"""每日分析流水线:采集 -> 五维打分 -> 综合信号 -> 持有期建议 -> 入库。

用法:uv run python -m mini_aladdin.pipeline [--skip-fetch]
无数据的维度(政策/舆情抓取失败等)不以中性分拖拽综合分,
而是剔除后对剩余维度权重归一化,并在明细中记录实际使用的权重。
"""

from __future__ import annotations

import argparse
import datetime as dt
import inspect
import json
import logging

from . import DISCLAIMER
from .compliance import run_checks
from .config import load_config
from .data import fundamental as fund_data
from .data import market
from .data import sentiment_feed
from .data import astock
from .data import valuation as valuation_data
from .data.annual_report import load_extract
from .db import get_db, init_db
from .execution.suggest import build_suggestion
from .scoring import v22
from .scoring.fundamental import score_fundamental_pool
from .scoring.holding import suggest_holding
from .scoring.risk import score_risk_pool
from .scoring.technical import score_technical

log = logging.getLogger(__name__)


def _fetch_all(cfg):
    log.info("== 采集行情 ==")
    market.sync_pool_quotes(cfg)
    log.info("== 采集财务 ==")
    fund_data.sync_pool_financials(cfg)
    log.info("== 采集估值(V2.2 估值模块:PE 历史/FCF)==")
    valuation_data.sync_pool_valuations(cfg)
    log.info("== 采集个股新闻(证据层,V2.2 不进分数)==")
    sentiment_feed.sync_pool_news(cfg)
    if cfg["data"].get("astock_enabled", True):
        log.info("== 采集盘后数据(龙虎榜/资金流/研报/筹码)==")
        try:
            astock.sync_pool_astock(cfg)
        except Exception as e:  # noqa: BLE001 - 盘后数据失败不阻断评分主链路
            log.warning("盘后数据采集失败,本轮跳过: %s", e)


def run_pipeline(skip_fetch: bool = False) -> list[dict]:
    cfg = load_config()
    init_db()
    # V2.3:valuations 表补齐 dividend_yield 列(幂等;老库 ALTER 补列)
    valuation_data.migrate_valuations_schema()

    if not skip_fetch:
        _fetch_all(cfg)
    elif skip_fetch == "smart":
        # 智能模式:只拉行情+新闻+估值(每天变),跳过财务(季度变)。
        # "smart" 字符串仅由 web 层 /api/refresh 传入(已做白名单校验);
        # CLI --skip-fetch 是 store_true,只有 True/False 两种值。
        log.info("== 智能采集:行情+新闻+估值(跳过财务)==")
        market.sync_pool_quotes(cfg)
        sentiment_feed.sync_pool_news(cfg)
        valuation_data.sync_pool_valuations(cfg)

    codes = [s["code"] for s in cfg["stock_pool"]]
    names = {s["code"]: s["name"] for s in cfg["stock_pool"]}
    sectors = {s["code"]: s.get("sector", "") for s in cfg["stock_pool"]}

    quotes_map = {}
    skipped = []
    for c in codes:
        try:
            q = market.load_quotes(c)
            if len(q) > 0:
                quotes_map[c] = q
            else:
                skipped.append(c)
        except Exception as e:
            log.warning("加载行情失败 %s,跳过: %s", c, e)
            skipped.append(c)
    if not quotes_map:
        raise RuntimeError("库中无行情数据,请先执行采集")
    if skipped:
        log.warning("以下股票无行情数据,本轮跳过: %s", ", ".join(skipped))

    end = dt.date.today().strftime("%Y%m%d")
    start = (dt.date.today() - dt.timedelta(days=200)).strftime("%Y%m%d")
    try:
        benchmark = market.fetch_benchmark(cfg["benchmark"], start, end)
    except Exception as e:  # noqa: BLE001
        log.warning("基准指数获取失败,RS 项将缺失: %s", e)
        benchmark = None
    # 美股基准(纳指):RS 按各自市场比较,跨市场基准无意义
    bench_us = None
    markets = {s["code"]: s.get("market") for s in cfg["stock_pool"]}
    if "us" in markets.values():
        try:
            bench_us = market.fetch_benchmark(".IXIC", start, end)
        except Exception as e:  # noqa: BLE001
            log.warning("纳指获取失败,美股 RS 项将缺失: %s", e)
    # 港股基准(恒指):与美股同理,失败仅记录不阻断
    bench_hk = None
    if "hk" in markets.values():
        try:
            bench_hk = market.fetch_benchmark("^HSI", start, end)
        except Exception as e:  # noqa: BLE001
            log.warning("恒指获取失败,港股 RS 项将缺失: %s", e)

    financials = {c: fund_data.load_latest_financials(c) for c in quotes_map}

    # V2.2 估值/时机预备:池内 PE 分位、自身历史 PE 分位、60日波动率、近一年收益
    v22_cfg = cfg.get("v22", {})
    utility_sectors = set(v22_cfg.get("utility_sectors") or [])
    resource_sectors = set(v22_cfg.get("resource_sectors") or [])
    val_latest = {}
    pe_map: dict[str, float | None] = {}
    with get_db() as conn:
        fin_hist = {c: [dict(r) for r in conn.execute(
            "SELECT * FROM financials WHERE code=? ORDER BY report_date", (c,)).fetchall()]
            for c in quotes_map}
    for c in quotes_map:
        val_latest[c] = valuation_data.load_latest_valuation(c)
        pe_map[c] = (val_latest[c].get("pe_ttm") if val_latest[c] else None)
    vol_map: dict[str, float | None] = {}
    ret_map: dict[str, float | None] = {}
    dd_map: dict[str, float | None] = {}
    for c, q in quotes_map.items():
        closes = q["close"]
        if len(closes) >= 61:
            rets = closes.pct_change().dropna().tail(60)
            vol_map[c] = round(float(rets.std()) * (252 ** 0.5) * 100, 1)
        else:
            vol_map[c] = None
        if len(closes) >= 200:
            ret_map[c] = round((float(closes.iloc[-1]) / float(closes.iloc[-200]) - 1) * 100, 1)
        else:
            ret_map[c] = None
        # 近 250 交易日最大回撤(%):稳定投资否决用(2026-11-19)
        if len(closes) >= 250:
            w = closes.iloc[-250:]
            dd_map[c] = round(float((w / w.cummax() - 1).min()) * 100, 1)
        else:
            dd_map[c] = None

    # 基本面/风险面按"行业内百分位"打分:V2.4 起 sector 优先分组,
    # 组内 <8 只时回退 category(1 只煤炭/2 只石油油气各自成组噪声太大)
    categories = {s["code"]: s.get("category", "AI科技") for s in cfg["stock_pool"]}
    sector_counts: dict[str, int] = {}
    for s in cfg["stock_pool"]:
        sec = s.get("sector") or ""
        if sec:
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
    groups: dict[str, list[str]] = {}
    for c in quotes_map:
        sec = sectors.get(c) or ""
        key = sec if sector_counts.get(sec, 0) >= 8 else categories.get(c, "AI科技")
        groups.setdefault(key, []).append(c)
    fund_scores: dict = {}
    risk_scores: dict = {}
    for _cat, codes_g in groups.items():
        fund_scores.update(score_fundamental_pool({c: financials[c] for c in codes_g}))
        risk_scores.update(score_risk_pool(
            {c: quotes_map[c] for c in codes_g},
            target_capital=cfg["portfolio"]["target_capital"],
            max_position_pct=cfg["portfolio"]["max_position_pct"],
        ))

    # V2.2 池内分位:PE 反向分位、波动率反向分位(按市场+行业分组)
    pe_peer_pct: dict[str, float | None] = {}
    vol_pct: dict[str, float | None] = {}
    for _cat, codes_g in groups.items():
        gpe = {k: pe_map.get(k) for k in codes_g}
        gvol = {k: vol_map.get(k) for k in codes_g}
        vs = [v for v in gvol.values() if v is not None]
        for c in codes_g:
            pe_peer_pct[c] = v22.peer_valuation_percentile(gpe, c)
            v = vol_map.get(c)
            vol_pct[c] = (round(sum(1 for x in vs if x > v) / len(vs) * 100, 1)
                          if v is not None and len(vs) >= 3 else None)

    today = dt.date.today()
    weights = cfg["weights"]
    results = []
    # V2.4:各市场最新交易日分别取(美股/港股休市日不再把 A 股整组判"疑似停牌",
    # 旧实现 max(...) 会把美股盘后 12~13 小时的时差算成"整组停牌"block)
    market_dates: dict = {}
    for c2, q2 in quotes_map.items():
        m = markets.get(c2)
        d = q2["trade_date"].iloc[-1]
        if market_dates.get(m) is None or d > market_dates[m]:
            market_dates[m] = d
    with get_db() as conn:
        stock_status = {r["code"]: r["status"]
                        for r in conn.execute("SELECT code, status FROM stocks").fetchall()}
        # 文档第八节:卖出标签只对已持仓(虚拟组合)有意义
        held_codes = {r["code"] for r in conn.execute("SELECT code FROM positions").fetchall()}
        for c, q in quotes_map.items():
            trade_date = q["trade_date"].iloc[-1]
            if markets.get(c) == "us":
                rs_bench = bench_us
            elif markets.get(c) == "hk":
                rs_bench = bench_hk
            else:
                rs_bench = benchmark
            tech = score_technical(q, rs_bench)

            # 年报深度解析(7.6):V2.2 里作为硬否决(RED)事件来源,不再叠加进任何分数维度
            extract = load_extract(c)
            report_veto = bool(
                extract and extract.get("overall", {}).get("label") == "negative"
                and (extract["overall"].get("score") or 0) >= 85)
            if report_veto:
                log.warning("%s 年报风险信号极强(整体 %.0f),红色否决",
                            c, extract["overall"]["score"])
            report_note = (f"年报风险信号:{extract['overall']['reason']}"
                           if extract and extract.get("overall", {}).get("label") == "negative"
                           else None)
            if report_note:
                risk_scores[c]["notes"] = risk_scores[c].get("notes", []) + [report_note]
            rd_reported = extract.get("rd_intensity_reported") if extract else None
            rd_fin = (financials.get(c) or {}).get("rd_intensity") if isinstance(financials.get(c), dict) else None
            if rd_reported is not None and rd_fin is not None and abs(rd_reported - rd_fin) > 3:
                fund_scores[c].setdefault("notes", []).append(
                    f"研发强度口径差异:年报披露 {rd_reported}% vs 财务接口 {rd_fin}%")

            # ---- V2.2 三模块(程序计算,LLM 不参与;文档第1/12节) ----
            fin = financials.get(c) or {}
            fin_rows = fin_hist.get(c, [])
            prev_fin = fin_rows[-2] if len(fin_rows) >= 2 else None
            metrics = {k: fin.get(k) for k in v22.FUND_ANCHORS}
            prev_metrics = ({k: prev_fin.get(k) for k in v22.FUND_ANCHORS}
                            if prev_fin else None)
            # V2.3 股息率维度:取 valuations 表该代码最新一条(无则 None)
            dv_yield = (val_latest.get(c) or {}).get("dividend_yield")
            # 兼容垫片:评分引擎 v22.py 更新( FUND_ANCHORS 含 dividend_yield、
            # fundamental_module 增加 sector 参数)落地前,不注入无锚点的指标键,
            # 避免 evidence_and_views 因锚点表缺失报错;引擎落地后自然走完整契约。
            if "dividend_yield" in v22.FUND_ANCHORS:
                metrics["dividend_yield"] = dv_yield
            else:
                metrics["dividend_yield"] = None
            # V2.3 §2 行业分档:按 stock_pool 的 sector 字段匹配。V2.4 起三值:
            # utility(水电/电网)/resources(煤炭/石油,新增)/general。
            sec_name = sectors.get(c)
            if sec_name in utility_sectors:
                sector = "utility"
            elif sec_name in resource_sectors:
                sector = "resources"
            else:
                sector = "general"
            # V2.0 §11 预期修正引擎:券商研报 EPS 预测 30/60/90 天 + 评级变化
            broker_rows = conn.execute(
                "SELECT pub_date, rating, eps_next, org FROM broker_reports "
                "WHERE code=? ORDER BY pub_date", (c,)).fetchall()
            revision = v22.revision_score([dict(r) for r in broker_rows],
                                          today.isoformat())
            metrics["revision"] = revision["score"]
            # V2.3 契约:sector="utility"/"general" 传入 fundamental_module。
            # 引擎(v22.py)尚未同步 sector 形参时用签名检测回退旧签名,避免 TypeError;
            # 引擎落地后自动走完整契约路径。
            if "sector" in inspect.signature(v22.fundamental_module).parameters:
                f_score, f_detail = v22.fundamental_module(
                    fund_scores[c]["score"], metrics, prev_metrics,
                    market=markets.get(c) or "a_share", sector=sector)
            else:
                f_score, f_detail = v22.fundamental_module(
                    fund_scores[c]["score"], metrics, prev_metrics,
                    market=markets.get(c) or "a_share")
            val = val_latest.get(c) or {}
            hist_pct = v22.pe_history_percentile(
                valuation_data.load_pe_history(c), pe_map.get(c))
            # V2.6:受管制资产的历史分位用市净率,不用 PE。
            pb_hist = None
            if sector == "utility" and val.get("pb"):
                pb_hist = v22.pe_history_percentile(
                    valuation_data.load_pb_history(c), val.get("pb"))
            # V2.0 §5 行业适配器:按赛道选择估值指标(当前可用子集相同,结构就位)
            adapter_name, adapter_note = None, None
            if markets.get(c) in ("us", "hk"):
                adapter_name = "us_tech"
            else:
                for aname, acfg in (v22_cfg.get("adapters") or {}).items():
                    if sectors.get(c) in acfg.get("sectors", []):
                        adapter_name, adapter_note = aname, acfg.get("note")
                        break
            # V2.5:股息率进入估值模块(绝对锚,与 PE 分位并列)。us_tech 适配器
            # 仍只用 peer+fcf 作为 PE 历史替代,但 div 由 valuation_module 强制保留。
            v_score, v_detail = v22.valuation_module(
                pe_peer_pct.get(c), hist_pct, val.get("fcf_yield"),
                allowed=["peer", "fcf"] if adapter_name == "us_tech" else None,
                dividend_yield=dv_yield, pb=val.get("pb"),
                pb_hist_pct=pb_hist, sector=sector)
            # V2.5 目标对齐:股息 + 截断后的利润增速,对标 10% 年化。
            implied = v22.implied_return(
                dv_yield, metrics.get("profit_yoy"), metrics.get("revenue_yoy"))
            t_score, t_detail = v22.timing_module(
                tech["score"], vol_pct.get(c), ret_map.get(c))

            # ---- 置信度(文档第15节) ----
            fund_avail = fund_scores[c].get("available", True) and f_score is not None
            val_avail = v_score is not None
            completeness = (50 * fund_avail + 30 * val_avail + 20 * (t_score is not None))
            if revision["score"] is None:
                completeness -= 10  # 预期修正缺失:核心子项不完整(V2.0 §11/§7)
            completeness = max(0.0, min(100.0, completeness))  # V2.4:负修正不越界
            mkt_dates = sorted({q2["trade_date"].iloc[-1] for c2, q2 in quotes_map.items()
                                if markets.get(c2) == markets.get(c)})
            days_lag = 0
            if mkt_dates:
                try:
                    days_lag = (dt.date.fromisoformat(mkt_dates[-1])
                                - dt.date.fromisoformat(trade_date)).days
                except ValueError:
                    pass
            price_fresh = 100 if days_lag <= 1 else 70 if days_lag <= 3 else 30
            report_fresh = 40
            if fin.get("report_date"):
                try:
                    age = (today - dt.date.fromisoformat(str(fin["report_date"])[:10])).days
                    report_fresh = 100 if age <= 120 else 70 if age <= 260 else 40
                except ValueError:
                    pass
            freshness = 0.6 * price_fresh + 0.4 * report_fresh
            src_quality = min(95, 80 + (10 if extract else 0))
            fsrc = fin.get("source") or ""
            cross_val = 85 if fsrc == "tushare" else 70 if fsrc == "yfinance" else 55
            conf = v22.confidence(completeness, freshness, src_quality, cross_val)
            gates = v22_cfg.get("confidence_gates", {})
            # 硬否决事件表(V2.0 §8):红=年报负面;橙/黄用代理指标,数据源补齐后替换
            vetoes: list[dict] = []
            if report_veto:
                vetoes.append({"event_code": "ANNUAL_REPORT_NEGATIVE", "severity": "RED",
                               "source": "annual_report", "claim": "年报风险信号极强"})
            debt = metrics.get("debt_ratio")
            if debt is not None and debt >= v22_cfg.get("veto_proxies", {}).get("debt_orange", 75):
                vetoes.append({"event_code": "LIQUIDITY_GAP", "severity": "ORANGE",
                               "source": "financials",
                               "claim": f"资产负债率 {debt:.0f}%(债务压力代理指标)"})
            # V2.3 股息陷阱否决:股息率异常偏高警惕价值陷阱(阈值 12%)
            if dv_yield is not None and dv_yield > 12:
                vetoes.append({"event_code": "DIV_TRAP", "severity": "YELLOW",
                               "source": "valuation",
                               "claim": "股息率异常偏高,警惕价值陷阱"})
            cust = (extract or {}).get("aspects", {}).get("customer", {})
            if (cust.get("label") == "negative" and (cust.get("score") or 0) >= 80
                    and not report_veto):
                vetoes.append({"event_code": "KEY_CUSTOMER_LOSS", "severity": "ORANGE",
                               "source": "annual_report",
                               "claim": f"大客户集中度风险:{str(cust.get('reason', ''))[:60]}"})
            if ret_map.get(c) is not None and ret_map[c] >= v22_cfg.get("veto_proxies", {}).get("crowd_yellow_pct", 80):
                vetoes.append({"event_code": "EXTREME_CROWDING", "severity": "YELLOW",
                               "source": "market",
                               "claim": f"近一年涨幅 {ret_map[c]:+.0f}%(拥挤度代理指标)"})
            # 稳定投资否决(2026-11-19 用户要求:长周期稳定 ~10% 年化,不追高波动):
            # 60日波动率处于同组前 10%(反向分位 <=vol_top_pct)或 250 日回撤过深
            # -> 长期封顶观察(见 v22.evaluate_horizon 稳定投资特殊规则)。
            stab_cfg = v22_cfg.get("stability_veto", {})
            vp = vol_pct.get(c)
            if vp is not None and vp <= stab_cfg.get("vol_top_pct", 10):
                vetoes.append({"event_code": "HIGH_VOLATILITY", "severity": "ORANGE",
                               "source": "market",
                               "claim": f"60日波动率高于同组 {100 - vp:.0f}% 股票(反向分位 {vp:.0f})"})
            dd = dd_map.get(c)
            if dd is not None and dd <= -stab_cfg.get("max_drawdown_pct", 40):
                vetoes.append({"event_code": "DEEP_DRAWDOWN", "severity": "ORANGE",
                               "source": "market",
                               "claim": f"近250交易日最大回撤 {abs(dd):.0f}%(阈值 {stab_cfg.get('max_drawdown_pct', 40)}%)"})
            # 仅长期视角(2026-09-20 用户决定):短/中期不再评价
            result = v22.evaluate_long(f_score, v_score, t_score, conf, completeness,
                                       vetoes, gates,
                                       buy_gates=v22_cfg.get("buy_gates"),
                                       implied=implied)
            signal = result["horizons"]["long"]["final_status"]
            comp = result["horizons"]["long"]["raw_score"] or 0.0

            holding = suggest_holding(
                {"fundamental": f_score or 50, "technical": t_score or 50},
                weights, signal, q,
                stop_loss_pct=cfg["portfolio"]["stop_loss_pct"])

            # 长期买入 -> 生成买入建议单(第11节,人工确认模式),入库前过合规检查(第9节)
            suggestion = None
            if signal == "买入":
                suggestion = build_suggestion(
                    c, q, cfg["portfolio"]["target_capital"],
                    cfg["portfolio"]["max_position_pct"],
                    cfg["portfolio"]["stop_loss_pct"])
                if suggestion:
                    position = conn.execute(
                        "SELECT * FROM positions WHERE code=?", (c,)).fetchone()
                    last_fill = conn.execute(
                        "SELECT direction, filled_at FROM trade_fills WHERE code=? "
                        "ORDER BY filled_at DESC LIMIT 1", (c,)).fetchone()
                    compliance = run_checks(
                        c, names.get(c, c), suggestion, cfg,
                        stock_status=stock_status.get(c),
                        last_trade_date=trade_date,
                        market_date=market_dates.get(markets.get(c)),
                        position=dict(position) if position else None,
                        last_fill=dict(last_fill) if last_fill else None,
                        market=markets.get(c))
                    suggestion["compliance"] = compliance
                    status = "pending" if compliance["passed"] else "blocked"
                    if not compliance["passed"]:
                        log.warning("%s 建议单被合规拦截: %s", c, ";".join(compliance["blocked_reasons"]))
                    # 幂等:同一代码只保留最新一条待确认建议(审计:同建议曾重复 5 条)
                    conn.execute(
                        "DELETE FROM trade_suggestions WHERE code=? AND direction='buy' AND status='pending'",
                        (c,))
                    conn.execute(
                        "INSERT INTO trade_suggestions(code, direction, price_low, price_high, "
                        "position_pct, batches, stop_loss, valid_until, status, compliance_json) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (c, "buy", suggestion["price_low"], suggestion["price_high"],
                         suggestion["position_pct"], json.dumps(suggestion["batches"]),
                         suggestion["stop_loss"], suggestion["valid_until"], status,
                         json.dumps(compliance, ensure_ascii=False)),
                    )
            # V2.4 数据质量标记:仅标记不改分——(a) 净利同比相邻报告期变化 >50pp;
            # (b) 经营现金流/净利润超合理区间(>5,比率口径)。yfinance/eastmoney_hk
            # 为百分数口径,先 ÷100 归一(实测 yfinance 均值 155.9、eastmoney_hk 208.7)。
            dq_warning = None
            if prev_fin is not None:
                p_now = fin.get("profit_yoy")
                p_prev = prev_fin.get("profit_yoy")
                if p_now is not None and p_prev is not None and abs(p_now - p_prev) > 50:
                    dq_warning = (f"净利同比相邻报告期波动 {p_prev:+.1f}pp → {p_now:+.1f}pp(>50pp)")
            if dq_warning is None:
                ocf = fin.get("ocf_to_profit")
                if ocf is not None:
                    ocf_n = ocf / 100.0 if fsrc in ("yfinance", "eastmoney_hk") else ocf
                    if abs(ocf_n) > 5:
                        dq_warning = f"经营现金流/净利润 {ocf_n:.1f}(比率口径>5,疑似异常)"
            detail = {
                "name": names.get(c, c),
                "market": markets.get(c),
                "model_version": v22.MODEL_VERSION,
                "scoring_version": 11,
                "implied_return": implied,
                "v22": result,
                "modules": {"fundamental": f_detail, "valuation": v_detail,
                            "timing": t_detail},
                "confidence_detail": {"completeness": round(completeness, 1),
                                      "freshness": round(freshness, 1),
                                      "source_quality": src_quality,
                                      "cross_validation": cross_val},
                "revision_detail": revision,
                "evidence_views": v22.evidence_and_views(
                    c, markets.get(c) or "a_share", metrics, revision, vetoes,
                    fin.get("report_date"), fin.get("source") or "unknown"),
                "valuation_detail": {"pe_ttm": pe_map.get(c),
                                     "pe_forward": val.get("pe_forward"),
                                     "pb": val.get("pb"),
                                     "peer_pct": pe_peer_pct.get(c),
                                     "hist_pct": hist_pct,
                                     "fcf_yield": val.get("fcf_yield"),
                                     "dividend_yield": val.get("dividend_yield"),
                                     "adapter": {"name": adapter_name,
                                                 "note": adapter_note}},
                "vetoes": vetoes,
                "fundamental_detail": {**fund_scores[c],
                                       "dividend_yield": dv_yield},
                "technical_detail": tech,
                "risk_detail": risk_scores[c],
                "data_quality_warning": dq_warning,
                "suggestion": suggestion,
                "report_extract": extract,
                "annual_report_veto": report_veto,
                "last_close": float(q["close"].iloc[-1]),
                "price_1y_pct": ret_map.get(c),
                "disclaimer": DISCLAIMER,
            }
            conn.execute(
                "INSERT OR REPLACE INTO scores(code, trade_date, fundamental, policy, sentiment, "
                "technical, risk, composite, signal, holding_advice, detail_json) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (c, trade_date, f_score, None, None, t_score, None, comp, signal,
                 json.dumps(holding, ensure_ascii=False), json.dumps(detail, ensure_ascii=False)),
            )
            results.append({"code": c, "name": names.get(c, c), "trade_date": trade_date,
                            "composite": comp, "signal": signal,
                            "holding": holding["label"], "fundamental": f_score,
                            "technical": t_score, "horizons": result["horizons"],
                            "confidence": conf})
            conn.commit()  # 每只股票即时提交

    # 组合层面风险快照(第8节):VaR/集中度/相关性/压力测试/止损
    try:
        from .risk.portfolio import build_snapshot
        snap = build_snapshot(cfg)
        log.info("组合风险快照已更新:VaR95=%s%%(%s)", snap["var_95"], snap["note"])
    except Exception:  # noqa: BLE001
        log.exception("组合风险快照生成失败(不影响评分结果)")

    # Phase1: 投研增强 — 论点自动更新 + 催化剂扫描(Anthropic Financial Services 集成)
    research_cfg = cfg.get("research", {})
    if research_cfg.get("enabled") and research_cfg.get("thesis", {}).get("auto_update_on_score"):
        log.info("== 论点自动检查 ==")
        from .research.thesis import auto_update_on_score_change
        for r in results:
            try:
                auto_update_on_score_change(r["code"], r["composite"], r["signal"], cfg)
            except Exception:  # noqa: BLE001
                log.warning("论点更新失败 %s", r["code"], exc_info=True)
    if research_cfg.get("enabled") and research_cfg.get("catalyst", {}).get("auto_scan_weekly"):
        from .research.catalyst import scan_and_seed, should_scan
        try:
            # "auto_scan_weekly" 语义:距上次扫描不足 7 天跳过(审计:旧代码
            # 每轮都扫,最坏 53×25s≈22 分钟,单这一项就逼近看门狗预算的一半)
            if should_scan(interval_days=7):
                scan_and_seed(cfg)
        except Exception:  # noqa: BLE001
            # 这里原来是 log.debug,而日志级别是 INFO —— 异常被完全吞掉,
            # catalysts 表空了几个月也没人知道。改成 warning 并带上堆栈。
            log.warning("催化剂扫描失败", exc_info=True)

    results.sort(key=lambda r: r["composite"], reverse=True)
    return results


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--skip-fetch", action="store_true", help="跳过采集,只用库中数据重算评分")
    args = ap.parse_args()
    results = run_pipeline(skip_fetch=args.skip_fetch)
    print(f"\n{'代码':<8}{'名称':<8}{'综合':>6}{'基本':>6}{'技术':>6}{'置信':>6}  信号 / 建议持有")

    def _fmt(v):
        # V2.4:维度不可用(None)时打印 N/A,不再让格式化器抛 TypeError
        return "   N/A" if v is None else f"{v:>6.1f}"

    for r in results:
        print(f"{r['code']:<8}{r['name']:<8}{_fmt(r['composite'])}{_fmt(r['fundamental'])}"
              f"{_fmt(r['technical'])}{_fmt(r.get('confidence', 0))}"
              f"  {r['signal']} / {r['holding']}")
    print(f"\n{DISCLAIMER}")


if __name__ == "__main__":
    main()
