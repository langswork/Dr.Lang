"""定时任务:每个交易日收盘后自动跑全流程,每周更新回测(需求文档第3节)。

两种运行方式:
1. 随 Web 服务自动启动(web/main.py lifespan,config.schedule.enabled 控制)
2. 独立进程:uv run python -m mini_aladdin.scheduler

交易日守卫(2026-09-18 审计):cron 只按周一~五触发,法定节假日照跑 ——
旧实现会把上一个交易日的已发布评分用节假日新闻重算覆盖(历史被追溯改写)。
现在用 akshare 交易日历跳过非交易日,日历接口失败时降级为仅跳过周末。

2026-11-19 修复(评分停更两个月,根因):本机是笔记本,18:05 触发时刻大概率在
睡眠;macOS 上 threading.Event.wait 的定时在系统睡眠期间不计时(mach_absolute_time),
调度线程的等待被睡眠无限拉长,醒来后任务又过了 1 秒默认 misfire 宽限被静默跳过
—— 定时评分自 09-18 起事实上从未跑过(仅 09-18 一次 scheduled 完成)。修复三层:
1. misfire_grace_time=None + coalesce=True:错过的任务不丢弃,醒来补跑,多次错过合并一次;
2. 心跳线程每 60 秒 wakeup() 调度器,把"长定时等待"降级为"60 秒轮询",
   机器醒着时错过任务的补跑延迟最多一个心跳周期,不再依赖 Event.wait 长定时;
3. 补跑判定从"今天是否交易日"改为"最近交易日是否已评分":错过周五的跑,
   周六醒来也能补上,而不是被"今天非交易日"拦掉。
"""

from __future__ import annotations

import datetime as dt
import logging
import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.schedulers.base import STATE_STOPPED

from .config import load_config

log = logging.getLogger(__name__)

_trade_days_cache: tuple[str, set[str]] | None = None


def _trading_days() -> set[str]:
    """akshare 交易日历(新浪源),按天缓存;失败返回空集合(调用方降级)。"""
    global _trade_days_cache
    today = dt.date.today().isoformat()
    if _trade_days_cache and _trade_days_cache[0] == today:
        return _trade_days_cache[1]
    try:
        import akshare as ak
        from .data._net import NEWS_TIMEOUT, call_with_timeout
        df = call_with_timeout(ak.tool_trade_date_hist_sina,
                               timeout=NEWS_TIMEOUT, what="交易日历")
        dates = {str(d)[:10] for d in df["trade_date"]}
        _trade_days_cache = (today, dates)
        return dates
    except Exception as e:  # noqa: BLE001 - 日历失败降级为仅跳过周末
        log.warning("交易日历获取失败,降级为仅跳过周末: %s", e)
        return set()


def _is_trading_day(d: dt.date | None = None) -> bool:
    d = d or dt.date.today()
    days = _trading_days()
    if days:
        return d.isoformat() in days
    return d.weekday() < 5


def _last_trading_day_str(today_s: str) -> str:
    """<= today 的最近交易日(ISO 字符串)。日历不可用时降级为仅跳过周末。"""
    days = _trading_days()
    past = {d for d in days if d <= today_s}
    if past:
        return max(past)
    d = dt.date.fromisoformat(today_s)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d.isoformat()


def _latest_scored_date() -> str | None:
    from .db import get_db
    with get_db() as conn:
        row = conn.execute("SELECT MAX(trade_date) FROM scores").fetchone()
    return row[0] if row else None


def _needs_run() -> bool:
    """最近一个交易日是否尚无评分(补跑判定,替代"今天是否交易日")。

    错过周五 18:05 的触发后,周六醒来也要补跑周五的评分;
    而节假日/周末不再需要任何"今天"判定 —— 最近交易日已评分即跳过。
    """
    last_td = _last_trading_day_str(dt.date.today().isoformat())
    latest = _latest_scored_date()
    if latest and latest >= last_td:
        log.info("最近交易日 %s 已有评分(%s),跳过定时补跑", last_td, latest)
        return False
    return True


def _pipeline_job():
    if not _needs_run():
        return
    now = dt.datetime.now()
    # 当天是工作日且收盘线尚未发布(新浪 T 日线 16:20~17:42 间发布)时提前醒来:
    # 此刻只能拿到 T-1 线,而正常触发能拿到当天线,现在跑会双倍浪费 LLM。
    # V2.4:截止点由配置 pipeline_time 前推 15 分钟决定,不再硬编码 17:45
    # (pipeline_time 18:05 -> 17:50 前的提前触发等待;配置不可用时退回旧值)。
    try:
        ph, pm = _parse_time(load_config().get("schedule", {}).get("pipeline_time", "15:45"))
        cutoff = (dt.datetime.combine(now.date(), dt.time(ph, pm))
                  - dt.timedelta(minutes=15)).time()
    except Exception:  # noqa: BLE001 - 配置加载失败退回旧硬编码
        cutoff = dt.time(17, 45)
    if now.weekday() < 5 and now.time() < cutoff:
        log.info("当天收盘线未发布,等待正常触发(pipeline_time 前 15 分钟)")
        return
    from .jobs import pipeline_status, start_pipeline
    if not start_pipeline(trigger="scheduled"):
        # 带上已运行时长和触发来源:过去只打一句"已有流水线在运行",
        # 与"正常运行被跳过"长得一模一样,当天那次僵死就是这样被漏掉的。
        st = pipeline_status()
        log.warning("定时评分跳过:已有流水线在运行(已运行 %s 秒,trigger=%s)",
                    st.get("running_seconds"), st.get("trigger"))


def _backtest_job():
    from .backtest.run import main as run_backtest
    try:
        run_backtest()
        log.info("每周回测更新完成")
    except Exception:  # noqa: BLE001
        log.exception("每周回测失败")


def _is_first_sunday(d: dt.date | None = None) -> bool:
    """是否当月第一个周日(月度年报检查的实际触发条件)。"""
    d = d or dt.date.today()
    return d.weekday() == 6 and d.day <= 7


def _report_job():
    # 触发条件收窄到"当月第一个周日":cron 的 day="1-7" + day_of_week="sun"
    # 在 APScheduler 是 OR 语义,会变成"每月1-7号每天 + 每个周日"约 11 次/月。
    if not _is_first_sunday():
        log.info("非本月第一个周日,年报检查跳过(今日 %s)", dt.date.today())
        return
    from .config import load_config
    from .data.annual_report import sync_pool_reports
    try:
        cfg = load_config()
        status = sync_pool_reports(cfg, limit_per_stock=cfg.get("reports", {}).get("per_stock", 1))
        parsed = sum(1 for v in status.values() if "已解析" in v)
        log.info("年报检查完成:%d 只有新报告解析入库", parsed)
    except Exception:  # noqa: BLE001
        log.exception("年报解析任务失败")


def _parse_time(time_str: str, default: tuple[int, int] = (15, 45)) -> tuple[int, int]:
    """安全解析 HH:MM 格式,解析失败返回默认值。"""
    try:
        parts = str(time_str).split(":")
        if len(parts) != 2:
            return default
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (ValueError, TypeError):
        pass
    log.warning("时间格式无效 '%s',使用默认值 %02d:%02d", time_str, *default)
    return default


HEARTBEAT_SECONDS = 60


def start_heartbeat(sched: BackgroundScheduler,
                    interval: float = HEARTBEAT_SECONDS) -> threading.Event:
    """周期唤醒调度线程(daemon)。macOS 上 Event.wait 的长定时在系统睡眠期间
    不计时,睡眠会无限拉长调度线程的等待;心跳把它降级为每 60 秒一次的轮询,
    机器醒着时错过任务的补跑延迟最多一个心跳周期。"""
    stop = threading.Event()

    def _beat():
        while not stop.wait(interval):
            if sched.state == STATE_STOPPED:
                return
            try:
                sched.wakeup()
            except Exception:  # noqa: BLE001 - 心跳绝不干扰主流程
                pass

    threading.Thread(target=_beat, daemon=True, name="sched-heartbeat").start()
    return stop


def stop_heartbeat(stop: threading.Event) -> None:
    stop.set()


def build_scheduler(cfg: dict | None = None) -> BackgroundScheduler | None:
    cfg = cfg or load_config()
    sc = cfg.get("schedule", {})
    if not sc.get("enabled", False):
        return None
    sched = BackgroundScheduler(timezone=sc.get("timezone", "Asia/Shanghai"))
    h, m = _parse_time(sc.get("pipeline_time", "15:45"))
    # misfire_grace_time=None:错过的触发不丢弃,醒来补跑;coalesce=True:连睡多日合并成一次。
    sched.add_job(_pipeline_job, "cron", day_of_week="mon-fri", hour=h, minute=m,
                  misfire_grace_time=None, coalesce=True,
                  id="daily_pipeline", name="每日评分流水线")
    bh, bm = _parse_time(sc.get("backtest_time", "10:00"), (10, 0))
    sched.add_job(_backtest_job, "cron", day_of_week=sc.get("backtest_day", "sat"),
                  hour=bh, minute=bm, misfire_grace_time=None, coalesce=True,
                  id="weekly_backtest", name="每周回测更新")
    rh, rm = _parse_time(sc.get("report_time", "11:00"), (11, 0))
    # 只挂每周日:day="1-7" 与 day_of_week="sun" 同时给出是 OR 语义(APScheduler cron),
    # 实际会触发 ~11 次/月。"第一个周日"由 _report_job 内的 _is_first_sunday 守卫收窄。
    sched.add_job(_report_job, "cron", day_of_week="sun",
                  hour=int(rh), minute=int(rm), misfire_grace_time=None, coalesce=True,
                  id="monthly_reports",
                  name="每月年报/半年报检查(幂等)")
    return sched


def main():
    import time
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    sched = build_scheduler()
    if sched is None:
        print("config.schedule.enabled 为 false,未启动调度")
        return
    sched.start()
    start_heartbeat(sched)
    for job in sched.get_jobs():
        print(f"已注册任务: {job.name} -> 下次运行 {job.next_run_time}")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        sched.shutdown()


if __name__ == "__main__":
    main()
