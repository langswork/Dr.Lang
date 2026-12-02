"""建议持有时间模块(用户核心需求,需求文档 v2 之外的新增设计)。

原理:按"驱动因子结构"推断信号的衰减速度——
  - 技术面/舆情面主导的高分:信号衰减快 -> 短线(1~4周)
  - 基本面/政策面主导的高分:逻辑兑现慢 -> 长线(3~6个月)
  - 驱动均衡:中线(1~3个月)

持有期是"复评节奏",不是"分数不变的承诺":评分每日更新,信号有黏性规则
(见 scoring.composite.sticky_signal,连续5个交易日或慢变量实质转向才翻转)。
2026-09-19 用户反馈后措辞从"中长线:3~6个月"改为"长线信号:3~6个月复评",
避免把复评周期误解为持有保证。

持有期建议始终附带退出条件(止损价、信号降级即离场、到期复评),
后续回测模块可用历史信号在 5/20/60/120 交易日的收益分布校准这些区间。
"""

from __future__ import annotations

import pandas as pd

from .utils import atr

SLOW_DIMS = ("fundamental", "policy")     # 慢变量:逻辑兑现以季度计
FAST_DIMS = ("technical", "sentiment")    # 快变量:信号以周计衰减

HORIZONS = {
    "short": {"label": "短线信号:1~4 周复评", "review_days": 10},
    "medium": {"label": "中线信号:1~3 个月复评", "review_days": 20},
    "long": {"label": "长线信号:3~6 个月复评", "review_days": 40},
}


def driver_structure(dims: dict[str, float], weights: dict[str, float]) -> dict:
    """计算慢/快变量的加权平均得分与贡献占比(风险面是约束项,不参与驱动归因)。

    归因用"组内加权平均分"而非贡献占比:慢变量权重和(0.50)天然大于
    快变量(0.30),直接比占比会系统性偏向慢变量。
    """
    contrib = {k: dims[k] * weights[k] for k in dims if k != "risk" and k in weights}
    total = sum(contrib.values())
    slow_keys = [k for k in SLOW_DIMS if k in contrib]
    fast_keys = [k for k in FAST_DIMS if k in contrib]
    slow_w = sum(weights[k] for k in slow_keys)
    fast_w = sum(weights[k] for k in fast_keys)
    slow_avg = sum(dims[k] * weights[k] for k in slow_keys) / slow_w if slow_w else 0.0
    fast_avg = sum(dims[k] * weights[k] for k in fast_keys) / fast_w if fast_w else 0.0
    slow_share = sum(contrib[k] for k in slow_keys) / total if total > 0 else 0.5
    return {"slow_avg": round(slow_avg, 2), "fast_avg": round(fast_avg, 2),
            "slow_share": round(slow_share, 3), "fast_share": round(1 - slow_share, 3),
            "contrib": {k: round(v, 2) for k, v in contrib.items()}}


def suggest_holding(dims: dict[str, float], weights: dict[str, float], signal: str,
                    quotes: pd.DataFrame | None = None,
                    stop_loss_pct: float = 0.12) -> dict:
    """返回持有期建议(dict,存库为 JSON)。

    dims: 五维得分;quotes: 日线(用于 ATR 止损价);signal: 文档第八节标签。
    """
    if signal == "回避":
        return {
            "horizon": "none",
            "label": "回避:存在一级否决或评分过低,不纳入投资池",
            "drivers": driver_structure(dims, weights),
            "exit_rules": ["一级否决条件不允许被其他维度高分抵消", "若已误持,建议按纪律离场"],
            "review_days": 5,
        }

    if signal == "卖出":
        return {
            "horizon": "none",
            "label": "卖出:原投资逻辑被破坏或重大风险暴露",
            "drivers": driver_structure(dims, weights),
            "exit_rules": ["原有投资逻辑被破坏:基本面显著恶化、重大风险暴露或评分跌破观察下界",
                           "已持仓的退出/降仓判断,按纪律执行,不因沉没成本拖延"],
            "review_days": 5,
        }

    if signal == "等待":
        return {
            "horizon": "wait",
            "label": "等待:质量达标但估值/买点透支",
            "drivers": driver_structure(dims, weights),
            "reason": "基本面达到质量线,但近一年涨幅过大,估值或买点不理想;不是否定公司,"
                      "而是等待更合理价格或更明确的业绩验证",
            "exit_rules": ["等待价格回调或业绩兑现后再评估,不追高"],
            "review_days": 10,
        }

    ds = driver_structure(dims, weights)
    # 归因时只看得分>=60的"有效驱动"维度;全都平庸时归中线
    strong_slow = [k for k in SLOW_DIMS if dims.get(k, 0) >= 60]
    strong_fast = [k for k in FAST_DIMS if dims.get(k, 0) >= 60]

    if ds["slow_avg"] >= ds["fast_avg"] + 10 and strong_slow:
        horizon = "long"
        reason = ("基本面/政策面主导(慢变量均分 {:.0f} vs 快变量 {:.0f}),"
                  "逻辑兑现需以季度计;持有期指复评节奏,评分每日更新".format(
                      ds["slow_avg"], ds["fast_avg"]))
    elif ds["fast_avg"] >= ds["slow_avg"] + 10 and strong_fast:
        horizon = "short"
        reason = "技术面/舆情面主导(快变量均分 {:.0f} vs 慢变量 {:.0f}),信号衰减快,宜短持勤复评".format(
            ds["fast_avg"], ds["slow_avg"])
    else:
        horizon = "medium"
        reason = "快慢变量驱动均衡,按中线持有并跟踪驱动结构变化"

    exit_rules = [
        "信号降级(慢变量实质恶化立即降级;否则连续5个交易日确认;或跌破止损价)即离场/减仓",
        f"固定止损:自成本价回撤 -{stop_loss_pct:.0%} 触发减仓提示",
        "到期复评:持有期届满重新跑评分,驱动结构变化则调整",
        "评分为每日快照:持有期是复评节奏,不代表分数在此期间保持不变",
    ]
    stop_price = None
    if quotes is not None and len(quotes) >= 15:
        last_close = float(quotes["close"].iloc[-1])
        a = atr(quotes, 14).iloc[-1]
        if pd.notna(a):
            # 2倍ATR 与固定止损比例取更严的一个。止损价越高 = 容忍回撤越小 = 越严,所以用 max。
            # (高波动标的 2×ATR 可能远超固定比例,用 min 会把止损放宽成一倍以上,与"取严"相反。)
            stop_price = round(max(last_close - 2 * float(a), last_close * (1 - stop_loss_pct)), 2)
            exit_rules.insert(0, f"技术止损参考价:{stop_price}(现价-2×ATR14 与 -{stop_loss_pct:.0%} 取严)")

    return {
        "horizon": horizon,
        "label": HORIZONS[horizon]["label"],
        "reason": reason,
        "drivers": ds,
        "stop_price": stop_price,
        "exit_rules": exit_rules,
        "review_days": HORIZONS[horizon]["review_days"],
    }
