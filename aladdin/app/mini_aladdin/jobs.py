"""流水线的受控执行:手动触发(Web按钮)与定时任务共用,互斥防并发。

僵死看门狗(2026-09-17 加):采集侧的网络调用过去没有超时,线程挂在 socket 上
永不返回,于是 _lock 永不释放 —— 之后所有手动/定时运行全部被静默跳过:当天
15:45 的定时评分就这样丢了,而页面上只显示"已有流水线在运行",看不出任何异常。

现在的规则:单轮运行超过 MAX_RUN_SECONDS 判定僵死,换一个新锁对象让新运行能开始,
并显式报错。旧线程无法强杀,但它捕获的是旧锁对象 —— 即便日后苏醒,也只会释放旧锁,
不会误放新运行的锁。这是刻意的取舍:宁可承受两个运行短暂交错的写入风险
(INSERT OR REPLACE,幂等),也不要整个调度被一个死线程永久锁死。
"""

from __future__ import annotations

import datetime as dt
import itertools
import logging
import threading

log = logging.getLogger(__name__)

# 正常一轮 5~12 分钟(53 只 × 行情+新闻+LLM 评分),给足余量再判僵死。
MAX_RUN_SECONDS = 45 * 60

_lock = threading.Lock()
_state: dict = {"running": False, "started_at": None, "finished_at": None,
                "ok": None, "error": None, "trigger": None, "skip_fetch": False,
                "run_id": None}
_run_seq = itertools.count(1)  # 运行轮次:看门狗换锁后,旧线程的状态更新靠它识别
_stale_warned = False


def _held_seconds() -> float | None:
    """当前运行已持续的秒数;没有在跑(或时间戳坏了)返回 None。"""
    if not _state.get("running"):
        return None
    started = _state.get("started_at")
    if not started:
        return None
    try:
        t0 = dt.datetime.fromisoformat(started)
    except (TypeError, ValueError):
        return None
    return (dt.datetime.now() - t0).total_seconds()


def _is_stale() -> bool:
    held = _held_seconds()
    return held is not None and held > MAX_RUN_SECONDS


def _run(trigger: str, skip_fetch, lock: threading.Lock, run_id: int):
    from .pipeline import run_pipeline
    stale = False

    def _publish(**kw):
        """只有仍是"当前这一轮"才发布状态:看门狗换锁后,旧线程苏醒不得覆盖
        新一轮的 running/ok/error —— 那是 9-17 静默丢分的元凶。"""
        nonlocal stale
        if _state.get("run_id") != run_id:
            stale = True
            return
        _state.update(**kw)

    try:
        results = run_pipeline(skip_fetch=skip_fetch)
        _publish(ok=True, error=None)
        log.info("流水线完成(%s):%d 只", trigger, len(results))
    except Exception as e:  # noqa: BLE001
        _publish(ok=False, error=str(e)[:200])
        log.exception("流水线失败(%s)", trigger)
    finally:
        if stale:
            log.warning("旧运行(第%d轮)在换锁后苏醒,其状态更新已忽略", run_id)
        _publish(running=False, finished_at=dt.datetime.now().isoformat(timespec="seconds"))
        try:
            lock.release()  # 释放自己这一轮捕获的锁对象(可能已被看门狗换掉)
        except RuntimeError:
            pass


def start_pipeline(trigger: str = "manual", skip_fetch: bool = False) -> bool:
    """非阻塞启动流水线。skip_fetch=True 跳过数据采集只重算评分。

    返回 False 表示已有流水线在跑且未超时,本次不启动。
    """
    global _lock, _stale_warned
    if not _lock.acquire(blocking=False):
        if not _is_stale():
            return False
        log.error("上一次流水线已运行 %.1f 分钟仍未结束(上限 %.0f 分钟),判定僵死;"
                  "更换运行锁并启动新的运行。旧线程若恢复,其写入可能与本轮交错。",
                  (_held_seconds() or 0) / 60, MAX_RUN_SECONDS / 60)
        _lock = threading.Lock()  # 丢弃旧锁对象(它仍被僵死线程持有,无法强行释放)
        _lock.acquire(blocking=False)
        _stale_warned = False
    run_id = next(_run_seq)
    _state.update(running=True, ok=None, error=None, trigger=trigger,
                  started_at=dt.datetime.now().isoformat(timespec="seconds"),
                  finished_at=None, skip_fetch=skip_fetch, run_id=run_id)
    _stale_warned = False
    threading.Thread(target=_run, args=(trigger, skip_fetch, _lock, run_id),
                     daemon=True, name="pipeline").start()
    return True


def pipeline_status() -> dict:
    global _stale_warned
    st = dict(_state)
    held = _held_seconds()
    st["running_seconds"] = round(held, 1) if held is not None else None
    st["stale"] = _is_stale()
    # 状态接口被页面每 2 秒轮询一次,僵死能被及时发现而不用等下一次触发。
    # 只报一次,避免刷屏。
    if st["stale"] and not _stale_warned:
        _stale_warned = True
        log.error("流水线已运行 %.1f 分钟(上限 %.0f 分钟),视为僵死:"
                  "新的运行会被接管启动。请检查采集是否卡在某个数据源上。",
                  (held or 0) / 60, MAX_RUN_SECONDS / 60)
    return st
