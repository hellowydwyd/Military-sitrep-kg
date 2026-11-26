"""兵力调动视图：部署方 -> 目的地 的投向矩阵与月度时序。

不画「从 A 到 B」的箭头——实测只有 6.8% 的事件同时有起点和终点，新闻里
记者很少写「从哪出发」。改用「谁投向哪里」，这是数据真正支持的形态：
部署方 82.3% 能归到国家，终点 36.3% 能归到国家或区域。

输出两种聚合：
  matrix   国家 -> (国家或区域) 的投向计数，可画热力图
  monthly  每个部署方按月的投向次数，可画时间序列

    python3 -m extract.deploy_view --src data/extract/kgfull_norm.jsonl \
        --out data/reports/deploy_view.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from extract.place_ll import locate

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

# 只统计真正的兵力移动。「战备」是状态，「演习」是活动，都不算投向。
MOVEMENT = ("投送", "机动", "撤离")


def _week(day: str) -> str:
    """归到该日所在周的周一，时间轴按周而不是按月。"""
    dt = date(int(day[:4]), int(day[5:7]), int(day[8:10]))
    return (dt - timedelta(days=dt.weekday())).isoformat()


def _loc(ents: dict, name: str, allow_region: bool) -> str:
    """把端点解析成国家或区域。allow_region=False 时只认国家。"""
    if not name:
        return ""
    e = ents.get(name) or {}
    if e.get("type") == "国家":
        return name
    if e.get("country"):
        return e["country"]
    if allow_region and e.get("region"):
        return e["region"]
    return ""


def build(rows: list[dict], *, include_region: bool = True,
          year_from: str = "2026-01", year_to: str = "2026-12") -> dict:
    """按投向聚合。

    year_from/year_to 限定事件时间窗。语料里夹着大量背景回顾（2025 年及更早的
    空袭、2027 年的计划），不限定窗口会把历史事件算进当期态势。
    没有时间的事件不进时序，但仍计入矩阵——它们本身是有效的投向记录。

    每条投向边同时收拢兵力/装备取值（forces），因为「投了什么」与「投到哪里」
    同样重要，只给计数看不出规模与类型。
    """
    matrix: Counter = Counter()
    monthly: dict[str, Counter] = defaultdict(Counter)
    # 每条投向自己的月份，时间轴才能按目的地演化，而不是只缩放部署方总量
    edge_month: dict[tuple[str, str], Counter] = defaultdict(Counter)
    edge_week: dict[tuple[str, str], Counter] = defaultdict(Counter)
    point_country: dict[str, str] = {}
    by_subtype: Counter = Counter()
    forces: dict[tuple[str, str], Counter] = defaultdict(Counter)
    unresolved: Counter = Counter()
    docs: set[str] = set()
    out_of_window = 0

    for row in rows:
        ents = {e.get("text"): e for e in row.get("entities") or []}
        events = {e.get("text"): e for e in row.get("events") or []}
        by_head: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        for r in row.get("relations") or []:
            if r.get("head") in events:
                by_head[r["head"]][r.get("name") or ""].append(r.get("tail") or "")

        for head, ev in events.items():
            if ev.get("event_type") != "部署" or ev.get("subtype") not in MOVEMENT:
                continue
            g = by_head.get(head) or {}
            actor_raw = (g.get("部署方") or [""])[0]
            actor = _loc(ents, actor_raw, allow_region=False)
            dest_raw = (g.get("终点") or [""])[0]
            countries = {t for t, e in ents.items() if (e or {}).get("type") == "国家"}
            dest, dest_country = locate(dest_raw, countries)
            if not actor:
                unresolved["actor"] += 1
                continue
            if not dest:
                unresolved["dest"] += 1
                if dest_raw:
                    unresolved[f"dest_name:{dest_raw}"] += 1
                continue
            if dest == actor or (dest_country and dest_country == actor):
                continue
            if dest_country:
                point_country[dest] = dest_country
            day = (ev.get("time_norm") or "")[:10]
            in_window = bool(day) and year_from <= day[:7] <= year_to
            if day and not in_window:
                out_of_window += 1
            key = (actor, dest)
            matrix[key] += 1
            by_subtype[(ev.get("subtype"), actor, dest)] += 1
            if in_window:
                monthly[actor][day[:7]] += 1
                edge_month[key][day[:7]] += 1
                if len(day) >= 10:
                    edge_week[key][_week(day)] += 1
            # 兵力取值：跳过与部署方同名的（那是省略写法，不提供信息）
            for f in g.get("兵力") or []:
                f = (f or "").strip()
                if not f or f == actor or f == actor_raw:
                    continue
                forces[key][f] += 1
            docs.add(row.get("doc_id") or "")

    # 只保留有一定量的边，避免长尾噪声
    edges = []
    for (a, b), n in matrix.items():
        if n < 2 or a == b:
            continue
        item = {"from": a, "to": b, "n": n}
        parent = point_country.get(b) or ""
        if parent and parent != b:
            item["to_country"] = parent
        # 投送的兵力/装备，按出现次数排序，最多留 12 个
        fl = forces.get((a, b)) or Counter()
        if fl:
            item["forces"] = [{"name": k, "n": v} for k, v in fl.most_common(12)]
        em = edge_month.get((a, b))
        if em:
            item["months"] = dict(sorted(em.items()))
        ew = edge_week.get((a, b))
        if ew:
            item["weeks"] = dict(sorted(ew.items()))
        edges.append(item)
    edges.sort(key=lambda x: -x["n"])

    top_unresolved = [
        (k.split(":", 1)[1], v) for k, v in unresolved.most_common(40)
        if k.startswith("dest_name:")
    ]

    return {
        "edges": edges,
        "monthly": {a: dict(sorted(c.items())) for a, c in monthly.items() if sum(c.values()) >= 5},
        "by_subtype": [
            {"subtype": s, "from": a, "to": b, "n": n}
            for (s, a, b), n in by_subtype.most_common(60)
        ],
        "unresolved_dest": top_unresolved,
        "stats": {
            "edges": len(edges),
            "docs": len(docs),
            "unresolved_actor": unresolved["actor"],
            "unresolved_dest": unresolved["dest"],
            "out_of_window": out_of_window,
            "window": f"{year_from} ~ {year_to}",
        },
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="兵力调动视图统计")
    ap.add_argument("--src", default=str(DATA / "extract" / "kgfull_norm.jsonl"))
    ap.add_argument("--out", default=str(DATA / "reports" / "deploy_view.json"))
    ap.add_argument("--no-region", action="store_true", help="只统计国家到国家")
    ap.add_argument("--from", dest="date_from", default="2026-01", help="时序起始月")
    ap.add_argument("--to", dest="date_to", default="2026-12", help="时序结束月")
    a = ap.parse_args(argv)

    rows = []
    for line in Path(a.src).open(encoding="utf-8"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    out = build(rows, include_region=not a.no_region,
                year_from=a.date_from, year_to=a.date_to)

    path = Path(a.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    print(json.dumps(out["stats"], ensure_ascii=False, indent=1))
    print("\n投向 top20:")
    for e in out["edges"][:20]:
        print(f'  {e["n"]:3d}  {e["from"]} -> {e["to"]}')
    print(f"\n已写 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
