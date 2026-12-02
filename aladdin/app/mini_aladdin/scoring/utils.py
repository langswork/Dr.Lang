"""打分通用工具:百分位、缺失值处理、技术指标(pandas 自实现,不依赖 TA-Lib)。"""

from __future__ import annotations

import numpy as np
import pandas as pd


def pool_percentile(values: dict[str, float | None], higher_better: bool = True) -> dict[str, float | None]:
    """把股票池内各股的指标值转成 0-100 百分位分。

    缺失值返回 None(调用方按"可比中位数的80%折算分"处理并标注)。
    池内仅 1 只有效值时给 50 分(无可比性)。
    """
    valid = {k: v for k, v in values.items() if v is not None and not (isinstance(v, float) and np.isnan(v))}
    out: dict[str, float | None] = {k: None for k in values}
    n = len(valid)
    if n == 0:
        return out
    if n == 1:
        out[next(iter(valid))] = 50.0
        return out
    s = pd.Series(valid)
    ranks = s.rank(pct=True, ascending=higher_better)
    for k, r in ranks.items():
        out[k] = round(float((r - 1 / (2 * n)) * 100), 2)
    return out


def fill_missing_score(scores: dict[str, float | None]) -> tuple[dict[str, float], list[str]]:
    """缺失分按有效分中位数的 80% 填充,返回(填充后分数, 被填充的股票列表)。"""
    valid = [v for v in scores.values() if v is not None]
    median = float(np.median(valid)) if valid else 50.0
    fallback = round(median * 0.8, 2)
    filled = {}
    missing = []
    for k, v in scores.items():
        if v is None:
            filled[k] = fallback
            missing.append(k)
        else:
            filled[k] = v
    return filled, missing


def clamp(x: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, x))


# ---------- 技术指标 ----------

def ma(close: pd.Series, n: int) -> pd.Series:
    return close.rolling(n).mean()


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9):
    ema_fast = close.ewm(span=fast, adjust=False).mean()
    ema_slow = close.ewm(span=slow, adjust=False).mean()
    dif = ema_fast - ema_slow
    dea = dif.ewm(span=signal, adjust=False).mean()
    hist = (dif - dea) * 2
    return dif, dea, hist


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    """df 需含 high/low/close 列。"""
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()],
        axis=1,
    ).max(axis=1)
    return tr.rolling(n).mean()


def annualized_volatility(close: pd.Series, window: int = 60) -> float | None:
    ret = close.pct_change().dropna().tail(window)
    if len(ret) < window // 2:
        return None
    return float(ret.std() * np.sqrt(250) * 100)


def max_drawdown(close: pd.Series, window: int = 250) -> float | None:
    c = close.tail(window)
    if len(c) < 30:
        return None
    peak = c.cummax()
    dd = (c / peak - 1).min()
    return float(abs(dd) * 100)
