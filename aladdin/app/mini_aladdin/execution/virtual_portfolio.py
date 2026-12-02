"""虚拟持仓管理(Phase4):模拟买入卖出,验证系统推荐合理性。

- 初始资金: config.portfolio.target_capital (默认100万)
- 按最新收盘价成交(模拟市价单)
- 单票仓位上限: config.portfolio.max_position_pct
- 手续费: 万2.5(0.025%),最低5元
- 实时计算持仓盈亏
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any

from ..config import load_config
from ..db import get_db

log = logging.getLogger(__name__)

COMMISSION_RATE = 0.00025  # 万2.5
MIN_COMMISSION = 5.0       # 最低5元
STAMP_TAX_RATE = 0.0005    # 卖出印花税 0.05%(单边收)。提为常量:持仓页的权益曲线
                           # 回推卖出到账金额时要用同一个费率,否则曲线会高估现金。
US_FX_RATE = 7.25          # 美元→人民币折算率。虚拟账户统一以人民币计价,
                           # 美股行情(daily_quotes)是美元,估值/成交/盈亏全部按此折算。
HK_FX_RATE = 0.92          # 港币→人民币折算率(港股行情为港币计价)。


def _market_map() -> dict[str, str]:
    """股票代码 → 市场(a_share/us),取自 config stock_pool。"""
    cfg = load_config()
    return {s["code"]: s.get("market", "a_share") for s in cfg.get("stock_pool", [])}


def _fx(code: str) -> float:
    """该股票的行情币种→人民币折算系数(美股=美元汇率,港股=港币汇率,否则 1)。"""
    mkt = _market_map().get(code)
    if mkt == "us":
        return US_FX_RATE
    if mkt == "hk":
        return HK_FX_RATE
    return 1.0


# ---------------------------------------------------------------------------
# 账户管理
# ---------------------------------------------------------------------------

def init_account(initial_capital: float | None = None) -> dict:
    """初始化或获取虚拟账户(幂等)。"""
    cfg = load_config()
    capital = initial_capital or cfg["portfolio"]["target_capital"]
    with get_db() as conn:
        row = conn.execute("SELECT * FROM virtual_account WHERE id=1").fetchone()
        if not row:
            conn.execute(
                "INSERT INTO virtual_account(id, initial_capital, cash) VALUES(1,?,?)",
                (capital, capital))
            conn.commit()
            row = conn.execute("SELECT * FROM virtual_account WHERE id=1").fetchone()
    return dict(row)


def get_account() -> dict:
    """获取当前账户状态。"""
    return init_account()


def reset_account(initial_capital: float | None = None) -> dict:
    """重置账户(清仓 + 恢复初始资金)。"""
    with get_db() as conn:
        conn.execute("DELETE FROM virtual_trades")
        conn.execute("DELETE FROM positions")
        conn.execute("DELETE FROM virtual_account")
        conn.commit()
    return init_account(initial_capital)


def adjust_capital(new_capital: float) -> dict:
    """调整账户资金(保留现有持仓,只改现金差额)。"""
    if new_capital <= 0:
        return {"success": False, "message": "资金必须 > 0"}
    pos = get_positions()
    market_value = pos["summary"]["total_market_value"]
    if new_capital < market_value:
        return {"success": False,
                "message": f"新资金 ¥{new_capital:,.0f} 不足以覆盖当前持仓市值 ¥{market_value:,.0f}"}
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE virtual_account SET initial_capital=?, cash=cash+?, updated_at=datetime('now') "
            "WHERE id=1",
            (new_capital, new_capital - pos["summary"]["total_assets"]))
        conn.commit()
        if cur.rowcount == 0:
            # virtual_account 无 id=1 行(全新库直接调接口):UPDATE 影响 0 行,
            # 旧代码仍返回"调整成功",误导调用方
            return {"success": False, "message": "账户未初始化,请先执行 init_account()"}
    new_pos = get_positions()
    return {"success": True,
            "message": f"✅ 资金已调整为 ¥{new_capital:,.0f}(可用现金 ¥{new_pos['summary']['cash']:,.0f})",
            "account": dict(new_pos["account"]),
            "summary": new_pos["summary"]}


# ---------------------------------------------------------------------------
# 获取最新价格
# ---------------------------------------------------------------------------

def _latest_price(code: str) -> float | None:
    """获取股票最新收盘价。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT close FROM daily_quotes WHERE code=? ORDER BY trade_date DESC LIMIT 1",
            (code,)).fetchone()
    return float(row["close"]) if row else None


def _latest_trade_date(code: str) -> str:
    """获取最新交易日。"""
    with get_db() as conn:
        row = conn.execute(
            "SELECT trade_date FROM daily_quotes WHERE code=? ORDER BY trade_date DESC LIMIT 1",
            (code,)).fetchone()
    return row["trade_date"] if row else dt.date.today().isoformat()


# ---------------------------------------------------------------------------
# 持仓计算
# ---------------------------------------------------------------------------

def get_positions() -> dict:
    """获取完整持仓状态: {positions: [...], account: {...}, summary: {...}}。"""
    with get_db() as conn:
        account = dict(conn.execute("SELECT * FROM virtual_account WHERE id=1").fetchone()
                       or {"initial_capital": 0, "cash": 0})
        pos_rows = conn.execute("SELECT * FROM positions ORDER BY code").fetchall()

        # 批量查询所有持仓的最新评分(单次查询,避免 N+1)
        codes = [p["code"] for p in pos_rows]
        scores_map: dict[str, dict] = {}
        if codes:
            placeholders = ",".join("?" for _ in codes)
            score_rows = conn.execute(
                f"SELECT s.code, s.composite, s.signal FROM scores s "
                f"JOIN (SELECT code, MAX(trade_date) md FROM scores GROUP BY code) t "
                f"ON s.code=t.code AND s.trade_date=t.md "
                f"WHERE s.code IN ({placeholders})",
                codes
            ).fetchall()
            scores_map = {r["code"]: {"composite": r["composite"], "signal": r["signal"]}
                          for r in score_rows}

        # 批量查询股票名称
        names_map: dict[str, str] = {}
        if codes:
            name_rows = conn.execute(
                f"SELECT code, name FROM stocks WHERE code IN ({placeholders})", codes
            ).fetchall()
            names_map = {r["code"]: r["name"] for r in name_rows}

        # 批量查最新两日收盘价(单条窗口函数,替代每股一次 _latest_price + 一次 prev 查询)
        latest_map: dict[str, float] = {}
        prev_map: dict[str, float] = {}
        if codes:
            quote_rows = conn.execute(
                f"SELECT code, close, rn FROM (SELECT code, close, "
                f"ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) rn "
                f"FROM daily_quotes WHERE code IN ({placeholders})) WHERE rn <= 2",
                codes,
            ).fetchall()
            for r in quote_rows:
                if r["rn"] == 1:
                    latest_map[r["code"]] = r["close"]
                else:
                    prev_map[r["code"]] = r["close"]

    positions = []
    total_cost = 0.0
    total_value = 0.0
    for p in pos_rows:
        has_quote = p["code"] in latest_map
        px = latest_map.get(p["code"]) or p["avg_cost"]
        fx = _fx(p["code"])
        # 统一折成人民币:美股行情是美元,成本价也是人民币计价;
        # 无任何行情记录时回退到成本价(人民币),持仓不得从页面静默消失
        px_cny = px * fx if has_quote else px
        cost = p["shares"] * p["avg_cost"]
        value = p["shares"] * px_cny
        pnl = value - cost
        pnl_pct = (px_cny / p["avg_cost"] - 1) * 100 if p["avg_cost"] > 0 else 0
        total_cost += cost
        total_value += value

        sc = scores_map.get(p["code"], {})
        # 昨日收盘价(算当日盈亏)
        prev_px = prev_map.get(p["code"])
        daily_pnl = round((px - prev_px) * fx * int(p["shares"]), 2) if px and prev_px else None
        daily_pct = round((px / prev_px - 1) * 100, 2) if px and prev_px and prev_px > 0 else None

        positions.append({
            "code": p["code"],
            "name": names_map.get(p["code"], p["code"]),
            "shares": int(p["shares"]),
            "avg_cost": round(p["avg_cost"], 2),
            "current_price": round(px_cny, 2),
            "prev_price": round(prev_px * fx, 2) if prev_px else None,
            "cost_value": round(cost, 2),
            "market_value": round(value, 2),
            "pnl": round(pnl, 2),
            "pnl_pct": round(pnl_pct, 2),
            "daily_pnl": daily_pnl,
            "daily_pct": daily_pct,
            "opened_at": p["opened_at"],
            "composite": sc.get("composite"),
            "signal": sc.get("signal"),
        })

    # 排序:综合评分降序
    positions.sort(key=lambda p: p.get("composite") or 0, reverse=True)

    total_pnl = total_value - total_cost
    total_pnl_pct = (total_value / total_cost - 1) * 100 if total_cost > 0 else 0

    summary = {
        "initial_capital": account["initial_capital"],
        "cash": round(account["cash"], 2),
        "total_cost": round(total_cost, 2),
        "total_market_value": round(total_value, 2),
        "total_assets": round(account["cash"] + total_value, 2),
        "total_pnl": round(total_pnl, 2),
        "total_pnl_pct": round(total_pnl_pct, 2),
        "position_count": len(positions),
    }
    return {"positions": positions, "account": account, "summary": summary}


def _get_name(code: str) -> str:
    with get_db() as conn:
        row = conn.execute("SELECT name FROM stocks WHERE code=?", (code,)).fetchone()
    return row["name"] if row else code


# ---------------------------------------------------------------------------
# 买入 / 卖出
# ---------------------------------------------------------------------------

def _get_position_for(code: str) -> dict | None:
    """快速查询单只股票持仓(仅供 buy/sell 使用),避免全量 get_positions()。"""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM positions WHERE code=?", (code,)).fetchone()
    if not row:
        return None
    p = dict(row)
    px = _latest_price(code)
    # 只依赖 positions 表判断是否持仓;无行情时按成本价(人民币)作现价占位,
    # 否则 buy 会误走 INSERT 分支撞主键、sell 会误报"未持有"
    px_cny = px * _fx(code) if px is not None else p["avg_cost"]
    return {
        "code": p["code"], "shares": int(p["shares"]), "avg_cost": p["avg_cost"],
        "current_price": round(px_cny, 2),
        "market_value": round(int(p["shares"]) * px_cny, 2),
    }


def buy(code: str, shares: int, price: float | None = None,
         note: str = "") -> dict[str, Any]:
    """模拟买入股票。

    - shares: 买入股数(整百股)
    - price: None 则按最新收盘价成交
    """
    if shares <= 0:
        return {"success": False, "message": "股数必须 > 0"}
    if shares % 100 != 0:
        return {"success": False, "message": "A股必须以整百股(100的倍数)买入"}

    px = price or (_latest_price(code) or 0) * _fx(code)  # 未指定价时按最新收盘,美股×汇率折人民币
    if px is None or px <= 0:
        return {"success": False, "message": f"无法获取 {code} 最新价格"}

    cfg = load_config()
    max_pct = cfg["portfolio"]["max_position_pct"]
    name = _get_name(code)
    amount = shares * px
    commission = max(amount * COMMISSION_RATE, MIN_COMMISSION)
    total_cost = amount + commission

    # 快速查询(不扫全量持仓)
    acc = get_account()
    if acc["cash"] < total_cost:
        return {"success": False,
                "message": f"现金不足:需要 ¥{total_cost:,.2f}(含手续费{commission:.2f}),"
                           f"可用 ¥{acc['cash']:,.2f}"}

    existing = _get_position_for(code)
    current_value = existing["market_value"] if existing else 0
    new_value = current_value + amount
    # 总资产 = 现金 + 全持仓市值(轻量SQL,不走get_positions全流程)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT p.code, p.shares, p.avg_cost, (SELECT close FROM daily_quotes "
            "WHERE code=p.code ORDER BY trade_date DESC LIMIT 1) as px FROM positions p"
        ).fetchall()
    total_market = sum(
        r["shares"] * (r["px"] * _fx(r["code"]) if r["px"] else r["avg_cost"])
        for r in rows if r["px"] or r["avg_cost"])
    total_assets = acc["cash"] + total_market
    max_allowed = total_assets * max_pct
    warn_msg = ""
    if new_value > max_allowed:
        warn_msg = (f" ⚠️ 仓位 {new_value/max(total_assets,1)*100:.0f}% > 建议上限 {max_pct*100:.0f}%")

    trade_date = _latest_trade_date(code)
    with get_db() as conn:
        conn.execute("UPDATE virtual_account SET cash=cash-?, updated_at=datetime('now') "
                     "WHERE id=1", (total_cost,))
        conn.execute(
            "INSERT INTO virtual_trades(code, name, direction, price, shares, amount, "
            "commission, trade_date, note) VALUES(?,?,?,?,?,?,?,?,?)",
            (code, name, "buy", px, shares, amount, round(commission, 2), trade_date, note))
        if existing:
            new_shares = existing["shares"] + shares
            new_avg = ((existing["avg_cost"] * existing["shares"] + amount) / new_shares
                       if new_shares > 0 else px)
            conn.execute("UPDATE positions SET shares=?, avg_cost=?, opened_at=? WHERE code=?",
                         (new_shares, round(new_avg, 4), trade_date, code))
        else:
            conn.execute("INSERT INTO positions(code, shares, avg_cost, opened_at) VALUES(?,?,?,?)",
                         (code, shares, round(px, 4), trade_date))
        conn.commit()

    return {"success": True, "message": f"✅ 买入 {name} {shares}股 @¥{px:.2f},"
            f"成交 ¥{amount:,.2f},手续费 ¥{commission:.2f}{warn_msg}",
            "trade": {"code": code, "name": name, "direction": "buy", "price": round(px, 2),
                      "shares": shares, "amount": round(amount, 2),
                      "commission": round(commission, 2)}}


def sell(code: str, shares: int | None = None, price: float | None = None,
          note: str = "") -> dict[str, Any]:
    """模拟卖出股票。

    - shares: None 或 0 则全部卖出
    - price: None 则按最新收盘价成交
    """
    px = price or (_latest_price(code) or 0) * _fx(code)  # 未指定价时按最新收盘,美股×汇率折人民币
    if px is None or px <= 0:
        return {"success": False, "message": f"无法获取 {code} 最新价格"}

    name = _get_name(code)
    existing = _get_position_for(code)
    if not existing:
        return {"success": False, "message": f"未持有 {name}({code})"}

    sell_shares = shares if shares and shares > 0 else existing["shares"]
    if sell_shares > existing["shares"]:
        return {"success": False, "message": f"卖出股数 {sell_shares} > 持仓 {existing['shares']}"}

    amount = sell_shares * px
    commission = max(amount * COMMISSION_RATE, MIN_COMMISSION)
    stamp_tax = amount * STAMP_TAX_RATE  # A股卖出印花税
    net_amount = amount - commission - stamp_tax
    realized_pnl = (px - existing["avg_cost"]) * sell_shares

    trade_date = _latest_trade_date(code)
    with get_db() as conn:
        conn.execute("UPDATE virtual_account SET cash=cash+?, updated_at=datetime('now') "
                     "WHERE id=1", (net_amount,))
        conn.execute(
            "INSERT INTO virtual_trades(code, name, direction, price, shares, amount, "
            "commission, trade_date, note) VALUES(?,?,?,?,?,?,?,?,?)",
            (code, name, "sell", px, sell_shares, amount, round(commission, 2), trade_date,
             note or f"实现盈亏 ¥{realized_pnl:,.2f}"))
        remaining = existing["shares"] - sell_shares
        if remaining <= 0:
            conn.execute("DELETE FROM positions WHERE code=?", (code,))
        else:
            conn.execute("UPDATE positions SET shares=?, opened_at=? WHERE code=?",
                         (remaining, trade_date, code))
        conn.commit()

    return {"success": True,
            "message": f"✅ 卖出 {name} {sell_shares}股 @¥{px:.2f},"
                       f"到账 ¥{net_amount:,.2f}(手续费{commission:.2f} 印花税{stamp_tax:.2f}),"
                       f"实现盈亏 ¥{realized_pnl:,.2f}",
            "trade": {"code": code, "name": name, "direction": "sell", "price": round(px, 2),
                      "shares": sell_shares, "amount": round(amount, 2),
                      "commission": round(commission, 2), "stamp_tax": round(stamp_tax, 2),
                      "realized_pnl": round(realized_pnl, 2)}}


# ---------------------------------------------------------------------------
# 交易历史
# ---------------------------------------------------------------------------

def trade_history(code: str | None = None, limit: int = 50) -> list[dict]:
    """获取交易历史,支持按股票筛选。"""
    with get_db() as conn:
        if code:
            rows = conn.execute(
                "SELECT * FROM virtual_trades WHERE code=? ORDER BY created_at DESC LIMIT ?",
                (code, limit)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM virtual_trades ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
    return [dict(r) for r in rows]


def performance_stats() -> dict:
    """计算绩效统计:累计收益率、胜率、最大回撤等。"""
    pos = get_positions()
    trades = trade_history(limit=1000)
    sell_trades = [t for t in trades if t["direction"] == "sell"]

    total_realized = sum(
        (t["price"] - _get_avg_cost_at_trade(t)) * t["shares"]
        for t in sell_trades
    )

    win_count = sum(1 for t in sell_trades
                    if t["price"] > _get_avg_cost_at_trade(t))
    total_sells = len(sell_trades)

    return {
        "total_assets": pos["summary"]["total_assets"],
        "total_pnl": pos["summary"]["total_pnl"],
        "total_pnl_pct": pos["summary"]["total_pnl_pct"],
        "initial_capital": pos["summary"]["initial_capital"],
        "cash": pos["summary"]["cash"],
        "position_count": pos["summary"]["position_count"],
        "total_trades": len(trades),
        "win_rate": round(win_count / total_sells * 100, 1) if total_sells > 0 else None,
        "realized_pnl": round(total_realized, 2),
    }


def _get_avg_cost_at_trade(trade: dict) -> float:
    """推算交易时的持仓成本(近似)。"""
    with get_db() as conn:
        prev_buys = conn.execute(
            "SELECT price, shares FROM virtual_trades WHERE code=? AND direction='buy' "
            "AND created_at <= ? ORDER BY created_at ASC",
            (trade["code"], trade["created_at"])).fetchall()
    if not prev_buys:
        return trade["price"]
    total_cost = sum(b["price"] * b["shares"] for b in prev_buys)
    total_shares = sum(b["shares"] for b in prev_buys)
    return total_cost / total_shares if total_shares > 0 else trade["price"]
