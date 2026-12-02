"""Mock 后端:无 API key 时的占位实现,一律返回中性 50 分。

用途:1) 开发/测试阶段跑通流程;2) pytest 的确定性用例。
舆情/政策维度用它时,报告会标注"LLM 后端未启用,维度为中性占位"。
"""

from __future__ import annotations

from .base import BaseScorer, LLMScore, input_hash


class MockScorer(BaseScorer):
    name = "mock"
    model_id = "mock-v0"
    prompt_version = "rubric-v0"

    def score_batch(self, texts: list[str], task: str) -> list[LLMScore]:
        return [
            LLMScore(task=task, score=50.0, label="neutral", confidence=1.0,
                     reason="mock后端占位:未启用真实LLM", model=self.model_id,
                     prompt_version=self.prompt_version, input_hash=input_hash(t))
            for t in texts
        ]
