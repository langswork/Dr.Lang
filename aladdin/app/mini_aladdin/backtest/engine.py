"""回测引擎(需求文档第12节):每月调仓、持有综合分前N名。

范围与防前视:
- 仅用可完整重建历史的三维:基本面(财报按"法定披露截止日"才可用)、技术面、风险面;
  政策/舆情历史评分无法重建(新闻接口只留存近期),不纳入回测
- 每个调仓日只用该日及之前的行情与"已披露"财报打分
纯函数设计,便于测试;先 precompute 各调仓日三维分,权重网格搜索时无需重复打分。
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd

from ..scoring.fundamental import score_fundamental_pool
from ..scoring.risk import score_risk_pool
from ..scoring.technical import score_technical

BT_DIMS = ("fundamental", "technical", "risk")


def month_end_dates(trade_dates: list[str]) -> list[str]:
    """每个自然月的最后一个交易日。trade_dates 为升序 YYYY-MM-DD。"""
    out = []
    for i, d in enumerate(trade_dates):
        if i == len(trade_dates) - 1 or trade_dates[i + 1][:7] != d[:7]:
            out.append(d)
    return out


def _report_available_date(report_date: str) -> dt.date:
    """财报视为可用的日期:报告期的法定披露截止日(保守口径)。

    库里没有公告日(披露日历接口已失效),只能按报告期推。旧口径"报告期+45天"
    对年报前视严重——12-31 + 45d = 02-15,早于法定截止 04-30 两个半月,
    回测会在 2 月就"看到"年报;对季报反而过度保守。宁可晚用、不可前视:
    年报/一季报 04-30,半年报 08-31,三季报 10-31。
    """
    rd = dt.date.fromisoformat(report_date)
    if rd.month == 12:
        return dt.date(rd.year + 1, 4, 30)
    if rd.month == 6:
        return dt.date(rd.year, 8, 31)
    if rd.month == 3:
        return dt.date(rd.year, 4, 30)
    if rd.month == 9:
        return dt.date(rd.year, 10, 31)
    return rd + dt.timedelta(days=45)


def pit_financial(fins: list[dict], asof: str) -> dict | None:
    """时点财报:法定披露截止日 <= asof 的最近一期(防前视)。"""
    usable = None
    asof_d = dt.date.fromisoformat(asof)
    for f in fins:  # fins 按 report_date 升序
        if _report_available_date(f["report_date"]) <= asof_d:
            usable = f
    return usable


def precompute_dim_history(quotes_map: dict[str, pd.DataFrame],
                           financials_map: dict[str, list[dict]],
                           rebalance_dates: list[str],
                           benchmark: pd.DataFrame | None = None,
                           target_capital: float = 1_000_000,
                           max_position_pct: float = 0.15,
                           category_map: dict[str, str] | None = None) -> dict[str, dict[str, dict[str, float]]]:
    """返回 {调仓日: {code: {fundamental, technical, risk}}}。

    category_map 提供时,基本面/风险面按分类内百分位打分(与实盘流水线口径一致)。
    """
    history: dict[str, dict[str, dict[str, float]]] = {}
    for d in rebalance_dates:
        trunc = {c: q[q["trade_date"] <= d] for c, q in quotes_map.items()}
        trunc = {c: q for c, q in trunc.items() if len(q) >= 70}  # 数据太短的剔除
        if len(trunc) < 2:
            continue
        bench_t = benchmark[benchmark["trade_date"] <= d] if benchmark is not None else None
        fins = {c: pit_financial(financials_map.get(c, []), d) for c in trunc}
        groups: dict[str, list[str]] = {}
        for c in trunc:
            groups.setdefault((category_map or {}).get(c, "_all"), []).append(c)
        fund: dict = {}
        risk: dict = {}
        for codes_g in groups.values():
            fund.update(score_fundamental_pool({c: fins[c] for c in codes_g}))
            risk.update(score_risk_pool({c: trunc[c] for c in codes_g},
                                        target_capital, max_position_pct))
        history[d] = {}
        for c, q in trunc.items():
            tech = score_technical(q, bench_t)
            fc, rc = fund.get(c) or {}, risk.get(c) or {}
            # 维度不可用(打分函数新增 available 标志)时该日剔除该票,
            # 不让占位分污染权重校准(审计:"缺失≠中性"应在回测同样成立)
            if not (fc.get("available", True) and rc.get("available", True)
                    and tech.get("available", True)):
                continue
            history[d][c] = {"fundamental": fc["score"],
                             "technical": tech["score"],
                             "risk": rc["score"]}
    return history


def _norm_weights(weights: dict[str, float]) -> dict[str, float]:
    w = {k: weights[k] for k in BT_DIMS}
    total = sum(w.values())
    return {k: v / total for k, v in w.items()}


def run_backtest(dim_history: dict[str, dict[str, dict[str, float]]],
                 quotes_map: dict[str, pd.DataFrame],
                 trade_dates: list[str],
                 weights: dict[str, float],
                 top_n: int = 2) -> dict:
    """按给定权重回放:调仓日选综合分前N名,等权持有到下个调仓日。

    返回 {"dates", "nav", "holdings": {调仓日: [codes]}}。
    """
    w = _norm_weights(weights)
    closes = {c: q.set_index("trade_date")["close"] for c, q in quotes_map.items()}
    rebal = sorted(dim_history.keys())
    if not rebal:
        return {"dates": [], "nav": [], "holdings": {}}

    holdings: dict[str, list[str]] = {}
    for d in rebal:
        scores = {c: sum(v[k] * w[k] for k in BT_DIMS) for c, v in dim_history[d].items()}
        holdings[d] = [c for c, _ in sorted(scores.items(), key=lambda x: -x[1])[:top_n]]

    start = rebal[0]
    dates = [d for d in trade_dates if d > start]
    nav, cur = [], 1.0
    held: list[str] = holdings[start]
    ri = 0
    prev_d = start
    for d in dates:
        # 若跨过了新的调仓日,切换持仓(调仓日收盘后生效)
        while ri + 1 < len(rebal) and rebal[ri + 1] <= prev_d:
            ri += 1
            held = holdings[rebal[ri]]
        rets = []
        for c in held:
            s = closes[c]
            if d in s.index and prev_d in s.index and s[prev_d] > 0:
                rets.append(s[d] / s[prev_d] - 1.0)
        cur *= 1.0 + (float(np.mean(rets)) if rets else 0.0)
        nav.append(cur)
        prev_d = d
    return {"dates": dates, "nav": nav, "holdings": holdings}


def perf_metrics(dates: list[str], nav: list[float],
                 bench_nav: list[float] | None = None) -> dict:
    """年化收益、年化波动、夏普(rf=0)、最大回撤、(对基准)月度胜率。"""
    if len(nav) < 20:
        return {"error": "样本不足"}
    s = pd.Series(nav, index=pd.to_datetime(dates))
    ret = s.pct_change().dropna()
    n = len(ret)
    ann_ret = float((nav[-1]) ** (250 / n) - 1)
    ann_vol = float(ret.std() * np.sqrt(250))
    sharpe = float(ret.mean() / ret.std() * np.sqrt(250)) if ret.std() > 0 else 0.0
    # 回撤基线含起始本金 1.0:nav 首点是"调仓日->次日"净值,旧写法漏掉
    # 起始点,首日亏损(如 nav=[0.9,...])被算成 0 回撤(审计发现)
    peak = np.maximum.accumulate([1.0] + list(nav))[1:]
    mdd = float((np.array(nav) / peak - 1).min())
    out = {"ann_return": round(ann_ret, 4), "ann_vol": round(ann_vol, 4),
           "sharpe": round(sharpe, 3), "max_drawdown": round(abs(mdd), 4),
           "days": n}
    if bench_nav and len(bench_nav) == len(nav):
        b = pd.Series(bench_nav, index=pd.to_datetime(dates))
        pm = s.resample("ME").last().pct_change().dropna()
        bm = b.resample("ME").last().pct_change().dropna()
        common = pm.index.intersection(bm.index)
        if len(common) > 0:
            out["monthly_win_rate"] = round(float((pm[common] > bm[common]).mean()), 3)
        bret = b.pct_change().dropna()
        out["bench_ann_return"] = round(float(bench_nav[-1] ** (250 / len(bret)) - 1), 4)
    return out


def grid_weights(step: float = 0.1, floor: float = 0.1) -> list[dict[str, float]]:
    """三维权重网格(和为1,每维≥floor)。step=0.1 -> 36组。"""
    combos = []
    n = round(1.0 / step)
    lo = round(floor / step)
    for a in range(lo, n - 2 * lo + 1):
        for b in range(lo, n - a - lo + 1):
            c = n - a - b
            if c < lo:
                continue
            combos.append({"fundamental": a * step, "technical": b * step, "risk": c * step})
    return combos


def stability_objective(m: dict) -> float:
    """稳定目标分(2026-11-19 用户目标:年化 ~10% 的稳定投资,不追高收益)。

    输入为 perf_metrics 的小数口径(0.10 = 10%)。年化收益 15% 封顶计酬
    (超过不奖励,避免追逐高收益组合);波动率 >15% 逐点扣分,
    最大回撤 >20% 每点扣 0.5 —— 与"稳定"目标同向。
    """
    reward = min(m.get("ann_return", 0.0), 0.15)
    penalty = (max(0.0, m.get("ann_vol", 0.0) - 0.15)
               + 0.5 * max(0.0, m.get("max_drawdown", 0.0) - 0.20))
    return round(reward - penalty, 4)


def calibrate(dim_history: dict, quotes_map: dict, trade_dates: list[str],
              top_n: int, train_ratio: float, default_weights: dict[str, float],
              overfit_drop: float = 0.30) -> dict:
    """网格搜索:训练期选稳定目标分最优权重,验证期检验;过拟合则回退默认权重。

    2026-11-19 之前按夏普选权重;现按 stability_objective(收益封顶+波动/回撤扣分)
    对齐用户"年化 ~10% 稳定"的目标。夏普仍输出供参考。
    """
    rebal = sorted(dim_history.keys())
    split_idx = int(len(rebal) * train_ratio)
    if split_idx < 6 or len(rebal) - split_idx < 3:
        return {"error": "调仓期数不足,无法做训练/验证切分", "n_rebalance": len(rebal)}
    split_date = rebal[split_idx]
    train_hist = {d: v for d, v in dim_history.items() if d < split_date}
    valid_hist = {d: v for d, v in dim_history.items() if d >= split_date}
    train_dates = [d for d in trade_dates if d < split_date]
    valid_dates = [d for d in trade_dates if d >= split_date]

    rows = []
    for w in grid_weights():
        bt = run_backtest(train_hist, quotes_map, train_dates, w, top_n)
        m = perf_metrics(bt["dates"], bt["nav"])
        if "error" not in m:
            rows.append({"weights": w, "train_stab": stability_objective(m),
                         "train_sharpe": m["sharpe"], "train_ann": m["ann_return"]})
    if not rows:
        return {"error": "训练期样本不足"}
    rows.sort(key=lambda r: -r["train_stab"])
    best = rows[0]

    bt_v = run_backtest(valid_hist, quotes_map, valid_dates, best["weights"], top_n)
    mv = perf_metrics(bt_v["dates"], bt_v["nav"])
    valid_stab = stability_objective(mv)
    valid_sharpe = mv.get("sharpe", 0.0)
    overfit = (best["train_stab"] > 0
               and valid_stab < best["train_stab"] * (1 - overfit_drop))
    return {
        "split_date": split_date,
        "best_weights": best["weights"],
        "train_stab": best["train_stab"],
        "train_sharpe": best["train_sharpe"],
        "valid_stab": valid_stab,
        "valid_sharpe": valid_sharpe,
        "overfit": bool(overfit),
        "chosen_weights": _norm_weights(default_weights) if overfit else best["weights"],
        "top5": rows[:5],
    }
