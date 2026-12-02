"""舆情面打分(权重15%):媒体情感 + 舆论热度变化(需求文档 7.3)。

媒体情感:LLM 后端三分类,得分 =(正面数-负面数)/总数 映射到 0-100;
热度:近7日日均提及量 vs 近30日日均,异常放量(>3倍)且负面主导则扣分;
研报态度/重大负面事件子项待数据源接入,权重归一到前两项。
"""

from __future__ import annotations

import datetime as dt

from .utils import clamp

SUB_W = {"media": 0.7, "heat": 0.3}


def score_sentiment(news: list[dict], today: dt.date,
                    lookback_days: int = 14, heat_short: int = 7, heat_long: int = 30) -> dict:
    """news: [{"pub_date": "YYYY-MM-DD ...", "label": "positive|neutral|negative"}, ...]

    label 由 LLM 后端标注(mock 后端全部 neutral,报告标注)。
    """
    if not news:
        return {"score": 50.0, "available": False,
                "detail": {"note": "无个股新闻数据,维度不计入综合分"}}

    def days_ago(item: dict) -> float | None:
        try:
            d = dt.date.fromisoformat(str(item["pub_date"])[:10])
            return (today - d).days
        except ValueError:
            return None

    dated = [(days_ago(n), n) for n in news]
    dated = [(a, n) for a, n in dated if a is not None and a >= 0]

    # 媒体情感:lookback 窗口内三分类计数;窗口内无新闻时 media 缺失,
    # 只按热度打分并重归一(旧代码给 50 占位,与热度加权后把无舆情拉到 44 分,
    # 违反"缺失≠中性")
    window = [n for a, n in dated if a <= lookback_days]
    pos = sum(1 for n in window if n.get("label") == "positive")
    neg = sum(1 for n in window if n.get("label") == "negative")
    total = len(window)
    media = clamp(50.0 + (pos - neg) / total * 50.0) if total > 0 else None

    # 热度:短窗日均 vs 长窗日均
    short_n = sum(1 for a, _ in dated if a <= heat_short)
    long_n = sum(1 for a, _ in dated if a <= heat_long)
    short_avg = short_n / heat_short
    long_avg = long_n / heat_long
    ratio = short_avg / long_avg if long_avg > 0 else 1.0
    negative_dominant = total > 0 and neg > pos
    if ratio > 3 and negative_dominant:
        heat = 20.0     # 异常放量且负面主导:风险信号
    elif ratio > 3:
        heat = 70.0     # 放量但非负面:关注度提升
    else:
        heat = clamp(50.0 + (ratio - 1.0) * 20.0, 20, 80)

    if media is None:
        score = heat
    else:
        score = media * SUB_W["media"] + heat * SUB_W["heat"]
    return {"score": round(score, 2), "available": True,
            "detail": {"media_score": round(media, 2) if media is not None else None,
                       "heat_score": round(heat, 2),
                       "pos": pos, "neg": neg, "total_14d": total,
                       "heat_ratio": round(ratio, 2),
                       "note": ("14日窗口内无新闻,媒体情感缺失,只按热度打分"
                                if media is None else
                                "研报态度/重大负面事件子项待接入,权重归一到情感+热度")}}
