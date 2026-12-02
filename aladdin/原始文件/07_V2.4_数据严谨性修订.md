# V2.4 严谨性修复规格(基于四代理审查报告)

依据四份报告:code-review-data / code-review-core(工程审查)、analyst-wallstreet / analyst-ashare(金融逻辑审查)。
目标:修正"输入数据口径错误"与"0 买入不可达"两大系统性问题,使评分输出贴合用户"稳健年化 ~10%"目标。
MODEL_VERSION → 2.4.0,scoring_version → 9。

---

## A. data-pipeline 职责(只改 data/*.py、pipeline.py、scheduler.py;不得改 config.yaml / v22.py / web / tests)

1. **ROE 年化**(两分析师共同 #1):新浪源 ROE 是"累计口径"(600900 实测 Q1 2.97/H1 6.83/Q3 11.53/FY 15.59)。在 fundamental.py 标准化后按报告期月年化:3月×4、6月×2、9月×4/3、12月×1。只对 A股新浪源生效(美股 yfinance、港股东财 ROE_AVG 已是年化口径,不动)。
2. **股息率口径核查与修复**:用 ak.stock_fhps_em 实测 601088/600938 的"现金分红-股息率"列是否按方案日股价计算导致陈旧(库里 神华 2.45%、海油 1.69%,疑似偏低)。若证实,改为从 fhps 取每股股利(DPS)并用最新收盘价重算股息率回填 valuations;否则报告实测数字说明无需改。
3. **跨市场停牌误判(P0)**:pipeline.py:181 `market_date = max(...)` 改为按市场分组各取各组最新交易日,再传给 run_checks(美股/港股休市日不再把 A 股整组判"疑似停牌"block)。
4. **占位 50 分污染**:scoring/fundamental.py:53 与 scoring/technical.py:89 在 available=False 时返回 None 而非 50.0;调用方 pipeline.py:247/268 把 None 传给 v22 模块(让缺失重归一机制生效)。注意技术分结构兼容(返回 None 时 pipeline 传 None)。
5. **分组修正**:pipeline.py:151 改 sector 优先分组,组内 <8 只 fallback 到 category。
6. **健壮性**:pipeline.py:481-482 CLI 打印 None 防护;L201/L316 LLM score 为 null 时 `(x or 0) >= N`;L275-276 completeness clamp(0,100)。
7. **调度守卫**:scheduler.py:105 硬编码 17:45 改为相对配置 pipeline_time(余量 15 分钟)。
8. **港股估值回退不覆盖**:valuation.py:74-77 回退只补主路径缺失日期,不覆盖同日已存在的 pb/pe_forward/fcf_yield/dividend_yield。
9. **数据质量标记**:pipeline 里 profit_yoy 相邻报告期变化 >50pp 或 ocf_to_profit >5 时,detail_json 加 data_quality_warning 字段(仅标记不改分)。
10. pipeline.py:392 scoring_version 硬编码 8→9(与 config 同步)。

## B. scoring-engine 职责(只改 v22.py、tests/test_v22.py、config.yaml;不得改 pipeline.py / data / web)

1. MODEL_VERSION="2.4.0";config.yaml signal.scoring_version→9。
2. bands:buy 85→80、observe 70→65(config v22.bands + status_band 同步)。
3. `_GROWTH` 改钟形(峰值 10-12%):`[(25,60),(20,70),(15,80),(12,88),(10,92),(8,90),(6,82),(3,70),(0,55),(-5,45),(-10,38),(-1e9,25)]`;
   `_GROWTH_UTIL` 峰值 6-8%:`[(15,85),(12,88),(10,90),(8,90),(6,82),(4,72),(2,62),(0,52),(-5,38),(-1e9,22)]`。
4. `_DEBT_UTIL`:70 档 55→60、80 档 45→52。
5. 新增 resources sector(煤炭/石油油气):`RESOURCE_BUCKET_WEIGHTS={performance_cashflow:.90,growth_orders:.10}`;`_GROWTH_RES=[(15,60),(10,70),(8,74),(6,70),(4,62),(0,52),(-5,42),(-10,32),(-1e9,22)]`(高增封顶 60);roe/debt 复用通用锚点。sector 参数三值:"general"/"utility"/"resources";US_LIKE_MARKETS 强制 general。
6. fundamental_module blend 0.3/0.5/0.2 → 0.15/0.65/0.20。
7. `_trend_delta` 方向感知:debt_ratio 等"越低越好"指标差值取反。
8. DEEP_DRAWDOWN/HIGH_VOLATILITY 稳定否决豁免("质量在售"):触发时若 F≥78 且 V≥62 且 completeness≥85 → 不封顶,降级为"观察"+notes 标注"质量在售豁免"。
9. config.yaml:v22.stability_veto.max_drawdown_pct 40→55;utility_sectors 改为 `[电力, 电网设备]`(去掉煤炭/石油油气);新增 v22.resource_sectors: `[煤炭, 石油油气]`。
10. tests/test_v22.py:全部锚点/边界断言同步新值;新增 TestResourceSector / TestGrowthBell / TestDrawdownExemption;全量 pytest 保持绿。

## C. config-web 职责(只改 web/main.py、web/templates/*、execution/*、risk/portfolio.py;不得改 v22.py / data / config.yaml)

1. suggest.py:39-42 流动性约束:`avg_amount × _fx(code)`(人民币口径)。
2. risk/portfolio.py:219 `_exit_days` 成交额折算人民币后再算清仓天数。
3. web/main.py:90-91 CSRF Origin 用 urlsplit 精确比较 scheme/hostname/port(白名单 127.0.0.1:8080、localhost:8080)。
4. web/main.py:screener composite None 防护;api_refresh body 非 dict→400;buy 端点 int(shares) 非整数→400。
5. virtual_portfolio.py:`_get_position_for` 只依赖 positions 表(行情缺失不再返回 None→防重复 INSERT 主键冲突 500);get_positions 对无最新行情的持仓用最近可用价而非静默跳过。
6. rules.html:系数 0.5/0.3 笔误改为 0.3/0.5;标题 V2.2/scoring_version 7→V2.4/scoring_version 9;决策链补"⑤稳定否决"。
7. _score_card.html 与 screener.html:币种标签按 market(us→$、hk→HK$、else ¥);confidence None 显示保护。

## 集成验收(lead)
- pytest 全量绿;compileall 通过;
- pipeline --skip-fetch 全池重评;信号分布对比(目标:买入 > 0,且分数中枢上移);
- kickstart 重启 web;首页/详情/风险页抽查;
- 交付报告:四份审查摘要 + 修复清单 + 修复前后实测对照。
