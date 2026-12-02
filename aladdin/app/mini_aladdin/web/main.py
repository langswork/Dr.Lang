"""Web 应用:股票池评分卡列表 + 个股详情。

启动:uv run uvicorn mini_aladdin.web.main:app --reload --port 8080
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import DISCLAIMER, __version__
from ..config import load_config
from ..db import get_db
try:
    from ..scheduler import build_scheduler
except ImportError:  # 公开站不装 apscheduler,只展示评分快照
    def build_scheduler():
        return None

# uvicorn 只配置了自己的 uvicorn.* logger,root logger 无 handler——
# web 触发的流水线/业务日志全部被静默丢弃,运行中卡在哪一步完全不可见。
# 这里给 root 补一个 stdout handler(launchd 已把 stdout 重定向到 logs/web.log),
# 业务日志与 access log 同文件,便于 grep 观察流水线进度。
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                    stream=sys.stdout)

log = logging.getLogger(__name__)

# launchd 的 StandardOutPath 每次启动都会把 web.log 截断 —— 重启一次故障现场就没了。
# (2026-09-17 那次流水线僵死正是如此:重启后 grep 不到任何 15:xx 的业务日志,
#  只能靠进程状态和 socket 反推。)
# 这里再挂一个应用自己管理的轮转文件,重启不清空。
try:
    from logging.handlers import RotatingFileHandler
    _log_dir = Path(__file__).resolve().parents[2] / "logs"
    _log_dir.mkdir(exist_ok=True)
    _fh = RotatingFileHandler(_log_dir / "app.log", maxBytes=5_000_000,
                              backupCount=5, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(_fh)
except OSError as e:  # 日志目录不可写时不应阻止服务启动
    log.warning("应用日志文件不可写,仅输出到 stdout: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    sched = build_scheduler()
    hb_stop = None
    if sched:
        sched.start()
        # 心跳唤醒(见 scheduler.py 2026-11-19 修复):macOS 睡眠会拉长
        # Event.wait 定时,没有心跳则错过 18:05 的任务永远不补跑。
        from ..scheduler import start_heartbeat, stop_heartbeat
        hb_stop = start_heartbeat(sched)
        for job in sched.get_jobs():
            log.info("定时任务已注册: %s -> 下次 %s", job.name, job.next_run_time)
    app.state.scheduler = sched
    yield
    if hb_stop:
        stop_heartbeat(hb_stop)
    if sched:
        sched.shutdown(wait=False)


app = FastAPI(title="Aladdin", docs_url=None, redoc_url=None, lifespan=lifespan)
# Plotly 本地托管(2026-11-20):此前模板从 cdn.plot.ly 加载,浏览器代理/扩展拦截
# CDN 时全部图表(K线/净值/权益曲线)静默变空白。venv 自带打包版,不再依赖外网。
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")),
          name="static")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

# testserver 供 TestClient。ALADDIN_PUBLIC=1 时允许 Render 域名只读访问。
ALLOWED_HOSTS = ("127.0.0.1", "localhost", "testserver")


@app.middleware("http")
async def local_access_guard(request: Request, call_next):
    """本机防护:服务只绑 127.0.0.1,但浏览器侧仍可被跨站表单(CSRF)与
    DNS rebinding 打中(审计实测:跨站 POST 可清空持仓/触发扫描)。
    带 Host/Origin 的请求必须指向本机地址,否则拒绝。"""
    host = (request.headers.get("host") or "").split(":")[0]
    # 公开评分卡认域名,不依赖 Render 环境变量是否已保存。
    public = host.endswith(".onrender.com") or os.environ.get("ALADDIN_PUBLIC") == "1"
    if host not in ALLOWED_HOSTS and not public:
        return JSONResponse({"detail": "仅限本机访问"}, status_code=403)
    if public and request.method in ("POST", "PUT", "DELETE"):
        return JSONResponse({"detail": "公开站只读"}, status_code=403)
    origin = request.headers.get("origin")
    if request.method in ("POST", "PUT", "DELETE") and origin:
        # 前缀匹配 + 端口硬编码会把 "http://127.0.0.1:8080.evil.com" 也放进来,
        # 改用 urlsplit 拆出 scheme/hostname/port 精确比较,只放行本机 8080。
        # 注意 o.port 对 "8080.evil.com" 这类非数字端口会抛 ValueError,一并按拒绝处理。
        try:
            o = urlsplit(origin)
            ok = (o.scheme == "http"
                  and o.hostname in ("127.0.0.1", "localhost")
                  and o.port == 8080)
        except ValueError:
            ok = False
        if not ok:
            return JSONResponse({"detail": "跨站请求被拒绝"}, status_code=403)
    return await call_next(request)

# V2.2 三大模块(文档第17节);政策/舆情不再进分数
DIM_LABELS = {"fundamental": "基本面", "valuation": "估值", "timing": "时机"}
SIGNAL_STATUS = {"买入": "good", "观察": "warning", "等待": "info", "卖出": "serious", "回避": "serious"}
# 首页标签顺序(2026-11-21 起按黄仁勋五层理论:能源/芯片/基础建设/模型/应用,
# 美股科技与消费品在标签后面)。layer 只用于展示,不参与评分。
CATEGORIES = ["能源", "芯片", "基础建设", "模型", "应用", "美股科技", "消费品"]
LAYER_A_SHARE = ("能源", "芯片", "基础建设", "模型", "应用")


def _category_map() -> dict[str, str]:
    cfg = load_config()
    return {s["code"]: s.get("category", "AI科技") for s in cfg["stock_pool"]}


def _layer_map() -> dict[str, str]:
    cfg = load_config()
    return {s["code"]: s.get("layer") or s.get("category", "AI科技")
            for s in cfg["stock_pool"]}


def _market_map() -> dict[str, str]:
    cfg = load_config()
    return {s["code"]: s.get("market", "a_share") for s in cfg["stock_pool"]}


def _latest_scores(include_raw: bool = True) -> list[dict]:
    """全池最新评分。include_raw=False 时剔除 detail_json 原始串(审计 L10):

    detail_json 是打分明细的原始 JSON 串(每条几 KB,是载荷里最大的一块),
    解析后的 detail 已含页面需要的全部字段;只有审计/导出场景才需要原始串。
    """
    cfg = load_config()
    pool_codes = {s["code"] for s in cfg["stock_pool"]}
    with get_db() as conn:
        placeholders = ",".join("?" for _ in pool_codes)
        rows = conn.execute(
            f"SELECT s.*, st.name, st.sector FROM scores s "
            f"JOIN (SELECT code, MAX(trade_date) md FROM scores GROUP BY code) t "
            f"  ON s.code=t.code AND s.trade_date=t.md "
            f"LEFT JOIN stocks st ON st.code=s.code "
            f"WHERE s.code IN ({placeholders}) "
            f"ORDER BY s.composite DESC",
            list(pool_codes)
        ).fetchall()
    # 批量查前一天收盘价（算涨跌幅），一次SQL搞定
    prev_map = {}
    if rows:
        with get_db() as conn2:
            codes = [r["code"] for r in rows]
            placeholders2 = ",".join("?" for _ in codes)
            # 子查询取每只股票倒数第二条记录的close
            prev_rows = conn2.execute(
                f"SELECT code, close FROM (SELECT code, close, ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) as rn FROM daily_quotes WHERE code IN ({placeholders2})) WHERE rn=2",
                codes).fetchall()
            prev_map = {r["code"]: r["close"] for r in prev_rows}

    cat_map = _category_map()
    layer_map = _layer_map()
    market_map = _market_map()
    out = []
    for r in rows:
        d = dict(r)
        d["holding"] = json.loads(d["holding_advice"] or "{}")
        d["detail"] = json.loads(d["detail_json"] or "{}")
        if not isinstance(d["detail"].get("v22"), dict):
            # 旧格式行(迁移期/测试夹具)回退:三周期都取行内 composite/signal
            d["detail"]["v22"] = {
                "modules": {"fundamental": d.get("fundamental"),
                            "valuation": None, "timing": d.get("technical")},
                "confidence": None,
                "horizons": {h: {"raw_score": d.get("composite"),
                                 "raw_status": d.get("signal"),
                                 "final_status": d.get("signal"), "notes": []}
                             for h in ("short", "mid", "long")},
            }
        if not include_raw:
            d.pop("detail_json", None)
        d["status"] = SIGNAL_STATUS.get(d["signal"], "warning")
        d["category"] = cat_map.get(d["code"], "AI科技")
        d["layer"] = layer_map.get(d["code"], d["category"])
        d["market"] = market_map.get(d["code"], "a_share")
        # 今日涨跌幅
        last = d["detail"].get("last_close", 0)
        prev = prev_map.get(d["code"])
        if last and prev and prev > 0:
            d["change_pct"] = round((last - prev) / prev * 100, 2)
        else:
            d["change_pct"] = None
        out.append(d)
    return out


@app.get("/", response_class=HTMLResponse)
def index(request: Request, cat: str | None = None):
    try:
        scores = _latest_scores()
    except Exception as exc:
        return HTMLResponse(
            f"<pre>scorecard failed\n{type(exc).__name__}: {exc}\n"
            f"ALADDIN_DB={os.environ.get('ALADDIN_DB')}\n"
            f"cwd={os.getcwd()}</pre>",
            status_code=500,
        )
    # 标签计数用全池(每个标签都能看到自己有多少只);
    # 默认视图只含 A 股五层,美股科技/消费品走各自标签(2026-11-21 五层分类)
    counts = {c: sum(1 for s in scores if s["layer"] == c) for c in CATEGORIES}
    if cat is None:
        scores = [s for s in scores if s["layer"] in LAYER_A_SHARE]
    elif cat in CATEGORIES:
        scores = [s for s in scores if s["layer"] == cat]
    # 健康度统计(五档标签:文档第八节)
    stats = {
        "total": len(scores),
        "buy": sum(1 for s in scores if s["signal"] == "买入"),
        "watch": sum(1 for s in scores if s["signal"] == "观察"),
        "wait": sum(1 for s in scores if s["signal"] == "等待"),
        "avoid": sum(1 for s in scores if s["signal"] == "回避"),
        "sell": sum(1 for s in scores if s["signal"] == "卖出"),
        "avg_score": round(sum(s["composite"] for s in scores) / len(scores), 1) if scores else 0,
    }
    return templates.TemplateResponse(request, "index.html", {
        "current_page": "/",
        "scores": scores, "dim_labels": DIM_LABELS, "disclaimer": DISCLAIMER,
        "categories": CATEGORIES, "counts": counts, "active_cat": cat,
        "stats": stats,
    })


@app.get("/signal/{signal}", response_class=HTMLResponse)
def signal_page(request: Request, signal: str, cat: str | None = None):
    """信号二级页:首页「买入/观察/回避」统计卡点击后进入,
    展示该信号下所有股票的评分卡(与首页同款卡片)。"""
    if signal not in SIGNAL_STATUS:
        raise HTTPException(404, f"未知信号: {signal}")
    all_scores = _latest_scores()
    # 信号计数用全池(每个标签都能看到自己有多少只),与首页分类计数口径一致
    sig_counts = {s: sum(1 for x in all_scores if x["signal"] == s) for s in SIGNAL_STATUS}
    scores = [x for x in all_scores if x["signal"] == signal]
    if cat is None:
        scores = [x for x in scores if x["layer"] in LAYER_A_SHARE]
    elif cat in CATEGORIES:
        scores = [x for x in scores if x["layer"] == cat]
    stats = {
        "total": len(scores),
        "avg_score": round(sum(x["composite"] for x in scores) / len(scores), 1) if scores else 0,
    }
    return templates.TemplateResponse(request, "signal.html", {
        "current_page": "/",
        "signal": signal,
        "scores": scores, "dim_labels": DIM_LABELS, "disclaimer": DISCLAIMER,
        "sig_counts": sig_counts, "active_cat": cat, "stats": stats,
    })


@app.get("/stock/{code}", response_class=HTMLResponse)
def stock_detail(request: Request, code: str):
    # 全量列表留给"可比公司"表:旧代码把 scores 过滤成单元素,
    # 同伴的 composite 永远查不到,整列渲染成 "—"(审计 M2)。
    all_scores = _latest_scores()
    scores = [s for s in all_scores if s["code"] == code]
    if not scores:
        raise HTTPException(404, f"股票 {code} 无评分记录,请先运行 pipeline")
    s = scores[0]

    with get_db() as conn:
        quotes = conn.execute(
            "SELECT * FROM (SELECT trade_date, open, high, low, close, volume FROM daily_quotes "
            "WHERE code=? ORDER BY trade_date DESC LIMIT 120) ORDER BY trade_date ASC",
            (code,),
        ).fetchall()
    kline = {
        "dates": [q["trade_date"] for q in quotes],
        "open": [q["open"] for q in quotes],
        "high": [q["high"] for q in quotes],
        "low": [q["low"] for q in quotes],
        "close": [q["close"] for q in quotes],
    }
    # 同赛道可比公司数据
    sector = s.get("sector", "")
    comps = []
    if sector:
        cfg = load_config()
        peers = [st for st in cfg["stock_pool"] if st.get("sector") == sector and st["code"] != code]
        peer_codes = [p["code"] for p in peers]
        if peer_codes:
            # 查询列表必须带上自己:peer_codes 已排除自己,只查它会让"当前股票"行
            # 的财务列恒为空、整行渲染成 "—"(审计 L1/M3)。一次查询把自己并进去。
            fin_codes = peer_codes + [code]
            with get_db() as conn:
                fin_rows = conn.execute(
                    f"SELECT f.* FROM financials f JOIN (SELECT code, MAX(report_date) md FROM financials GROUP BY code) t "
                    f"ON f.code=t.code AND f.report_date=t.md WHERE f.code IN ({','.join('?'*len(fin_codes))})",
                    fin_codes).fetchall()
            fin_map = {r["code"]: dict(r) for r in fin_rows}
            for p in peers:
                sc = next((x for x in all_scores if x["code"] == p["code"]), None)
                fin = fin_map.get(p["code"], {})
                comps.append({
                    "code": p["code"], "name": p["name"],
                    "composite": sc["composite"] if sc else None,
                    "revenue_yoy": fin.get("revenue_yoy"),
                    "profit_yoy": fin.get("profit_yoy"),
                    "gross_margin": fin.get("gross_margin"),
                    "roe": fin.get("roe"),
                    "debt_ratio": fin.get("debt_ratio"),
                    "rd_intensity": fin.get("rd_intensity"),
                })
            # 把自己也加进去排序(财务数据取自上面同一次查询)
            my_fin = fin_map.get(code, {})
            comps.append({
                "code": code, "name": s["name"],
                "composite": s["composite"],
                "revenue_yoy": my_fin.get("revenue_yoy"),
                "profit_yoy": my_fin.get("profit_yoy"),
                "gross_margin": my_fin.get("gross_margin"),
                "roe": my_fin.get("roe"),
                "debt_ratio": my_fin.get("debt_ratio"),
                "rd_intensity": my_fin.get("rd_intensity"),
            })
            comps.sort(key=lambda x: x.get("composite") or 0, reverse=True)

    # 交易面板的参考价(审计 L5):s.detail.last_close 是"评分时点"的收盘价,流水线跑完
    # 到用户下单之间可能已过了一个交易日,而虚拟组合是按最新收盘价成交的 ——
    # 表单直接引用评分时点的价格,会和实际成交价分叉。这里现查一次最新行情。
    with get_db() as conn:
        last_row = conn.execute(
            "SELECT trade_date, close FROM daily_quotes WHERE code=? "
            "ORDER BY trade_date DESC LIMIT 1", (code,)).fetchone()
    last_price = last_row["close"] if last_row else None
    last_price_date = last_row["trade_date"] if last_row else None

    from ..data.astock import load_broker_reports, load_chips, load_lhb, load_moneyflow
    mkt = {
        "lhb": load_lhb(code),
        "moneyflow": load_moneyflow(code),
        "reports": load_broker_reports(code),
        "chips": load_chips(code),
    }
    return templates.TemplateResponse(request, "stock.html", {
        "s": s, "dim_labels": DIM_LABELS, "kline": kline,
        "comps": comps, "mkt": mkt, "disclaimer": DISCLAIMER,
        "last_price": last_price, "last_price_date": last_price_date,
    })


@app.get("/risk", response_class=HTMLResponse)
def risk_page(request: Request):
    from ..risk.portfolio import build_snapshot
    cfg = load_config(refresh=True)
    names = {s["code"]: s["name"] for s in cfg["stock_pool"]}
    # 采集/评分在跑时 build_snapshot 可能因库被写锁占住而失败。快照只是页面的一部分,
    # 不该让整页变成 500 —— 降级成"快照暂不可用",其余信息照常显示。
    error = None
    try:
        # persist=False:GET 只读页面不写 risk_snapshots(审计 L9)。
        # 快照落库由流水线统一负责,页面刷新几次就 REPLACE 几次没有意义。
        snap = build_snapshot(cfg, persist=False)
    except Exception as e:  # noqa: BLE001
        log.warning("风险摘要生成失败: %s", e, exc_info=True)
        snap, error = None, str(e)
    return templates.TemplateResponse(request, "risk.html", {
        "current_page": "/risk",
        "snap": snap, "error": error, "names": names, "disclaimer": DISCLAIMER,
    })


@app.get("/backtest", response_class=HTMLResponse)
def backtest_page(request: Request):
    with get_db() as conn:
        row = conn.execute(
            "SELECT result_json FROM backtest_results ORDER BY id DESC LIMIT 1").fetchone()
    r = json.loads(row["result_json"]) if row else None
    return templates.TemplateResponse(request, "backtest.html", {
        "current_page": "/backtest",
        "r": r, "series": r["series"] if r else None,
        "disclaimer": DISCLAIMER,
    })


@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    """评分规则说明页(2026-11-21):静态文档,内容与 v22 引擎/config 阈值保持一致。"""
    return templates.TemplateResponse(request, "rules.html", {
        "current_page": "/rules",
        "disclaimer": DISCLAIMER,
    })


# ——— 投研增强路由(Phase1: Anthropic Financial Services 集成) ———


@app.get("/thesis", response_class=HTMLResponse)
def thesis_list(request: Request, code: str | None = None):
    """投资论点管理页面。code 可选筛选。"""
    from ..research.thesis import get_scorecard, load_thesis
    cfg = load_config(refresh=True)
    names = {s["code"]: s["name"] for s in cfg["stock_pool"]}
    if code:
        t = load_thesis(code)
        sc = get_scorecard(code)
        return templates.TemplateResponse(request, "thesis_detail.html", {
        "current_page": "/thesis",
            "code": code, "name": names.get(code, code), "thesis": t, "scorecard": sc,
            "disclaimer": DISCLAIMER,
        })
    cards = []
    for s in cfg["stock_pool"]:
        sc = get_scorecard(s["code"])
        cards.append({"code": s["code"], "name": s["name"], "sector": s.get("sector", ""),
                      "scorecard": sc})
    has_thesis = sum(1 for c in cards if c["scorecard"])
    return templates.TemplateResponse(request, "thesis.html", {
        "current_page": "/thesis",
        "cards": cards, "has_thesis": has_thesis, "total": len(cards),
        "disclaimer": DISCLAIMER,
    })


@app.get("/catalysts", response_class=HTMLResponse)
def catalyst_page(request: Request, code: str | None = None,
                  days: int = Query(30, ge=1, le=3650)):
    """催化剂日历页面。"""
    from ..research.catalyst import upcoming, upcoming_weekly_preview
    cfg = load_config(refresh=True)
    codes = [s["code"] for s in cfg["stock_pool"]]
    names = {s["code"]: s["name"] for s in cfg["stock_pool"]}
    events = upcoming(code=code, days=days)
    preview = upcoming_weekly_preview(codes=codes)
    # 当前窗口为空时(定期报告截止日之间的空档期很常见),给一个"下一个事件"。
    # 否则页面只剩"本周无催化剂事件",和功能坏掉的样子没区别。
    next_event = None
    if not events:
        later = upcoming(code=code, days=400)
        next_event = later[0] if later else None
    return templates.TemplateResponse(request, "catalyst.html", {
        "current_page": "/catalysts",
        "events": events, "preview": preview, "days": days,
        "filter_code": code, "names": names, "next_event": next_event,
        "disclaimer": DISCLAIMER,
    })


async def _json_body(request: Request) -> dict:
    """解析 JSON 请求体;非 JSON/非对象返回空 dict,由端点给 4xx 语义而非 500。

    之前 thesis/create、portfolio/buy、sell、adjust-capital 都裸调 await request.json():
    body 非法时 Starlette 抛异常直接 500。API 客户端的输入错误应得到明确 message。
    """
    try:
        data = await request.json()
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - JSONDecodeError/UnicodeDecodeError 统一按 400 处理
        return {}


@app.post("/api/thesis/create")
async def api_thesis_create(request: Request):
    """手动创建投资论点(JSON body)。"""
    from ..research.thesis import create_thesis
    body = await _json_body(request)
    code = str(body.get("code", "")).strip()
    statement = str(body.get("thesis_statement", "")).strip()
    if not code or not statement:
        # 200 + {"error": ...} 会被调用方当成成功(审计 L11):参数错误是客户端问题,
        # 应当用 400 表达,而不是靠调用方记得检查响应体里的 error 字段。
        raise HTTPException(400, "参数无效:需要 code 和 thesis_statement")
    tid = create_thesis(
        code=code, direction=body.get("direction", "long"),
        thesis_statement=statement,
        pillars=body.get("pillars", []), risks=body.get("risks", []),
        target_price=body.get("target_price"),
        stop_loss_trigger=body.get("stop_loss_trigger"),
        conviction=body.get("conviction", "medium"),
    )
    return {"thesis_id": tid, "status": "created"}


@app.get("/api/thesis/{code}")
def api_thesis(code: str):
    """返回该股票 active 论点的计分卡;没有 active 论点时 404(审计 L11)。

    过去返回 200 + {"error": ...}:调用方按 HTTP 语义判断"拿没拿到论点"时会误判成命中。
    """
    from ..research.thesis import get_scorecard
    sc = get_scorecard(code)
    if not sc:
        raise HTTPException(404, f"{code} 无 active 投资论点")
    return sc


@app.post("/api/catalysts/scan")
def api_catalyst_scan():
    from ..research.catalyst import scan_and_seed
    result = scan_and_seed()
    return {"result": result, "total": sum(result.values())}


@app.get("/api/scores")
def api_scores(raw: int = Query(0, ge=0, le=1)):
    """评分卡数据。默认不带 detail_json 原始串,?raw=1 才返回(审计 L10)。

    2026-09-20 起仅评价长期视角,无 period 参数。"""
    return _latest_scores(include_raw=bool(raw))


@app.post("/api/refresh")
async def api_refresh(request: Request):
    from ..jobs import pipeline_status, start_pipeline
    try:
        body = await request.json()
    except Exception:
        # 坏 JSON 显式 400,不要静默回退——调用方需要知道请求格式错了
        return JSONResponse({"detail": "请求体必须是合法 JSON"}, status_code=400)
    if not isinstance(body, dict):
        # JSON 数组/字符串/数字等非对象体,后续 body.get 会 500,显式拒绝
        return JSONResponse({"detail": "请求体必须是 JSON 对象"}, status_code=400)
    # 白名单校验:任意其他真值字符串会落入 run_pipeline 的 if/elif 缝隙,
    # 既不采集也不重算,静默什么都没做
    skip_fetch = body.get("skip_fetch", "smart")  # 默认智能模式:拉行情+新闻,跳过财务/政策
    if not (skip_fetch is True or skip_fetch is False or skip_fetch == "smart"):
        return JSONResponse({"detail": 'skip_fetch 仅接受 true/false/"smart"'}, status_code=400)
    started = start_pipeline(trigger="manual", skip_fetch=skip_fetch)
    return {"started": started, **pipeline_status()}


@app.get("/api/refresh/status")
def api_refresh_status():
    from ..jobs import pipeline_status
    return pipeline_status()


@app.get("/health")
def health_check():
    """健康检查端点:返回服务状态、DB连通性、最后评分时间。"""
    import time as _time
    status: dict[str, object] = {"status": "ok", "service": "Aladdin", "version": __version__}
    try:
        with get_db() as conn:
            last = conn.execute("SELECT MAX(created_at) t, MAX(trade_date) d FROM scores").fetchone()
            status["db"] = "connected"
            status["last_score_at"] = last["t"]
            status["last_trade_date"] = last["d"]
    except Exception as e:
        status["db"] = f"error: {e}"
    return status


@app.get("/api/status")
def api_status(request: Request):
    sched = request.app.state.scheduler
    jobs = ([{"name": j.name, "next_run": str(j.next_run_time)} for j in sched.get_jobs()]
            if sched else [])
    with get_db() as conn:
        last = conn.execute("SELECT MAX(created_at) t, MAX(trade_date) d FROM scores").fetchone()
    return {"scheduler_enabled": sched is not None, "jobs": jobs,
            "last_score_at": last["t"], "last_trade_date": last["d"]}


# ——— 新增路由:晨报 / 行业全景 / 财报分析 / 选股筛选 (Financial Services 集成) ———


@app.get("/morning-note", response_class=HTMLResponse)
def morning_note_page(request: Request):
    """每日晨报页面(Phase3)。GET 只读,不落库(审计 L9)。"""
    from ..research.morning_note import build_morning_note
    from ..risk.portfolio import no_persist
    # 晨报里的风险摘要内部会调 build_snapshot,且拿不到 persist 参数(那是 research 层),
    # 用 no_persist() 把这次调用标记成"只算不落库"——与 /risk 同一口径。
    with no_persist():
        note = build_morning_note()
    return templates.TemplateResponse(request, "morning_note.html", {
        "current_page": "/morning-note",
        "note": note, "disclaimer": DISCLAIMER,
    })


@app.get("/sector", response_class=HTMLResponse)
def sector_page(request: Request):
    """行业全景分析页面(Phase2)。"""
    from ..research.sector_overview import build_sector_overview
    overview = build_sector_overview()
    return templates.TemplateResponse(request, "sector.html", {
        "current_page": "/sector",
        "overview": overview, "disclaimer": DISCLAIMER,
    })


@app.get("/earnings", response_class=HTMLResponse)
def earnings_page(request: Request):
    """财报深度分析页面。"""
    cfg = load_config(refresh=True)
    codes = [s["code"] for s in cfg["stock_pool"]]
    names = {s["code"]: s["name"] for s in cfg["stock_pool"]}
    sectors = {s["code"]: s.get("sector", "") for s in cfg["stock_pool"]}

    with get_db() as conn:
        # 只统计股票池内的票:旧查询全表扫描,已剔除出池的 13 只代码会混进排名,
        # 且它们链接到 /stock/<code> 全是 404(审计 M1)
        placeholders = ",".join("?" for _ in codes)
        fin_rows = conn.execute(
            "SELECT f.* FROM financials f JOIN (SELECT code, MAX(report_date) md "
            "FROM financials GROUP BY code) t ON f.code=t.code AND f.report_date=t.md "
            f"WHERE f.code IN ({placeholders})", codes
        ).fetchall()

    growth_ranking = []
    for r in fin_rows:
        growth_ranking.append({
            "code": r["code"], "name": names.get(r["code"], r["code"]),
            "sector": sectors.get(r["code"], ""),
            "revenue_yoy": r["revenue_yoy"],
            "profit_yoy": r["profit_yoy"],
            "gross_margin": r["gross_margin"],
            "rd_intensity": r["rd_intensity"],
            "ocf_to_profit": r["ocf_to_profit"],
            "debt_ratio": r["debt_ratio"],
            "roe": r["roe"],
        })
    growth_ranking.sort(key=lambda x: x["revenue_yoy"] or -999, reverse=True)

    # 年报解析摘要
    from ..data.annual_report import load_extract
    report_extracts = []
    for s in cfg["stock_pool"]:
        rx = load_extract(s["code"])
        if rx and rx.get("overall"):
            report_extracts.append({
                "code": s["code"], "name": s["name"],
                "report_date": rx.get("report_date", ""),
                "model": rx.get("model", ""),
                "overall_score": rx["overall"]["score"],
                "overall_label": rx["overall"]["label"],
                "overall_reason": rx["overall"]["reason"],
                "aspects": rx.get("aspects", {}),
            })

    # 找最新报告期
    report_dates = [rx["report_date"] for rx in report_extracts if rx["report_date"]]
    report_period = max(report_dates) if report_dates else "无数据"

    return templates.TemplateResponse(request, "earnings.html", {
        "current_page": "/earnings",
        "data": {
            "growth_ranking": growth_ranking,
            "report_extracts": report_extracts,
            "report_period": report_period,
            "stock_count": len([r for r in growth_ranking if r["revenue_yoy"] is not None]),
        },
        "disclaimer": DISCLAIMER,
    })


@app.get("/screener", response_class=HTMLResponse)
def screener_page(request: Request, category: str | None = None,
                  signal: str | None = None, min_score: str | None = None,
                  sort: str = "composite"):
    """选股筛选页面。"""
    scores = _latest_scores()
    # 旧批次 detail_json 可能没有 composite 键:None 参与比较会 TypeError 500,
    # 排序/均分展示统一按 0 处理(不静默丢行,页面仍可见,只是排在最末)
    for s in scores:
        if s.get("composite") is None:
            s["composite"] = 0
    if category:
        scores = [s for s in scores if s["category"] == category]
    if signal:
        scores = [s for s in scores if s["signal"] == signal]
    if min_score:
        try:
            ms = float(min_score)
            scores = [s for s in scores if s["composite"] >= ms]
        except ValueError:
            pass

    sort_key = {
        "composite": lambda s: s["composite"],
        "fundamental": lambda s: s["fundamental"] or 0,
        "technical": lambda s: s["technical"] or 0,
        "risk": lambda s: -(s["risk"] or 0),
        "name": lambda s: s["name"],
    }.get(sort, lambda s: s["composite"])
    scores.sort(key=sort_key, reverse=True)

    return templates.TemplateResponse(request, "screener.html", {
        "current_page": "/screener",
        "results": scores,
        "dim_labels": DIM_LABELS,
        "active_category": category,
        "active_signal": signal,
        "min_score": min_score,
        "active_sort": sort,
        "disclaimer": DISCLAIMER,
    })


# ——— 虚拟持仓路由(Phase4):模拟买入卖出 ———


@app.get("/portfolio", response_class=HTMLResponse)
def portfolio_page(request: Request):
    """虚拟持仓管理页面。

    注意:这里刻意不做任何写操作。重置账户曾绑在 GET ?reset=1 上,任意网页里放一个
    <img src="http://127.0.0.1:8080/portfolio?reset=1"> 就能清空持仓与交易记录。
    破坏性操作只走 POST /api/portfolio/reset。
    """
    from ..execution.virtual_portfolio import (
        STAMP_TAX_RATE, get_positions, get_account, trade_history,
    )
    data = get_positions()
    # 交易历史原为 50 笔:权益曲线是从交易流水回推的,截断会让曲线少掉前半段(审计 L6)。
    # 提到 500 笔——页面表格只展示前 30 条,曲线用全量。
    trades = trade_history(limit=500)
    # 权益曲线末点要用总权益(现金 + 持仓市值)。模板只从 summary 里读的话,
    # 曲线画出来其实是"现金曲线",持仓浮盈/浮亏完全看不见(审计 L6)。
    data["total_assets"] = data["summary"]["total_assets"]
    data["market_value"] = data["summary"]["total_market_value"]
    return templates.TemplateResponse(request, "portfolio.html", {
        "current_page": "/portfolio",
        "data": data, "trades": trades,
        "stamp_tax_rate": STAMP_TAX_RATE,  # 曲线回推卖出到账金额时扣印花税,与后端同源
        "disclaimer": DISCLAIMER,
    })


@app.post("/api/portfolio/buy")
async def api_portfolio_buy(request: Request):
    """模拟买入。"""
    from ..execution.virtual_portfolio import buy
    body = await _json_body(request)
    code = str(body.get("code", "")).strip()
    shares = body.get("shares", 0)
    # bool 是 int 子类(True 会买 1 股);NaN 能过 isinstance 但 isfinite 拦下
    if (not code or isinstance(shares, bool) or not isinstance(shares, (int, float))
            or not math.isfinite(shares) or shares <= 0):
        return {"success": False, "message": "参数无效:需要code和shares>0"}
    if int(shares) != shares:
        # 小数股(如 1.5 股)会被 int() 静默截断,显式拒绝而不是买错数量
        raise HTTPException(400, "股数必须是整数")
    result = buy(code=code, shares=int(shares), note=str(body.get("note", "")))
    return result


@app.post("/api/portfolio/sell")
async def api_portfolio_sell(request: Request):
    """模拟卖出。"""
    from ..execution.virtual_portfolio import sell
    body = await _json_body(request)
    code = str(body.get("code", "")).strip()
    if not code:
        return {"success": False, "message": "参数无效:需要code"}
    # shares 缺省/显式 null = 全部卖出(sell() 的约定),给了值就必须是正整数。
    # 不能写 `shares or None`:那会把 0、NaN 都折成 None,而 sell() 把 None 当"全部卖出",
    # 前端少一个字段或传个 0 就会清仓。
    shares = body.get("shares")
    if shares is not None:
        if isinstance(shares, bool) or not isinstance(shares, (int, float)):
            return {"success": False, "message": "股数必须是正整数"}
        if not math.isfinite(shares) or shares <= 0 or int(shares) != shares:
            return {"success": False, "message": "股数必须是正整数"}
        shares = int(shares)
    result = sell(code=code, shares=shares, note=str(body.get("note", "")))
    return result


@app.post("/api/portfolio/reset")
async def api_portfolio_reset():
    """重置虚拟账户。"""
    from ..execution.virtual_portfolio import reset_account
    result = reset_account()
    return {"success": True, "account": result}


@app.post("/api/portfolio/adjust-capital")
async def api_portfolio_adjust_capital(request: Request):
    """调整虚拟账户资金。"""
    from ..execution.virtual_portfolio import adjust_capital
    body = await _json_body(request)
    capital = body.get("capital", 0)
    try:
        capital = float(capital)
    except (TypeError, ValueError):
        return {"success": False, "message": "资金金额无效"}
    # isfinite:JSON 的 Infinity/1e400 会被 float() 解析为 inf 落库,
    # 账户从此 ¥inf 且不可恢复(审计实测),必须先拦
    if not math.isfinite(capital) or capital <= 0:
        return {"success": False, "message": "资金必须为有限正数"}
    result = adjust_capital(capital)
    return result
