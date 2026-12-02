"""SQLite 表结构与连接管理(需求文档第 10 节)。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from .config import db_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS stocks (
    code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sector TEXT,
    listed_date TEXT,
    status TEXT DEFAULT 'active'
);

CREATE TABLE IF NOT EXISTS daily_quotes (
    code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    open REAL, high REAL, low REAL, close REAL,
    volume REAL, amount REAL, turnover REAL,
    source TEXT,
    PRIMARY KEY (code, trade_date)
);

-- V2.2 估值字典(A股:百度PE历史;美股:yfinance快照;fcf_yield 为百分数)
CREATE TABLE IF NOT EXISTS valuations (
    code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    pe_ttm REAL, pe_forward REAL, pb REAL, fcf_yield REAL,
    source TEXT,
    PRIMARY KEY (code, trade_date)
);

CREATE TABLE IF NOT EXISTS financials (
    code TEXT NOT NULL,
    report_date TEXT NOT NULL,
    revenue_yoy REAL,          -- 营收同比增速 %
    profit_yoy REAL,           -- 归母净利润同比增速 %
    gross_margin REAL,         -- 毛利率 %
    rd_intensity REAL,         -- 研发投入/营收 %
    ocf_to_profit REAL,        -- 经营现金流/净利润
    debt_ratio REAL,           -- 资产负债率 %
    roe REAL,
    raw_json TEXT,
    source TEXT,
    PRIMARY KEY (code, report_date)
);

CREATE TABLE IF NOT EXISTS policy_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT, source TEXT, pub_date TEXT, url TEXT,
    raw_text TEXT
);

CREATE TABLE IF NOT EXISTS news_sentiment (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, title TEXT, source TEXT, pub_date TEXT, url TEXT,
    raw_text TEXT
);

CREATE TABLE IF NOT EXISTS llm_scores (
    input_hash TEXT NOT NULL,
    task TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    score REAL, label TEXT, confidence REAL, reason TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (input_hash, task, model, prompt_version)
);

CREATE TABLE IF NOT EXISTS report_extracts (
    code TEXT NOT NULL,
    report_date TEXT NOT NULL,
    extract_json TEXT,
    model TEXT, prompt_version TEXT,
    created_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (code, report_date)
);

CREATE TABLE IF NOT EXISTS scores (
    code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    fundamental REAL, policy REAL, sentiment REAL, technical REAL, risk REAL,
    composite REAL,
    signal TEXT,
    holding_advice TEXT,       -- 建议持有时间(JSON:期限/驱动/退出条件)
    detail_json TEXT,          -- 打分明细(可审计)
    created_at TEXT DEFAULT (datetime('now')),
    PRIMARY KEY (code, trade_date)
);

CREATE TABLE IF NOT EXISTS positions (
    code TEXT PRIMARY KEY,
    shares REAL, avg_cost REAL, opened_at TEXT
);

CREATE TABLE IF NOT EXISTS trade_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT, direction TEXT, price_low REAL, price_high REAL,
    position_pct REAL, batches TEXT, stop_loss REAL,
    valid_until TEXT, status TEXT DEFAULT 'pending',
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS trade_fills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    suggestion_id INTEGER, code TEXT, direction TEXT,
    price REAL, shares REAL, filled_at TEXT
);

CREATE TABLE IF NOT EXISTS risk_snapshots (
    snap_date TEXT PRIMARY KEY,
    var_95 REAL, max_position_pct REAL, notes TEXT,
    detail_json TEXT
);

-- 投资论点(Phase1: Anthropic Financial Services thesis-tracker skill 集成)
CREATE TABLE IF NOT EXISTS investment_thesis (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    direction TEXT NOT NULL DEFAULT 'long',
    thesis_statement TEXT NOT NULL,
    conviction TEXT DEFAULT 'medium',
    target_price REAL,
    stop_loss_trigger TEXT,
    status TEXT DEFAULT 'active',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS thesis_pillars (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thesis_id INTEGER NOT NULL REFERENCES investment_thesis(id),
    pillar_text TEXT NOT NULL,
    original_expectation TEXT,
    current_status TEXT,
    trend TEXT DEFAULT 'stable'
);

CREATE TABLE IF NOT EXISTS thesis_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thesis_id INTEGER NOT NULL REFERENCES investment_thesis(id),
    update_date TEXT NOT NULL,
    data_point TEXT NOT NULL,
    impact TEXT NOT NULL,
    action TEXT DEFAULT 'no_change',
    updated_conviction TEXT,
    notes TEXT DEFAULT ''
);

-- 催化剂日历(Phase1: Anthropic Financial Services catalyst-calendar skill 集成)
CREATE TABLE IF NOT EXISTS catalysts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT,
    event_date TEXT NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    expected_impact TEXT DEFAULT 'medium',
    actual_outcome TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

-- 虚拟账户(Phase4):模拟持仓买入卖出,验证系统推荐合理性
CREATE TABLE IF NOT EXISTS virtual_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),  -- 单行账户
    initial_capital REAL NOT NULL DEFAULT 1000000,
    cash REAL NOT NULL DEFAULT 1000000,
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS virtual_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('buy', 'sell')),
    price REAL NOT NULL,
    shares INTEGER NOT NULL,
    amount REAL NOT NULL,
    commission REAL DEFAULT 0,
    trade_date TEXT NOT NULL,
    note TEXT DEFAULT '',
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS backtest_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT, run_date TEXT, result_json TEXT
);

-- 研报存储(Phase3)
CREATE TABLE IF NOT EXISTS research_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_type TEXT NOT NULL,
    code TEXT,
    title TEXT NOT NULL,
    report_date TEXT NOT NULL,
    content_md TEXT NOT NULL,
    content_html TEXT,
    model TEXT,
    created_at TEXT DEFAULT (datetime('now'))
);

-- 盘后市场数据(东财公开接口,data/astock.py;龙虎榜盘后约18:00发布,流水线15:45取到T-1)
CREATE TABLE IF NOT EXISTS lhb_events (
    code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    reason TEXT,
    net_buy REAL,           -- 龙虎榜净买入(万元)
    turnover_rate REAL,     -- 当日换手率(%)
    buy_seats TEXT,         -- 买入席位 TOP5(JSON)
    sell_seats TEXT,        -- 卖出席位 TOP5(JSON)
    inst_buy REAL,          -- 机构专用席位买入(万元)
    inst_sell REAL,         -- 机构专用席位卖出(万元)
    PRIMARY KEY (code, trade_date)
);

CREATE TABLE IF NOT EXISTS moneyflow (
    code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    main_net REAL,          -- 主力净流入(元)
    super_net REAL,         -- 超大单净流入(元)
    large_net REAL,         -- 大单净流入(元)
    mid_net REAL,           -- 中单净流入(元)
    small_net REAL,         -- 小单净流入(元)
    PRIMARY KEY (code, trade_date)
);

CREATE TABLE IF NOT EXISTS broker_reports (
    code TEXT NOT NULL,
    pub_date TEXT NOT NULL,
    org TEXT,
    title TEXT,
    rating TEXT,            -- 买入/增持/中性/减持/卖出
    eps_this REAL,          -- 今年 EPS 预测
    eps_next REAL,          -- 明年 EPS 预测
    eps_next2 REAL,         -- 后年 EPS 预测
    PRIMARY KEY (code, pub_date, org, title)
);

CREATE TABLE IF NOT EXISTS chips (
    code TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    profit_ratio REAL,      -- 获利比例(%)
    avg_cost REAL,          -- 平均成本
    p10 REAL,               -- 10% 筹码价位
    p90 REAL,               -- 90% 筹码价位
    peak_price REAL,        -- 筹码峰价位
    PRIMARY KEY (code, trade_date)
);

-- 查询索引(审计补:此前 news_sentiment/policy_events/scores 全靠全表扫,
-- news 每轮被按 code 查 70+ 次,scores 被按 trade_date 扫描)
CREATE INDEX IF NOT EXISTS idx_news_code_pub ON news_sentiment(code, pub_date);
CREATE INDEX IF NOT EXISTS idx_policy_pub ON policy_events(pub_date);
CREATE INDEX IF NOT EXISTS idx_scores_td ON scores(trade_date);
"""


def get_conn(path: str | Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    # 外键约束此前声明了却从未启用(thesis_pillars/thesis_updates 的
    # REFERENCES 是摆设,删论点会留孤儿记录;审计发现)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def get_db(path: str | Path | None = None) -> Generator[sqlite3.Connection, None, None]:
    """上下文管理器,自动关闭连接。替代手动 try/finally 模式。"""
    conn = get_conn(path)
    try:
        yield conn
    finally:
        conn.close()


# 增量迁移:老库补列(SQLite 无 IF NOT EXISTS 列语法,靠异常忽略)
MIGRATIONS = (
    "ALTER TABLE trade_suggestions ADD COLUMN compliance_json TEXT",
    # 缓存键归一:DeepSeek 曾以 "deepseek:deepseek-chat" 落库,而查询键是裸 model_id,
    # 1762 条缓存全部失配(审计实测)。UPDATE 幂等:老库一次转正,新库无行可改。
    "UPDATE llm_scores SET model='deepseek-chat' WHERE model='deepseek:deepseek-chat'",
    # 建议单去重:旧插入非幂等,同建议曾重复 5 条(审计实测库里 600900×5)。
    # 每组 (code,direction,valid_until,status) 只留最新一条;DELETE 幂等。
    "DELETE FROM trade_suggestions WHERE rowid NOT IN (SELECT MAX(rowid) FROM trade_suggestions GROUP BY code, direction, valid_until, status)",
)


def init_db(path: str | Path | None = None) -> None:
    with get_db(path) as conn:
        conn.executescript(SCHEMA)
        for mig in MIGRATIONS:
            try:
                conn.execute(mig)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e):
                    raise  # DB locked 等真实错误不能当"列已存在"吞掉
                pass
        conn.commit()


if __name__ == "__main__":
    init_db()
    print(f"数据库初始化完成: {db_path()}")
