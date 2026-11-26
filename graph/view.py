"""事件图谱的实用视图。

页面在 graph/view.html。态势聚合直接写进页面，整张图谱另存成同目录的
sitrep-data.json，打开页面后再取，避免首屏解析几十兆。

    python3 -m graph.view
    python3 -m graph.view --src data/graph/sitrep.json
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

from extract.place_ll import PLACE_LL

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
TEMPLATE = Path(__file__).with_name("view.html")

# 参与「谁和谁互动」的角色。页面里用 __(ACTOR_ROLES)__ 引用。
ACTOR_ROLES = (
    "打击方", "受击方", "拦截方", "袭击方", "控制方", "发射方",
    "部署方", "表态方", "甲方", "乙方", "援助方", "受援方", "施动方", "主体",
)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="图谱实用视图")
    ap.add_argument("--src", default=str(DATA / "graph" / "sitrep.json"))
    ap.add_argument("--out", default=str(DATA / "graph" / "sitrep.html"))
    ap.add_argument("--deploy", default=str(DATA / "reports" / "deploy_view.json"),
                    help="兵力投向视图聚合结果，缺省读 data/reports/deploy_view.json")
    ap.add_argument("--strike", default=str(DATA / "reports" / "strike_view.json"),
                    help="打击态势视图聚合结果，缺省读 data/reports/strike_view.json")
    a = ap.parse_args(argv)

    graph = json.loads(Path(a.src).read_text(encoding="utf-8"))
    for e in graph["edges"]:
        e.pop("evidence", None)
    # 页面不读这些字段。events 与 nodes 里的事件重复，去掉能少传几兆。
    graph.pop("events", None)
    for n in graph["nodes"]:
        n.pop("aliases", None)
        n.pop("literals", None)
        n.pop("time_raw", None)

    # 两个态势视图是独立聚合产物，缺失时页面显示提示而不是报错
    def _load_optional(path: str) -> dict:
        p = Path(path)
        if not p.is_file():
            print(f"[warn] 未找到 {p}，页面该视图将为空")
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    deploy = _load_optional(a.deploy)
    strike = _load_optional(a.strike)

    html = TEMPLATE.read_text(encoding="utf-8")
    html = (html
            .replace("__(TITLE)__", "军事事件图谱")
            .replace("__(GRAPH_URL)__", "sitrep-data.json")
            .replace("__(DEPLOY)__", json.dumps(deploy, ensure_ascii=False))
            .replace("__(STRIKE)__", json.dumps(strike, ensure_ascii=False))
            .replace("__(PLACES)__", json.dumps(
                {k: [v[0], v[1]] for k, v in PLACE_LL.items()}, ensure_ascii=False))
            .replace("__(ACTOR_ROLES)__", json.dumps(list(ACTOR_ROLES), ensure_ascii=False)))
    leftover = [k for k in ("__(TITLE)__", "__(GRAPH_URL)__", "__(DEPLOY)__",
                            "__(STRIKE)__", "__(PLACES)__", "__(ACTOR_ROLES)__") if k in html]
    if leftover:
        raise SystemExit(f"页面仍有未替换的占位符：{', '.join(leftover)}")

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    data_path = out.with_name("sitrep-data.json")
    data_path.write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
    out.write_text(html, encoding="utf-8")
    print(f"已生成 {out}（{out.stat().st_size/1024:.0f} KB）")
    print(f"已生成 {data_path}（{data_path.stat().st_size/1024/1024:.1f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
