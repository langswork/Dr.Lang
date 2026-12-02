"""投研增强模块(Phase1: Anthropic Financial Services 集成)。

将 institutional-quality 的研究方法论翻译为可运行的 Python 模块。
"""

from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)

DISCLAIMER = "本报告为量化研究参考,不构成投资建议。数据来源详见各字段标注。"


def _name_for(code: str, pool: list[dict]) -> str:
    for s in pool:
        if s["code"] == code:
            return s["name"]
    return code


def _sector_for(code: str, pool: list[dict]) -> str:
    for s in pool:
        if s["code"] == code:
            return s.get("sector", "")
    return ""


def load_thesis_context(code: str, cfg: dict) -> dict:
    """构建 LLM 生成投资论点所需的数据上下文。

    汇集:最新财务指标、近期评分趋势、近30天新闻摘要。
    """
    from ..data.fundamental import load_latest_financials
    from ..data.sentiment_feed import load_news
    from ..db import get_db

    with get_db() as conn:
        scores = conn.execute(
            "SELECT trade_date, composite, signal FROM scores "
            "WHERE code=? ORDER BY trade_date DESC LIMIT 10", (code,)
        ).fetchall()

    fin = load_latest_financials(code)
    news = load_news(code, days=30)
    news_texts = [(n.get("title") or "") + "。" + (n.get("raw_text") or "")[:300]
                  for n in (news or [])[:20]]

    return {
        "code": code,
        "name": _name_for(code, cfg["stock_pool"]),
        "sector": _sector_for(code, cfg["stock_pool"]),
        "financials": {k: v for k, v in (fin or {}).items()
                       if k not in ("raw_json", "source") and v is not None},
        "score_trend": [dict(r) for r in (scores or [])],
        "recent_news": news_texts,
    }
