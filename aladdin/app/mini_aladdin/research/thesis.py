"""投资论点管理(Phase1: Anthropic Financial Services thesis-tracker skill 集成)。

工作流(5步):
1. 定义/加载论点 -> 2. 更新日志 -> 3. 计分卡 -> 4. 催化剂日历 -> 5. 输出

LLM 调用仅用于"自动生成初始论点"(手动触发),日常更新为确定性逻辑。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any

from ..config import load_config
from ..db import get_db

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# CRUD: 论点
# ---------------------------------------------------------------------------


def create_thesis(code: str, direction: str, thesis_statement: str,
                  pillars: list[str] | None = None,
                  risks: list[str] | None = None,
                  target_price: float | None = None,
                  stop_loss_trigger: str | None = None,
                  conviction: str = "medium") -> int:
    """创建新的投资论点。返回 thesis_id。已有 active 论点时自动归档旧记录。"""
    with get_db() as conn:
        # 归档旧的 active 论点
        conn.execute(
            "UPDATE investment_thesis SET status='closed', updated_at=datetime('now') "
            "WHERE code=? AND status='active'", (code,))
        conn.execute(
            "INSERT INTO investment_thesis(code, direction, thesis_statement, "
            "conviction, target_price, stop_loss_trigger) VALUES(?,?,?,?,?,?)",
            (code, direction, thesis_statement, conviction, target_price, stop_loss_trigger),
        )
        tid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        for p in (pillars or []):
            conn.execute(
                "INSERT INTO thesis_pillars(thesis_id, pillar_text) VALUES(?,?)", (tid, p))
        for r in (risks or []):
            conn.execute(
                "INSERT INTO thesis_pillars(thesis_id, pillar_text, trend) "
                "VALUES(?,?,'watch')", (tid, "[风险] " + r))
        conn.commit()
    log.info("投资论点已创建: %s (%s, %s)", code, direction, conviction)
    return tid


def load_thesis(code: str, status: str = "active") -> dict | None:
    """加载某股当前 active(或指定状态)的投资论点。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM investment_thesis WHERE code=? AND status=? "
            "ORDER BY id DESC LIMIT 1", (code, status)).fetchone()
        if not row:
            return None
        thesis = dict(row)
        pillars = conn.execute(
            "SELECT * FROM thesis_pillars WHERE thesis_id=? ORDER BY id",
            (thesis["id"],)).fetchall()
        thesis["pillars"] = [dict(p) for p in pillars]
        updates = conn.execute(
            "SELECT * FROM thesis_updates WHERE thesis_id=? ORDER BY update_date DESC LIMIT 20",
            (thesis["id"],)).fetchall()
        thesis["updates"] = [dict(u) for u in updates]
    return thesis


def get_scorecard(code: str) -> dict | None:
    """生成当前论点计分卡(兼容 thesis-tracker Step 3 格式)。"""
    t = load_thesis(code)
    if not t:
        return None
    pillars = []
    for p in t.get("pillars", []):
        if not p["pillar_text"].startswith("[风险]"):
            pillars.append({
                "pillar": p["pillar_text"],
                "original_expectation": p.get("original_expectation") or "—",
                "current_status": p.get("current_status") or "待评估",
                "trend": p.get("trend", "stable"),
            })
    return {
        "code": code,
        "direction": t["direction"],
        "thesis": t["thesis_statement"],
        "conviction": t["conviction"],
        "target_price": t["target_price"],
        "stop_loss": t["stop_loss_trigger"],
        "pillars": pillars,
        "last_updated": t["updated_at"],
        "update_count": len(t.get("updates", [])),
    }


def log_update(code: str, data_point: str, impact: str = "neutralize",
               action: str = "no_change",
               updated_conviction: str | None = None,
               notes: str = "") -> int | None:
    """记录一次论点更新事件(Step 2)。返回 update_id 或 None。"""
    t = load_thesis(code)
    if not t:
        log.warning("无 active 论点: %s,跳过更新", code)
        return None
    with get_db() as conn:
        if updated_conviction:
            conn.execute("UPDATE investment_thesis SET conviction=?, updated_at=datetime('now') "
                         "WHERE id=?", (updated_conviction, t["id"]))
        conn.execute(
            "INSERT INTO thesis_updates(thesis_id, update_date, data_point, impact, "
            "action, updated_conviction, notes) VALUES(?,?,?,?,?,?,?)",
            (t["id"], dt.date.today().isoformat(), data_point, impact, action,
             updated_conviction or t["conviction"], notes),
        )
        conn.commit()
        uid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    return uid


def auto_update_on_score_change(code: str, composite: float, signal: str, cfg: dict) -> None:
    """每日评分后自动检查:综合分变动 > 阈值 或 信号变更时,记录论点更新。

    此为确定性逻辑（无 LLM 调用），用于日常自动跟踪。
    """
    t = load_thesis(code)
    if not t:
        return
    ct = cfg.get("research", {}).get("thesis", {})
    threshold = ct.get("conviction_threshold_update", 5)

    with get_db() as conn:
        prev = conn.execute(
            "SELECT composite, signal FROM scores WHERE code=? "
            "ORDER BY trade_date DESC LIMIT 1 OFFSET 1", (code,)).fetchone()

    if not prev:
        return
    delta = composite - prev["composite"]
    signal_changed = signal != prev["signal"]
    if abs(delta) < threshold and not signal_changed:
        return

    if signal_changed:
        impact = "strengthen" if signal == "买入" else (
            "weaken" if signal in ("回避", "卖出") else "neutralize")
        log_update(code, f"信号变更: {prev['signal']} → {signal},综合分 {composite:.1f}",
                   impact=impact, notes=f"综合分变动 {delta:+.1f}")
    elif delta > 0:
        log_update(code, f"综合分上升 {delta:+.1f}(当前 {composite:.1f})",
                   impact="strengthen")
    else:
        log_update(code, f"综合分下降 {delta:+.1f}(当前 {composite:.1f})",
                   impact="weaken")


def get_scorecard_with_history(code: str) -> dict | None:
    """增强版论点计分卡:含更新历史时间线,用于 equity-research thesis-tracker Step 5。"""
    sc = get_scorecard(code)
    if not sc:
        return None
    t = load_thesis(code)
    if t:
        sc["updates_timeline"] = [
            {"date": u["update_date"], "data_point": u["data_point"],
             "impact": u["impact"], "action": u["action"]}
            for u in t.get("updates", [])[:10]
        ]
        sc["created_at"] = t["created_at"]
        sc["risk_pillars"] = [
            p["pillar_text"].replace("[风险] ", "")
            for p in t.get("pillars", []) if p["pillar_text"].startswith("[风险]")
        ]
    return sc


def get_all_thesis_summaries() -> list[dict]:
    """获取所有 active 论点的简要摘要(用于概览页)。"""
    with get_db() as conn:
        rows = conn.execute(
            "SELECT t.code, t.direction, t.thesis_statement, t.conviction, "
            "t.target_price, t.updated_at, st.name, st.sector "
            "FROM investment_thesis t LEFT JOIN stocks st ON st.code=t.code "
            "WHERE t.status='active' ORDER BY t.updated_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_pillar_status(thesis_id: int, pillar_id: int, current_status: str,
                          trend: str = "stable") -> None:
    """手动更新支柱状态(Step 3 计分卡日常维护)。"""
    with get_db() as conn:
        conn.execute(
            "UPDATE thesis_pillars SET current_status=?, trend=?, "
            "original_expectation=COALESCE(original_expectation, current_status) "
            "WHERE id=? AND thesis_id=?",
            (current_status, trend, pillar_id, thesis_id),
        )
        conn.execute(
            "UPDATE investment_thesis SET updated_at=datetime('now') WHERE id=?",
            (thesis_id,))
        conn.commit()


def generate_thesis_with_llm(code: str, cfg: dict | None = None) -> dict | None:
    """使用 LLM 自动生成投资论点(手动触发)。

    调用 Claude/DeepSeek 按 thesis-tracker 方法论输出结构化 JSON。
    """
    cfg = cfg or load_config()
    if not cfg.get("research", {}).get("enabled", False):
        log.info("research.enabled=false,跳过 LLM 论点生成")
        return None

    from . import load_thesis_context
    ctx = load_thesis_context(code, cfg)

    # 构建 prompt（从 thesis-tracker SKILL.md 提炼）
    prompt = _build_thesis_prompt(ctx)

    try:
        from ..llm.claude_scorer import build_scorer
        from ..llm.deepseek_scorer import _safe_json_parse
        scorer = build_scorer(cfg)
        result = scorer.score_batch([prompt], "thesis_assessment")
        if result:
            reason = (result[0].reason or "").strip()
            try:
                # 复用统一的容错解析:startswith("{") 遇到前导空白/```json 代码块
                # 即失效,并静默返回空 dict(论点生成看似成功实则空)
                return _safe_json_parse(reason)
            except ValueError as e:
                log.warning("论点 reason 解析失败 %s: %s", code, e)
                return None
    except Exception:
        log.exception("LLM 论点生成失败: %s", code)
    return None


def _build_thesis_prompt(ctx: dict) -> str:
    """按 thesis-tracker SKILL.md 的 Step 1-4 构造 prompt。"""
    return f"""你是 A 股权益研究员。请基于以下数据,为 {ctx['name']}({ctx['code']}) 构建投资论点。

## Step 1: 定义投资论点
- 方向: long(看多) 或 short(看空)
- 核心论点: 1-2 句话总结
- 关键支柱: 3-5 个支撑论据,每个引用具体数据
- 关键风险: 3-5 个可能使论点失效的风险
- 目标价: 若有足够数据,给出估算
- 止损触发条件

## Step 2: 计分卡
对每个支柱给出: 原始预期 | 当前状态 | 趋势(stable/improving/concerning/watch)

## 数据
- 行业: {ctx.get('sector', '')}
- 最新财务: {json.dumps(ctx.get('financials', {}), ensure_ascii=False)}
- 近期评分趋势: {json.dumps(ctx.get('score_trend', []), ensure_ascii=False)}
- 近30天新闻摘要: {json.dumps(ctx.get('recent_news', []), ensure_ascii=False)}

只返回一个 JSON,格式:
{{"direction": "long", "thesis_statement": "...", "pillars": ["p1","p2","p3"],
  "risks": ["r1","r2","r3"], "target_price": null, "stop_loss_trigger": "...",
  "conviction": "medium"}}
"""
