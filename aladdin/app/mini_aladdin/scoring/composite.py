"""综合评分与信号。

2026-09-20 起按《A股科技股_AI评测模型_设计说明文档_V1.0》重构:
- 第八节:五档直白标签 买入/观察/等待/卖出/回避(替代旧的 建仓候选/观察/回避/减持候选)。
  文档的触发阈值(综合分≥80、基本面≥70、风险≥60)是按理想分布写的,
  本系统评分分布整体下移(综合分上限~69),阈值锚定原则:按文档的筛选强度意图
  (买入≈前 15~20%、观察带覆盖中上部、回避=尾部+否决),随本系统分布重锚定,
  数值在 config.yaml signal 段,勿在此硬编码。
- 第九节:一级否决(年报风险信号/数据可信度D)直接 回避,已持仓则 卖出。
  二级否决(客户集中、现金流背离等)待数据接入,预留 veto_l2 参数。
- 第十一节:数据可信度 A/B/C/D 独立于总分展示(credibility_grade)。
- 第六节:三周期权重(period_weights)由 config 提供,/api/scores 按 period 重算。
"""

from __future__ import annotations

# 实盘综合分必须是完整五维权重:回测只校准三维(基本面/技术/风险),
# 其权重直接粘贴进 config 会静默丢掉政策/舆情(审计发现),此处显式报错。
REQUIRED_DIMS = ("fundamental", "policy", "sentiment", "technical", "risk")

# 五档直白标签(文档第八节)。顺序即升降级方向感:回避/卖出为终态,买入为最强态。
SIGNALS = ("买入", "观察", "等待", "卖出", "回避")

# 信号黏性:原始信号需连续这么多交易日同向,评级才翻转(提示文案同款口径)。
SIGNAL_FLIP_DAYS = 5


def composite_score_available(dims: dict[str, float], weights: dict[str, float],
                              available: dict[str, bool]) -> tuple[float, dict[str, float]]:
    """无数据维度剔除、剩余权重归一化后的综合分。

    "无数据"(数据源未接入/抓取失败)不同于"数据为中性":前者不该以50分
    拖拽综合分。返回 (综合分, 实际使用的归一化权重) 供报告审计。
    """
    missing = [k for k in REQUIRED_DIMS if k not in weights]
    if missing:
        raise ValueError(f"weights 缺少维度 {missing}:综合分必须完整五维权重,"
                         f"回测三维权重不可直接用于实盘(会静默丢弃政策/舆情)")
    used = {k: w for k, w in weights.items() if available.get(k, False)}
    total = sum(used.values())
    if total <= 0:
        return 0.0, {}
    norm = {k: w / total for k, w in used.items()}
    return round(sum(dims[k] * norm[k] for k in norm), 2), {k: round(w, 4) for k, w in norm.items()}


def credibility_grade(available: dict[str, bool], filled_submetrics: int) -> tuple[str, str]:
    """文档第十一节:数据可信度 A/B/C/D,不计入总分,独立展示。

    - A: 五维齐全且子指标无占位填充(核心结论可交叉验证)
    - B: 五维齐全,但有子指标为占位填充值
    - C: 有维度缺失(基本面之外 ≤1 维),关键判断依赖不完整数据
    - D: 基本面缺失或 ≥2 维缺失(重要数据缺失,不应形成强结论)

    返回 (等级, 一句话理由)。
    """
    missing = [k for k in REQUIRED_DIMS if not available.get(k, False)]
    if "fundamental" in missing or len(missing) >= 2:
        return "D", "重要数据缺失,不应形成强结论"
    if missing:
        names = {"policy": "政策", "sentiment": "舆情", "technical": "技术",
                 "risk": "风险", "fundamental": "基本面"}
        return "C", f"维度缺失:{'、'.join(names.get(k, k) for k in missing)}"
    if filled_submetrics:
        return "B", f"{filled_submetrics} 个子指标为占位填充值"
    return "A", "核心数据齐备,无占位填充"


def decide_signal(composite: float, risk_score: float, cfg_signal: dict,
                  veto: bool = False, risk_available: bool = True,
                  fundamental_score: float | None = None,
                  fundamental_available: bool = True,
                  price_stretched: bool = False, held: bool = False) -> str:
    """文档第八节:买入/观察/等待/卖出/回避。

    触发条件(阈值在 config.yaml signal 段,按本系统分布锚定):
      回避: 一级否决 / 综合分 < watch(尾部)
      卖出: 仅对已持仓——一级否决或综合分跌破 watch(原逻辑破坏,退出判断)
      等待: 基本面达标(质量线以上)但近一年涨幅过大(估值/买点透支),
            不是否定公司,而是等待更合理价格
      买入: 综合分 >= buy_candidate 且基本面 >= quality_floor 且风险 >= risk_floor
            且无否决且价格未透支
      观察: 其余(需要继续研究)

    risk_available=False / fundamental_available=False 时对应门槛不设
    (缺失≠中性,见审计;但可信度会被 credibility_grade 降级)。
    """
    if veto or composite < cfg_signal["watch"]:
        return "卖出" if held else "回避"
    quality = (fundamental_available and fundamental_score is not None
               and fundamental_score >= cfg_signal["quality_floor"])
    if quality and price_stretched:
        return "等待"
    if (composite >= cfg_signal["buy_candidate"] and quality
            and (not risk_available or risk_score >= cfg_signal["risk_floor"])
            and not price_stretched):
        return "买入"
    return "观察"


def slow_dim_signal(dims: dict[str, float], weights: dict[str, float],
                    available: dict[str, bool], risk_score: float,
                    cfg_signal: dict, veto: bool = False) -> str:
    """只用慢变量(基本面+政策)算一个"实质信号"。

    信号黏性的快车道用:慢变量自身已指向新方向时,评级立即翻转,
    不等 5 个交易日确认 —— 情绪/技术的日频噪音不该推动评级,
    但基本面/政策的实质变化该。注意:阈值锚在完整综合分的分布上,
    慢变量综合分分布更窄,快车道因此偏保守(升级方向尤其),这是有意的。
    慢车道不产出 等待/卖出(价格时机与持仓态不属于慢变量)。
    """
    slow = {k: dims[k] for k in ("fundamental", "policy") if k in dims}
    slow_avail = {k: v for k, v in available.items() if k in slow}
    comp, _ = composite_score_available(slow, weights, slow_avail)
    return decide_signal(comp, risk_score, cfg_signal,
                         veto=veto, risk_available=slow_avail.get("risk", True),
                         fundamental_score=dims.get("fundamental"),
                         fundamental_available=available.get("fundamental", True),
                         price_stretched=False, held=False)


def sticky_signal(raw: str, slow: str, prev: str | None,
                  history_raws: list[str], flip_days: int = 5) -> tuple[str, bool, str | None]:
    """信号黏性(2026-09-19 用户反馈后新增):评级不随日频噪音逐日翻转。

    背景:提示文案承诺"连续5个交易日降级才离场",但旧实现里信号一天就翻转,
    建仓候选次日变观察,长期持有提示失去意义。

    规则:
      - prev 为空(首日/打分版本变更=规则实质重评):以 raw 为新基线,直接采用。
      - raw == prev:维持,无黏性事件。
      - raw 为 回避/卖出(终态:否决、跌破观察下界、逻辑破坏):立即执行,不设确认期。
      - slow == raw:慢变量已实质转向,立即翻转(快车道,双向)。
      - 否则 raw 需连续 flip_days 个交易日同向才翻转,期间维持 prev,
        返回 blocked=True 供页面提示"待确认"。

    history_raws: 此前各交易日的原始信号,最新在前(用于连涨/连跌计数)。
    返回 (最终信号, 是否被黏性拦截, 说明或 None)。
    """
    if prev is None or prev == raw:
        return raw, False, None
    if raw in ("回避", "卖出"):
        return raw, False, "重大否决或逻辑破坏,评级立即执行"
    if slow == raw:
        return raw, False, "慢变量(基本面/政策)已实质转向,评级立即翻转"
    n = 1  # 今天
    for h in history_raws:
        if h == raw:
            n += 1
        else:
            break
    if n >= flip_days:
        return raw, False, f"原始信号已连续 {n} 个交易日指向 {raw},确认翻转"
    return prev, True, (f"原始信号已转向 {raw}(连续 {n} 天,未满 {flip_days} 天),"
                        f"维持 {prev} 待确认")
