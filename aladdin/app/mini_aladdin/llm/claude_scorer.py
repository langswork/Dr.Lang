"""Claude API 后端(默认生产后端):固定 rubric + 只返回 JSON,指数退避重试。"""

from __future__ import annotations

import json
import time

from ..config import anthropic_api_key, load_config
from .base import BaseScorer, LLMScore, input_hash, validate_llm_output

PROMPT_VERSION = "rubric-v1"

RUBRICS = {
    "sentiment": (
        "你是A股财经新闻情感分类器。对给定文本判断对相关上市公司股价的短期影响:\n"
        "positive(利好)/ neutral(中性)/ negative(利空)。\n"
        "score:0-100,50为中性,>50偏利好,<50偏利空。confidence:你的确定程度0-1。"
    ),
    "policy_relevance": (
        "你是A股政策分析师。判断给定政策文本与目标公司主营业务的相关受益程度。\n"
        "score:0-100,0完全无关,100直接重大利好。label固定填n/a。confidence:0-1。"
    ),
    "report_risk": (
        "你是年报风险审查员。从给定年报片段中判断风险信号强度。\n"
        "score:0-100,分数越高风险越大。label:negative表示有明确风险信号,neutral表示无。"
    ),
    "thesis_assessment": (
        "你是A股权益研究员。基于给定数据构建投资论点,评估该股票的投资价值。\n"
        "score:0-100,分数越高投资价值越大。label填n/a。confidence:0-1。\n"
        "返回的reason字段需为完整JSON,包含direction/pillars/risks/conviction等字段。"
    ),
}


class ClaudeScorer(BaseScorer):
    name = "claude"

    def __init__(self, cfg: dict | None = None):
        cfg = cfg or load_config()
        c = cfg["llm"]["claude"]
        self.model_id = c.get("model", "claude-sonnet-4-6")
        self.max_retries = c.get("max_retries", 3)
        self.prompt_version = PROMPT_VERSION
        key = anthropic_api_key(cfg)
        if not key:
            raise RuntimeError("未配置 Anthropic API key(config.llm.claude.api_key 或环境变量 ANTHROPIC_API_KEY)")
        import anthropic
        # timeout: SDK 默认 600s,一次挂死的 HTTPS 读会拖满 10 分钟;
        # 60s 与 DeepSeekScorer 口径一致(max_tokens=300 的健康响应约 2-5s)。
        # max_retries=0: 重试策略单一来源——_call_one 自己的指数退避循环,
        # SDK 层重试(默认2次)会叠加成 3×3 次且每次都可能再拖 60s。
        self.client = anthropic.Anthropic(api_key=key, timeout=60.0, max_retries=0)

    def _call_one(self, text: str, task: str) -> LLMScore:
        system = (
            RUBRICS[task]
            + '\n只返回一个JSON对象,不要任何其他文字,格式:'
            '{"score": <0-100>, "label": "positive|neutral|negative|n/a", '
            '"confidence": <0-1>, "reason": "一句话理由,不超过50字"}'
        )
        delay = 2.0
        last_err: Exception | None = None
        for _ in range(self.max_retries):
            try:
                resp = self.client.messages.create(
                    model=self.model_id, max_tokens=300, system=system,
                    messages=[{"role": "user", "content": text[:6000]}],
                )
                # 首个 content 块可能不是 text(思考块等),遍历找文本块;找不到 raise 走重试
                texts = [b.text for b in resp.content
                         if getattr(b, "type", None) == "text" and getattr(b, "text", None)]
                if not texts:
                    raise ValueError("Claude 响应无文本块")
                from .deepseek_scorer import _safe_json_parse
                data = validate_llm_output(_safe_json_parse(texts[0]))
                return LLMScore(
                    task=task, score=data["score"], label=data["label"],
                    confidence=data["confidence"], reason=data["reason"],
                    model=self.model_id, prompt_version=self.prompt_version,
                    input_hash=input_hash(text),
                )
            except Exception as e:  # noqa: BLE001 - 网络/解析错误统一退避重试
                last_err = e
                time.sleep(delay)
                delay *= 2
        raise RuntimeError(f"Claude 评分失败({self.max_retries}次重试后)") from last_err

    def score_batch(self, texts: list[str], task: str) -> list[LLMScore]:
        return [self._call_one(t, task) for t in texts]


def build_scorer(cfg: dict | None = None):
    """按 config 构造评分后端(带缓存)。mock 后端不缓存(结果恒定)。"""
    from .cache import CachedScorer
    from .mock_scorer import MockScorer

    cfg = cfg or load_config()
    primary = cfg["llm"].get("primary", "mock")
    if primary == "claude":
        return CachedScorer(ClaudeScorer(cfg))
    if primary == "deepseek":
        from .deepseek_scorer import DeepSeekScorer
        return CachedScorer(DeepSeekScorer(cfg))
    if primary in ("xuanyuan", "fingpt"):
        raise NotImplementedError(f"{primary} 后端接口已预留,尚未实现(见需求文档 6.3/6.4)")
    return MockScorer()
