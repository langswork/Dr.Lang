"""行业全景分析(Phase2):赛道对比 + 同类排名 + 主题词云。

借鉴 Anthropic Financial Services equity-research/sector-overview skill 框架。
"""

from __future__ import annotations

import datetime as dt
import logging

from ..config import load_config
from ..db import get_db

log = logging.getLogger(__name__)

# 赛道元信息
SECTOR_META = {
    "算力芯片": {"theme": "AI算力基础设施", "benchmark": "中华半导体芯片指数",
              "drivers": ["国产替代", "AI大模型训练推理", "先进制程突破", "Chiplet/3D封装"]},
    "算力服务器": {"theme": "AI算力基础设施", "benchmark": "中证计算机指数",
                "drivers": ["数据中心建设", "东数西算", "液冷/绿色算力", "信创采购"]},
    "光模块": {"theme": "AI算力基础设施", "benchmark": "通信设备指数",
              "drivers": ["800G/1.6T升级周期", "数据中心互联", "CPO硅光技术"]},
    "AI应用软件": {"theme": "AI应用落地", "benchmark": "中证软件指数",
                 "drivers": ["大模型应用", "AI Agent", "SaaS订阅", "行业AI渗透"]},
    "数据要素": {"theme": "数据要素市场", "benchmark": "中证数据指数",
               "drivers": ["数据资产入表", "数据交易所", "隐私计算", "数据标注"]},
    "白酒": {"theme": "消费升级", "benchmark": "中证白酒指数",
            "drivers": ["消费复苏", "高端化", "渠道改革", "股息率"]},
    "食品饮料": {"theme": "消费升级", "benchmark": "中证消费指数",
               "drivers": ["消费复苏", "产品升级", "成本下行", "渠道下沉"]},
    "家电": {"theme": "消费升级", "benchmark": "中证家电指数",
            "drivers": ["以旧换新", "出海", "智能家居", "地产回暖"]},
    "免税零售": {"theme": "消费升级", "benchmark": "中证旅游指数",
               "drivers": ["旅游复苏", "免税政策", "消费回流"]},
    "石油油气": {"theme": "能源安全", "benchmark": "中证能源指数",
               "drivers": ["油价走势", "能源安全", "增储上产", "高股息"]},
    "煤炭": {"theme": "能源安全", "benchmark": "中证煤炭指数",
            "drivers": ["煤价走势", "能源安全", "高股息", "产能置换"]},
    "电力": {"theme": "能源安全", "benchmark": "中证电力指数",
            "drivers": ["电力改革", "特高压", "绿电转型", "高股息"]},
    "新能源": {"theme": "能源转型", "benchmark": "中证新能源指数",
             "drivers": ["双碳目标", "光伏/风电装机", "储能", "消纳改善"]},
}


def build_sector_overview(cfg: dict | None = None) -> dict:
    """构建行业全景数据。"""
    cfg = cfg or load_config()
    # 一次批量取回全池最新评分(不再每股一条 N+1 查询)
    codes = [s["code"] for s in cfg["stock_pool"]]
    latest: dict[str, dict] = {}
    if codes:
        ph = ",".join("?" for _ in codes)
        with get_db() as conn:
            rows = conn.execute(
                f"SELECT s.* FROM scores s JOIN "
                f"(SELECT code, MAX(trade_date) md FROM scores GROUP BY code) t "
                f"ON s.code=t.code AND s.trade_date=t.md WHERE s.code IN ({ph})",
                codes,
            ).fetchall()
        latest = {r["code"]: dict(r) for r in rows}

    sectors_data = {}
    # 美股单独成页(2026-09-20 用户要求),行业页只展示 A 股
    for s in cfg["stock_pool"]:
        if s.get("market") == "us":
            continue
        sec = s.get("sector", "未知")
        if sec not in sectors_data:
            sectors_data[sec] = {"stocks": [], "meta": SECTOR_META.get(sec, {})}
        row = latest.get(s["code"])
        if row:
            import json
            try:
                d = json.loads(row.get("detail_json") or "{}")
                mods = (d.get("v22") or {}).get("modules") or {}
            except (TypeError, ValueError):
                mods = {}
            sectors_data[sec]["stocks"].append({
                "code": s["code"], "name": s["name"],
                "composite": row["composite"], "signal": row["signal"],
                "fundamental": mods.get("fundamental", row["fundamental"]),
                "valuation": mods.get("valuation"),
                "timing": mods.get("timing"),
            })

    # 计算每赛道的统计
    overview = []
    for sec, data in sectors_data.items():
        stocks = data["stocks"]
        if not stocks:
            continue
        avg_comp = round(sum(s["composite"] for s in stocks) / len(stocks), 1)
        buy_count = sum(1 for s in stocks if s["signal"] == "买入")
        watch_count = sum(1 for s in stocks if s["signal"] == "观察")
        avoid_count = sum(1 for s in stocks if s["signal"] in ("回避", "卖出"))
        top_stock = max(stocks, key=lambda s: s["composite"])
        overview.append({
            "sector": sec,
            "meta": data["meta"],
            "stock_count": len(stocks),
            "avg_composite": avg_comp,
            "buy_count": buy_count,
            "watch_count": watch_count,
            "avoid_count": avoid_count,
            "top_stock": top_stock,
            "stocks": sorted(stocks, key=lambda s: s["composite"], reverse=True),
        })

    # 按主题分组
    themes: dict[str, list] = {}
    for o in overview:
        theme = o["meta"].get("theme", "其他")
        themes.setdefault(theme, []).append(o)

    return {
        "generated_at": dt.datetime.now().isoformat(timespec="minutes"),
        "overview": sorted(overview, key=lambda o: o["avg_composite"], reverse=True),
        "themes": {k: v for k, v in sorted(themes.items())},
    }


def main():
    logging.basicConfig(level=logging.INFO)
    import json
    data = build_sector_overview()
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
