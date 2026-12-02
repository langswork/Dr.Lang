"""DeepSeek API 后端:OpenAI 兼容接口,中文金融文本表现好且成本低。

与 ClaudeScorer 共用同一份 rubric(评分口径跨后端统一),JSON 模式输出,指数退避重试。
"""

from __future__ import annotations

import json
import os
import time

import requests

from ..config import load_config
from .base import BaseScorer, LLMScore, input_hash, validate_llm_output
from .claude_scorer import RUBRICS, PROMPT_VERSION


def _safe_json_parse(raw: str) -> dict:
    """容错解析LLM返回的JSON: 处理markdown代码块、多余文本。

    解析失败抛 ValueError,绝不返回"中性50分"兜底:兜底值会作为成功结果
    被 CachedScorer 写入 llm_scores 缓存并永久固化(缓存键不含重试计数),
    一次坏输出会污染之后所有重跑。失败应走重试,重试尽则整批失败,
    与网络失败的失败语义一致——宁可本轮无评分,不静默固化坏数据。
    """
    import re
    # 1. 尝试直接解析
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        pass
    # 2. 尝试提取 ```json ... ``` 代码块
    m = re.search(r'```(?:json)?\s*(\{.*?\})\s*```', raw, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except (json.JSONDecodeError, ValueError):
            pass
    # 3. 尝试找第一个 { 到最后一个 }
    m = re.search(r'\{.*\}', raw, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except (json.JSONDecodeError, ValueError):
            pass
    raise ValueError(f"LLM 返回无法解析为 JSON: {str(raw)[:100]!r}")


class DeepSeekScorer(BaseScorer):
    name = "deepseek"

    def __init__(self, cfg: dict | None = None):
        cfg = cfg or load_config()
        c = cfg["llm"].get("deepseek", {})
        self.model_id = c.get("model", "deepseek-chat")
        self.base_url = c.get("base_url", "https://api.deepseek.com").rstrip("/")
        self.max_retries = c.get("max_retries", 3)
        self.prompt_version = PROMPT_VERSION
        self.api_key = c.get("api_key") or os.environ.get("DEEPSEEK_API_KEY", "")
        if not self.api_key:
            raise RuntimeError("未配置 DeepSeek API key(config.llm.deepseek.api_key 或环境变量 DEEPSEEK_API_KEY)")

    def _call_one(self, text: str, task: str) -> LLMScore:
        system = (
            RUBRICS[task]
            + '\n只返回一个JSON对象,格式:'
            '{"score": <0-100>, "label": "positive|neutral|negative|n/a", '
            '"confidence": <0-1>, "reason": "一句话理由,不超过50字"}'
        )
        delay = 2.0
        last_err: Exception | None = None
        for _ in range(self.max_retries):
            try:
                resp = requests.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "model": self.model_id,
                        "messages": [{"role": "system", "content": system},
                                     {"role": "user", "content": text[:6000]}],
                        "temperature": 0,
                        "max_tokens": 300,
                        "response_format": {"type": "json_object"},
                    },
                    timeout=60,
                )
                resp.raise_for_status()
                # choices 为空/无 content 时立即抛错进重试,不要 IndexError 白等下一轮
                choices = resp.json().get("choices") or []
                if not choices:
                    raise ValueError("DeepSeek 响应无 choices")
                raw = (choices[0].get("message") or {}).get("content")
                if not raw:
                    raise ValueError("DeepSeek 响应 content 为空")
                # 容错: 尝试从markdown代码块提取JSON(解析失败会 raise,走重试)
                data = _safe_json_parse(raw)
                data = validate_llm_output(data)
                return LLMScore(
                    task=task, score=data["score"], label=data["label"],
                    confidence=data["confidence"], reason=data["reason"],
                    # 缓存键用裸 model_id(CachedScorer 以此查询)。曾写 "deepseek:deepseek-chat"
                    # 与查询键 "deepseek-chat" 错位,1762 条缓存全部不可见、每轮全量重跑
                    model=self.model_id, prompt_version=self.prompt_version,
                    input_hash=input_hash(text),
                )
            except Exception as e:  # noqa: BLE001 - 网络/解析错误统一退避重试
                last_err = e
                time.sleep(delay)
                delay *= 2
        raise RuntimeError(f"DeepSeek 评分失败({self.max_retries}次重试后)") from last_err

    def score_batch(self, texts: list[str], task: str) -> list[LLMScore]:
        return [self._call_one(t, task) for t in texts]
