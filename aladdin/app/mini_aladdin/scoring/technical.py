"""技术面打分(权重15%):均线排列、MACD、量价配合、相对强度、北向资金。

每项 0-20 分;不可用项(如北向资金在非东财网络环境)剔除后按可用项等比映射到 0-100。
"""

from __future__ import annotations

import pandas as pd

from .utils import clamp, ma, macd


def score_technical(quotes: pd.DataFrame, benchmark: pd.DataFrame | None = None,
                    northbound: float | None = None) -> dict:
    """quotes: 单股日线(升序,含 close/volume);benchmark: 基准指数日线。"""
    close, volume = quotes["close"], quotes["volume"]
    items: dict[str, float | None] = {}
    notes: list[str] = []

    # 1) 均线多头排列 MA5>MA20>MA60
    if len(close) >= 60:
        ma5, ma20, ma60 = ma(close, 5).iloc[-1], ma(close, 20).iloc[-1], ma(close, 60).iloc[-1]
        if ma5 > ma20 > ma60:
            items["ma_trend"] = 20.0
        elif ma5 > ma20:
            items["ma_trend"] = 12.0
        elif close.iloc[-1] > ma20:
            items["ma_trend"] = 8.0
        else:
            items["ma_trend"] = 2.0
    else:
        items["ma_trend"] = None
        notes.append("K线不足60日,均线项缺失")

    # 2) MACD 位置
    if len(close) >= 35:
        dif, dea, _hist = macd(close)
        d, e = dif.iloc[-1], dea.iloc[-1]
        if d > e and d > 0:
            items["macd"] = 20.0
        elif d > e:
            items["macd"] = 13.0
        elif d > 0:
            items["macd"] = 8.0
        else:
            items["macd"] = 3.0
    else:
        items["macd"] = None

    # 3) 量价配合:近20日上涨日均量 / 下跌日均量
    if len(close) >= 21:
        chg = close.diff().tail(20)
        vol20 = volume.tail(20)
        up_vol = vol20[chg > 0].mean()
        down_vol = vol20[chg < 0].mean()
        if pd.isna(up_vol) or pd.isna(down_vol) or down_vol == 0:
            items["vol_price"] = 10.0
        else:
            ratio = up_vol / down_vol
            items["vol_price"] = clamp((ratio - 0.5) / 1.5 * 20, 0, 20)  # ratio 0.5->0分, 2.0->20分
    else:
        items["vol_price"] = None

    # 4) 相对强度 RS:近60日收益 vs 基准(按日期对齐,不用位置对齐——
    # 位置对齐在基准冻结/缺最新日时会拿错误窗口比较且无任何告警,审计发现)
    if benchmark is not None and len(close) >= 61 and len(benchmark) >= 61:
        bench = benchmark
        if "trade_date" in quotes.columns and "trade_date" in benchmark.columns:
            stock_end = quotes["trade_date"].iloc[-1]
            bench = benchmark[benchmark["trade_date"] <= stock_end].tail(61)
            if len(bench) < 61:
                bench = benchmark.tail(61)
        r_stock = close.iloc[-1] / close.iloc[-61] - 1
        r_bench = bench["close"].iloc[-1] / bench["close"].iloc[0] - 1
        excess = (r_stock - r_bench) * 100  # 百分点
        items["rs"] = clamp(10 + excess / 3, 0, 20)  # 超额+30pct 满分,-30pct 0分
    else:
        items["rs"] = None
        notes.append("基准指数不可用,RS 项缺失")

    # 5) 北向资金近20日净流入方向(东财独有,不可用则缺失)
    if northbound is not None:
        items["northbound"] = 20.0 if northbound > 0 else 5.0
    else:
        items["northbound"] = None
        notes.append("北向资金数据不可用(需东财源),该项不计入")

    avail = {k: v for k, v in items.items() if v is not None}
    # V2.4:available=False 时 score 返回 None 而非占位 50.0(同 scoring/fundamental.py,
    # 四审查报告 #4);pipeline 原样把 None 传给 v22.timing_module 做缺失重归一。
    score = round(sum(avail.values()) / (20 * len(avail)) * 100, 2) if avail else None
    return {"score": score, "available": bool(avail),
            "detail": {k: (round(v, 2) if v is not None else None) for k, v in items.items()},
            "notes": notes}
