"""政策面打分(权重20%):官方媒体政策文本的关键词命中 + 时间衰减。

原型阶段用"新闻联播全文关键词命中"量化政策方向一致性(需求文档 7.2 第二项);
"国家级政策直接受益度"的 LLM 相关度精判(强制 ClaudeScorer)在配置 API key 后启用。
打分口径:基准 50 分,每次命中按时间衰减加分,负面监管关键词扣分,截断到 0-100。
"""

from __future__ import annotations

import datetime as dt
import math

from .utils import clamp

HIT_POINTS = 3.0        # 单次关键词命中的基础加分(衰减前)
NEG_POINTS = 10.0       # 单次负面关键词命中扣分
MAX_HITS_PER_EVENT = 5  # 单篇文本命中计分上限(防单篇长文刷分)
GAIN_CEILING = 45.0     # 加分上限(50+45=95,留出LLM精判空间)
GAIN_SCALE = 40.0       # 边际递减速率:raw_gain=40 时到达上限的 63%


def _decay(days_ago: float, half_life: float) -> float:
    return math.pow(0.5, max(days_ago, 0) / half_life)


def score_policy(events: list[dict], keywords: list[str], negative_keywords: list[str],
                 today: dt.date, half_life_days: float = 30.0) -> dict:
    """events: [{"pub_date": "YYYY-MM-DD", "title": str, "raw_text": str}, ...]

    返回 {"score", "detail": {命中明细}, "available"}。
    """
    if not events:
        return {"score": 50.0, "available": False,
                "detail": {"note": "无政策文本数据,维度不计入综合分"}}
    if not keywords:
        # 板块未配置关键词:维度缺失而非中性 50 —— 50 分会被当"真实政策面"
        # 以 0.20 权重进综合分,与配了关键词的板块产生纯配置性偏差
        # (审计实测:北方华创 50 vs 中芯国际 94,只因关键词表不对称)
        return {"score": 50.0, "available": False,
                "detail": {"note": "该板块未配置政策关键词,维度不计入综合分"}}

    gain, loss = 0.0, 0.0
    hits: list[dict] = []
    for ev in events:
        try:
            d = dt.date.fromisoformat(str(ev["pub_date"])[:10])
        except ValueError:
            continue
        decay = _decay((today - d).days, half_life_days)
        text = (ev.get("title") or "") + (ev.get("raw_text") or "")
        ev_hits = 0
        for kw in keywords:
            n = text.count(kw)
            if n and ev_hits < MAX_HITS_PER_EVENT:
                take = min(n, MAX_HITS_PER_EVENT - ev_hits)
                ev_hits += take
                gain += HIT_POINTS * take * decay
                hits.append({"date": str(d), "keyword": kw, "count": take,
                             "decay": round(decay, 3)})
        for kw in negative_keywords:
            if kw in text:
                loss += NEG_POINTS * decay
                hits.append({"date": str(d), "keyword": f"-{kw}", "count": 1,
                             "decay": round(decay, 3)})

    # 边际递减:高频关键词(如"人工智能")不至于把所有相关股都推到满分
    gain_capped = GAIN_CEILING * (1.0 - math.exp(-gain / GAIN_SCALE))
    score = clamp(50.0 + gain_capped - loss)
    return {"score": round(score, 2), "available": True,
            "detail": {"hits": hits[:50], "gain": round(gain_capped, 2), "raw_gain": round(gain, 2),
                       "loss": round(loss, 2),
                       "method": "新闻联播关键词命中+30日半衰期+边际递减;LLM相关度精判待启用"}}
