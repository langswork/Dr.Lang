"""LLM Prompt 模板(Phase1: Anthropic Financial Services skill -> prompt 提炼)。

每个函数对应一个 skill 中的方法论,产出结构化 prompt 供 LLM 后端调用。
"""

from __future__ import annotations

import json


def sector_overview(sector_name: str, companies: list[dict],
                    market_data: dict | None = None) -> str:
    """行业深度分析 prompt(参考 sector-overview SKILL.md Step 1-6)。

    companies: [{code, name, sector, revenue_yoy, gross_margin, rd_intensity, ...}]
    """
    return f"""你是 A 股行业研究员。请为"{sector_name}"板块撰写行业深度分析。

## Step 1: 行业概况
- 市场规模与增长(TAM,近3年 CAGR,预测增速)
- 行业结构(集中度、价值链、商业模式)
- 进入壁垒(资金、技术、监管、网络效应)

## Step 2: 关键趋势
- 3-5 个长期趋势/顺风
- 主要风险/逆风
- 技术颠覆因素
- 政策监管动态

## Step 3: 竞争格局
基于以下公司数据构建竞争分析:

{json.dumps(companies, ensure_ascii=False, indent=2)}

补充市场数据: {json.dumps(market_data or {}, ensure_ascii=False)}

## Step 4: 估值背景
- 板块当前估值水平及历史区间
- 估值溢价/折价驱动因素
- 近期并购交易倍数参考

## Step 5: 投资含义
- 风险/回报最佳区域在哪?
- 哪些主题能通过该板块表达?
- 板块关键争论(多 vs 空论点)

只返回一个 JSON,格式:
{{"sector": "...", "tam": "...", "cagr_3y": "...", "structure": {{...}},
  "trends": ["t1","t2","t3"], "headwinds": ["h1","h2"],
  "competitive_map": [{{"code":"...","position":"...","moat":"...","share_estimate":"..."}}],
  "valuation_context": "一句话总结",
  "investment_implications": {{"best_risk_reward": "...", "key_debates": ["..."]}},
  "top_picks": ["code1","code2","code3"],
  "one_line_thesis": "一句话行业主题判断"}}
"""


def competitive_position(company: dict, peers: list[dict]) -> str:
    """竞争定位分析 prompt(参考 competitive-analysis SKILL.md frameworks)。

    company: {code, name, sector, revenue_yoy, gross_margin, rd_intensity, market_cap}
    peers: 同级公司列表
    """
    return f"""你是 A 股竞争策略分析师。评估以下公司的竞争定位。

## 目标公司
{json.dumps(company, ensure_ascii=False)}

## 同赛道对手
{json.dumps(peers, ensure_ascii=False)}

请按以下维度评估:

1. **市场份额与地位**(领导者/挑战者/利基)
2. **护城河类型**(技术壁垒/品牌/网络效应/规模经济/监管壁垒)
3. **竞争基础**(价格竞争 vs 产品差异化 vs 服务质量)
4. **近期动态**(份额变化、新产品、并购)
5. **SWOT 简析**

只返回一个 JSON:
{{"position": "leader|challenger|niche", "moat_type": "tech|brand|network|scale|regulatory",
  "moat_strength": 0-100, "market_share_rank": 1-10,
  "competitive_advantage": "一句话", "swot": {{"strengths":[],"weaknesses":[],"opportunities":[],"threats":[]}},
  "position_score": 0-100, "disruption_risk": "low|medium|high"}}
"""


def morning_note(scores_diff: list[dict], catalysts_today: list[dict],
                 news_highlights: list[dict]) -> str:
    """晨会简报 prompt(参考 morning-note SKILL.md)。"""
    return f"""你是 A 股交易台策略师。请生成今日晨会简报。

## 前日评分变动
{json.dumps(scores_diff, ensure_ascii=False)}

## 今日催化剂
{json.dumps(catalysts_today, ensure_ascii=False)}

## 重要新闻
{json.dumps(news_highlights, ensure_ascii=False)}

格式(纯文本,供 Markdown 渲染):

# 晨会简报 - [日期]

## 市场焦点
[2-3 句话总结今日最重要的市场动态]

## 评分异动
| 代码 | 名称 | 变动 | 新信号 | 原因 |
[评分变动 >5 分的股票]

## 今日催化剂
| 时间 | 标的 | 事件 | 影响 |
[今天/明天的催化剂事件]

## 重点关注
- [需要特别留意的股票和理由 3-5 条]

## 风险提示
[需要警惕的风险信号]
"""
