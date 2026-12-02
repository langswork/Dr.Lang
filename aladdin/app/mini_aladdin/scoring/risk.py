"""风险面打分(权重20%,得分越高风险越低)。

原型阶段覆盖:波动率、最大回撤、流动性;
股权质押/商誉/解禁/业绩地雷需 Tushare token 或年报解析,先中性处理并标注。
"""

from __future__ import annotations

import pandas as pd

from .utils import annualized_volatility, clamp, fill_missing_score, max_drawdown, pool_percentile

SUB_WEIGHTS = {"volatility": 0.35, "drawdown": 0.30, "liquidity": 0.35}


def _liquidity_days(quotes: pd.DataFrame, target_capital: float, max_position_pct: float) -> float | None:
    """按"单日建仓不超过日均成交额2%"测算建仓所需天数(原始值,打分前先百分位)。

    审计发现旧实现直接对 days_needed 做钳制映射:全池日均成交额巨大时
    days_needed≈0,53 只流动性分恒为 100 —— 0.35 子权重是死权重,
    且 amount 缺失时反而给 50(与"缺失≠中性"相反)。
    """
    if "amount" not in quotes.columns or len(quotes) < 20:
        return None
    avg_amount = float(quotes["amount"].tail(20).mean())
    if avg_amount <= 0 or pd.isna(avg_amount):
        return None
    target_position = target_capital * max_position_pct
    return target_position / (avg_amount * 0.02)


def score_risk_pool(quotes_map: dict[str, pd.DataFrame], target_capital: float = 1_000_000,
                    max_position_pct: float = 0.15) -> dict[str, dict]:
    codes = list(quotes_map)

    vols = {c: annualized_volatility(quotes_map[c]["close"]) for c in codes}
    dds = {c: max_drawdown(quotes_map[c]["close"]) for c in codes}
    days_map = {c: _liquidity_days(quotes_map[c], target_capital, max_position_pct) for c in codes}
    vol_pct = pool_percentile(vols, higher_better=False)     # 低波动高分
    dd_pct = pool_percentile(dds, higher_better=False)       # 低回撤高分
    liq_pct = pool_percentile(days_map, higher_better=False)  # 建仓天数越少越好

    # 覆盖率判据(与 fundamental 同口径):池内有效占比 <30% 的子项是常数,
    # 剔除并重归一,不给 40/50 占位(审计:流动性旧实现恒 100,死权重)
    n = len(codes)
    keep: dict[str, dict] = {}
    for name, pct in (("volatility", vol_pct), ("drawdown", dd_pct), ("liquidity", liq_pct)):
        cov = sum(1 for v in pct.values() if v is not None) / n if n else 0.0
        if cov >= 0.3:
            keep[name] = pct

    out: dict[str, dict] = {}
    for c in codes:
        # 每只股票只计入自己有值的子项并重归一:缺失即剔除,不给中性占位
        subs = {k: keep[k][c] for k in keep if keep[k][c] is not None}
        w_total = sum(SUB_WEIGHTS[k] for k in subs)
        notes = ["股权质押/商誉/解禁/业绩地雷项待接入 Tushare 后启用,当前未计入"]
        if w_total <= 0:
            out[c] = {"score": 50.0, "available": False,
                      "detail": {"note": "波动/回撤/流动性均无数据,维度不计入综合分"},
                      "notes": notes}
            continue
        total = sum(subs[k] * SUB_WEIGHTS[k] for k in subs) / w_total
        out[c] = {
            "score": round(total, 2),
            "available": True,
            "detail": {
                "volatility_pct60d": vols[c] and round(vols[c], 2),
                "volatility_score": subs.get("volatility"),
                "max_drawdown_250d": dds[c] and round(dds[c], 2),
                "drawdown_score": subs.get("drawdown"),
                "liquidity_days": (round(days_map[c], 3) if days_map[c] is not None else None),
                "liquidity_score": subs.get("liquidity"),
            },
            "notes": notes,
        }
    return out
