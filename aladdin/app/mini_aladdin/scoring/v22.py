"""V2.4 评测引擎(《科技股AI评测系统_V2.2_程序执行与数据字典》+ V2.0 产品规范)。

三大模块:基本面 Fundamental / 估值预期 ValuationExpectation / 市场时机 MarketTiming。
三周期权重(V2.0 §9 / V2.2 §17):
  short = 35% F + 20% V + 45% T
  mid   = 55% F + 25% V + 20% T
  long  = 75% F + 20% V +  5% T
状态带: 80-100 买入 / 65-79 观察 / 55-64 等待 / 40-54 卖出 / 0-39 回避。
执行顺序:Raw Score → Confidence Gate → Hard Veto → Special Rules → Buy Gates → Final。

V2.3(2026-11 稳健化,主线=年化~10%:股息 3-5% + 温和增长 + 低回撤 + 不追高):
- 基本面模块 blend 改为 0.3×池内分位 + 0.5×绝对值 + 0.2×趋势(绝对质量优先,缺项重归一);
- metrics 新增 dividend_yield(%):a_share 业绩现金流桶 / us 盈利质量桶纳入股息维度;
- sector="utility"(仅 a_share 生效,美股不分 utility):growth/roe/debt 换公用事业专用锚点,
  industry_position 桶权重并入 performance_cashflow({perf:.85, growth:.15});
- _RET_12M 换凸形曲线:温和上涨 10-20% 最优,大涨回落,不追高。

V2.3.1(2026-11 港股接入):market="hk" 与 "us" 完全同口径(港股数据走 yfinance,
指标集与美股一致:us 桶结构/us 桶权重、忽略 sector、无 rd_intensity 产业地位桶)。

V2.4(2026-11 严谨性修复,基于四份审查报告;主线不变=年化~10%稳健投资):
- 状态带下移:buy 85→80、observe 70→65(修复"0 买入不可达");
- _GROWTH 改钟形(峰值 10-12%,高增封顶 60 防过度奖励激进成长)、_GROWTH_UTIL 峰值 6-8%;
- 新增 resources sector(煤炭/石油油气):_GROWTH_RES(高增封顶 60)、roe/debt 复用通用锚点、
  桶权 {performance_cashflow:.90, growth_orders:.10};
- fundamental_module blend 0.3/0.5/0.2 → 0.15/0.65/0.20(绝对值质量主导);
- _trend_delta 方向感知:debt_ratio 等"越低越好"指标差值取反;
- DEEP_DRAWDOWN/HIGH_VOLATILITY 稳定否决增加"质量在售豁免":F≥78 且 V≥62 且
  completeness≥85 → 不按否决封顶,降级为观察并标注。

V2.5(2026-12 目标对齐:年化 ~10% 不是成长动量榜):
- 估值模块纳入股息率锚点(权重 0.25,与 PE 分位并列)。A 股此前 100% 相对 PE,
  高股息资产处在自身历史高 PE 分位时被当成"贵"(神华 dy 5.94% 但 V=32.9)。
  股息本身就是估值锚:5-6% 现金回报不因 PE 处在历史高位而失效。
- 新增 implied_return = 股息率 + 截断后的利润增速(上限 12%,不奖励不可持续高增)。
  与 10% 目标的差距映射为长期综合分 ±6 调节项。这是 Gordon 恒等式里程序能算的两腿
  (重估腿留在估值模块,不重复加)。调节后仍走完整门控,不放宽买入线。

关键设计(程序负责"算得准",LLM 不参与打分):
- 基本面模块按 V2.0 §3/4/19 分市场用不同桶结构(美股:盈利质量/增长质量/AI竞争力/财务风险;
  A股:业绩现金流/增长订单/产业地位);估值合理性与治理风险拆到 V 模块与否决层。
- 预期修正(V2.0 §11):券商研报 EPS 预测 30/60/90 天变化 + 评级变化,进增长类桶;
  无覆盖时 N/A 重归一 + 降置信度。
- 硬否决(V2.0 §8):红=回避;橙=上限等待;黄=短/中期降一级(不动长期质量)。
  橙/黄目前用代理指标(债务率/近一年涨幅),数据源补齐后替换。
- 买入附加条件(V2.0 §10):核心基本面≥70 且数据覆盖率≥80%。
"""

from __future__ import annotations

MODEL_VERSION = "2.6.0"

HORIZON_WEIGHTS = {
    "short": {"F": 0.35, "V": 0.20, "T": 0.45},
    "mid":   {"F": 0.55, "V": 0.25, "T": 0.20},
    "long":  {"F": 0.75, "V": 0.20, "T": 0.05},
}
HORIZONS = ("short", "mid", "long")

STATUS_ORDER = {"回避": 0, "卖出": 1, "等待": 2, "观察": 3, "买入": 4}
VETO_ORDER = {"YELLOW": 1, "ORANGE": 2, "RED": 3}

# ---- 分市场基本面桶结构(V2.0 §3/4/19 五维模型;估值→V 模块,治理风险→否决层)----
# bucket -> {metric: weight};revision 是 0-100 的注入分,不走锚点表。
FUND_BUCKETS = {
    "us": {
        "profit_quality": {"gross_margin": 0.30, "roe": 0.30, "ocf_to_profit": 0.30,
                           "dividend_yield": 0.10},
        "growth_quality": {"revenue_yoy": 0.40, "profit_yoy": 0.40, "revision": 0.20},
        "ai_competitiveness": {"rd_intensity": 1.0},   # 代理:AI 商业化证据待接入
        "financial_risk": {"debt_ratio": 1.0},
    },
    "a_share": {
        "performance_cashflow": {"roe": 0.20, "gross_margin": 0.20, "ocf_to_profit": 0.40,
                                 "dividend_yield": 0.20},
        "growth_orders": {"revenue_yoy": 0.40, "profit_yoy": 0.40, "revision": 0.20},
        "industry_position": {"rd_intensity": 1.0},     # 代理:产业地位(市占率待接入)
    },
}
BUCKET_WEIGHTS = {
    "us": {"profit_quality": 0.25, "growth_quality": 0.25,
           "ai_competitiveness": 0.20, "financial_risk": 0.10},
    "a_share": {"performance_cashflow": 0.25, "growth_orders": 0.25,
                "industry_position": 0.20},
}
# V2.3:a_share 公用事业 rd_intensity 无意义,industry_position 桶权重并入 performance_cashflow
UTILITY_BUCKET_WEIGHTS = {"performance_cashflow": 0.85, "growth_orders": 0.15}
# V2.4:资源股(煤炭/石油油气)更依赖现金流质量,成长权重进一步压低
RESOURCE_BUCKET_WEIGHTS = {"performance_cashflow": 0.90, "growth_orders": 0.10}
# V2.3.1:港股数据走 yfinance,与美股同口径,评分上完全等同
US_LIKE_MARKETS = ("us", "hk")


def status_band(raw: float) -> str:
    """状态带(V2.0 §10 / V2.2 §17;V2.4 下移:买入 80、观察 65)。"""
    if raw >= 80:
        return "买入"
    if raw >= 65:
        return "观察"
    if raw >= 55:
        return "等待"
    if raw >= 40:
        return "卖出"
    return "回避"


# ---- 锚点表:绝对值打分(V2.2 §12 scoring.absolute_weight) ----
_GROWTH = [(25, 60), (20, 70), (15, 80), (12, 88), (10, 92), (8, 90), (6, 82),
           (3, 70), (0, 55), (-5, 45), (-10, 38), (-1e9, 25)]  # V2.4:钟形,峰值10-12%,高增封顶60
_GROWTH_UTIL = [(15, 85), (12, 88), (10, 90), (8, 90), (6, 82), (4, 72), (2, 62),
                (0, 52), (-5, 38), (-1e9, 22)]  # V2.4:公用事业峰值6-8%
_GROWTH_RES = [(15, 60), (10, 70), (8, 74), (6, 70), (4, 62), (0, 52), (-5, 42),
               (-10, 32), (-1e9, 22)]  # V2.4:资源股(煤炭/石油油气)高增封顶60,周期属性不强求成长
_MARGIN = [(50, 92), (35, 78), (25, 64), (15, 50), (-1e9, 32)]
_ROE = [(25, 92), (15, 75), (10, 60), (5, 48), (0, 38), (-1e9, 20)]
_ROE_UTIL = [(25, 95), (20, 90), (15, 85), (12, 80), (10, 72), (8, 62), (5, 50),
             (0, 38), (-1e9, 20)]  # V2.3:重资产公用事业 ROE 中枢下移
_OCF = [(1.2, 90), (0.9, 78), (0.6, 64), (0.3, 50), (0, 38), (-1e9, 25)]
_DEBT = [(1e9, 20), (70, 30), (55, 45), (40, 62), (25, 80), (-1e9, 92)]  # 越低越好
_DEBT_UTIL = [(1e9, 35), (80, 52), (70, 60), (60, 68), (50, 78), (40, 85), (25, 92),
              (-1e9, 95)]  # V2.3:公用事业高负债是商业模式常态;V2.4:70/80档收紧(55→60/45→52)
_RD = [(15, 90), (8, 72), (4, 58), (1, 42), (-1e9, 30)]
_FCF_YIELD = [(6, 90), (4, 75), (2, 58), (0, 42), (-1e9, 25)]  # 百分数
_DIV_YIELD = [(12, 45), (10, 55), (8, 70), (6, 90), (5, 92), (4, 88), (3, 82),
              (2, 68), (1, 50), (0, 32), (-1e9, 25)]  # V2.3:3-6% 最优;>8% 股息陷阱回落
_RET_12M = [(60, 55), (40, 65), (30, 78), (20, 85), (10, 88), (5, 85), (0, 75),
            (-10, 60), (-20, 45), (-1e9, 35)]  # V2.3:凸形,温和上涨 10-20% 最优,不追高

FUND_ANCHORS = {
    "revenue_yoy": _GROWTH, "profit_yoy": _GROWTH, "gross_margin": _MARGIN,
    "roe": _ROE, "ocf_to_profit": _OCF, "debt_ratio": _DEBT, "rd_intensity": _RD,
    "dividend_yield": _DIV_YIELD,
}
# V2.3:sector="utility"(仅 a_share)替换 growth/roe/debt 三个锚点,其余沿用 FUND_ANCHORS
UTILITY_ANCHORS = {
    "revenue_yoy": _GROWTH_UTIL, "profit_yoy": _GROWTH_UTIL,
    "roe": _ROE_UTIL, "debt_ratio": _DEBT_UTIL,
}
# V2.4:sector="resources"(仅 a_share,煤炭/石油油气)只换 growth 锚点,roe/debt 复用通用锚点
RESOURCE_ANCHORS = {
    "revenue_yoy": _GROWTH_RES, "profit_yoy": _GROWTH_RES,
}


def _anchor(v: float | None, table: list[tuple[float, float]]) -> float | None:
    if v is None:
        return None
    for t, s in table:
        if v >= t:
            return s
    return table[-1][1]


def _metric_anchor(metric: str, value: float | None,
                   sector: str = "general") -> float | None:
    if metric == "revision":  # 已是 0-100 分,直接注入
        return value
    table = None
    if sector == "utility":
        table = UTILITY_ANCHORS.get(metric)
    elif sector == "resources":
        table = RESOURCE_ANCHORS.get(metric)
    if table is None:
        table = FUND_ANCHORS.get(metric)
    return _anchor(value, table)


def _bucket_avg(bucket: dict[str, float], metrics: dict[str, float | None],
                use_anchor: bool = True, sector: str = "general") -> float | None:
    num = den = 0.0
    for m, w in bucket.items():
        v = _metric_anchor(m, metrics.get(m), sector) if use_anchor else metrics.get(m)
        if v is None:
            continue
        num += v * w
        den += w
    return round(num / den, 1) if den > 0 else None


def _bucket_weighted(buckets: dict, metrics, weights: dict,
                     use_anchor: bool = True, sector: str = "general") -> float | None:
    num = den = 0.0
    for bname, bucket in buckets.items():
        w = weights.get(bname)
        if not w:  # 未列入权重(如 utility 下 industry_position 并入 performance_cashflow)
            continue
        s = _bucket_avg(bucket, metrics, use_anchor, sector)
        if s is None:
            continue
        num += s * w
        den += w
    return round(num / den, 1) if den > 0 else None


def _effective_weights(market: str, sector: str) -> dict[str, float]:
    """分市场 × sector 的桶权重;美股/港股不分 utility/resources,忽略 sector。"""
    if market in US_LIKE_MARKETS:
        return BUCKET_WEIGHTS["us"]
    if sector == "utility":
        return UTILITY_BUCKET_WEIGHTS
    if sector == "resources":
        return RESOURCE_BUCKET_WEIGHTS
    return BUCKET_WEIGHTS["a_share"]


def _market_buckets(market: str) -> dict:
    """市场桶结构:us/hk 同口径(盈利质量/增长质量/AI竞争力/财务风险),默认 a_share。"""
    key = "us" if market in US_LIKE_MARKETS else market
    return FUND_BUCKETS.get(key, FUND_BUCKETS["a_share"])


def fundamental_absolute(metrics: dict[str, float | None], market: str,
                         sector: str = "general") -> float | None:
    """基本面绝对值分:市场桶结构 × 锚点表(V2.0 §3/4 五维口径)。

    V2.3:sector="utility"(仅 a_share 生效,美股/港股不分 utility)用公用事业专用锚点
    (_GROWTH_UTIL/_ROE_UTIL/_DEBT_UTIL),industry_position 桶权重并入
    performance_cashflow({perf:.85, growth:.15})。
    """
    sector = "general" if market in US_LIKE_MARKETS else sector
    buckets = _market_buckets(market)
    weights = _effective_weights(market, sector)
    return _bucket_weighted(buckets, metrics, weights, use_anchor=True, sector=sector)


_LOWER_IS_BETTER_METRICS = {"debt_ratio"}  # V2.4:趋势方向感知——越低越好指标差值取反


def _trend_delta(metric: str, a: float | None, b: float | None) -> float | None:
    """指标环比趋势(百分点差);debt_ratio 等"越低越好"指标差值取反(V2.4)。"""
    if a is None or b is None:
        return None
    d = a - b
    if metric in _LOWER_IS_BETTER_METRICS:
        d = -d
    return 85 if d >= 5 else 65 if d >= 0 else 45 if d >= -5 else 25


def fundamental_trend(prev: dict[str, float | None], cur: dict[str, float | None],
                      market: str, sector: str = "general") -> float | None:
    """指标环比趋势(百分点差),同样按市场桶结构聚合;可比指标 <3 个返回 None。"""
    sector = "general" if market in US_LIKE_MARKETS else sector
    buckets = _market_buckets(market)
    weights = _effective_weights(market, sector)
    n = 0
    num = den = 0.0
    for bname, bucket in buckets.items():
        w = weights.get(bname)
        if not w:
            continue
        bnum = bden = 0.0
        for m, wm in bucket.items():
            t = _trend_delta(m, cur.get(m), prev.get(m))
            if t is None:
                continue
            bnum += t * wm
            bden += wm
            n += 1
        if bden:
            num += (bnum / bden) * w
            den += w
    return round(num / den, 1) if den > 0 and n >= 3 else None


def fundamental_module(pool_pct: float, metrics: dict, prev_metrics: dict | None,
                       market: str, sector: str = "general") -> tuple[float | None, dict]:
    """基本面模块 = 0.15×池内百分位 + 0.65×绝对值 + 0.20×趋势(缺失重归一,V2.4)。"""
    abs_score = fundamental_absolute(metrics, market, sector)
    trend = fundamental_trend(prev_metrics, metrics, market, sector) if prev_metrics else None
    parts = {"pct": (pool_pct, 0.15), "abs": (abs_score, 0.65), "trend": (trend, 0.20)}
    num = sum(v * w for v, w in parts.values() if v is not None)
    den = sum(w for v, w in parts.values() if v is not None)
    score = round(num / den, 1) if den > 0 else None
    return score, {"pool_pct": pool_pct, "absolute": abs_score, "trend": trend}


def valuation_module(peer_pct: float | None, hist_pct: float | None,
                     fcf_yield_pct: float | None,
                     allowed: list[str] | None = None,
                     dividend_yield: float | None = None,
                     pb: float | None = None,
                     pb_hist_pct: float | None = None,
                     sector: str = "general") -> tuple[float | None, dict]:
    """估值预期模块:同行 PE 反向分位(0.40) + 自身历史分位(0.20)
    + FCF 收益率锚点(0.15) + 股息率锚点(0.25)。

    V2.5:股息率是绝对估值锚,与 PE 分位并列。高股息资产即使处在自身历史高 PE
    分位,现金回报仍然成立——不能只问"比自己过去贵不贵"。缺失按重归一。
    V2.6:utility(水电/核电/电网)的历史分位改用市净率。受管制资产的 PE 长期
    处在自身历史高位是电价机制,不是"贵了该卖"。有 PB 历史就替换 hist。
    allowed: V2.0 §5 行业适配器允许的估值指标子集;None = 全部允许。
    "div" 默认始终允许(稳健目标的估值锚,不随行业适配器关掉)。
    """
    allowed = set(allowed) if allowed else {"peer", "hist", "fcf", "div"}
    allowed.add("div")
    hist_basis = "pe"
    if sector == "utility" and pb_hist_pct is not None and "hist" in allowed:
        hist_pct = pb_hist_pct
        hist_basis = "pb"
    abs_fcf = (_anchor(fcf_yield_pct, _FCF_YIELD)
               if fcf_yield_pct is not None and "fcf" in allowed else None)
    abs_div = (_anchor(dividend_yield, _DIV_YIELD)
               if dividend_yield is not None and "div" in allowed else None)
    parts = {"peer": (peer_pct if "peer" in allowed else None, 0.40),
             "hist": (hist_pct if "hist" in allowed else None, 0.20),
             "fcf": (abs_fcf, 0.15),
             "div": (abs_div, 0.25)}
    num = sum(v * w for v, w in parts.values() if v is not None)
    den = sum(w for v, w in parts.values() if v is not None)
    score = round(num / den, 1) if den > 0 else None
    return score, {"peer_pct": peer_pct, "hist_pct": hist_pct, "hist_basis": hist_basis,
                   "pb": pb, "fcf_yield_abs": abs_fcf,
                   "dividend_yield": dividend_yield, "dividend_abs": abs_div,
                   "allowed": sorted(allowed)}


# 隐含回报的增长腿。先取利润/营收增速的较低者,再做可持续折减:
# 8% 以内全额计入(这是"每年 10%"能指望的增长),超出部分只计一半,12% 封顶。
# 周期年 +16% 因此只贡献 10%,不会和 6% 股息合成 18% 去买买入。
_IMPLIED_G_FULL = 8.0
_IMPLIED_G_CAP = 12.0
_IMPLIED_TARGET = 10.0
_IMPLIED_ADJ_CAP = 6.0


def _sustainable_growth(raw: float) -> float:
    """8% 以内全额,超出部分减半,封顶 12%,下限 -10%。"""
    if raw <= _IMPLIED_G_FULL:
        g = raw
    else:
        g = _IMPLIED_G_FULL + (raw - _IMPLIED_G_FULL) * 0.5
    return max(-10.0, min(_IMPLIED_G_CAP, g))


def implied_return(dividend_yield: float | None,
                   profit_yoy: float | None,
                   revenue_yoy: float | None = None) -> dict:
    """Gordon 两腿:股息率 + 可持续增长,对标 10% 年化目标。

    增长腿取利润增速与营收增速的较低者,再做可持续折减(8% 内全额,
    超出减半,12% 封顶)。周期年的双位数脉冲不能和股息合成 18%。
    缺股息率时不合成。调节项 = clamp((r - 10) / 10, -1, 1) × 6。
    调节后的分数仍走完整门控与否决,这不是买入许可证。
    """
    if dividend_yield is None:
        return {"rate": None, "growth_used": None, "gap": None, "adjustment": 0.0,
                "note": "无股息率,不合成隐含回报"}
    legs = [x for x in (profit_yoy, revenue_yoy) if x is not None]
    if not legs:
        raw_g, g_note = 0.0, "增速缺失,增长腿按 0"
    else:
        raw_g = min(legs)
        g_note = (f"取较低增速 {raw_g:+.1f}%"
                  f"(利润 {profit_yoy if profit_yoy is not None else '—'},"
                  f"营收 {revenue_yoy if revenue_yoy is not None else '—'})")
    g = _sustainable_growth(raw_g)
    if abs(g - raw_g) > 0.05:
        g_note += f",可持续折减至 {g:+.1f}%"
    rate = round(dividend_yield + g, 2)
    gap = round(rate - _IMPLIED_TARGET, 2)
    adj = max(-_IMPLIED_ADJ_CAP, min(_IMPLIED_ADJ_CAP, gap / 10.0 * _IMPLIED_ADJ_CAP))
    return {"rate": rate, "dividend_yield": round(dividend_yield, 2),
            "growth_used": round(g, 2), "profit_yoy": profit_yoy,
            "revenue_yoy": revenue_yoy, "gap": gap,
            "adjustment": round(adj, 2),
            "target": _IMPLIED_TARGET,
            "note": f"隐含回报 {rate:.1f}% = 股息 {dividend_yield:.2f}% + {g_note};"
                    f"距 {_IMPLIED_TARGET:.0f}% 目标 {gap:+.1f}pp,调节 {adj:+.1f}"}


def timing_module(tech_score: float | None, vol_pct: float | None,
                  ret_12m: float | None) -> tuple[float | None, dict]:
    """市场时机模块:技术形态 0.55 + 波动率反向分位 0.25 + 近一年收益锚点 0.20。"""
    ret_score = _anchor(ret_12m, _RET_12M) if ret_12m is not None else None
    parts = {"tech": (tech_score, 0.55), "vol": (vol_pct, 0.25), "ret": (ret_score, 0.20)}
    num = sum(v * w for v, w in parts.values() if v is not None)
    den = sum(w for v, w in parts.values() if v is not None)
    score = round(num / den, 1) if den > 0 else None
    return score, {"technical": tech_score, "vol_pct": vol_pct, "ret_12m_abs": ret_score}


def revision_score(reports: list[dict], today: str) -> dict:
    """V2.0 §11 预期修正引擎:券商研报 EPS 预测 30/60/90 天变化 + 评级变化。

    reports: [{pub_date, rating, eps_next}] 升序。评分 50 为中性,
    EPS 上修 1% ≈ +2 分(封顶 ±40),评级每升降一级 ±8 分(封顶 ±10)。
    90 天内 <2 份带 EPS 的研报 -> score=None(重归一+降置信度)。
    """
    def _rank(rating: str) -> int:
        return {"买入": 5, "增持": 4, "中性": 3, "减持": 2, "卖出": 1}.get(rating, 3)

    with_eps = [r for r in reports if r.get("eps_next") not in (None, 0)]
    if len(with_eps) < 2:
        return {"score": None, "eps_90d": None, "eps_60d": None, "eps_30d": None,
                "rating_delta": None, "analysts": 0, "note": "90天内带EPS预测的研报不足2份"}
    latest = with_eps[-1]
    def _rev(days: int):
        cutoff = latest["pub_date"][:10]
        older = [r for r in with_eps if _days_between(r["pub_date"][:10], cutoff) >= days]
        if not older:
            return None
        old = max(older, key=lambda r: r["pub_date"])
        return round((latest["eps_next"] - old["eps_next"]) / abs(old["eps_next"]) * 100, 1)

    eps30, eps60, eps90 = _rev(30), _rev(60), _rev(90)
    rating_delta = None
    if len(with_eps) >= 2:
        rating_delta = _rank(latest["rating"]) - _rank(with_eps[-2]["rating"])
    score = 50.0
    if eps90 is not None:
        score += max(-40.0, min(40.0, eps90 * 2))
    if rating_delta is not None:
        score += max(-10.0, min(10.0, rating_delta * 8))
    return {"score": round(max(0.0, min(100.0, score)), 1),
            "eps_90d": eps90, "eps_60d": eps60, "eps_30d": eps30,
            "rating_delta": rating_delta,
            "analysts": len({r.get("org") for r in with_eps}),
            "note": None}


def _days_between(d1: str, d2: str) -> int:
    import datetime as _dt
    try:
        return (_dt.date.fromisoformat(d2) - _dt.date.fromisoformat(d1)).days
    except ValueError:
        return 0


def confidence(completeness: float, freshness: float, source_quality: float,
               cross_validation: float) -> int:
    """V2.0 §13 / V2.2 §15:0.35×完整度 + 0.20×新鲜度 + 0.25×来源质量 + 0.20×交叉验证。"""
    return round(0.35 * completeness + 0.20 * freshness
                 + 0.25 * source_quality + 0.20 * cross_validation)


def _cap(status: str, cap: str) -> str:
    return status if STATUS_ORDER[status] <= STATUS_ORDER[cap] else cap


def evaluate_horizon(raw_score: float, confidence_score: int, completeness: float,
                     veto_level: str | None, fundamental: float | None,
                     valuation: float | None, horizon: str,
                     confidence_gates: dict, buy_gates: dict | None,
                     vetoes: list[dict] | None = None) -> dict:
    """单周期:Raw → Confidence Gate → Hard Veto → Special Rules → Buy Gates → Final。"""
    raw_status = status_band(raw_score)
    final = raw_status
    notes: list[str] = []

    # Confidence Gate(V2.0 §7/§13):覆盖不足禁止强方向状态(双向封顶/托底)
    if completeness < confidence_gates.get("core_coverage_floor", 70):
        if STATUS_ORDER[final] < STATUS_ORDER["等待"]:
            final = "等待"
        else:
            final = _cap(final, "观察")
        notes.append(f"核心覆盖 {completeness:.0f}% < 70%,禁止强方向状态")
    elif confidence_score < confidence_gates.get("facts_only", 50):
        final = "等待"
        notes.append(f"置信度 {confidence_score} < 50,仅陈述事实")
    elif confidence_score < confidence_gates.get("observe_cap", 70):
        final = _cap(final, "观察")
        notes.append(f"置信度 {confidence_score} < 70,状态上限观察")

    # V2.4 "质量在售"豁免预判:稳定否决事件(高波动/深回撤)在基本面≥78、估值≥62、
    # 覆盖率≥85 时不再参与橙色封顶,最终在稳定规则处降级为观察并标注豁免。
    stab_exempt = False
    if horizon == "long" and vetoes:
        for v in vetoes:
            if v.get("event_code") in ("HIGH_VOLATILITY", "DEEP_DRAWDOWN"):
                if (fundamental is not None and fundamental >= 78
                        and valuation is not None and valuation >= 62
                        and completeness >= 85):
                    stab_exempt = True
                break
    level = veto_level
    if stab_exempt:
        remaining = [v for v in (vetoes or [])
                     if v.get("event_code") not in ("HIGH_VOLATILITY", "DEEP_DRAWDOWN")]
        level = (max(remaining, key=lambda v: VETO_ORDER.get(v.get("severity"), 0))
                 .get("severity") if remaining else None)

    # Hard Veto(V2.0 §8):红无条件覆盖;橙最高等待;黄降一级
    if level == "RED":
        final = "回避"
        notes.append("红色否决:无条件回避")
    elif level == "ORANGE":
        final = _cap(final, "等待")
        notes.append("橙色否决:状态上限等待,进入人工复核")
    elif level == "YELLOW":
        # 2026-11-19 起黄色警报对长期同样降一级(拥挤度不追高):此前只对短/中期生效,
        # 长期只记录不降级 —— 年涨≥80% 的过热股长期状态照旧高挂。
        final = list(STATUS_ORDER)[max(STATUS_ORDER[final] - 1, 0)]
        notes.append("黄色警报:状态降一级(含长期)")

    # Special Rules(V2.2 §18 / V2.0 §2)
    if horizon == "long" and fundamental is not None and valuation is not None:
        if fundamental >= 85 and valuation < 35:
            final = _cap(final, "观察")
            notes.append("基本面≥85 且估值<35:长期最高观察(质量分保留)")
        if fundamental < 55:
            final = _cap(final, "观察")
            notes.append("基本面<55:长期不得输出买入")

    # 稳定投资特殊规则(2026-11-19 用户要求:长周期稳定 ~10% 年化,不追高波动)。
    # 高波动/深回撤 -> 长期封顶观察;V2.4 起"质量在售"(F≥78/V≥62/覆盖≥85)不封顶,
    # 仅降级为观察并标注豁免。
    if horizon == "long" and vetoes:
        for v in vetoes:
            if v.get("event_code") in ("HIGH_VOLATILITY", "DEEP_DRAWDOWN"):
                if stab_exempt:
                    final = _cap(final, "观察")
                    notes.append(f"质量在售豁免:稳定否决({v.get('event_code')})不封顶,"
                                 f"降级为观察({str(v.get('claim', ''))[:40]})")
                else:
                    final = _cap(final, "观察")
                    notes.append(f"稳定否决({v.get('event_code')}):{str(v.get('claim', ''))[:60]}")
                break

    # Buy Gates(V2.0 §10):买入附加条件——核心基本面≥70 且数据覆盖率≥80%
    if final == "买入" and buy_gates:
        if fundamental is None or fundamental < buy_gates.get("fundamental_floor", 70):
            final = "观察"
            notes.append(f"基本面 {fundamental and round(fundamental):.0f} < "
                         f"{buy_gates.get('fundamental_floor', 70)},不符合买入条件")
        elif completeness < buy_gates.get("coverage_floor", 80):
            final = "观察"
            notes.append(f"数据覆盖率 {completeness:.0f}% < "
                         f"{buy_gates.get('coverage_floor', 80)}%,不符合买入条件")

    return {"raw_score": round(raw_score, 1), "raw_status": raw_status,
            "final_status": final, "notes": notes}


def evaluate_long(fundamental: float | None, valuation: float | None, timing: float | None,
                  confidence_score: int, completeness: float,
                  vetoes: list[dict] | None, confidence_gates: dict,
                  buy_gates: dict | None = None,
                  implied: dict | None = None) -> dict:
    """仅长期视角(2026-09-20 用户决定:不盯盘,只做 1 年以上的长期评价)。

    长期权重 75% F + 20% V + 5% T。V2.5:合成后加隐含回报调节项(±6),
    让"股息 + 截断增长"接近 10% 的标的上移、远离目标的下移。调节发生在门控之前,
    否决、买入门槛、稳定规则全部照旧——调节不是豁免。
    """
    result = evaluate(fundamental, valuation, timing, confidence_score, completeness,
                      vetoes, confidence_gates, buy_gates)
    long = result["horizons"]["long"]
    adj = float((implied or {}).get("adjustment") or 0.0)
    if long.get("raw_score") is not None and adj:
        adjusted = max(0.0, min(100.0, long["raw_score"] + adj))
        # 调节后重走门控:用调节后的原始分替换,notes 追加对齐说明
        rerun = evaluate_horizon(
            adjusted, confidence_score, completeness,
            _veto_level(vetoes), fundamental, valuation, "long",
            confidence_gates, buy_gates, vetoes)
        note = (implied or {}).get("note")
        if note:
            rerun["notes"] = list(rerun["notes"]) + [f"目标对齐:{note}"]
        rerun["unadjusted_raw"] = long["raw_score"]
        result["horizons"]["long"] = rerun
    elif (implied or {}).get("note"):
        long["notes"] = list(long.get("notes") or []) + [f"目标对齐:{(implied or {})['note']}"]
    result["horizons"] = {"long": result["horizons"]["long"]}
    result["implied_return"] = implied
    return result


def _veto_level(vetoes: list[dict] | None) -> str | None:
    if not vetoes:
        return None
    return max(vetoes, key=lambda v: VETO_ORDER.get(v.get("severity"), 0)).get("severity")


def evaluate(fundamental: float | None, valuation: float | None, timing: float | None,
             confidence_score: int, completeness: float,
             vetoes: list[dict] | None, confidence_gates: dict,
             buy_gates: dict | None = None) -> dict:
    """三周期完整执行。vetoes: [{severity: RED|ORANGE|YELLOW, event_code, source}]。"""
    veto_level = None
    if vetoes:
        veto_level = max(vetoes, key=lambda v: VETO_ORDER.get(v.get("severity"), 0)
                         ).get("severity")
    horizons = {}
    for h in HORIZONS:
        w = HORIZON_WEIGHTS[h]
        parts = {"F": (fundamental, w["F"]), "V": (valuation, w["V"]), "T": (timing, w["T"])}
        num = sum(v * ww for v, ww in parts.values() if v is not None)
        den = sum(ww for v, ww in parts.values() if v is not None)
        raw = num / den if den > 0 else None
        if raw is None:
            horizons[h] = {"raw_score": None, "raw_status": None,
                           "final_status": "回避", "notes": ["模块全缺失,无法评分"]}
            continue
        horizons[h] = evaluate_horizon(raw, confidence_score, completeness,
                                       veto_level, fundamental, valuation, h,
                                       confidence_gates, buy_gates, vetoes)
    return {
        "model_version": MODEL_VERSION,
        "modules": {"fundamental": fundamental, "valuation": valuation, "timing": timing},
        "confidence": confidence_score,
        "completeness": round(completeness, 1),
        "horizons": horizons,
    }


def pe_history_percentile(pe_history: list[float], current_pe: float | None) -> float | None:
    """当前 PE 在自身历史中的"便宜度"分位:历史中比当前贵的天数占比(0-100)。"""
    if current_pe is None or current_pe <= 0 or len(pe_history) < 100:
        return None
    hist = [p for p in pe_history if p and p > 0]
    if len(hist) < 100:
        return None
    pricier = sum(1 for p in hist if p > current_pe)
    return round(pricier / len(hist) * 100, 1)


def peer_valuation_percentile(pe_map: dict[str, float | None], code: str) -> float | None:
    """池内 PE 反向分位:同行中比它贵(PE 更高)的占比(0-100)。PE<=0 剔除。"""
    pe = pe_map.get(code)
    if pe is None or pe <= 0:
        return None
    peers = [p for p in pe_map.values() if p is not None and p > 0]
    if len(peers) < 3:
        return None
    pricier = sum(1 for p in peers if p > pe)
    return round(pricier / len(peers) * 100, 1)


def evidence_and_views(code: str, market: str, metrics: dict, revision: dict,
                       vetoes: list[dict], report_date: str | None,
                       source_name: str) -> dict:
    """V2.0 §6/§15/§17:证据对象 + 3正/3险/3监测(程序生成,确定性)。

    每个进入分数的指标生成一条 evidence 对象(evidence_id/source/date/value);
    positives = 锚点分最高 3 项,risks = 锚点分最低 3 项 + 否决事件,
    watch_items = 3 条可验证的升降级触发条件。
    """
    evidence = []
    scores: list[tuple[float, str, str]] = []
    for m, v in metrics.items():
        if v is None or m == "revision":
            continue
        s = _metric_anchor(m, v)
        if s is None:
            continue
        scores.append((s, m, v))
        evidence.append({
            "evidence_id": f"EV_{code}_{m}",
            "claim_type": "FINANCIAL",
            "claim": f"{m}={v}",
            "value": v, "unit": "pct",
            "period": report_date,
            "source_tier": "P1",
            "source_name": source_name,
            "publication_date": report_date,
            "verification": "single_source",
            "confidence": 0.8,
        })
    if revision.get("score") is not None:
        # eps_90d/analysts 可能为 None(如研报全落在 90 天窗口内,无更早基准):
        # 直接 f"{None:+}" 会 TypeError(2026-11-20 新票入池触发),分段兜底。
        eps90 = revision.get("eps_90d")
        analysts = revision.get("analysts")
        eps_txt = f"{eps90:+.1f}%" if eps90 is not None else "无90日基准"
        cov_txt = f"覆盖 {analysts} 家" if analysts else "覆盖不足"
        evidence.append({
            "evidence_id": f"EV_{code}_revision",
            "claim_type": "GUIDANCE",
            "claim": f"券商EPS预测90日修正 {eps_txt}({cov_txt})",
            "value": revision["score"], "unit": "score",
            "period": None,
            "source_tier": "P3", "source_name": "broker_reports",
            "publication_date": None, "verification": "single_source", "confidence": 0.6,
        })
    for v in vetoes or []:
        evidence.append({
            "evidence_id": f"EV_{code}_veto_{v.get('event_code')}",
            "claim_type": "RISK",
            "claim": v.get("claim", v.get("event_code", "")),
            "value": None, "unit": None, "period": None,
            "source_tier": v.get("source_tier", "P1"),
            "source_name": v.get("source", ""),
            "publication_date": None,
            "verification": "single_source", "confidence": 0.9,
        })

    ordered = sorted(scores, key=lambda x: -x[0])
    positives = [f"{m}: {v:+.1f}%({s:.0f}分)" for s, m, v in ordered[:3] if s >= 60]
    risks = [f"{m}: {v:+.1f}%({s:.0f}分)" for s, m, v in reversed(ordered[-3:]) if s < 60]
    for v in vetoes or []:
        risks.append(f"[{v.get('severity')}] {v.get('claim', v.get('event_code', ''))}")
    watch_items = [
        "券商 EPS 预测连续两期下修(Revision 引擎)",
        "综合分单日变化 >10 分或跨状态带",
        "PE 突破自身 5 年历史 P80(估值透支)",
    ]
    if metrics.get("revenue_yoy") is not None:
        watch_items[1] = f"营收同比增速回落至 {max(metrics['revenue_yoy'] * 0.5, 0):.0f}% 以下"
    return {"evidence": evidence, "positives": positives[:3],
            "risks": risks[:5], "watch_items": watch_items}
