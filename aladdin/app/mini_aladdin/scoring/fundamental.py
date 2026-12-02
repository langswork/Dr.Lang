"""基本面打分(权重30%):行业内百分位法。

原型阶段以"股票池内百分位"代替"申万行业内百分位"(池小时噪声大,报告中标注);
接入全行业数据后只需替换 pool_percentile 的输入集合。
"""

from __future__ import annotations

from .utils import fill_missing_score, pool_percentile

# 指标 -> (子权重, 方向 higher_better)
METRICS = {
    "revenue_yoy": (0.20, True),
    "profit_yoy": (0.20, True),
    "gross_margin": (0.15, True),
    "rd_intensity": (0.15, True),
    "ocf_to_profit": (0.15, True),
    "debt_ratio": (0.15, False),
}


def score_fundamental_pool(financials: dict[str, dict | None]) -> dict[str, dict]:
    """financials: {code: 最新一期标准化指标 dict 或 None}。

    覆盖率判据(2026-09-18 审计):池内有效值占比 <30% 的指标对全池是常数,
    剔除并把子权重按剩余项归一 —— 曾因毛利率/研发强度全池 NULL,
    30% 子权重被常数 40 分占据(死权重,并把维度上限结构性截断)。
    全部指标不可用时 available=False,整维剔除而非给中性分。
    """
    codes = list(financials)
    kept: dict[str, float] = {}
    per_metric_scores: dict[str, dict[str, float]] = {}
    per_metric_missing: dict[str, list[str]] = {}
    coverage: dict[str, float] = {}

    for metric, (_w, higher) in METRICS.items():
        values = {c: (financials[c] or {}).get(metric) for c in codes}
        pct = pool_percentile(values, higher_better=higher)
        n_valid = sum(1 for v in pct.values() if v is not None)
        cov = n_valid / len(codes) if codes else 0.0
        coverage[metric] = cov
        if cov < 0.3:
            continue
        filled, missing = fill_missing_score(pct)
        per_metric_scores[metric] = filled
        per_metric_missing[metric] = missing
        kept[metric] = METRICS[metric][0]
    total_w = sum(kept.values())

    out: dict[str, dict] = {}
    for c in codes:
        if total_w <= 0:
            # V2.4:available=False 时 score 返回 None 而非占位 50.0——50 会被当成
            # "可用维度"以满权重拖拽综合分,违反"缺失≠中性"(四审查报告 #4);
            # pipeline 原样把 None 传给 v22,由 v22 的缺失重归一机制生效。
            out[c] = {"score": None, "available": False, "detail": {},
                      "note": "无可用财务指标(池内覆盖率不足),维度不计入综合分"}
            continue
        total, detail = 0.0, {}
        for metric, w in kept.items():
            sub = per_metric_scores[metric][c]
            total += sub * (w / total_w)
            detail[metric] = {
                "value": (financials[c] or {}).get(metric),
                "sub_score": sub,
                "filled": c in per_metric_missing.get(metric, []),
            }
        out[c] = {"score": round(total, 2), "available": True, "detail": detail,
                  "coverage": {m: round(v, 3) for m, v in coverage.items()},
                  "note": "百分位基准为池内同分类股票,非全行业;覆盖率<30%的指标已剔除"}
    return out
