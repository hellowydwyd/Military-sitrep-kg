"""事件共指消解：把多篇报道里的同一事件合并为一个事件节点。

问题：同一件事（如「伊朗袭击以色列」）在 N 篇稿子里出现，现在会产生 N 个
事件节点，图谱上看起来像 N 件不同的事，无法回答「这件事被多少家媒体报道」。

做法：先看时间、地点、参与方是否相容，措辞只作辅证。
时间只用正文日历日；「当天」「当日」继承同篇里该词之前的日历日，不用见报日。
施动方名称相同加 0.50；否则沿隶属、辖属收到国家，国家相交加 0.20。
两边都有事发地点且对不上，直接否决。时间、国家、地点都相容再加 0.10。
阈值 0.62。不做全量 LLM 判定。

    python3 -m extract.event_coref --src data/extract/kgv10_....jsonl --out /tmp/coref.jsonl
    python3 -m extract.event_coref --src ... --stats
"""

from __future__ import annotations

import argparse
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"

# 时间容差：同一事件在不同稿件里的日期可能差 1 天
DAY_TOLERANCE = 1
# 「当天」「当日」没有日历日，继承同篇里该词之前已经写出的日期
REL_DAY_CUES = ("当天", "当日", "同日")
AGENT_ROLES = {
    "打击方", "拦截方", "袭击方", "控制方", "部署方",
    "表态方", "甲方", "援助方", "施动方", "主体",
}
# 对象与地点。战果、表态内容不参与，也不往国家上收。
OBJECT_ROLES = {
    "受击方", "打击对象", "控制对象", "受灾对象", "拦截对象", "事发地点",
}
LOCATION_ROLE = "事发地点"


def load(src: Path) -> list[dict]:
    rows = []
    for line in src.open(encoding="utf-8"):
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def norm(s: str) -> str:
    """文本归一：去标点空白，用于相似度比对。"""
    return re.sub(r"[\s，。、；：“”‘’（）()《》〈〉·—\-…!?！？]", "", s or "")


def bigrams(s: str) -> set[str]:
    t = norm(s)
    return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) >= 2 else {t}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _raw_bodies(doc_ids: set[str]) -> dict[str, str]:
    """抽取结果常常不带正文。只为还缺正文的 doc_id 回原始稿。"""
    if not doc_ids:
        return {}
    found: dict[str, str] = {}
    for path in (DATA / "raw").glob("*/*.jsonl"):
        if len(found) == len(doc_ids):
            break
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            did = row.get("doc_id")
            if did in doc_ids and did not in found:
                found[did] = row.get("body") or ""
    return found


def _calendar_before_cue(body: str, raw_time: str, publish_time: str) -> str:
    """「当天/当日」继承同篇里、该词之前已经写出的日历日。不用见报日。"""
    from graph.time import last_abs_day_in_text, parse_pub_date

    text = body or ""
    cut = -1
    if raw_time and raw_time in text:
        cut = text.find(raw_time)
    else:
        for cue in REL_DAY_CUES:
            i = text.find(cue)
            if i >= 0 and (cut < 0 or i < cut):
                cut = i
    if cut < 0:
        return ""
    return last_abs_day_in_text(text[:cut], parse_pub_date(publish_time)) or ""


def event_day(raw_time: str, publish_time: str, body: str) -> str:
    """正文日历日。相对的「当天」只继承同篇前文里的日历日。"""
    from graph.time import occur_day

    day = occur_day(raw_time, publish_time)
    if day:
        return day
    if any(cue in (raw_time or "") for cue in REL_DAY_CUES):
        return _calendar_before_cue(body, raw_time, publish_time)
    return ""


def _doc_links(row: dict) -> tuple[dict[str, set[str]], dict[str, set[str]], set[str]]:
    """隶属、辖属，以及标成国家的名字。"""
    belong: dict[str, set[str]] = defaultdict(set)
    aff: dict[str, set[str]] = defaultdict(set)
    countries: set[str] = set()
    for ent in row.get("entities") or []:
        if ent.get("type") == "国家" and ent.get("text"):
            countries.add(ent["text"])
    for rel in row.get("relations") or []:
        head, tail = rel.get("head") or "", rel.get("tail") or ""
        if not head or not tail:
            continue
        if rel.get("name") == "隶属":
            belong[head].add(tail)
        elif rel.get("name") == "辖属":
            aff[head].add(tail)
            countries.add(tail)
    return belong, aff, countries


def countries_of(
    name: str,
    belong: dict[str, set[str]],
    aff: dict[str, set[str]],
    country_names: set[str],
    seen: Optional[set[str]] = None,
) -> set[str]:
    """名称本身是国家，或沿隶属再到辖属能走到的国家。"""
    seen = seen or set()
    if not name or name in seen:
        return set()
    seen.add(name)
    out: set[str] = set()
    if name in country_names:
        out.add(name)
    out |= aff.get(name, set())
    for tail in belong.get(name, ()):
        out |= countries_of(tail, belong, aff, country_names, seen)
    return out


def collect_events(rows: list[dict]) -> list[dict]:
    """整理成扁平事件列表，附上论元、发生日和国别索引。"""
    need_body = set()
    for row in rows:
        if row.get("body"):
            continue
        for ev in row.get("events") or []:
            raw = ev.get("raw_time") or ""
            if any(cue in raw for cue in REL_DAY_CUES):
                need_body.add(row.get("doc_id") or "")
                break
    bodies = _raw_bodies({d for d in need_body if d})
    out = []
    for row in rows:
        doc_id = row.get("doc_id") or ""
        body = row.get("body") or bodies.get(doc_id) or ""
        publish = row.get("publish_time") or ""
        belong, aff, country_names = _doc_links(row)
        evs = {e["text"]: e for e in (row.get("events") or [])}
        argmap: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for rel in row.get("relations") or []:
            if rel.get("head") in evs and rel["name"] != "包含":
                argmap[rel["head"]].append((rel["name"], rel.get("tail") or ""))
        for text, ev in evs.items():
            raw_time = ev.get("raw_time") or ""
            out.append({
                "eid": f"{doc_id}#{hash(text) & 0xFFFFFF:06x}",
                "doc": doc_id,
                "doc_title": row.get("title") or "",
                "text": text,
                "type": ev.get("event_type") or "",
                "subtype": ev.get("subtype") or "",
                "trigger": ev.get("trigger") or "",
                "time": event_day(raw_time, publish, body),
                "time_raw": raw_time,
                "args": argmap.get(text, []),
                "bigrams": bigrams(text),
                "belong": belong,
                "aff": aff,
                "country_names": country_names,
            })
    return out


def day_gap(a: str, b: str) -> int:
    """两个 YYYY-MM-DD 相差天数，任一为空返回 999。"""
    if not a or not b:
        return 999
    try:
        from datetime import date
        ya, ma, da = (int(x) for x in a.split("-")[:3])
        yb, mb, db = (int(x) for x in b.split("-")[:3])
        return abs((date(ya, ma, da) - date(yb, mb, db)).days)
    except Exception:
        return 999


def _side(ev: dict, roles: set[str]) -> set[str]:
    return {value for role, value in ev["args"] if role in roles and value}


def _norm_names(names: set[str]) -> set[str]:
    return {norm(name) for name in names if norm(name)}


def names_compatible(left: set[str], right: set[str]) -> bool:
    """整串相等，或较短的一边不少于两字且包含在较长的一边里。"""
    aa, bb = _norm_names(left), _norm_names(right)
    if aa & bb:
        return True
    for one in aa:
        for other in bb:
            short, long_ = (one, other) if len(one) <= len(other) else (other, one)
            if len(short) >= 2 and short in long_:
                return True
    return False


def agent_countries(ev: dict) -> set[str]:
    out: set[str] = set()
    for name in _side(ev, AGENT_ROLES):
        out |= countries_of(name, ev["belong"], ev["aff"], ev["country_names"])
    return out


def score_pair(a: dict, b: dict) -> tuple[float, dict]:
    """给两个事件打分。没有发生日的不进候选；地点冲突直接否决。"""
    if a["type"] != b["type"]:
        return 0.0, {}
    if a["subtype"] and b["subtype"] and a["subtype"] != b["subtype"]:
        return 0.0, {}
    if not a.get("time") or not b.get("time"):
        return 0.0, {}
    gap = day_gap(a["time"], b["time"])
    if gap > DAY_TOLERANCE:
        return 0.0, {}

    loc_a, loc_b = _side(a, {LOCATION_ROLE}), _side(b, {LOCATION_ROLE})
    loc_ok = bool(loc_a) and bool(loc_b) and names_compatible(loc_a, loc_b)
    if loc_a and loc_b and not loc_ok:
        return 0.0, {"veto": "location", "gap": gap}

    agent_a, agent_b = _side(a, AGENT_ROLES), _side(b, AGENT_ROLES)
    same_agent = bool(agent_a) and agent_a == agent_b
    countries = agent_countries(a) & agent_countries(b)
    same_country = bool(countries)
    obj_overlap = names_compatible(_side(a, OBJECT_ROLES), _side(b, OBJECT_ROLES))
    text_sim = jaccard(a["bigrams"], b["bigrams"])

    score = 0.0
    if same_agent:
        score += 0.50
    elif same_country:
        score += 0.20
    if obj_overlap:
        score += 0.18
    score += text_sim * 0.30
    if gap == 0:
        score += 0.08
    elif gap <= DAY_TOLERANCE:
        score += 0.04
    anchored = same_country and loc_ok
    if anchored:
        score += 0.10

    return min(score, 1.0), {
        "text_sim": round(text_sim, 3),
        "same_agent": same_agent,
        "same_country": same_country,
        "countries": sorted(countries),
        "target_overlap": obj_overlap,
        "anchored": anchored,
        "gap": gap,
    }


def build_clusters(events: list[dict], threshold: float = 0.62) -> list[list[dict]]:
    """按类型分组后两两比对，用并查集合并。"""
    by_type: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        by_type[e["type"]].append(e)

    parent: dict[str, str] = {e["eid"]: e["eid"] for e in events}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: str, y: str) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    pairs = []
    for typ, group in by_type.items():
        # 按时间排序，只比邻近的，避免 O(n^2)
        group = sorted(group, key=lambda e: e["time"] or "")
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                if day_gap(a["time"], b["time"]) > DAY_TOLERANCE:
                    continue
                if a["doc"] == b["doc"]:
                    continue
                s, detail = score_pair(a, b)
                if s >= threshold:
                    union(a["eid"], b["eid"])
                    pairs.append((s, a["eid"], b["eid"], detail))

    clusters: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        clusters[find(e["eid"])].append(e)
    return list(clusters.values()), pairs


def merge_cluster(cluster: list[dict]) -> dict:
    """把一个簇合并成一条事件。

    事件文本取最长的那条（信息最全），论元取并集，
    文档列表与报道数记下来，用于「被多少家媒体报道」。
    """
    cluster = sorted(cluster, key=lambda e: -len(e["text"]))
    main = cluster[0]
    docs = []
    for e in cluster:
        if e["doc"] not in docs:
            docs.append(e["doc"])

    # 论元按 (角色, 值) 去重，保留首次出现
    args: list[tuple[str, str]] = []
    seen = set()
    for e in cluster:
        for pair in e["args"]:
            if pair in seen:
                continue
            seen.add(pair)
            args.append(pair)

    return {
        "eid": main["eid"],
        "text": main["text"],
        "event_type": main["type"],
        "subtype": main["subtype"],
        "trigger": main["trigger"],
        "time": main["time"],
        "time_raw": main["time_raw"],
        "arguments": [{"role": r, "text": t} for r, t in args],
        "docs": docs,
        "doc_titles": [e["doc_title"] for e in cluster],
        "mentions": len(cluster),
        "variants": [e["text"] for e in cluster],
    }


def run(src: Path, threshold: float) -> tuple[list[dict], dict]:
    rows = load(src)
    events = collect_events(rows)
    clusters, pairs = build_clusters(events, threshold)
    merged = [merge_cluster(c) for c in clusters]
    stat = {
        "docs": len(rows),
        "events_raw": len(events),
        "events_merged": len(merged),
        "clusters_multi": sum(1 for c in clusters if len(c) > 1),
        "merged_away": len(events) - len(merged),
        "pairs": len(pairs),
    }
    return merged, stat


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="事件共指消解")
    ap.add_argument("--src", default=str(DATA / "extract" / "kgv10_huanqiu_mil_2026-01.jsonl"))
    ap.add_argument("--out", default="")
    ap.add_argument("--threshold", type=float, default=0.62)
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--show", type=int, default=0, help="打印前 N 个多报道事件")
    a = ap.parse_args(argv)

    merged, stat = run(Path(a.src), a.threshold)
    print(json.dumps(stat, ensure_ascii=False, indent=2))

    multi = [m for m in merged if m["mentions"] > 1]
    multi.sort(key=lambda m: -m["mentions"])
    print(f"\n被多篇报道的事件 {len(multi)} 个")
    if a.show:
        for m in multi[: a.show]:
            print(f"\n[{m['mentions']} 篇] {m['text'][:60]}")
            print(f"  类型 {m['event_type']}·{m['subtype']}　时间 {m['time']}")
            print(f"  报道: {', '.join(t[:24] for t in m['doc_titles'][:4])}")
            arg_txt = ", ".join(
                "{}={}".format(x["role"], x["text"][:16]) for x in m["arguments"][:6]
            )
            print(f"  论元: {arg_txt}")

    if a.out:
        out = Path(a.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as g:
            for m in merged:
                g.write(json.dumps(m, ensure_ascii=False) + "\n")
        print(f"\n已写 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
