"""因果候选的人工打分。

在现有抽取结果上列出规则筛出的全部因果候选，并标上上次模型有没有把它
写入因果边。人只判一件事：原文是否主张 A 导致了 B。不判军事上是否真成立。

    python3 -m eval.causal_check
    # 把 data/eval/causal_check.md 里的 [ ] 改成 [x] 或 [-]
    python3 -m eval.causal_check --score data/eval/causal_check.md
    # 只用正文日历日重筛，对照已有标注，不覆盖判定文件
    python3 -m eval.causal_check --occur data/eval/causal_check.md

[x] 原文主张 A 导致 B。[-] 原文没有这种主张。先标「上次已写入」的几条，
就能算出当前因果边的精确率；108 条都标完，才有召回率。
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Optional

from extract.event_links import causal_candidates, collect, day_diff, load
from graph.time import occur_day

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
DEFAULT_SRC = DATA / "extract" / "kgv15_huanqiu_mil_2026-01.jsonl"
DEFAULT_LINKS = DATA / "extract" / "event_links_kgv15.jsonl"
DEFAULT_OUT = DATA / "eval" / "causal_check.md"

HEADER = """# 因果候选人工判定

**判什么**：原文是否主张「A 导致了 B」。军事上是否真成立，不在这次判定里。

算主张的：原文写了回应、报复、导致、因此、为回应，并且指的就是这两件事。
不算主张的：只是时间挨着、像报复、同一件事的另一种说法、同一行动的不同阶段、两篇都出现了同一个国家。

**怎么标**：把 `- [ ]` 改成 `- [x]`（主张）或 `- [-]`（不主张）。

先标「上次已写入」的条目，得到当前 8 条因果边的精确率。全部标完，才算召回率。上次没写入的，可能是模型判了无关，也可能是当次没留下记录，这里不再区分。
"""


def clip(text: str, n: int = 180) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n] + "…"


def saved_causal(path: Path) -> dict[tuple, dict]:
    if not path.is_file():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("rel") != "causal":
            continue
        key = (row.get("from_doc"), row.get("from_text"), row.get("to_doc"), row.get("to_text"))
        out[key] = row
    return out


def build_items(src: Path, links: Path) -> list[dict]:
    rows = load(src)
    events, docs = collect(rows)
    prev = saved_causal(links)
    items = []
    for a, b, common in causal_candidates(events):
        key = (a["doc"], a["text"], b["doc"], b["text"])
        hit = prev.get(key)
        da, db = docs.get(a["doc"]) or {}, docs.get(b["doc"]) or {}
        items.append({
            "kept": hit is not None,
            "confidence": (hit or {}).get("confidence") or "",
            "reason": (hit or {}).get("reason") or "",
            "days": day_diff(a["time"], b["time"]),
            "a": a,
            "b": b,
            "common": common,
            "a_title": da.get("title") or "",
            "b_title": db.get("title") or "",
            "a_body": clip(da.get("body") or ""),
            "b_body": clip(db.get("body") or ""),
        })
    items.sort(key=lambda x: (not x["kept"], x["a"]["time"], x["b"]["time"], x["a"]["text"]))
    return items


def render(items: list[dict]) -> str:
    kept = sum(1 for x in items if x["kept"])
    lines = [HEADER, f"候选 {len(items)} 对，其中上次已写入因果边 {kept} 条。", ""]
    for i, x in enumerate(items, 1):
        a, b = x["a"], x["b"]
        flag = "上次已写入" if x["kept"] else "上次未写入"
        conf = f"，{x['confidence']}" if x["confidence"] else ""
        lines.append(f"### {i}. {flag}{conf}")
        lines.append(f"<!-- model:{'kept' if x['kept'] else 'miss'} -->")
        lines.append("- [ ] 主张")
        lines.append("")
        lines.append(f"**A** {a['time']} {a['type']}·{a['subtype'] or '-'}　相隔 {x['days']} 天")
        lines.append(f"{a['text']}")
        lines.append(f"**B** {b['time']} {b['type']}·{b['subtype'] or '-'}")
        lines.append(f"{b['text']}")
        lines.append(f"**共享** {x['common']}")
        lines.append(f"**A稿** {x['a_title']}")
        lines.append(f"> {x['a_body']}")
        lines.append(f"**B稿** {x['b_title']}")
        lines.append(f"> {x['b_body']}")
        if x["reason"]:
            lines.append(f"**模型** {x['reason']}")
        lines.append("")
    return "\n".join(lines)


def load_marks(path: Path) -> dict[tuple[str, str], tuple[bool, Optional[bool]]]:
    """(A文本, B文本) → (上次是否写入, 主张与否；未标为 None)。"""
    text = path.read_text(encoding="utf-8")
    blocks = re.split(r"(?=^### )", text, flags=re.M)
    out = {}
    for block in blocks:
        if not block.startswith("###"):
            continue
        am = re.search(r"^\*\*A\*\* .+\n(.+)$", block, re.M)
        bm = re.search(r"^\*\*B\*\* .+\n(.+)$", block, re.M)
        if not am or not bm:
            continue
        kept = "<!-- model:kept -->" in block
        mark = re.search(r"^- \[([ xX\-])\]", block, flags=re.M)
        gold = None
        if mark and mark.group(1) != " ":
            gold = mark.group(1).lower() == "x"
        out[(am.group(1).strip(), bm.group(1).strip())] = (kept, gold)
    return out


def with_occur_time(rows: list[dict], events: list[dict]) -> list[dict]:
    """用时间短语里的日历日替换 time_norm。当天、随后、见报日回填的日期清空。"""
    raws = {}
    pubs = {}
    for row in rows:
        doc = row.get("doc_id") or ""
        pubs[doc] = row.get("publish_time") or ""
        for ev in row.get("events") or []:
            raws[(doc, ev.get("text"))] = ev.get("raw_time") or ""
    out = []
    for e in events:
        raw = raws.get((e["doc"], e["text"]), "")
        pub = pubs.get(e["doc"], "")
        day = occur_day(raw, pub)
        copied = dict(e)
        copied["time"] = day
        copied["raw"] = raw
        copied["norm"] = e["time"]
        copied["pub"] = (pub or "")[:10]
        out.append(copied)
    return out


def _why_dropped(a: dict, b: dict) -> str:
    if not a["time"] or not b["time"]:
        missing = []
        if not a["time"]:
            missing.append("A")
        if not b["time"]:
            missing.append("B")
        return "、".join(missing) + "没有日历日"
    d = day_diff(a["time"], b["time"])
    if d < 0:
        return f"发生日倒过来了（{a['time']} → {b['time']}）"
    if d > 3:
        return f"发生日相隔 {d} 天，超出 3 天"
    return "仍应留下"


def occur_rescore(src: Path, marked: Path) -> int:
    rows = load(src)
    events, _docs = collect(rows)
    marks = load_marks(marked)
    old = {(a["text"], b["text"]): (a, b) for a, b, _c in causal_candidates(events)}
    timed = with_occur_time(rows, events)
    by_text = {(e["doc"], e["text"]): e for e in timed}
    new = {(a["text"], b["text"]): (a, b) for a, b, _c in causal_candidates(timed)}

    def side(ev: dict) -> dict:
        return by_text[(ev["doc"], ev["text"])]

    stayed = [k for k in old if k in new]
    dropped = [k for k in old if k not in new]
    fresh = [k for k in new if k not in old]

    kept_stay = [k for k in stayed if marks.get(k, (False, None))[0]]
    kept_drop = [k for k in dropped if marks.get(k, (False, None))[0]]
    tp = sum(1 for k in kept_stay if marks.get(k, (False, None))[1] is True)
    fp = sum(1 for k in kept_stay if marks.get(k, (False, None))[1] is False)
    gold_stay = [k for k in stayed if marks.get(k, (False, None))[1] is True]
    gold_drop = [k for k in dropped if marks.get(k, (False, None))[1] is True]

    print(f"原候选 {len(old)} 对，发生日重筛后 {len(new)} 对")
    print(f"留下 {len(stayed)}，退出 {len(dropped)}，新进入 {len(fresh)}（新进入的没有旧标注）")
    judged = tp + fp
    print(f"上次写入且仍留下 {len(kept_stay)} 条，其中主张 {tp}，不主张 {fp}")
    if judged:
        print(f"精确率 {tp / judged:.1%}（{tp}/{judged}）")
    else:
        print("精确率还算不出：上次写入的边都已退出")
    print(f"原判定为主张的 {len(gold_stay) + len(gold_drop)} 条，留下 {len(gold_stay)}，退出 {len(gold_drop)}")
    print("退出的上次写入：")
    for k in kept_drop:
        a, b = old[k]
        aa, bb = side(a), side(b)
        gold = marks.get(k, (False, None))[1]
        flag = "主张" if gold else "不主张"
        print(f"- [{flag}] {_why_dropped(aa, bb)}")
        print(f"  A raw={aa['raw'] or '∅'} norm={aa['norm']} occur={aa['time'] or '∅'} pub={aa['pub']}")
        print(f"  B raw={bb['raw'] or '∅'} norm={bb['norm']} occur={bb['time'] or '∅'} pub={bb['pub']}")
    if kept_stay:
        print("留下的上次写入：")
        for k in kept_stay:
            a, b = new[k]
            gold = marks.get(k, (False, None))[1]
            flag = "主张" if gold else "不主张"
            print(f"- [{flag}] {a['time']} → {b['time']}　{a['text'][:40]}")
    return 0


def score(path: Path) -> int:
    text = path.read_text(encoding="utf-8")
    blocks = re.split(r"(?=^### )", text, flags=re.M)
    tp = fp = fn = tn = pending_kept = pending_miss = 0
    for block in blocks:
        if not block.startswith("###"):
            continue
        kept = "<!-- model:kept -->" in block
        mark = re.search(r"^- \[([ xX\-])\]", block, flags=re.M)
        if not mark or mark.group(1) == " ":
            if kept:
                pending_kept += 1
            else:
                pending_miss += 1
            continue
        gold = mark.group(1).lower() == "x"
        if kept and gold:
            tp += 1
        elif kept and not gold:
            fp += 1
        elif (not kept) and gold:
            fn += 1
        else:
            tn += 1
    judged_pos = tp + fp
    gold_pos = tp + fn
    print(f"上次写入且已判定 {judged_pos} 条，其中主张 {tp}，不主张 {fp}")
    if judged_pos:
        print(f"精确率 {tp / judged_pos:.1%}（{tp}/{judged_pos}）")
    else:
        print("精确率还算不出：先标「上次已写入」的条目")
    print(f"判定为主张 {gold_pos} 条，其中上次写入 {tp}，上次未写入 {fn}")
    if gold_pos:
        print(f"召回率 {tp / gold_pos:.1%}（{tp}/{gold_pos}）")
    else:
        print("召回率还算不出：需要把候选都标完，且至少有一条主张")
    print(f"未标：已写入 {pending_kept}，未写入 {pending_miss}；判定为不主张且上次也未写入 {tn}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="因果候选人工判定")
    ap.add_argument("--src", default=str(DEFAULT_SRC))
    ap.add_argument("--links", default=str(DEFAULT_LINKS))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--score", default="", help="回收判定文件，算精确率和召回率")
    ap.add_argument("--occur", default="", help="只用正文日历日重筛，对照已有判定，不覆盖该文件")
    a = ap.parse_args(argv)
    if a.occur:
        return occur_rescore(Path(a.src), Path(a.occur))
    if a.score:
        return score(Path(a.score))
    items = build_items(Path(a.src), Path(a.links))
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(items), encoding="utf-8")
    kept = sum(1 for x in items if x["kept"])
    print(f"已写 {out}（候选 {len(items)}，上次已写入 {kept}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
