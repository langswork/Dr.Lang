"""组合层面风险评估(需求文档第 8 节)。

- 组合 VaR:95%,历史模拟法,250 交易日窗口
- 集中度:单票仓位上限 15%、单一细分赛道合计上限 40%
- 相关性:成员/候选两两相关系数 > 0.85 提示同质化
- 压力测试:流动性冲击、单日板块跌停、美国出口管制升级(算力链降档)
- 止损纪律:个股回撤 -12% 减仓提示;组合回撤 -8% 降仓提示

positions 表为空时,退化为"最新评分前 N 名等权模拟组合"演示口径(明确标注)。
结果写入 risk_snapshots,并由 Web /risk 页展示。

用法:uv run python -m mini_aladdin.risk.portfolio
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar

import numpy as np
import pandas as pd

from ..config import load_config
from ..db import get_db, init_db

log = logging.getLogger(__name__)

VAR_WINDOW = 250          # 历史模拟窗口(交易日)
VAR_ALPHA = 0.95
CORR_THRESHOLD = 0.85
CORR_MIN_OVERLAP = 60     # 相关系数最少重叠样本
SIM_TOP_N = 5             # 无持仓时的模拟组合规模

# 压力情景参数(需求 8:三情景,幅度为可审计的固定假设)
COMPUTE_CHAIN_SECTORS = ("算力芯片", "算力服务器", "光模块")
SCENARIO_EXPORT_CONTROL = {"chain_drop": 0.15, "other_drop": 0.03}   # 算力链 -15%,其余 -3%
LIQUIDITY_EXTRA_LOSS_PER_DAY = 0.005                                 # 清仓每多 1 天,冲击成本 +0.5%

# 汇率:持仓市值统一按人民币口径(与 execution.virtual_portfolio 一致)。
# positions.avg_cost 对美股/港股存的是折算后的人民币成本,daily_quotes 里
# 美股/港股 close 是外币原币价格 —— 不做折算会得出"市值缩水 86%"这类假警报。
US_FX_RATE = 7.25
HK_FX_RATE = 0.92

# 快照落库开关。Web 只读页面(GET /risk、/morning-note)不应写库(审计 L9),
# 但 /morning-note 的快照是在 morning_note 内部调的、拿不到 persist 参数,
# 于是用一个 ContextVar 表达"本次调用只算不落库"。
# 不用全局 bool:GET 请求跑在线程池里,全局标志会在并发请求间串台。
_suppress_persist: ContextVar[bool] = ContextVar("risk_snapshot_suppress_persist",
                                                 default=False)


def _fx_map(cfg: dict) -> dict[str, float]:
    """{code: 汇率}:美股 7.25、港股 0.92、A股 1.0。用于把原币 close 折算成人民币。"""
    return {s["code"]: (US_FX_RATE if s.get("market") == "us"
                        else HK_FX_RATE if s.get("market") == "hk" else 1.0)
            for s in cfg["stock_pool"]}


@contextmanager
def no_persist():
    """在 with 块内禁用快照落库(只计算、不写 risk_snapshots)。

    给 Web 只读页面用:GET 打开一次页面就 INSERT OR REPLACE 一次快照,
    等于让读请求隐式写库;落库口径应由流水线统一决定。
    """
    token = _suppress_persist.set(True)
    try:
        yield
    finally:
        _suppress_persist.reset(token)


def _limit_pct(code: str) -> float:
    """涨跌停幅度:科创板/创业板 20%,其余 10%(ST 股在合规环节已拦截)。"""
    return 0.20 if code.startswith(("688", "300")) else 0.10


def _load_returns(codes: list[str], window: int = VAR_WINDOW) -> pd.DataFrame:
    """按交易日对齐的日收益率矩阵(列=code)。"""
    with get_db() as conn:
        frames = {}
        for c in codes:
            rows = conn.execute(
                "SELECT trade_date, close FROM (SELECT trade_date, close FROM daily_quotes "
                "WHERE code=? ORDER BY trade_date DESC LIMIT ?) ORDER BY trade_date ASC",
                (c, window + 1)).fetchall()
            if len(rows) >= 2:
                s = pd.Series([r["close"] for r in rows],
                              index=[r["trade_date"] for r in rows], name=c)
                frames[c] = s.pct_change().dropna()
    if not frames:
        return pd.DataFrame()
    return pd.DataFrame(frames)


def portfolio_var(returns: pd.DataFrame, weights: dict[str, float],
                  alpha: float = VAR_ALPHA) -> float | None:
    """历史模拟法单日 VaR(正数,组合市值百分比)。样本不足 60 天返回 None。"""
    cols = [c for c in weights if c in returns.columns]
    if not cols:
        return None
    sub = returns[cols].dropna()
    if len(sub) < 60:
        return None
    w = np.array([weights[c] for c in cols])
    port_ret = sub.values @ w
    return float(-np.percentile(port_ret, (1 - alpha) * 100) * 100)


def correlation_pairs(returns: pd.DataFrame, threshold: float = CORR_THRESHOLD) -> list[dict]:
    """两两相关系数超阈值的同质化组合(250日窗口,最少60天重叠)。"""
    out = []
    cols = list(returns.columns)
    for i, a in enumerate(cols):
        for b in cols[i + 1:]:
            pair = returns[[a, b]].dropna()
            if len(pair) < CORR_MIN_OVERLAP:
                continue
            r = float(pair[a].corr(pair[b]))
            if r > threshold:
                out.append({"a": a, "b": b, "corr": round(r, 3)})
    out.sort(key=lambda d: d["corr"], reverse=True)
    return out


def concentration_checks(weights: dict[str, float], sectors: dict[str, str],
                         max_position_pct: float, max_sector_pct: float) -> list[dict]:
    alerts = []
    for c, w in weights.items():
        if w > max_position_pct + 1e-9:
            alerts.append({"type": "单票超限", "target": c,
                           "value": round(w * 100, 1), "limit": max_position_pct * 100})
    by_sector: dict[str, float] = {}
    for c, w in weights.items():
        by_sector[sectors.get(c, "未知")] = by_sector.get(sectors.get(c, "未知"), 0) + w
    for sec, w in by_sector.items():
        if w > max_sector_pct + 1e-9:
            alerts.append({"type": "赛道超限", "target": sec,
                           "value": round(w * 100, 1), "limit": max_sector_pct * 100})
    return alerts


def stress_test(weights: dict[str, float], sectors: dict[str, str],
                exit_days: dict[str, float]) -> list[dict]:
    """三个固定情景的组合损失估算(占组合市值 %)。"""
    scenarios = []

    # 1. 流动性冲击:全组合需尽快退出,按"清仓天数-1"计冲击成本
    liq_loss = sum(w * max(exit_days.get(c, 1) - 1, 0) * LIQUIDITY_EXTRA_LOSS_PER_DAY
                   for c, w in weights.items())
    worst_days = max(exit_days.values()) if exit_days else 0
    scenarios.append({"name": "流动性冲击(急速清仓)", "loss_pct": round(liq_loss * 100, 2),
                      "note": f"按单日成交≤日均额2%测算,最长清仓 {worst_days:.1f} 天,每多1天冲击成本0.5%"})

    # 2. 单日板块跌停:损失最大的单一赛道全部跌停
    by_sector: dict[str, float] = {}
    for c, w in weights.items():
        loss = w * _limit_pct(c)
        by_sector[sectors.get(c, "未知")] = by_sector.get(sectors.get(c, "未知"), 0) + loss
    if by_sector:
        worst = max(by_sector, key=by_sector.get)
        scenarios.append({"name": "单日板块跌停(最坏赛道)", "loss_pct": round(by_sector[worst] * 100, 2),
                          "note": f"假设「{worst}」内持仓全部跌停(主板-10%/科创创业-20%)"})

    # 3. 美国出口管制升级:算力链整体降档
    exp_loss = sum(w * (SCENARIO_EXPORT_CONTROL["chain_drop"]
                        if sectors.get(c) in COMPUTE_CHAIN_SECTORS
                        else SCENARIO_EXPORT_CONTROL["other_drop"])
                   for c, w in weights.items())
    scenarios.append({"name": "美国出口管制升级", "loss_pct": round(exp_loss * 100, 2),
                      "note": "算力芯片/服务器/光模块 -15%,其余 -3%(固定假设)"})
    return scenarios


def stop_loss_alerts(positions: list[dict], last_close: dict[str, float],
                     stop_loss_pct: float, portfolio_dd_pct: float) -> list[dict]:
    """个股回撤(相对成本)与组合回撤(市值/成本)的止损提示。"""
    alerts = []
    total_cost = total_value = 0.0
    for p in positions:
        c = p["code"]
        px = last_close.get(c)
        if not px or not p["avg_cost"]:
            continue
        cost = p["avg_cost"] * p["shares"]
        value = px * p["shares"]
        total_cost += cost
        total_value += value
        dd = px / p["avg_cost"] - 1
        if dd <= -stop_loss_pct:
            alerts.append({"type": "个股止损", "target": c,
                           "value": round(dd * 100, 1), "limit": -stop_loss_pct * 100,
                           "note": f"现价较成本回撤 {dd * 100:.1f}%,触发减仓提示"})
    if total_cost > 0:
        pdd = total_value / total_cost - 1
        if pdd <= -portfolio_dd_pct:
            alerts.append({"type": "组合止损", "target": "组合",
                           "value": round(pdd * 100, 1), "limit": -portfolio_dd_pct * 100,
                           "note": f"组合市值较成本回撤 {pdd * 100:.1f}%,触发降仓提示"})
    return alerts


def _exit_days(codes: list[str], values: dict[str, float]) -> dict[str, float]:
    """按"单日卖出不超过20日均成交额2%"估算各持仓清仓天数。

    values 是人民币市值,行情 amount 是原币(美元/港币),先按汇率折算再除。
    """
    fx_map = _fx_map(load_config())
    with get_db() as conn:
        out = {}
        for c in codes:
            rows = conn.execute(
                "SELECT amount FROM daily_quotes WHERE code=? ORDER BY trade_date DESC LIMIT 20",
                (c,)).fetchall()
            amounts = [r["amount"] for r in rows if r["amount"]]
            avg = float(np.mean(amounts)) if amounts else 0.0
            avg_cny = avg * fx_map.get(c, 1.0)
            out[c] = values[c] / (avg_cny * 0.02) if avg_cny > 0 else 99.0
    return out


def build_snapshot(cfg: dict | None = None, snap_date: str | None = None,
                   persist: bool = True) -> dict:
    """计算组合风险快照。persist=True 时额外写入 risk_snapshots,返回快照 dict。

    persist=False 供 Web 只读页面使用(审计 L9):GET 请求不应产生写操作。
    落库交给流水线(唯一调用方仍用默认 persist=True),页面只拿算好的返回值。
    """
    cfg = cfg or load_config()
    persist = persist and not _suppress_persist.get()
    if persist:
        init_db()  # 只有真的要落库时才建表/迁移;只读路径连表结构都不碰
    pcfg = cfg["portfolio"]
    sectors = {s["code"]: s.get("sector", "") for s in cfg["stock_pool"]}
    names = {s["code"]: s["name"] for s in cfg["stock_pool"]}

    with get_db() as conn:
        pos_rows = [dict(r) for r in conn.execute("SELECT * FROM positions").fetchall()]
        latest = conn.execute(
            "SELECT s.code, s.composite, s.signal FROM scores s "
            "JOIN (SELECT code, MAX(trade_date) md FROM scores GROUP BY code) t "
            "  ON s.code=t.code AND s.trade_date=t.md ORDER BY s.composite DESC").fetchall()
        close_rows = conn.execute(
            "SELECT code, close FROM daily_quotes q "
            "JOIN (SELECT code cc, MAX(trade_date) md FROM daily_quotes GROUP BY code) t "
            "  ON q.code=t.cc AND q.trade_date=t.md").fetchall()
    last_close = {r["code"]: r["close"] for r in close_rows}
    # 市值/止损统一人民币口径:美股/港股 close 是原币价,avg_cost 已是人民币
    # (execution.virtual_portfolio 买入时按汇率折算),直接相减会得出 -86% 这类假警报
    fx_map = _fx_map(cfg)
    last_close_cny = {c: px * fx_map.get(c, 1.0) for c, px in last_close.items()}

    simulated = not pos_rows
    if simulated:
        # 虚拟组合无持仓:评分前 N 名等权模拟组合(演示口径)
        top = [r["code"] for r in latest[:SIM_TOP_N]]
        weights = {c: 1.0 / len(top) for c in top} if top else {}
        values = {c: weights[c] * pcfg["target_capital"] for c in weights}
        positions = []
        note = f"positions 表为空,以最新综合分前 {SIM_TOP_N} 名等权构造模拟组合"
    else:
        values = {p["code"]: p["shares"] * last_close_cny.get(p["code"], p["avg_cost"] or 0)
                  for p in pos_rows}
        total = sum(values.values()) or 1.0
        weights = {c: v / total for c, v in values.items()}
        positions = pos_rows
        # 口径措辞:positions 表是虚拟账户的持仓,不是券商实际持仓(审计 L1),
        # 页面上写"实际持仓"会让读者误以为是真仓。
        note = f"虚拟组合持仓 {len(pos_rows)} 只"

    codes = list(weights)
    # 相关性检查覆盖:组合成员 + 最新买入(新标的同质化提示)。
    # 只对 corr_universe 读一次库,组合收益矩阵从其列切片复用,
    # 不再 _load_returns 连调两次重复读库计算。
    candidates = [r["code"] for r in latest if r["signal"] == "买入" and r["code"] not in weights]
    corr_universe = codes + candidates[:10]
    returns_all = _load_returns(corr_universe) if corr_universe else pd.DataFrame()
    returns = returns_all[[c for c in codes if c in returns_all.columns]] \
        if not returns_all.empty else returns_all
    var95 = portfolio_var(returns, weights) if codes else None
    corr = correlation_pairs(returns_all) if len(corr_universe) > 1 else []

    snapshot = {
        "snap_date": snap_date or dt.date.today().isoformat(),
        "simulated": simulated,
        "note": note,
        "members": [{"code": c, "name": names.get(c, c), "sector": sectors.get(c, ""),
                     "weight": round(w, 4), "value": round(values.get(c, 0), 0)}
                    for c, w in sorted(weights.items(), key=lambda kv: -kv[1])],
        "var_95": var95 and round(var95, 2),
        "var_window": VAR_WINDOW,
        "concentration": concentration_checks(weights, sectors,
                                              pcfg["max_position_pct"], pcfg["max_sector_pct"]),
        "correlation": corr,
        "stress": stress_test(weights, sectors, _exit_days(codes, values)) if codes else [],
        "stop_loss": stop_loss_alerts(positions, last_close_cny,
                                      pcfg["stop_loss_pct"], pcfg["portfolio_drawdown_pct"]),
    }

    # 快照落库只是留痕,/risk 页面本身要的是上面算好的 snapshot。
    # 采集/评分在跑时写库会撞锁(database is locked),过去这个异常直接冒到页面变 500,
    # 整页打不开 —— 但数据其实已经算完了,没理由因为一次写入失败就把页面废掉。
    if not persist:
        return snapshot  # 只读调用:不落库(审计 L9)
    for attempt in range(3):
        try:
            with get_db() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO risk_snapshots(snap_date, var_95, max_position_pct, notes, detail_json) "
                    "VALUES(?,?,?,?,?)",
                    (snapshot["snap_date"], snapshot["var_95"],
                     max(weights.values()) if weights else None, note,
                     json.dumps(snapshot, ensure_ascii=False)),
                )
                conn.commit()
            break
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == 2:
                log.warning("风险快照写入失败(不影响页面): %s", e)
                break
            time.sleep(0.5 * (attempt + 1))
    return snapshot


def main():
    logging.basicConfig(level=logging.INFO)
    snap = build_snapshot()
    print(f"组合口径: {snap['note']}")
    print(f"单日VaR(95%, {snap['var_window']}日历史模拟): "
          f"{snap['var_95']}%" if snap["var_95"] is not None else "VaR: 样本不足")
    for a in snap["concentration"]:
        print(f"[集中度] {a['type']} {a['target']}: {a['value']}% > {a['limit']}%")
    for p in snap["correlation"]:
        print(f"[同质化] {p['a']} vs {p['b']}: corr={p['corr']}")
    for s in snap["stress"]:
        print(f"[压力] {s['name']}: -{s['loss_pct']}%  {s['note']}")
    for a in snap["stop_loss"]:
        print(f"[止损] {a['note']}")


if __name__ == "__main__":
    main()
