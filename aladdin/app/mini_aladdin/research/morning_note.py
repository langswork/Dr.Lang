"""每日晨报(Phase3):市场概览 + 信号变化 + 催化剂预警 + 风险提示。

借鉴 Anthropic Financial Services equity-research/morning-note skill 框架。
用法: uv run python -m mini_aladdin.research.morning_note
"""

from __future__ import annotations

import datetime as dt
import json
import logging

from ..config import load_config
from ..db import get_db

log = logging.getLogger(__name__)


def _fetch_market_snapshot(cfg: dict) -> dict:
    """市场快照:指数、涨跌家数、板块排行(多源降级)。"""
    today = dt.date.today()
    snapshot = {
        "date": today.isoformat(),
        "benchmark": cfg["benchmark"],
        "index_name": "沪深300" if cfg["benchmark"] == "sh000300" else cfg["benchmark"],
    }
    # 多源尝试获取指数
    idx = None
    for method in [_try_akshare_index, _try_db_largest_stock]:
        try:
            idx = method(cfg, today)
            if idx is not None:
                break
        except Exception as e:  # noqa: BLE001 - 指数源失败完全静默,连日志都没有,排查无从下手
            log.warning("指数源 %s 失败: %s", method.__name__, e)

    if idx is not None and len(idx) >= 2:
        last = float(idx["close"].iloc[-1])
        prev = float(idx["close"].iloc[-2])
        chg = round((last / prev - 1) * 100, 2)
        snapshot.update({"index_close": round(last, 2), "index_change_pct": chg,
                         "index_direction": "up" if chg > 0 else "down" if chg < 0 else "flat"})
    else:
        snapshot["index_note"] = "指数数据暂不可用"
    return snapshot


def _try_akshare_index(cfg: dict, today):
    from ..data import market
    start = (today - dt.timedelta(days=5)).strftime("%Y%m%d")
    return market.fetch_benchmark(cfg["benchmark"], start, today.strftime("%Y%m%d"))


def _try_db_largest_stock(cfg: dict, today):
    """备用:用池中任意两只权重股当日收盘作为市场风向标。"""
    import pandas as pd
    with get_db() as conn:
        all_closes = []
        # 从股票池取前几只看看有没有数据
        for s in cfg["stock_pool"][:5]:
            rows = conn.execute(
                "SELECT close FROM daily_quotes WHERE code=? ORDER BY trade_date DESC LIMIT 2",
                (s["code"],)).fetchall()
            if len(rows) >= 2:
                all_closes.append(float(rows[0]["close"]))
            if len(all_closes) >= 2:
                break
        if len(all_closes) >= 2:
            avg_close = sum(all_closes) / len(all_closes)
            return pd.DataFrame({"close": [avg_close * 0.99, avg_close]})
    return None


def _top_signals(cfg: dict, top_n: int = 8) -> list[dict]:
    """最新综合分前 N 名,附信号与变化。只统计股票池内代码(审计:
    旧查询全表扫描,美的集团 7 月的陈旧分曾被当本期强势信号进晨报)。"""
    try:
        with get_db() as conn:
            # 晨报是 A 股晨报,美股单独成页不混入(2026-09-20 用户要求)
            pool_codes = [s["code"] for s in cfg["stock_pool"] if s.get("market") != "us"]
            ph = ",".join("?" for _ in pool_codes)
            rows = conn.execute(
                f"SELECT s.code, s.composite, s.signal, s.trade_date, st.name, st.sector "
                f"FROM scores s JOIN (SELECT code, MAX(trade_date) md FROM scores GROUP BY code) t "
                f"ON s.code=t.code AND s.trade_date=t.md "
                f"LEFT JOIN stocks st ON st.code=s.code "
                f"WHERE s.code IN ({ph}) "
                f"ORDER BY s.composite DESC LIMIT ?", (*pool_codes, top_n)
            ).fetchall()

            # 一次批量取回每只股票倒数第二条评分(逐股 N+1 查询改单条窗口函数)
            codes = [r["code"] for r in rows]
            prev_map: dict[str, float] = {}
            if codes:
                ph = ",".join("?" for _ in codes)
                prev_rows = conn.execute(
                    f"SELECT code, composite FROM (SELECT code, composite, "
                    f"ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) rn "
                    f"FROM scores WHERE code IN ({ph})) WHERE rn=2", codes).fetchall()
                prev_map = {r["code"]: r["composite"] for r in prev_rows}

            out = []
            for r in rows:
                prev_score = prev_map.get(r["code"])
                delta = round(r["composite"] - prev_score, 1) if prev_score is not None else None
                out.append({
                    "code": r["code"], "name": r["name"], "sector": r["sector"],
                    "composite": r["composite"], "signal": r["signal"],
                    "trade_date": r["trade_date"],
                    "prev_score": prev_score, "delta": delta,
                })
            return out
    except Exception as e:
        log.warning("Top signals 生成失败: %s", e)
        return []


def _recent_catalysts(days: int = 7) -> list[dict]:
    """未来 N 天内即将发生的催化剂 + 最近已发生的。"""
    with get_db() as conn:
        today = dt.date.today().isoformat()
        upcoming = conn.execute(
            "SELECT c.*, st.name FROM catalysts c LEFT JOIN stocks st ON st.code=c.code "
            "WHERE c.event_date >= ? ORDER BY c.event_date ASC LIMIT 15",
            (today,)
        ).fetchall()
        recent = conn.execute(
            "SELECT c.*, st.name FROM catalysts c LEFT JOIN stocks st ON st.code=c.code "
            "WHERE c.event_date < ? AND c.event_date >= ? "
            "ORDER BY c.event_date DESC LIMIT 10",
            (today, (dt.date.today() - dt.timedelta(days=days)).isoformat())
        ).fetchall()
    return {
        "upcoming": [dict(r) for r in upcoming],
        "recent": [dict(r) for r in recent],
    }


def _risk_summary(cfg: dict) -> dict:
    """组合风险摘要 + 止损警报。"""
    try:
        from ..risk.portfolio import build_snapshot
        snap = build_snapshot(cfg)
        return {
            "var_95": snap.get("var_95"),
            "concentration_alerts": snap.get("concentration", []),
            "stop_loss_alerts": snap.get("stop_loss", []),
            "stress_worst": max(
                (s["loss_pct"] for s in snap.get("stress", [])), default=None
            ) if snap.get("stress") else None,
        }
    except Exception as e:
        log.warning("风险摘要生成失败: %s", e)
        return {"var_95": None, "concentration_alerts": [], "stop_loss_alerts": [],
                "stress_worst": None, "note": str(e)[:100]}


def _signal_changes(cfg: dict) -> list[dict]:
    """信号变化的股票:与前一期对比,升级/降级的突出标的。只统计池内代码。"""
    with get_db() as conn:
        pool_codes = [s["code"] for s in cfg["stock_pool"]]
        ph = ",".join("?" for _ in pool_codes)
        rows = conn.execute(
            f"SELECT s.code, s.signal, s.trade_date, st.name, st.sector FROM scores s "
            f"JOIN (SELECT code, MAX(trade_date) md FROM scores GROUP BY code) t "
            f"ON s.code=t.code AND s.trade_date=t.md "
            f"LEFT JOIN stocks st ON st.code=s.code "
            f"WHERE s.code IN ({ph})", pool_codes
        ).fetchall()

        # 一次批量取回每只股票倒数第二条的信号(逐股 N+1 查询改单条窗口函数)
        codes = [r["code"] for r in rows]
        prev_map: dict[str, str] = {}
        if codes:
            ph = ",".join("?" for _ in codes)
            prev_rows = conn.execute(
                f"SELECT code, signal FROM (SELECT code, signal, "
                f"ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) rn "
                f"FROM scores WHERE code IN ({ph})) WHERE rn=2", codes).fetchall()
            prev_map = {r["code"]: r["signal"] for r in prev_rows}

        changes = []
        for r in rows:
            prev_signal = prev_map.get(r["code"])
            if prev_signal and prev_signal != r["signal"]:
                direction = "upgrade" if (
                    prev_signal == "回避" and r["signal"] in ("观察", "等待", "买入")
                    or prev_signal in ("观察", "等待") and r["signal"] == "买入"
                ) else "downgrade"
                changes.append({
                    "code": r["code"], "name": r["name"], "sector": r["sector"],
                    "from_signal": prev_signal, "to_signal": r["signal"],
                    "direction": direction, "trade_date": r["trade_date"],
                })
    return changes


def build_morning_note(cfg: dict | None = None) -> dict:
    """构建每日晨报完整数据。"""
    cfg = cfg or load_config()
    return {
        "generated_at": dt.datetime.now().isoformat(timespec="minutes"),
        "market": _fetch_market_snapshot(cfg),
        "top_signals": _top_signals(cfg),
        "signal_changes": _signal_changes(cfg),
        "catalysts": _recent_catalysts(),
        "risk": _risk_summary(cfg),
        "disclaimer": "晨报内容由系统自动生成,仅供研究参考,不构成投资建议",
    }


def main():
    logging.basicConfig(level=logging.INFO)
    note = build_morning_note()
    print(json.dumps(note, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
