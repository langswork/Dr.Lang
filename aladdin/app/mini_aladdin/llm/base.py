"""LLM 评分后端抽象基类 + 统一 JSON schema(需求文档第 6 节)。

业务代码只依赖 BaseScorer,切换模型只改 config,不改代码(策略模式)。
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass

TASKS = ("sentiment", "policy_relevance", "report_risk")
LABELS = ("positive", "neutral", "negative", "n/a")


def validate_llm_output(data: dict) -> dict:
    """LLM 返回值的统一规整:坏输出 raise 走重试,绝不静默固化。

    - label 不在白名单(如模型回了"利好"/"Positive")-> ValueError,走重试:
      sentiment 计数只认精确匹配,白名单外的 label 会被当"既非正也非负"
      静默按中性计(审计发现);
    - score/confidence 越界 -> 钳制到 [0,100]/[0,1];
    - NaN/Inf(json 接受裸 NaN 字面量,float() 会成功)-> 视为解析失败,
      否则 NaN 会进 llm_scores 缓存并固化。
    """
    import math

    label = str(data.get("label", ""))
    if label not in LABELS:
        raise ValueError(f"LLM label 不在白名单: {label!r}")
    try:
        score = float(data["score"])
        confidence = float(data["confidence"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("LLM 返回缺少 score/confidence") from None
    if not (math.isfinite(score) and math.isfinite(confidence)):
        raise ValueError("LLM 返回含 NaN/Inf")
    return {"score": min(max(score, 0.0), 100.0),
            "label": label,
            "confidence": min(max(confidence, 0.0), 1.0),
            "reason": str(data.get("reason", ""))[:100]}


@dataclass
class LLMScore:
    task: str
    score: float          # 0-100
    label: str            # positive | neutral | negative | n/a
    confidence: float     # 0.0-1.0
    reason: str           # 一句话理由(<=50字)
    model: str            # 后端标识+版本
    prompt_version: str   # rubric 版本号
    input_hash: str       # 输入文本 sha256 前16位

    def to_dict(self) -> dict:
        return asdict(self)


def input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class BaseScorer(ABC):
    """所有后端必须实现批量接口 score_batch。"""

    name: str = "base"

    @abstractmethod
    def score_batch(self, texts: list[str], task: str) -> list[LLMScore]:
        ...

    def score_one(self, text: str, task: str) -> LLMScore:
        return self.score_batch([text], task)[0]
