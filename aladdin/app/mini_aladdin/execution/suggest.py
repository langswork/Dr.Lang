"""建议单生成(需求文档第 11 节,建议单模式,不对接实盘)。

信号为"买入"时生成结构化买入提示:
- 建议价格区间:最新收盘 ± 0.5×ATR14(日内无 VWAP 数据,用 ATR 代理波动区间)
- 建议仓位:不超过 config 单票上限,且受流动性约束(单日建仓 ≤ 日均成交额2%)
- 分批计划:金字塔 40% / 30% / 30%
- 止损价:与持有期建议一致(现价-2×ATR 与固定止损比例取严)
所有建议须经人工确认,系统不下单。
"""

from __future__ import annotations

import datetime as dt

import pandas as pd

from ..scoring.utils import atr
from .virtual_portfolio import _fx

BATCH_PLAN = (0.4, 0.3, 0.3)
VALID_DAYS = 5  # 建议单有效期(自然日)


def build_suggestion(code: str, quotes: pd.DataFrame,
                     target_capital: float, max_position_pct: float,
                     stop_loss_pct: float = 0.12,
                     today: dt.date | None = None) -> dict | None:
    """quotes: 升序日线,需含 high/low/close/amount,至少15根。"""
    if len(quotes) < 15:
        return None
    close = float(quotes["close"].iloc[-1])
    a = atr(quotes, 14).iloc[-1]
    if pd.isna(a) or close <= 0:
        return None
    a = float(a)

    # 流动性约束:单日买入不超过20日均成交额的2%,分3批 -> 可容纳仓位
    position_pct = max_position_pct
    liq_note = None
    avg_amount = float(quotes["amount"].tail(20).mean()) if "amount" in quotes.columns else None
    if avg_amount and avg_amount > 0:
        max_daily_yuan = avg_amount * _fx(code) * 0.02
        cap_pct = max_daily_yuan * len(BATCH_PLAN) / target_capital
        if cap_pct < position_pct:
            position_pct = round(cap_pct, 4)
            liq_note = "受流动性约束,建议仓位由上限下调"

    stop = round(max(close - 2 * a, close * (1 - stop_loss_pct)), 2)
    today = today or dt.date.today()
    return {
        "direction": "buy",
        "price_low": round(close - 0.5 * a, 2),
        "price_high": round(close + 0.5 * a, 2),
        "last_close": round(close, 2),
        "position_pct": round(position_pct, 4),
        "batches": [round(position_pct * b, 4) for b in BATCH_PLAN],
        "stop_loss": stop,
        "valid_until": (today + dt.timedelta(days=VALID_DAYS)).isoformat(),
        "note": liq_note,
        "disclaimer": "建议单仅供研究参考,须人工确认,不构成投资建议",
    }
