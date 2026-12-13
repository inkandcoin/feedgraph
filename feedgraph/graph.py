"""图：TOML 是真相，执行器只是读它。

为什么不是 YAML：stdlib 就有 tomllib，YAML 要 PyYAML。这个项目的一条底线是引擎零依赖，
用一条依赖换一个更熟悉的格式不划算。TOML 照样能 diff、能 review、能进 CI。

"""
from __future__ import annotations

import datetime as dt
import pathlib
import tomllib
from dataclasses import dataclass, field

from . import nodes as _nodes  # noqa: F401  import 即注册；graph 是唯一需要全量节点的地方
from .contract import Entry
from .derive import Derive, entry_hash
from .graphs import gid_of
from .llm import sha
from .node import (
    PASS,
    REGISTRY,
    Batch,
    Ctx,
    Map,
    Metrics,
    Reduce,
    Sink,
    Source,
    canonical,
    coerce_params,
)


def display_name(node: GNode, label: str = "") -> str:
    """节点在界面上叫什么。规则只有一份，在 `labels.py`；这里是引擎侧的入口。"""
    from .labels import of

    return of(node.id, node.type, node.name, label)


@dataclass
class GNode:
    id: str                     # 系统生成、不可改（见 ids.py）：引用、URL、目录名都靠它
    type: str
    params: dict = field(default_factory=dict)
    inputs: list[str] = field(default_factory=list)
    name: str = ""              # 人能改的那行字；空 = 回落到 label / 类型名 / id


def _add_node(nodes: dict[str, GNode], seen: set[str], raw: dict, where: str) -> None:
    nid = str(raw.get("id") or "").strip()
    if not nid:
        raise ValueError(f"{where} 里有个节点没写 id")
    if nid in nodes:
        raise ValueError(f"{where} 里节点 id 重复：{nid}")
    seen.add(nid)
    nodes[nid] = GNode(nid, str(raw.get("type") or ""), raw.get("params") or {},
                       list(raw.get("inputs") or []), str(raw.get("name") or "").strip())


class Graph:
    def __init__(self, name: str, nodes: dict[str, GNode], meta: dict | None = None,
                 gid: str = ""):
        self.name = name
        self.nodes = nodes
        self.meta = meta or {}
        # id 来自文件名：要进 URL、进 layout 文件名、进 preview 目录。
        # name 是给人看的中文标题，不能担这个责任（会重名、带空格）。
        self.id = gid or name
        self._validate()

    @classmethod
    def load(cls, path: pathlib.Path | str) -> Graph:
        p = pathlib.Path(path).expanduser().resolve()
        d = tomllib.loads(p.read_text())
        meta = dict(d.get("graph") or {})
        if isinstance(d.get("app"), dict):
            meta["app"] = dict(d["app"])
        nodes: dict[str, GNode] = {}
        seen: set[str] = set()
        for raw in d.get("node") or []:
            _add_node(nodes, seen, raw, where=p.name)
        # 身份优先读文件里的 `[graph] id`；手写的文件没写就回落到文件名
        return cls(meta.get("name", "graph"), nodes, meta, gid=gid_of(p))

    def _validate(self) -> None:
        for n in self.nodes.values():
            if n.type not in REGISTRY:
                raise ValueError(f"[{n.id}] 未知节点类型 {n.type}（已注册: {sorted(REGISTRY)}）")
            for up in n.inputs:
                if up not in self.nodes:
                    raise ValueError(f"[{n.id}] 输入 {up} 不存在")

    def topo(self) -> list[str]:
        order, state = [], {}

        def visit(nid: str) -> None:
            if state.get(nid) == "done":
                return
            if state.get(nid) == "visiting":
                raise ValueError(f"图里有环: {nid}")
            state[nid] = "visiting"
            for up in self.nodes[nid].inputs:
                visit(up)
            state[nid] = "done"
            order.append(nid)

        for nid in self.nodes:
            visit(nid)
        return order

    def upstream_of(self, nid: str) -> dict:
        """返回某个节点及其全部祖先（画布高亮、失效计算都要用）。"""
        seen = set()

        def walk(x: str) -> None:
            if x in seen:
                return
            seen.add(x)
            for up in self.nodes[x].inputs:
                walk(up)

        walk(nid)
        return {k: self.nodes[k] for k in seen}


def run(graph: Graph, derive: Derive, now: dt.datetime, log=print,
        overrides: dict[str, dict] | None = None,
        preview_dir: pathlib.Path | None = None,
        progress=None, labels: dict[str, str] | None = None) -> dict:
    """跑一趟图。`progress` 是可选的一个登记簿（`progress.Progress`），给画布看进度用。

    `labels` 是 {节点 id: 显示名}（`labels.graph_labels()`），只影响日志里怎么称呼它。
    不传就退回 id——日志难看一点，但不会错。
    """
    overrides = overrides or {}
    results: dict[str, list[Entry]] = {}
    chains: dict[str, str] = {}
    metrics: list[Metrics] = []
    ts = now.astimezone(dt.UTC).isoformat()

    for nid in graph.topo():
        g = graph.nodes[nid]
        cls = REGISTRY[g.type]
        raw_params = {**g.params, **overrides.get(nid, {})}
        params = coerce_params(g.type, raw_params, cls.SCHEMA)
        node = cls(params)

        chain = sha(g.type, canonical(node.param_hash_input()),
                    *[chains[u] for u in g.inputs])
        chains[nid] = chain
        ctx = Ctx(node_id=nid, chain=chain, params=params, now=now, log=log,
                  label=(labels or {}).get(nid) or display_name(g), graph_id=graph.id,
                  derive=derive)

        inputs: list[Entry] = []
        for u in g.inputs:
            inputs.extend(results.get(u, []))

        m = Metrics(node_id=nid, type=g.type, entries_in=len(inputs))
        t0 = dt.datetime.now()
        if progress is not None:
            progress.begin(nid, len(inputs))       # 源节点 total=0 → 不定进度

        try:
            if isinstance(node, Source):
                entries = node.produce(ctx)
            elif isinstance(node, Batch):
                entries = node.apply_batch(ctx, inputs)
            elif isinstance(node, Map):
                entries, m.cache_hits, m.cache_miss = _map_cached(
                    node, ctx, inputs, derive, ts, progress)
            elif isinstance(node, Reduce):
                entries, m.cache_hits, m.cache_miss = _reduce_cached(
                    node, ctx, inputs, derive, ts, progress)
            elif isinstance(node, Sink):
                m.note = repr(node.emit(ctx, inputs))[:120]
                entries = inputs
            else:
                raise TypeError(f"{g.type} 既不是 Source/Batch/Map/Sink")
        except Exception as e:
            if progress is not None:
                progress.fail(nid, f"{type(e).__name__}: {e}")
            raise

        m.entries_out = len(entries)
        m.seconds = (dt.datetime.now() - t0).total_seconds()
        m.tokens_in, m.tokens_out = node.usage()
        m.entries_new = node.fresh()
        m.out_new, m.out_changed = node.emitted()
        metrics.append(m)
        derive.record_run(ts, graph.id, nid, m.as_dict())   # 按 id：name 随便改
        results[nid] = entries
        if preview_dir is not None:
            _write_preview(preview_dir, nid, entries)
        if progress is not None:
            progress.finish(nid, m.entries_out, m.seconds)

    return {"metrics": metrics, "results": results, "chains": chains}


def _write_preview(preview_dir: pathlib.Path, node_id: str, entries: list[Entry]) -> None:
    """把每个节点的产出落成快照，供画布「看这一节点输出了什么」。

    这是**上一次运行的结果**，不是实时重算——看预览不该触发一次模型调用。
    """
    import json

    from .blocks import plain
    from .contract import cjk_count, word_count

    preview_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for e in entries:
        rows.append({
            "id": e.id, "source": e.source, "source_label": e.source_label,
            "url": e.url, "title": e.title, "kind": e.kind,
            "published": e.published.isoformat(), "lang": e.lang, "author": e.author,
            "fetched": e.fetched.isoformat(),
            "updated": e.updated.isoformat() if e.updated else None,
            "words": word_count(plain(e.body)),
            "cjk": cjk_count(plain(e.body)),
            "body": e.body[:200000],
            "derived": {k: v for k, v in e.derived.items() if isinstance(v, dict)},
        })
    (preview_dir / f"{node_id}.json").write_text(
        json.dumps(rows, ensure_ascii=False), encoding="utf-8")


def _reduce_cached(node: Reduce, ctx: Ctx, entries: list[Entry], derive: Derive,
                   ts: str, progress=None) -> tuple[list[Entry], int, int]:
    buckets: dict[str, list[Entry]] = {}
    for e in entries:
        buckets.setdefault(node.bucket_key(ctx, e), []).append(e)

    out, hits, miss = [], 0, 0
    # 分完桶才知道要综合几次：进度从「按条目」换成「按桶」
    if progress is not None:
        progress.expect(ctx.node_id, len([b for b in buckets.values()
                                          if len(b) >= node.min_items]))
    for bucket, members in sorted(buckets.items()):
        if len(members) < node.min_items:
            continue
        if progress is not None:
            progress.step(ctx.node_id)
        eh = sha(*sorted(entry_hash(e) for e in members))
        payload = derive.get(ctx.node_id, ctx.chain, bucket, eh)
        if payload is not None:
            hits += 1
        else:
            before = node.usage()
            payload = node.reduce(ctx, members)
            after = node.usage()
            miss += 1
            if payload is None:
                continue
            derive.put_raw(ctx.node_id, ctx.chain, bucket, eh, payload,
                           (after[0] - before[0], after[1] - before[1]), ts)
        out.append(node.make_entry(ctx, bucket, members, payload))
    return out, hits, miss


def _map_cached(node: Map, ctx: Ctx, entries: list[Entry], derive: Derive,
                ts: str, progress=None) -> tuple[list[Entry], int, int]:
    out, hits, miss = [], 0, 0
    for e in entries:
        if progress is not None:
            progress.step(ctx.node_id)
        eh = entry_hash(e)
        payload = derive.get(ctx.node_id, ctx.chain, e.id, eh)
        if payload is not None:
            hits += 1
        else:
            before = node.usage()
            payload = node.apply_one(ctx, e)
            after = node.usage()
            miss += 1
            if payload is PASS:        # 这次没算出来：条目原样过，不占缓存，下轮再来
                out.append(e)
                continue
            if payload is not None:
                derive.put(ctx.node_id, ctx.chain, e, eh, payload,
                           (after[0] - before[0], after[1] - before[1]), ts)
        if payload is None:            # 节点判定丢弃（如过滤失败项）
            continue
        child = e.copy_with_derived(ctx.node_id, payload)
        out.append(child)
    return out, hits, miss


def format_metrics(metrics: list[Metrics], labels: dict[str, str] | None = None) -> str:
    """跑完一趟的计量表。`labels` 给了就用名字当第一列（id 是生成的一串，认不出来）。"""
    labels = labels or {}
    head = f"{'node':<14}{'id':<10}{'type':<16}{'in':>5}{'out':>5}{'hit':>5}{'miss':>5}" \
           f"{'tok_in':>8}{'tok_out':>8}{'secs':>7}"
    rows = [head, "-" * len(head)]
    for m in metrics:
        name = labels.get(m.node_id) or m.node_id
        rows.append(f"{name[:12]:<14}{m.node_id:<10}{m.type:<16}{m.entries_in:>5}"
                    f"{m.entries_out:>5}{m.cache_hits:>5}{m.cache_miss:>5}"
                    f"{m.tokens_in:>8}{m.tokens_out:>8}{m.seconds:>7.1f}")
    return "\n".join(rows)
