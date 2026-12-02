# V2.3 稳健化优化规格(年化10%主线)

目标:把评分引擎从"成长科技股视角"改为"稳健绝对收益视角",主线=年化~10% = 股息3-5% + 温和盈利增长 + 低回撤 + 不追高。修复水电核电等低波动公用事业股被系统性打压的问题。

## 一、接口契约(所有子代理必须遵守)

### v22.py(scoring engine)
1. `fundamental_absolute(metrics, market, sector="general")` — 新增 sector 参数,默认 "general" 保持旧行为。
2. `fundamental_module(pool_pct, metrics, prev_metrics, market, sector="general")` — 新增 sector 参数;blend 权重改为 **0.3×池内百分位 + 0.5×绝对值 + 0.2×趋势**(缺项重归一)。绝对质量优先,减少组内混比误伤。
3. `MODEL_VERSION = "2.3.0"`。
4. metrics 新增键 `dividend_yield`(%),`FUND_ANCHORS` 加入。
5. 桶结构:
   - a_share `performance_cashflow` = {roe:.20, gross_margin:.20, ocf:.40, dividend_yield:.20}
   - us `profit_quality` = {gross_margin:.30, roe:.30, ocf:.30, dividend_yield:.10}(科技股不被股息惩罚)
   - 其余桶不变。
6. sector="utility" 时(公用事业):
   - 用专用锚点 `_GROWTH_UTIL` / `_ROE_UTIL` / `_DEBT_UTIL`(见下)
   - `industry_position` 桶权重并入 `performance_cashflow`(rd_intensity 对公用事业无意义)
   - 即 utility 的 a_share 桶权重 = {performance_cashflow:.85, growth_orders:.15}
7. 新增/替换锚点表(纯函数数据,格式同现有):

```
_DIV_YIELD = [(12,45),(10,55),(8,70),(6,90),(5,92),(4,88),(3,82),(2,68),(1,50),(0,32),(-1e9,25)]
# 3-6% 最优;>8% 回落(股息陷阱警惕);无股息不重罚
_GROWTH_UTIL = [(15,85),(10,90),(8,88),(6,80),(4,70),(2,60),(0,50),(-5,35),(-1e9,20)]
_ROE_UTIL = [(25,95),(20,90),(15,85),(12,80),(10,72),(8,62),(5,50),(0,38),(-1e9,20)]
_DEBT_UTIL = [(1e9,35),(80,45),(70,55),(60,68),(50,78),(40,85),(25,92),(-1e9,95)]
# 公用事业高负债是商业模式常态;质量由 ocf 桶(权重最高)保证
_RET_12M 替换(凸形,不追高):
_RET_12M = [(60,55),(40,65),(30,78),(20,85),(10,88),(5,85),(0,75),(-10,60),(-20,45),(-1e9,35)]
# 温和上涨10-20%最优;大涨回落;10%年化路径≈10-15%涨幅
```

8. `timing_module` 继续使用 `_RET_12M`(曲线替换即可,不改签名)。

### pipeline.py
1. 新增 sector 判定:`sector = "utility" if category in ("能源","基建") else "general"`;把 sector 传入 `fundamental_module` / `fundamental_absolute`。
2. metrics dict 增加 `dividend_yield`:从 valuations 表最新一条读取。
3. 新增 veto:`dividend_yield > 12` → YELLOW veto `DIV_TRAP`(股息陷阱警惕)。
4. detail_json:valuation_detail 与 fundamental_detail 增加 dividend_yield;scores.scoring_version 改为 8;detail_json.model_version 用 v22.MODEL_VERSION。

### data/valuation.py
1. `valuations` 表新增列 `dividend_yield REAL`(ALTER TABLE 幂等:PRAGMA table_info 检查后 ADD COLUMN;CREATE TABLE 语句同步加)。
2. A股采集:akshare `stock_fhps_em(date=YYYYMMDD)` 按报告期全量截面,取"最近一个已披露年报年度"(当年 5 月后为上一年,否则再往前一年,逐期回退最多 3 年)的"现金分红-股息率"列(小数×100 转百分比);失败则 None 不阻塞。(注:`stock_a_indicator_lg` 在 akshare 1.18.64 不存在,已弃用)
3. 美股采集:yfinance `info.get("dividendYield")`,小数×100 转百分比;失败 None。
4. 与 pe_ttm 同一行入库。

### config.yaml
1. `signal.scoring_version: 8`。
2. v22 段新增 `utility_sectors: ["电力", "煤炭", "石油油气", "电网设备"]`(注意:stock_pool 里没有"基建" category;"基础建设"layer 实为算力/光模块等 AI 基建,不属于公用事业。公用事业按 `sector` 字段匹配,新能源/电网设备中仅电网设备入选,宁德时代/隆基绿能走 general 成长口径)。

### web(templates/stock.html + main.py)
1. 详情页估值区展示股息率(detail_json.valuation_detail.dividend_yield)。
2. 若有 DIV_TRAP veto,展示警示。

### tests/test_v22.py
1. 更新因权重/曲线变化而失效的断言(fundamental_module blend、timing 动量期望值)。
2. 新增:dividend_yield 锚点各档、utility sector 锚点(4%增速的水电应得 60-75 分)、_RET_12M 凸形(涨40%分低于涨15%)、DIV_TRAP 逻辑。
3. 全部必须 pytest 通过。

## 二、写范围(disjoint,禁止越界)
- **Agent A(评分引擎)**:仅 `mini_aladdin/scoring/v22.py` + `tests/test_v22.py`
- **Agent B(数据与流水线)**:仅 `mini_aladdin/data/valuation.py` + `mini_aladdin/pipeline.py`
- **Agent C(配置与展示)**:仅 `config.yaml` + `web/main.py` + `web/templates/stock.html`

## 三、验收
- venv 修复后 `pytest tests/test_v22.py` 全绿。
- 复跑 pipeline(--skip-fetch 用缓存)后:长江电力/中国核电/华能水电长期信号应不再被压成回避/卖出,股息率出现在 detail_json。
