"""全站订阅列表：**只有正式发布（sink 节点）的 feed**，每个最多几条预览。

中间节点当然也有 `/feed/<图>/<节点>.atom`，但那是调试视图——「这一轮产出了什么」，
只在画布上点节点时看得到，不在这里冒充产品。这里出现的东西，读者订了就不该后悔。

内容按 `emit.compose_entry` 的组合规则渲染，跟 sink 落盘的那份、跟阅读页都是同一套。

**为什么这个页面要动态生成**：令牌只存 sha256（`auth.py`），服务器**拼不出**带令牌的
订阅地址。所以页面只能把「路径」给你，令牌由浏览器那一侧加：粘贴已有的，或当场生成一条。
这样也顺带保证了一件事：令牌不会出现在任何落盘的文件里。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib

from . import site
from .blocks import plain
from .graph import Graph
from .labels import graph_labels
from .node import REGISTRY, Sink
from .paths import data

PREVIEW = 4          # 每个 feed 给几条预览


def _excerpt(html: str, n: int = 110) -> str:
    text = " ".join(plain(html or "").split())
    return text[:n] + ("…" if len(text) > n else "")


def _read_json(p: pathlib.Path) -> list[dict]:
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    return rows if isinstance(rows, list) else []


def _node_feeds(graph: Graph, skip: set[str], show: dict[str, str] | None = None) -> list[dict]:
    """只列**正式发布节点**（sink.*）：中间节点的调试 feed 留在画布上，不进这里。"""
    # 快照目录按图的 **id** 分（runner.py 写的是 `<id>`）。写成 name 过一次，
    # 后果是「名字和 id 不一样的新图，一条都列不出来」。
    pdir = data("preview") / graph.id
    out = []
    for nid in graph.topo():
        if nid in skip:
            continue
        n = graph.nodes[nid]
        if not issubclass(REGISTRY[n.type], Sink):
            continue
        rows = _read_json(pdir / f"{nid}.json")
        if not rows:
            continue
        rows.sort(key=lambda r: r.get("published") or "", reverse=True)
        out.append({
            "kind": "published", "id": nid, "title": (show or {}).get(nid) or nid, "node": nid,
            "path": site.node_feed_path(graph.id, nid),
            "json_path": site.node_feed_path(graph.id, nid, ".json"),
            "count": len(rows),
            "updated": max((r.get("published") or "") for r in rows),
            "entries": [{
                "title": rec["title"] or "（无标题）", "url": rec["url"] or "",
                "published": (r.get("published") or "")[:10],
                "excerpt": _excerpt(rec["body_html"])}
                for r, rec in ((r, _compose(r)) for r in rows[:PREVIEW])],
        })
    return out


def _compose(row: dict) -> dict:
    """快照行 → 读者看到的那份（标题、正文、摘要导语都在里面）。

    跟 `/feed/...atom`、节点页面、`feedgraph publish` 用的是同一个函数，别在这边再写一份
    简化版——那就又变成「同一个节点，订阅页和 feed 内容不一样」了。
    """
    from .emit import compose_entry, entry_from_row

    return compose_entry(entry_from_row(row))


def discover(graph_path: pathlib.Path) -> dict:
    """这张图的**正式发布**订阅地址：只有 sink 节点。

    `has_sink` 让页面能区分「没放发布节点」和「放了但还没跑」——两种空白不该说同一句话。
    """
    g = Graph.load(graph_path)
    # 标题一律用画布上那个名字（`labels.py` 一条规则），别把十六进制 id 露给读者
    show = graph_labels(g)
    nodes = _node_feeds(g, skip=set(), show=show)
    return {
        "graph": g.name,
        "graph_id": g.id,
        "generated_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "has_sink": any(issubclass(REGISTRY[n.type], Sink) for n in g.nodes.values()),
        "nodes": nodes,
        "total": sum(f["count"] for f in nodes),
    }
