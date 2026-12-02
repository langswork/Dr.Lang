"""合规检查(需求文档第 9 节):生成交易建议前运行检查清单。

六项检查,分两级:
- block(拦截):停牌/退市整理/风险警示、用户黑名单、价格区间超出涨跌停、
  建议金额不足最小申报单位(100股)
- warn(提示,不拦截):定期报告披露窗口波动风险、科创/创业板权限与价格笼子、
  未满约定持有期的短线反向操作

任一 block 项不通过 -> passed=False,建议单以 blocked 状态入库并说明原因。
所有输出固定附免责声明。
"""

from __future__ import annotations

import datetime as dt
import re

from .. import DISCLAIMER

# 定期报告披露截止日(月, 日):年报+一季报 4-30,半年报 8-31,三季报 10-31
DISCLOSURE_DEADLINES = ((4, 30), (8, 31), (10, 31))
MIN_LOT = 100                 # 最小申报单位(股)
PRICE_CAGE_PCT = 0.02         # 主板连续竞价买入申报价格笼子:基准价 +2%


def _is_st_name(name: str) -> bool:
    """风险警示名称匹配:锚定名称开头,覆盖 ST/*ST/S*ST/SST。

    不用 re.search 子串匹配——"贝斯特""ST华通(重组更名)"等正常名称
    含 ST 子串会被误判为风险警示,block 级拦截整只股票。
    """
    return bool(re.match(r"^(?:\*?S)?\*?ST", (name or "").strip()))


def _is_delist_name(name: str) -> bool:
    """退市整理/已退市名称:"退市XX" 或 "XX退"(名称尾缀)。"""
    n = (name or "").strip()
    return n.startswith("退市") or n.endswith("退")


def _limit_pct(code: str, name: str) -> float:
    if _is_st_name(name) or _is_delist_name(name):
        return 0.05
    return 0.20 if code.startswith(("688", "300")) else 0.10


def _check_trading_status(code: str, name: str, stock_status: str | None,
                          last_trade_date: str | None, market_date: str | None) -> dict:
    """停牌/退市整理期/风险警示。行情落后于全市场最新交易日 -> 疑似停牌。"""
    reasons = []
    if stock_status and stock_status not in ("active", "上市", "L"):
        reasons.append(f"状态异常({stock_status})")
    if _is_st_name(name):
        reasons.append("风险警示(ST)")
    if _is_delist_name(name):
        reasons.append("退市整理期")
    if last_trade_date and market_date and last_trade_date < market_date:
        reasons.append(f"疑似停牌(最新行情 {last_trade_date} < 市场 {market_date})")
    return {"item": "停牌/退市/风险警示", "level": "block",
            "passed": not reasons, "note": ";".join(reasons) or "正常交易"}


def _check_disclosure_window(today: dt.date, window_days: int) -> dict:
    """临近定期报告披露截止日的波动风险提示(提示级,不拦截)。"""
    for mon, day in DISCLOSURE_DEADLINES:
        deadline = dt.date(today.year, mon, day)
        delta = (deadline - today).days
        if 0 <= delta <= window_days:
            return {"item": "定期报告披露窗口", "level": "warn", "passed": True,
                    "note": f"距 {deadline.isoformat()} 披露截止仅 {delta} 天,业绩披露期波动风险高"}
    return {"item": "定期报告披露窗口", "level": "warn", "passed": True, "note": "不在披露窗口"}


def _check_blacklist(code: str, name: str, blacklist: list) -> dict:
    bl = {str(b) for b in (blacklist or [])}
    hit = code in bl or (name or "") in bl
    return {"item": "用户黑名单", "level": "block", "passed": not hit,
            "note": "命中黑名单(防范内幕交易嫌疑)" if hit else "未命中"}


def _check_exchange_rules(code: str, name: str, suggestion: dict,
                          target_capital: float) -> list[dict]:
    """价格笼子、最小申报单位、涨跌幅与板块权限。"""
    out = []
    close = suggestion.get("last_close") or 0
    lim = _limit_pct(code, name)
    lo, hi = suggestion.get("price_low"), suggestion.get("price_high")
    band_ok = (close > 0 and lo is not None and hi is not None
               and lo >= close * (1 - lim) - 1e-6 and hi <= close * (1 + lim) + 1e-6)
    out.append({"item": "价格区间与涨跌幅", "level": "block", "passed": band_ok,
                "note": (f"区间 [{lo}, {hi}] 在 ±{lim * 100:.0f}% 涨跌幅内" if band_ok
                         else f"建议价格区间 [{lo}, {hi}] 超出昨收 {close} 的 ±{lim * 100:.0f}% 涨跌幅")})

    amount = target_capital * (suggestion.get("position_pct") or 0)
    min_batch = amount * min(b / suggestion["position_pct"] for b in suggestion["batches"]) \
        if suggestion.get("batches") and suggestion.get("position_pct") else amount
    lot_ok = close > 0 and min_batch >= MIN_LOT * close
    out.append({"item": "最小申报单位", "level": "block", "passed": lot_ok,
                "note": (f"最小分批约 {min_batch:,.0f} 元 ≥ 100股({MIN_LOT * close:,.0f} 元)" if lot_ok
                         else f"最小分批 {min_batch:,.0f} 元不足 100 股({MIN_LOT * close:,.0f} 元),无法申报")})

    notes = []
    if code.startswith("688"):
        notes.append("科创板:需开通权限(50万资产+2年经验),涨跌幅20%")
    elif code.startswith("300"):
        notes.append("创业板:需开通权限(10万资产+2年经验),涨跌幅20%")
    else:
        cage = round(close * (1 + PRICE_CAGE_PCT), 2)
        notes.append(f"主板价格笼子:连续竞价买入申报不高于基准价+2%(约 {cage}),高于区间上限时需分笔跟价")
    out.append({"item": "板块权限/价格笼子", "level": "warn", "passed": True, "note": ";".join(notes)})
    return out


def _check_short_swing(direction: str, position: dict | None, last_fill: dict | None,
                       today: dt.date, min_holding_days: int) -> dict:
    """未满约定持有期的反向操作提示(提示级)。"""
    note = "无短线反向风险"
    if direction == "sell" and position and position.get("opened_at"):
        try:
            opened = dt.date.fromisoformat(str(position["opened_at"])[:10])
            held = (today - opened).days
            if held < min_holding_days:
                note = f"持有仅 {held} 天(<约定 {min_holding_days} 天),属短线反向操作"
        except ValueError:
            pass
    elif direction == "buy" and last_fill and last_fill.get("direction") == "sell":
        try:
            filled = dt.date.fromisoformat(str(last_fill["filled_at"])[:10])
            gap = (today - filled).days
            if gap < min_holding_days:
                note = f"距上次卖出仅 {gap} 天(<约定 {min_holding_days} 天),属短线反向操作"
        except ValueError:
            pass
    return {"item": "短线反向操作", "level": "warn", "passed": True, "note": note}


def run_checks(code: str, name: str, suggestion: dict, cfg: dict,
               stock_status: str | None = None,
               last_trade_date: str | None = None, market_date: str | None = None,
               position: dict | None = None, last_fill: dict | None = None,
               today: dt.date | None = None, market: str | None = None) -> dict:
    """执行全部检查。返回 {passed, blocked_reasons, warnings, checks, disclaimer}。

    market in ("us", "hk") 时跳过 A 股特有检查(停牌/ST、涨跌停、披露窗口、短线反向),
    保留黑名单(名称/代码级,与市场无关)。"""
    today = today or dt.date.today()
    ccfg = cfg.get("compliance", {})
    if market in ("us", "hk"):
        checks = [
            _check_blacklist(code, name, ccfg.get("blacklist", [])),
        ]
    else:
        checks = [
            _check_trading_status(code, name, stock_status, last_trade_date, market_date),
            _check_disclosure_window(today, ccfg.get("disclosure_window_days", 10)),
            _check_blacklist(code, name, ccfg.get("blacklist", [])),
            *_check_exchange_rules(code, name, suggestion,
                                   cfg["portfolio"]["target_capital"]),
            _check_short_swing(suggestion.get("direction", "buy"), position, last_fill,
                               today, ccfg.get("min_holding_days", 5)),
        ]
    blocked = [c["note"] for c in checks if c["level"] == "block" and not c["passed"]]
    warnings = [c["note"] for c in checks
                if c["level"] == "warn" and ("风险" in c["note"] or "短线" in c["note"])
                and c["note"] not in ("不在披露窗口", "无短线反向风险")]
    return {"passed": not blocked, "blocked_reasons": blocked, "warnings": warnings,
            "checks": checks, "disclaimer": DISCLAIMER}
