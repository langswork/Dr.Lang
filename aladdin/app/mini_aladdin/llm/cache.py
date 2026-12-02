"""评分缓存:按 (input_hash, task, model, prompt_version) 存 SQLite,保证可复现且省成本。"""

from __future__ import annotations

from ..db import get_db
from .base import LLMScore


def get_cached(ih: str, task: str, model: str, prompt_version: str) -> LLMScore | None:
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM llm_scores WHERE input_hash=? AND task=? AND model=? AND prompt_version=?",
            (ih, task, model, prompt_version),
        ).fetchone()
    if not row:
        return None
    return LLMScore(task=row["task"], score=row["score"], label=row["label"],
                    confidence=row["confidence"], reason=row["reason"], model=row["model"],
                    prompt_version=row["prompt_version"], input_hash=row["input_hash"])


def put_cached(s: LLMScore) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO llm_scores(input_hash, task, model, prompt_version, score, label, confidence, reason) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (s.input_hash, s.task, s.model, s.prompt_version, s.score, s.label, s.confidence, s.reason),
        )
        conn.commit()


class CachedScorer:
    """给任意后端加缓存的装饰器式包装,批量缓存查找减少 DB 往返。"""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name

    def score_batch(self, texts, task):
        from .base import input_hash
        results: list = [None] * len(texts)
        misses, miss_idx = [], []

        # 批量查找缓存(单次 DB 连接)
        with get_db() as conn:
            for i, t in enumerate(texts):
                ih = input_hash(t)
                row = conn.execute(
                    "SELECT * FROM llm_scores WHERE input_hash=? AND task=? AND model=? AND prompt_version=?",
                    (ih, task, self.inner.model_id, self.inner.prompt_version),
                ).fetchone()
                if row:
                    results[i] = LLMScore(
                        task=row["task"], score=row["score"], label=row["label"],
                        confidence=row["confidence"], reason=row["reason"], model=row["model"],
                        prompt_version=row["prompt_version"], input_hash=row["input_hash"])
                else:
                    misses.append(t)
                    miss_idx.append(i)

        if misses:
            fresh = self.inner.score_batch(misses, task)
            # 批量写入缓存(单次连接)
            with get_db() as conn:
                for j, s in zip(miss_idx, fresh):
                    conn.execute(
                        "INSERT OR REPLACE INTO llm_scores(input_hash, task, model, prompt_version, "
                        "score, label, confidence, reason) VALUES(?,?,?,?,?,?,?,?)",
                        (s.input_hash, s.task, s.model, s.prompt_version, s.score, s.label,
                         s.confidence, s.reason),
                    )
                    results[j] = s
                conn.commit()
        return results
