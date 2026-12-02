# 项目需求文档 v2：A股AI科技股投资分析与决策辅助系统（Mini-Aladdin）

> 本文档供 Claude Code 使用。请按第 13 节的实现顺序逐模块开发，每完成一个模块先运行测试再进入下一个。
> 定位：**决策辅助系统**，不直接对接实盘交易，所有交易指令须经人工确认。
> 输出仅供研究参考，不构成投资建议。
>
> v2 更新：新增开发环境 Skills 准备（第 2 节）、可插拔 LLM 评分后端架构（第 6 节）、
> 轩辕（XuanYuan）与 FinGPT 本地模型接入方案（第 6.3 / 6.4 节）、年报深度解析模块（第 7.6 节）。

---

## 1. 项目目标

针对国内 AI 科技类 A 股上市公司（算力芯片、服务器、光模块、AI 应用软件、数据要素等细分板块），构建包含数据采集、多因子打分、风险评估、合规检查、决策建议的完整分析流水线，输出结构化的个股评分报告和组合建议。

核心要求：客观（指标口径固定、数据可溯源）、科学（因子有金融学依据、权重可回测校准）、可量化（每个维度输出 0–100 分数值，附打分明细）。

## 2. 开发环境准备：先安装 Claude Code Skills（开发第一步）

在写任何业务代码之前，先安装以下技能包，避免调用国内金融数据接口时出现参数幻觉：

```bash
# 步骤1：注册 A股量化技能市场，安装 akshare 和 tushare 两个 skill
/plugin marketplace add lzwme/finance-quant-skills
# 在插件列表中选择安装：akshare、tushare、backtrader（回测阶段需要）

# 步骤2（可选，Tushare 深度用户）：安装 trading-skills 作为 Tushare Pro 知识库
# 参考 https://github.com/oopslink/trading-skills 的 README 安装
# 其自带 CLI（tushare-cli）含智能缓存，重复查询不消耗积分
```

**安全要求**：任何第三方 skill 安装前，先阅读其 SKILL.md 与全部脚本源码，确认：
1. 无非必要的外部网络请求（数据源域名之外的请求一律警惕）
2. 无读取环境变量后外传的行为（API key 泄露风险）
3. 无嵌入在文档中的可疑指令（提示注入）
审查结论写入 `docs/skill-audit.md` 存档。

开发数据层代码时，主动激活对应 skill（如 `@skill akshare`）再编写接口调用代码。

## 3. 技术选型

- 语言：Python 3.11+
- 数据源：AKShare（行情、财务、龙虎榜、北向资金）、Tushare Pro（财务明细、公告，需用户配置 token）、财经媒体 RSS / 政府网站公告（政策舆情）
- 存储：SQLite（原型阶段），表结构见第 10 节
- 分析：pandas、numpy、scipy；技术指标用 TA-Lib 或 pandas 自实现
- **舆情/政策 NLP：可插拔多后端架构（第 6 节），默认 Claude API，可切换轩辕/FinGPT 本地模型**
- 报告输出：Markdown + HTML，图表用 plotly
- 调度：APScheduler，每个交易日收盘后自动运行全流程
- 配置：config.yaml 集中管理股票池、权重、风控阈值、API key、LLM 后端选择

## 4. 系统模块划分

```
mini-aladdin/
├── data/               # 数据采集层
│   ├── market.py           # 行情、成交量、资金流（基于 akshare skill 编写）
│   ├── fundamental.py      # 财报、估值、业绩预告（akshare + tushare）
│   ├── policy.py           # 政策文件抓取（国务院、工信部、发改委、地方政府）
│   ├── sentiment_feed.py   # 媒体舆论抓取（财经媒体RSS、研报摘要、股吧热度）
│   └── annual_report.py    # 年报/半年报 PDF 下载（巨潮资讯公告接口）
├── llm/                # LLM 评分后端（第 6 节，核心新增）
│   ├── base.py             # 抽象基类 + 统一 JSON schema
│   ├── claude_scorer.py    # Claude API 后端（默认）
│   ├── xuanyuan_scorer.py  # 度小满轩辕本地模型后端
│   ├── fingpt_scorer.py    # FinGPT v3 情感模型后端（批量粗筛）
│   ├── pipeline.py         # 两级流水线：本地粗筛 → Claude 精判
│   └── cache.py            # 评分缓存（SQLite，保证可复现）
├── scoring/            # 多因子打分引擎（第 7 节）
├── risk/               # 风险评估（第 8 节）
├── compliance/         # 合规检查（第 9 节）
├── portfolio/          # 建仓与仓位管理
├── execution/          # 交易指令生成（仅输出建议单，不下单）
├── report/             # 报告生成
├── backtest/           # 回测框架（backtrader skill 辅助）
└── docs/skill-audit.md # 第三方 skill 安全审查记录
```

## 5. 股票池管理

初始股票池由用户在 config.yaml 中维护，程序提供辅助筛选：从申万/中信行业分类中筛选"计算机、通信、电子"三个一级行业，再按关键词（AI、算力、大模型、智能、芯片、光模块、数据）匹配主营业务描述，输出候选清单供人工确认。股票池上限 50 只。

自动剔除规则：ST/*ST、上市不满一年、日均成交额低于 1 亿元、被证监会立案调查的公司。

## 6. LLM 评分后端：可插拔架构（核心设计）

### 6.1 设计原则

所有需要语义判断的任务（新闻情感分类、政策相关度评分、年报风险信号提取）统一走 `llm/` 层，采用**策略模式**。业务代码只依赖抽象接口，切换模型只改 config，不改代码。

统一输出 JSON schema（所有后端必须遵守）：

```json
{
  "task": "sentiment | policy_relevance | report_risk",
  "score": 0-100,
  "label": "positive | neutral | negative | n/a",
  "confidence": 0.0-1.0,
  "reason": "一句话理由（不超过50字）",
  "model": "后端标识+版本",
  "prompt_version": "rubric版本号",
  "input_hash": "输入文本的sha256前16位"
}
```

要求：
- 每个任务的评分标准（rubric）写在 `llm/prompts/` 下的独立文件中并带版本号，prompt 变更必须升版本，保证历史评分可追溯
- 所有评分结果按 `(input_hash, task, model, prompt_version)` 缓存到 SQLite，命中缓存直接返回，保证可复现且省成本
- 后端抽象基类定义 `score_batch(texts, task) -> list[dict]`，必须支持批量

### 6.2 后端一：ClaudeScorer（默认）

- 调用 Anthropic API，模型 claude-sonnet-4-6
- 中文理解强、零部署成本，适合政策相关度这类需要推理的任务
- prompt 中固定 rubric + few-shot 示例 + 要求只返回 JSON
- 实现重试（指数退避）与限流控制

### 6.3 后端二：XuanYuanScorer（度小满轩辕，本地部署，中文金融场景推荐）

轩辕是度小满开源的中文金融大模型系列，中文金融语料训练，对 A 股财经文本的理解优于英文底座的模型。

**接入方案：**

1. **模型获取**：从轩辕官方仓库 https://github.com/Duxiaoman-DI/XuanYuan 的 README 中确认当前可下载的模型列表与下载渠道（HuggingFace / wisemodel 均有托管）。选型原则：
   - 消费级单卡（24GB 显存内）：优先选 6B/13B 级别的 Chat 版本，必要时用 4bit 量化（bitsandbytes 或 GPTQ）
   - 有多卡或大显存服务器：可选 70B 级别版本（如 Llama3-XuanYuan3-70B-Chat），用 vLLM 部署
   - **实现时先让用户确认本机 GPU 配置，再决定模型规格，不要硬编码**
2. **部署方式（二选一，config 可配）**：
   - `transformers` 直接加载：适合低频、小批量调用，实现简单
   - `vLLM` 起本地 OpenAI 兼容服务（`vllm serve`），XuanYuanScorer 走 HTTP 调用：适合每日批量跑全股票池舆情，吞吐高
3. **Prompt 适配**：轩辕的对话模板与 Claude 不同，需按其官方 README 的 chat template 构造输入；rubric 内容与 ClaudeScorer 保持一致（同一份 prompt 文件渲染到不同模板），保证跨后端评分口径统一
4. **输出解析**：本地模型返回 JSON 的稳定性低于 Claude，必须实现容错解析：先尝试 json.loads，失败则用正则提取 score/label 字段，仍失败则标记 `parse_error` 并降级转发给 ClaudeScorer
5. **一致性校验脚本**：`scripts/backend_agreement.py`——随机抽 100 条历史新闻，同时用 Claude 和轩辕打分，输出标签一致率与分数相关系数。一致率 < 80% 时报告差异样本，供人工审查 rubric 或调整温度参数（本地模型 temperature 固定为 0，保证确定性）

### 6.4 后端三：FinGPTScorer（可选，批量粗筛用）

- FinGPT v3 系列是 LoRA 微调的金融情感分析模型（v3.1 底座 chatglm2-6B 对中文相对友好），单张 RTX 3090 可推理，权重在 HuggingFace 的 FinGPT 组织下
- **已知局限（写入代码注释和 README）**：项目 2023 年底后基本停止更新；训练语料以英文新闻/推文为主，中文 A 股语料效果需自行验证后才可启用
- 接入方式：transformers + peft 加载底座模型和 LoRA 权重，仅用于 `sentiment` 任务的三分类粗筛，不用于政策相关度等复杂任务
- 启用前必须先跑 `scripts/backend_agreement.py` 验证：与 Claude 的中文情感标签一致率 ≥ 75% 才允许进入生产流程，否则弃用该后端

### 6.5 两级流水线（成本优化，config 开关控制）

```
全量新闻/公告
   │
   ▼
本地模型粗筛（轩辕 或 FinGPT，免API成本）
   │
   ├─ 高置信度(confidence ≥ 0.8) 且 标签为中性 ──→ 直接采纳
   │
   └─ 低置信度 / 正负面标签 / 解析失败 ──→ Claude 精判（结果覆盖粗筛）
```

设计理由：中性新闻占绝大多数且对打分影响小，本地模型足以处理；影响评分的正负面信号和拿不准的样本交给 Claude 复核。预期可节省 70% 以上 API 调用量。每日报告中统计两级流水线的分流比例与覆盖率。

### 6.6 config.yaml 中的 LLM 配置示例

```yaml
llm:
  mode: pipeline          # single | pipeline
  primary: claude         # claude | xuanyuan | fingpt
  prescreen: xuanyuan     # pipeline 模式下的粗筛后端，null 表示关闭
  claude:
    model: claude-sonnet-4-6
    max_retries: 3
  xuanyuan:
    serve_mode: vllm      # transformers | vllm
    endpoint: http://127.0.0.1:8000/v1
    model_path: ""        # 用户填写本地权重路径
    quantization: 4bit    # none | 4bit
    temperature: 0
  fingpt:
    enabled: false        # 需先通过一致性校验才可置 true
    base_model_path: ""
    lora_path: ""
```

## 7. 多因子打分体系（总分 100 分）

每只股票每个交易日生成一份评分卡。五个维度加权求和，权重初始值如下，回测模块可校准。

### 7.1 基本面（权重 30%）

| 指标 | 量化口径 | 满分条件示例 | 数据源 |
|---|---|---|---|
| 营收增速 | 最近4个季度营收同比增速均值，行业内百分位排名 | 行业前10% | Tushare 财务 |
| 归母净利润增速 | 同上口径 | 行业前10% | Tushare |
| 毛利率及趋势 | 当期毛利率 + 近4季环比斜率 | 毛利率>40%且趋势向上 | Tushare |
| 研发投入强度 | 研发费用/营收，AI公司核心指标 | >15% | 年报/半年报 |
| 经营现金流质量 | 经营现金流净额/净利润 | >0.8 | Tushare |
| 估值合理性 | PE-TTM 与 PEG 在自身5年历史分位 | PE历史分位<50%且PEG<1.5 | AKShare |
| 资产负债率 | 剔除预收款后的负债率 | <50% | Tushare |

打分方法：每个指标先转为行业内百分位（0–100），再按子权重加权。缺失值不给0分，按该指标行业中位数的80%处理并在报告中标注。

### 7.2 政策面（权重 20%）

| 指标 | 量化口径 |
|---|---|
| 国家级政策直接受益度 | 抓取近90天国务院/工信部/发改委/网信办政策文件，LLM 后端（policy_relevance 任务）判断与公司主营业务相关度（0–100），按时间衰减加权（半衰期30天）。此任务复杂度高，强制使用 ClaudeScorer，不走粗筛 |
| 政策方向一致性 | 公司所属细分赛道是否出现在最新政府工作报告、五年规划、中央经济工作会议表述中，命中关键词计分 |
| 政府订单与补贴 | 政府补助金额/营收比例、中标政务项目金额，近12个月滚动 |
| 监管风险扣分项 | 细分领域出现收紧信号（数据安全审查、出口管制波及），按严重度扣 5–20 分 |

### 7.3 舆情面（权重 15%）

| 指标 | 量化口径 |
|---|---|
| 媒体情感得分 | 近14天主流财经媒体报道，走两级流水线做三分类，得分 =（正面数−负面数）/总数，映射到 0–100 |
| 舆论热度变化 | 新闻提及量7日均值 vs 30日均值比值，异常放量（>3倍）伴随负面主导则扣分 |
| 研报态度 | 近30天券商研报评级分布加权 |
| 重大负面事件 | 监管处罚、高管被查、财务造假质疑、大规模减持，出现即一票扣至该维度≤20分 |

### 7.4 技术面（权重 15%）

均线多头排列（MA5>MA20>MA60）、MACD 位置、量价配合、北向资金近20日净流入方向、相对强度 RS（个股 vs 中证人工智能指数）。每项 0–20 分，合计映射到 0–100。

### 7.5 风险面（权重 20%，得分越高风险越低）

| 指标 | 量化口径 |
|---|---|
| 波动率 | 60日年化波动率，行业内百分位（低波动高分） |
| 最大回撤 | 近250日最大回撤 |
| 流动性 | 按"单日建仓不超过日均成交额2%"测算能否支撑目标仓位 |
| 股权质押 | 大股东质押比例，>50% 重扣 |
| 商誉/净资产 | >30% 扣分 |
| 限售解禁 | 未来90天解禁市值/流通市值 |
| 业绩地雷概率 | 应收账款增速远超营收、存货异常、审计意见非标，任一命中即预警 |

### 7.6 年报深度解析（v2 新增，季度触发，反馈到基本面与风险面）

- annual_report.py 从巨潮资讯下载年报/半年报 PDF，提取"管理层讨论与分析""重大风险提示"章节文本
- 用 LLM 后端（report_risk 任务，ClaudeScorer）提取结构化信号：在建产能、大客户依赖度表述、存货/应收异常解释、诉讼与担保事项，输出 JSON 存入数据库
- 提取结果作为基本面"研发投入强度"的交叉验证来源，以及风险面"业绩地雷概率"的加分证据
- 备注：如后续想做更专业的年报问答，可参考 FinGLM 项目（MetaGLM/FinGLM）的年报结构化提取思路，但本期不引入其模型

### 7.7 综合评分与信号

- 综合分 = Σ(维度分 × 权重)
- 信号规则（config 可调）：≥75 且风险面≥60 → **建仓候选**；60–75 → **观察**；<60 或触发一票否决（重大负面、被立案）→ **回避/减持候选**
- 每份评分附明细表：每个指标的原始值、行业分位、得分、数据日期、数据来源、LLM评分的 model 与 prompt_version，保证可审计

## 8. 风险评估模块（组合层面）

- 单票仓位上限默认 15%；单一细分赛道合计上限 40%
- 组合 VaR（95%，历史模拟法，250日窗口）
- 相关性检查：新标的与现有持仓相关系数 >0.85 提示同质化
- 压力测试：流动性冲击情景、单日板块跌停、美国出口管制升级（算力链整体降档）
- 止损纪律：个股回撤 -12% 触发减仓提示；组合回撤 -8% 触发降仓提示（均可配置）

## 9. 合规检查模块

生成任何交易建议前运行检查清单，任一不通过则拦截并说明原因：

1. 标的是否停牌、退市整理期、风险警示状态
2. 是否临近定期报告披露窗口（波动风险提示）
3. 用户自定义黑名单（防范内幕交易嫌疑）
4. 建议单是否符合交易所规则（价格笼子、最小申报100股、科创板/创业板20%涨跌幅与权限提示）
5. 短线交易提示：未满约定持有期的反向操作提示
6. 报告尾部固定免责声明："本系统输出为量化研究参考，不构成投资建议"

## 10. 数据库表结构（核心表）

- `stocks` / `daily_quotes` / `financials`：股票池、日行情、季度财务
- `policy_events`：政策文件（标题、来源、日期、原文链接）
- `news_sentiment`：新闻舆情原始数据
- `llm_scores`：LLM 评分缓存（input_hash、task、model、prompt_version、score、label、confidence、reason、created_at；唯一索引在前四个字段上）
- `report_extracts`：年报结构化提取结果
- `scores`：每日评分卡（各维度分、明细JSON、综合分、信号）
- `positions` / `trade_suggestions` / `trade_fills`：持仓、建议单、实际成交
- `risk_snapshots`：组合风险快照

## 11. 交易执行模块（建议单模式）

不对接任何实盘接口。输出结构化建议单（JSON + 可读报告）：标的、方向、建议价格区间（当日 VWAP 和 ATR 计算）、建议仓位比例、分批计划（默认金字塔 40%/30%/30%）、止损价、有效期。用户人工确认后自行下单，事后回填实际成交用于绩效归因。

## 12. 回测与权重校准

近3年数据回测："每月调仓、持有综合分前N名"模拟组合 vs 中证人工智能指数（931071），输出年化收益、夏普、最大回撤、月度胜率。网格搜索做五维权重敏感性分析，训练期（前2年）与验证期（后1年）分离，验证期夏普下降超30%判定过拟合，回退默认权重。注意：历史 LLM 评分回测存在前视偏差风险——回测时只允许使用评分对象新闻发布日期之后生成的信号。

## 13. 实现顺序（给 Claude Code）

1. 安装并审查 Skills（第 2 节），审查记录写入 docs/skill-audit.md
2. 项目骨架 + config.yaml + SQLite 表结构
3. data/market.py 与 fundamental.py（激活 akshare/tushare skill 编写），先跑通 5 只样例股票
4. scoring 引擎：基本面 + 技术面（纯数值，无 LLM 依赖），pytest 覆盖打分函数
5. **llm/ 层：先实现 base.py + cache.py + claude_scorer.py，跑通舆情打分全流程**
6. policy.py 与 sentiment_feed.py 数据抓取，接入 LLM 层
7. **xuanyuan_scorer.py + backend_agreement.py 一致性校验脚本 + pipeline.py 两级流水线**（fingpt_scorer.py 留接口即可，默认 disabled）
8. annual_report.py 年报解析
9. 风险模块 + 合规模块
10. 报告生成
11. 回测框架与权重校准
12. APScheduler 定时任务串联全流程

每步完成后运行 pytest，打分函数必须有确定性测试用例。LLM 相关测试用 mock 后端，不真实调用 API。

## 14. 已知限制（写入 README）

- 免费数据源有延迟和字段缺失，重要决策前应人工核对
- LLM 舆情/政策评分存在主观性，通过固定 rubric、缓存复现、跨后端一致性校验缓解，无法完全消除
- 轩辕/FinGPT 本地模型的 JSON 输出稳定性低于 API 模型，已设计容错解析与降级机制
- FinGPT 项目已停止活跃维护且训练语料偏英文，默认关闭，启用前必须通过一致性校验
- 历史回测不代表未来表现；A 股政策市特征强，模型对突发政策的反应必然滞后
- 本系统不提供投资建议，不承担任何投资损失责任
