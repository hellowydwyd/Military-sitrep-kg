"""打击态势视图：国家 → 国家的打击网络与月度演化。

与部署视图不同，打击事件的两端更完整——打击方 85% 是实体，受击方/事发地点
80% 有值，两边都能归到国家的占 59.4%。这足以支撑「谁在打谁」的网络图和月度对比。

受击方优先取 `受击方`，没有时退回 `事发地点`：新闻常写「空袭加沙地带」而不点明
受击组织，此时地点就是打击落点，用它上卷到国家是合理的。

    python3 -m extract.strike_view --src data/extract/kgfull_norm.jsonl \
        --out data/reports/strike_view.json
"""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from extract.place_ll import PLACE_LL, locate

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

STRIKE_SUBTYPES = ("打击", "空袭")


def _week(day: str) -> str:
    """归到该日所在周的周一，时间轴按周而不是按月。"""
    dt = date(int(day[:4]), int(day[5:7]), int(day[8:10]))
    return (dt - timedelta(days=dt.weekday())).isoformat()


def _country(ents: dict, name: str) -> str:
    """端点解析成国家。机构走 country 字段，地点走 country 字段。"""
    if not name:
        return ""
    e = ents.get(name) or {}
    if e.get("type") == "国家":
        return name
    return e.get("country") or ""


def build(rows: list[dict], *, date_from: str = "2026-01", date_to: str = "2026-12") -> dict:
    pairs: Counter = Counter()
    monthly: dict[str, Counter] = defaultdict(Counter)
    edge_month: dict[tuple[str, str], Counter] = defaultdict(Counter)
    edge_week: dict[tuple[str, str], Counter] = defaultdict(Counter)
    point_country: dict[str, str] = {}
    by_subtype: Counter = Counter()
    unresolved: Counter = Counter()
    docs: set[str] = set()
    out_of_window = 0
    # 记录每对国家的最早/最晚出现，便于判断是持续冲突还是一次性
    span: dict[tuple[str, str], list[str]] = {}

    for row in rows:
        ents = {e.get("text"): e for e in row.get("entities") or []}
        events = {e.get("text"): e for e in row.get("events") or []}
        by_head: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        for r in row.get("relations") or []:
            if r.get("head") in events:
                by_head[r["head"]][r.get("name") or ""].append(r.get("tail") or "")

        for head, ev in events.items():
            if ev.get("event_type") != "对抗" or ev.get("subtype") not in STRIKE_SUBTYPES:
                continue
            g = by_head.get(head) or {}
            actor_raw = (g.get("打击方") or [""])[0]
            place_raw = (g.get("事发地点") or [""])[0]
            target_raw = (g.get("受击方") or [""])[0]
            actor = _country(ents, actor_raw)
            countries = {t for t, e in ents.items() if (e or {}).get("type") == "国家"}
            # 事发地点能落到具体坐标时用它，否则受击方上卷到国家
            point, parent = "", ""
            if place_raw:
                lab, ctry = locate(place_raw, countries)
                if lab in PLACE_LL:
                    point, parent = lab, ctry
            if not point:
                point = _country(ents, target_raw)
                parent = ""
                if not point and place_raw:
                    point, parent = locate(place_raw, countries)
            if not actor:
                unresolved["actor"] += 1
                continue
            if not point:
                unresolved["target"] += 1
                if target_raw or place_raw:
                    unresolved[f"target_name:{target_raw or place_raw}"] += 1
                continue
            if actor == point or (parent and actor == parent):
                unresolved["same_country"] += 1
                continue
            if parent:
                point_country[point] = parent
            key = (actor, point)
            pairs[key] += 1
            by_subtype[(ev.get("subtype"), actor, point)] += 1
            day = (ev.get("time_norm") or "")[:10]
            in_window = bool(day) and date_from <= day[:7] <= date_to
            if day and not in_window:
                out_of_window += 1
            if in_window:
                monthly[f"{actor}→{point}"][day[:7]] += 1
                edge_month[key][day[:7]] += 1
                if len(day) >= 10:
                    edge_week[key][_week(day)] += 1
                s = span.setdefault(key, [day, day])
                s[0] = min(s[0], day)
                s[1] = max(s[1], day)
            docs.add(row.get("doc_id") or "")

    edges = []
    for (a, b), n in pairs.items():
        if n < 2:
            continue
        item = {"from": a, "to": b, "n": n}
        parent = point_country.get(b) or ""
        if parent and parent != b:
            item["to_country"] = parent
        if (a, b) in span:
            item["first"], item["last"] = span[(a, b)]
        em = edge_month.get((a, b))
        if em:
            item["months"] = dict(sorted(em.items()))
        ew = edge_week.get((a, b))
        if ew:
            item["weeks"] = dict(sorted(ew.items()))
        edges.append(item)
    edges.sort(key=lambda x: -x["n"])

    # 每个国家作为打击方和受击方的总量，用于画节点大小
    out_deg: Counter = Counter()
    in_deg: Counter = Counter()
    for e in edges:
        out_deg[e["from"]] += e["n"]
        in_deg[e["to"]] += e["n"]

    return {
        "edges": edges,
        "monthly": {k: dict(sorted(v.items())) for k, v in monthly.items() if sum(v.values()) >= 3},
        "by_subtype": [
            {"subtype": s, "from": a, "to": b, "n": n}
            for (s, a, b), n in by_subtype.most_common(50)
        ],
        "nodes": [
            {"name": c, "out": out_deg.get(c, 0), "in": in_deg.get(c, 0),
             "total": out_deg.get(c, 0) + in_deg.get(c, 0)}
            for c in sorted(set(out_deg) | set(in_deg), key=lambda x: -(out_deg.get(x, 0) + in_deg.get(x, 0)))
        ],
        "unresolved_target": [
            (k.split(":", 1)[1], v) for k, v in unresolved.most_common(40)
            if k.startswith("target_name:")
        ],
        "stats": {
            "edges": len(edges),
            "nodes": len(set(out_deg) | set(in_deg)),
            "docs": len(docs),
            "unresolved_actor": unresolved["actor"],
            "unresolved_target": unresolved["target"],
            "same_country_pairs": unresolved["same_country"],
            "out_of_window": out_of_window,
            "window": f"{date_from} ~ {date_to}",
        },
    }


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="打击态势视图统计")
    ap.add_argument("--src", default=str(DATA / "extract" / "kgfull_norm.jsonl"))
    ap.add_argument("--out", default=str(DATA / "reports" / "strike_view.json"))
    ap.add_argument("--from", dest="date_from", default="2026-01")
    ap.add_argument("--to", dest="date_to", default="2026-12")
    a = ap.parse_args(argv)

    rows = []
    for line in Path(a.src).open(encoding="utf-8"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    out = build(rows, date_from=a.date_from, date_to=a.date_to)

    path = Path(a.out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    print(json.dumps(out["stats"], ensure_ascii=False, indent=1))
    print("\n打击对 top20:")
    for e in out["edges"][:20]:
        print(f'  {e["n"]:4d}  {e["from"]} -> {e["to"]}')
    print(f"\n已写 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
