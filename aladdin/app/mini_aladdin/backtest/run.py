"""回测 CLI:uv run python -m mini_aladdin.backtest.run

加载库中历史数据 -> 逐月调仓日预计算三维分 -> 当前权重回测 + 网格校准 -> 结果入库。
"""

from __future__ import annotations

import datetime as dt
import json
import logging

from ..config import load_config
from ..data import market
from ..db import get_db, init_db
from .engine import (calibrate, month_end_dates, perf_metrics,
                     precompute_dim_history, run_backtest,
                     stability_objective)

log = logging.getLogger(__name__)


def load_financials_all(code: str) -> list[dict]:
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM financials WHERE code=? ORDER BY report_date ASC", (code,)
        ).fetchall()
    return [dict(r) for r in rows]


def main() -> dict:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    cfg = load_config()
    init_db()
    bt_cfg = cfg["backtest"]

    # 美股只入了最近一期财务(yfinance 快照),历史调仓若用当期财务即前视泄漏——
    # 在接入美股季度历史财务前,回测样本排除美股(行情与评分照常)。
    codes = [s["code"] for s in cfg["stock_pool"] if s.get("market") != "us"]
    quotes_map = {c: market.load_quotes(c, limit=1200) for c in codes}
    quotes_map = {c: q for c, q in quotes_map.items() if len(q) > 100}
    financials_map = {c: load_financials_all(c) for c in quotes_map}

    all_dates = sorted({d for q in quotes_map.values() for d in q["trade_date"]})
    if not all_dates:
        log.warning("库中无行情数据,回测跳过")
        return {}
    window = all_dates[-bt_cfg["lookback_days"]:]
    rebal = month_end_dates(window)[:-1]  # 最后一个月末不调仓(无后续数据)
    log.info("回测窗口 %s ~ %s,调仓 %d 次", window[0], window[-1], len(rebal))

    end = dt.date.today().strftime("%Y%m%d")
    try:
        benchmark = market.fetch_benchmark(cfg["benchmark"], window[0].replace("-", ""), end)
    except Exception as e:  # noqa: BLE001
        log.warning("基准指数获取失败: %s", e)
        benchmark = None

    log.info("预计算各调仓日三维得分(防前视)...")
    hist = precompute_dim_history(
        quotes_map, financials_map, rebal, benchmark,
        target_capital=cfg["portfolio"]["target_capital"],
        max_position_pct=cfg["portfolio"]["max_position_pct"],
        category_map={s["code"]: s.get("category", "AI科技") for s in cfg["stock_pool"]},
    )

    bt = run_backtest(hist, quotes_map, window, cfg["weights"], bt_cfg["top_n"])
    bench_nav = None
    if benchmark is not None and bt["dates"]:
        b = benchmark.set_index("trade_date")["close"]
        b = b[b.index.isin(bt["dates"])]
        # b.size > 0:回测区间与基准无重叠时 b 为空,iloc[0] 会 IndexError
        if b.size > 0 and len(b) == len(bt["dates"]):
            bench_nav = (b / b.iloc[0]).tolist()
    metrics = perf_metrics(bt["dates"], bt["nav"], bench_nav)
    metrics["stability_score"] = stability_objective(metrics)  # 2026-11-19 稳定目标口径

    log.info("网格搜索权重校准(训练/验证分离)...")
    cal = calibrate(hist, quotes_map, window, bt_cfg["top_n"],
                    bt_cfg["train_ratio"], cfg["weights"],
                    bt_cfg["overfit_sharpe_drop"])

    result = {
        "run_date": dt.date.today().isoformat(),
        "window": [window[0], window[-1]],
        "top_n": bt_cfg["top_n"],
        "note": "回测仅含基本面/技术/风险三维(政策/舆情历史不可重建);策略为每月调仓持有综合分前N名",
        "metrics": metrics,
        "calibration": cal,
        "series": {"dates": bt["dates"][::2], "nav": [round(v, 4) for v in bt["nav"][::2]],
                   "bench_nav": [round(v, 4) for v in bench_nav[::2]] if bench_nav else None},
        "last_holdings": bt["holdings"].get(max(bt["holdings"]), []) if bt["holdings"] else [],
    }
    with get_db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS backtest_results ("
                     "id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT, result_json TEXT)")
        conn.execute("INSERT INTO backtest_results(run_date, result_json) VALUES(?,?)",
                     (result["run_date"], json.dumps(result, ensure_ascii=False)))
        conn.commit()

    print("\n=== 回测结果(组合 vs 基准 {} )===".format(cfg["benchmark"]))
    for k, v in metrics.items():
        print(f"  {k}: {v}")
    print("\n=== 权重校准 ===")
    for k, v in cal.items():
        if k != "top5":
            print(f"  {k}: {v}")
    return result


if __name__ == "__main__":
    main()
