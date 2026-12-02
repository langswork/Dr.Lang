"""催化剂日历(Phase1: Anthropic Financial Services catalyst-calendar skill 集成)。

工作流(5步):
1. 定义覆盖范围 -> 2. 收集催化剂 -> 3. 日历视图 -> 4. 周预览 -> 5. 输出
"""

from __future__ import annotations

import datetime as dt
import logging

from ..config import load_config
from ..db import get_db

log = logging.getLogger(__name__)

EVENT_TYPES = ["earnings", "product_launch", "regulatory", "conference", "corporate", "macro"]
IMPACT_LABELS = {"high": "高", "medium": "中", "low": "低"}


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------


def add_catalyst(code: str | None, event_date: str, event_type: str,
                 title: str, expected_impact: str = "medium",
                 notes: str = "") -> int:
    """手动添加催化剂事件。code 为 None 表示宏观/行业事件。

    event_type 必须是: earnings / product_launch / regulatory / conference / corporate / macro
    """
    if event_type not in EVENT_TYPES:
        raise ValueError(f"event_type 必须是 {EVENT_TYPES}")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO catalysts(code, event_date, event_type, title, expected_impact, "
            "actual_outcome) VALUES(?,?,?,?,?,?)",
            (code, event_date, event_type, title, expected_impact, notes or None),
        )
        conn.commit()
        cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return cid


def remove_catalyst(catalyst_id: int) -> bool:
    with get_db() as conn:
        conn.execute("DELETE FROM catalysts WHERE id=?", (catalyst_id,))
        conn.commit()
        return True


def update_outcome(catalyst_id: int, actual_outcome: str) -> None:
    with get_db() as conn:
        conn.execute("UPDATE catalysts SET actual_outcome=? WHERE id=?",
                     (actual_outcome, catalyst_id))
        conn.commit()


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def upcoming(code: str | None = None, days: int = 30,
             event_type: str | None = None) -> list[dict]:
    """未来 N 天的催化剂列表,可按股票和类型过滤。"""
    today = dt.date.today().isoformat()
    end = (dt.date.today() + dt.timedelta(days=days)).isoformat()
    with get_db() as conn:
        wheres = ["event_date BETWEEN ? AND ?"]
        params: list = [today, end]
        if code:
            wheres.append("code=?")
            params.append(code)
        if event_type:
            wheres.append("event_type=?")
            params.append(event_type)
        sql = ("SELECT * FROM catalysts WHERE " + " AND ".join(wheres)
               + " ORDER BY event_date ASC, expected_impact DESC")
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def upcoming_weekly_preview(codes: list[str] | None = None, days: int = 7) -> dict:
    """生成未来一周催化剂预览(Step 4: Weekly Preview)。

    返回 {"this_week": [...], "next_week": [...], "high_impact": [...]}
    """
    today = dt.date.today()
    week_end = today + dt.timedelta(days=7)
    next_end = today + dt.timedelta(days=14)
    all_events = upcoming(days=14)

    if codes:
        all_events = [e for e in all_events if e["code"] in codes or e["code"] is None]

    this_week = [e for e in all_events if e["event_date"] <= week_end.isoformat()]
    next_week = [e for e in all_events
                 if week_end.isoformat() < e["event_date"] <= next_end.isoformat()]
    high = [e for e in this_week if e["expected_impact"] == "high"]

    return {
        "generated_at": today.isoformat(),
        "lookahead_days": days,
        "total_events": len(all_events),
        "this_week": this_week,
        "next_week": next_week,
        "high_impact_this_week": high,
        "summary": (
            f"本周 {len(this_week)} 个事件(高影响 {len(high)} 个),"
            f"下周 {len(next_week)} 个"
        ),
    }


def past(catalyst_id: int | None = None, days: int = 90) -> list[dict]:
    """已发生的催化剂历史。"""
    today = dt.date.today().isoformat()
    start = (dt.date.today() - dt.timedelta(days=days)).isoformat()
    with get_db() as conn:
        wheres = ["event_date <= ?", "event_date >= ?"]
        params = [today, start]
        if catalyst_id is not None:
            wheres.append("id=?")
            params.append(str(catalyst_id))
        rows = conn.execute(
            "SELECT * FROM catalysts WHERE " + " AND ".join(wheres)
            + " ORDER BY event_date DESC", params).fetchall()
    return [dict(r) for r in rows]


def should_scan(interval_days: int = 7) -> bool:
    """距上次扫描是否已满间隔(按 catalysts 表 MAX(created_at));空表返回 True。

    "auto_scan_weekly" 的守卫:scan_and_seed 逐票打数据源、最坏 20+ 分钟,
    没有这个守卫会每轮全量扫(审计发现)。
    """
    with get_db() as conn:
        row = conn.execute("SELECT MAX(created_at) m FROM catalysts").fetchone()
    if not row or not row["m"]:
        return True
    try:
        last = dt.datetime.fromisoformat(row["m"])
    except (TypeError, ValueError):
        return True
    return (dt.datetime.now() - last).days >= interval_days


def scan_and_seed(cfg: dict | None = None) -> dict[str, int]:
    """从 AKShare 财报日历自动填充催化剂种子(幂等:已存在则跳过)。

    返回 {code: 新增数量}。
    """
    cfg = cfg or load_config()
    codes = [s["code"] for s in cfg["stock_pool"]]
    today = dt.date.today()

    with get_db() as conn:
        existing: set[tuple[str, str, str]] = set()
        for r in conn.execute("SELECT code, event_date, title FROM catalysts").fetchall():
            existing.add((r["code"] or "", r["event_date"], r["title"][:50]))

    added: dict[str, int] = {}
    with get_db() as conn:  # 单连接复用,不再每股开一个新连接
        for code in codes:
            added[code] = 0
            try:
                events = _discover_earnings_events(code, today)
            except Exception as e:
                # 这里原来是 log.debug,而日志级别是 INFO —— 异常被完全吞掉,
                # catalysts 表空了几个月也没人知道。改成 warning 并带上堆栈。
                log.warning("催化剂发现失败 %s: %s", code, e)
                continue
            for ev in events:
                key = (code, ev["event_date"], ev["title"][:50])
                if key in existing:
                    continue
                conn.execute(
                    "INSERT INTO catalysts(code, event_date, event_type, title, expected_impact) "
                    "VALUES(?,?,?,?,?)",
                    (code, ev["event_date"], ev["event_type"], ev["title"], ev["expected_impact"]),
                )
                added[code] += 1
                existing.add(key)
            conn.commit()
            if added[code]:
                log.info("%s 新增 %d 个催化剂", code, added[code])

    total = sum(added.values())
    log.info("催化剂扫描完成:总计新增 %d 条", total)
    return added


# 定期报告法定披露截止日:一季报/年报 4-30,半年报 8-31,三季报 10-31。
# 与 compliance/checks.py 的 DISCLOSURE_DEADLINES 同口径。
# 值 = (截止月, 截止日, 年份偏移):年报的报告期在年末,截止日在次年。
_DEADLINE_BY_PERIOD_END = {
    (3, 31): (4, 30, 0),
    (6, 30): (8, 31, 0),
    (9, 30): (10, 31, 0),
    (12, 31): (4, 30, 1),
}
_PERIOD_LABELS = {3: "一季报", 6: "半年报", 9: "三季报", 12: "年报"}


def _deadline_of(period_end: dt.date) -> dt.date | None:
    """报告期期末日 -> 法定披露截止日。非标准期末日返回 None。"""
    spec = _DEADLINE_BY_PERIOD_END.get((period_end.month, period_end.day))
    if spec is None:
        return None
    month, day, year_shift = spec
    return dt.date(period_end.year + year_shift, month, day)


def _parse_report_period(raw: object) -> dt.date | None:
    """解析「报告期」。AKShare 给的是 '2026-06-30'(带横线,当前实际格式),
    但也兼容 '20260630' 这种紧凑写法——旧代码按紧凑格式切片,于是把
    '2026-06-30' 切成 '2026-06--3' 再 fromisoformat,每一行都抛 ValueError 被 continue,
    结果 53 只股票永远扫出 0 条事件。"""
    s = str(raw).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _disclosed_periods(code: str) -> set[dt.date] | None:
    """该股已披露的报告期集合。

    返回 None = 接口挂了/无网络(取不到,不等于"没有披露")——
    调用方必须区分:此时种入未来全部 4 个季度会把假事件写满日历。
    返回空集 = 接口正常,确实没有已披露报告期。
    """
    import akshare as ak
    from ..data._net import REPORT_TIMEOUT, call_with_timeout
    try:
        df = call_with_timeout(ak.stock_financial_abstract_ths, symbol=code,
                               indicator="按报告期", timeout=REPORT_TIMEOUT,
                               what=f"财报摘要{code}")
    except Exception as e:  # noqa: BLE001
        log.warning("财报摘要拉取失败 %s: %s", code, e)
        return None
    if df is None or df.empty:
        return set()
    out: set[dt.date] = set()
    for raw in df.get("报告期", []):
        d = _parse_report_period(raw)
        if d is not None:
            out.add(d)
    return out


def _discover_earnings_events(code: str, today: dt.date,
                              lookahead_days: int = 400) -> list[dict]:
    """未来待披露的定期报告事件。

    口径说明:AKShare 的财报摘要接口只能给出**已披露**的报告期,拿不到公司预约披露日
    (stock_yysj_em / stock_report_disclosure 这两个真正的日历接口在当前离线源下均已失效)。
    所以这里用已披露报告期推断「下一个尚未披露的报告期」,再挂到它的**法定披露截止日**上。
    event_date 是监管截止日,不是公司实际预约日——标题里已标明,不要当成预约日期用。

    接口挂掉时返回 [] 并告警:宁可"该股本轮无事件",也不把 4 个季度全种成假事件。

    lookahead 默认约 13 个月:一次把未来四个季度都种进表里,这样两次扫描之间
    (auto_scan_weekly)日历也不会空;真正决定页面显示范围的是 upcoming(days=...)。
    """
    horizon = today + dt.timedelta(days=lookahead_days)
    disclosed = _disclosed_periods(code)
    if disclosed is None:
        log.warning("财报摘要接口不可用,跳过事件发现 %s(不种入任何事件)", code)
        return []

    events: list[dict] = []
    for year in (today.year, today.year + 1, today.year + 2):
        for month in (3, 6, 9, 12):
            period_end = dt.date(year, month, 30 if month != 3 else 31)
            deadline = _deadline_of(period_end)
            if deadline is None or deadline < today or deadline > horizon:
                continue
            if period_end in disclosed:
                continue
            label = _PERIOD_LABELS[month]
            events.append({
                "event_date": deadline.isoformat(),
                "event_type": "earnings",
                "title": f"{code} {year}{label}法定披露截止日(报告期 {period_end.isoformat()})",
                "expected_impact": "high" if deadline <= today + dt.timedelta(days=30) else "medium",
            })
    return events
