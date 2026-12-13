"""发布：把某个节点的这一轮产出落成静态文件（atom + 可读页）。

**为什么不是一个节点**：每个节点本来就有 `/feed/<图 id>/<节点 id>.atom`（现场渲染），
所以「能订阅」不需要图里多一环。真正需要的是一个**动作**：把某份产物导出成能被
反代/CDN 直接托管的文件、或者留一份备份——那就用 `feedgraph publish --node <id>`。

组合规则跟现场 feed、节点页面共用 `emit.compose_entry`：同一份产物导出成文件，
和点开网页看到的必须是同一个东西。
"""
from __future__ import annotations

import datetime as dt
import pathlib

from .emit import compose_entry, entry_from_row, feed_icon, feed_meta, write_outputs
from .graph import Graph
from .labels import source_of
from .paths import node_out, root
from .site import base_url


def publish(graph_path: pathlib.Path | str, node_id: str,
            rows: list[dict] | None = None, now: dt.datetime | None = None) -> dict:
    """把 `node_id` 的产出发布到 `out/<图 id>/<节点 id>/`。

    `rows` 不传就读这次运行留下的快照（`data/preview/<图 id>/<节点 id>.json`）——
    「发布」读的是**已经跑出来的东西**，不触发一次运行（那会花钱，而且要等）。
    """
    graph_path = pathlib.Path(graph_path)
    graph = Graph.load(graph_path)
    node = graph.nodes.get(node_id)
    if node is None:
        raise ValueError(f"这张图里没有节点 {node_id}")

    if rows is None:
        rows = _snapshot_rows(graph.id, node_id)
    if not rows:
        raise ValueError(f"{node_id} 还没跑过，没有可以发布的产出（先运行一次）")

    recs = [compose_entry(entry_from_row(r)) for r in rows]
    recs.sort(key=lambda r: r["published"], reverse=True)
    show = source_of(node_id, node.type, node.name, node.params or {})
    meta = feed_meta(title=f"{graph.name} · {show}", base=base_url(),
                     graph_id=graph.id, node_id=node_id, icon=feed_icon(recs))
    rep = write_outputs(node_out(graph.id, node_id), meta, recs, now or dt.datetime.now(dt.UTC))
    return {**rep, "graph": graph.id, "node": node_id, "entries": len(recs)}


def _snapshot_rows(graph_id: str, node_id: str) -> list[dict]:
    import json

    f = root() / "data" / "preview" / graph_id / f"{node_id}.json"
    if not f.is_file():
        return []
    try:
        rows = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return rows if isinstance(rows, list) else []