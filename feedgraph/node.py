"""节点协议：一份 schema 同时驱动参数校验（今天）与画布表单（以后）。

四种节点，区别只有基数（这东西必须显式，不然 reduce 会伪装成 map）：
    Source  : ()          -> [Entry]        拉取
    Batch   : [Entry]     -> [Entry]        跨条目的纯函数（过滤/排序/去重）
    Map     : Entry       -> payload        逐条变换（翻译/摘要/分类），带派生缓存
    Sink    : [Entry]     -> 文件           出口

新增功能 = 注册一个节点类，绝不是往某个大类里加 if。
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any

from .contract import Entry

REGISTRY: dict[str, type[Node]] = {}

# `Map.apply_one` 的第三种返回（前两种：dict = 有产物；None = 这条不要了）：
# **这次没有产物，但条目要原样往下走，而且不写缓存。** 网络失败用它——下轮自然重试；
# 「这条不该处理」也用它——判断本身很便宜，不值得为它占一条缓存。
# 和 None 的区别是那次教训：抓不到正文时用 None 会让整条内容从 feed 里消失。
PASS = object()


def register(cls: type[Node]) -> type[Node]:
    if not cls.type:
        raise ValueError(f"{cls.__name__} 缺 type")
    if cls.type in REGISTRY:
        raise ValueError(f"节点类型重复注册: {cls.type}")
    REGISTRY[cls.type] = cls
    return cls


# ---------------------------------------------------------------- schema
_TYPES = {"string": str, "integer": int, "number": (int, float), "boolean": bool,
          "array": list, "object": dict}


def coerce_params(node_type: str, params: dict, schema: dict) -> dict:
    """按 schema 填默认值、校验类型、拒绝未知键。

    未知键必须报错：图里写错一个参数名，静默忽略比崩溃难查一个数量级。
    """
    props = schema.get("properties", {})
    out: dict[str, Any] = {}
    unknown = set(params) - set(props)
    if unknown:
        raise ValueError(f"[{node_type}] 未知参数: {sorted(unknown)}（可用: {sorted(props)}）")
    for key, spec in props.items():
        if key in params:
            v = params[key]
        elif "default" in spec:
            v = spec["default"]
        else:
            continue
        want = spec.get("type")
        if want and want in _TYPES and not isinstance(v, _TYPES[want]):
            raise TypeError(f"[{node_type}] 参数 {key} 期望 {want}，得到 {type(v).__name__}")
        if "enum" in spec and v not in spec["enum"]:
            raise ValueError(f"[{node_type}] 参数 {key} 只能是 {spec['enum']}")
        out[key] = v
    missing = [k for k in schema.get("required", []) if k not in out]
    if missing:
        raise ValueError(f"[{node_type}] 缺必填参数: {missing}")
    return out


@dataclass
class Ctx:
    node_id: str
    chain: str                      # 祖先链哈希（含本节点参数哈希）
    params: dict
    now: dt.datetime
    log: Any = None                 # callable(str)
    label: str = ""                 # 日志里怎么称呼它：有 name 用 name，否则用 id
    graph_id: str = ""              # 出口要知道自己属于哪张图：产物落在 out/<图 id>/<节点 id>/
    # 派生表（可选）：Map/Reduce 由执行器代管缓存；Batch 想自己记判定（比如过滤器的
    # 逐条 pass/block）就用它。不给也能跑，只是每次重新判断。
    derive: Any = None

    def say(self, msg: str) -> None:
        if self.log:
            self.log(f"[{self.label or self.node_id}] {msg}")


@dataclass
class Metrics:
    node_id: str = ""
    type: str = ""
    entries_in: int = 0
    entries_out: int = 0
    cache_hits: int = 0
    cache_miss: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    entries_new: int = 0      # 源：这一轮新入库几条
    out_new: int = 0          # 出口：新增几条
    out_changed: int = 0      # 出口：有几条内容变了
    seconds: float = 0.0
    note: str = ""

    def as_dict(self) -> dict:
        return dict(self.__dict__)


class Node:
    type: str = ""
    # 没起名字时给人看的短标签（「翻译」「取前几条」）。id 是生成的一串十六进制，
    # 直接显示那个等于没显示，所以每个节点类型自己声明一个。
    LABEL = ""
    # 值是「另一个节点的 id」的参数。画布把它们渲染成下拉（显示节点名字，值是 id）；
    # 存参数时也按「必须是自己的上游」校验——`body_from=780d9266` 这种手打一个 hex 太容易错。
    REF_PARAMS: tuple[str, ...] = ()
    SCHEMA: dict = {"type": "object", "properties": {}}
    # 影响输出的参数之外的杂项（显示名、颜色）不该进哈希——这个清单就是它们的位置
    DISPLAY_ONLY: tuple[str, ...] = ()

    def __init__(self, params: dict):
        self.params = params

    def param_hash_input(self) -> dict:
        return {k: v for k, v in self.params.items() if k not in self.DISPLAY_ONLY}

    # 子类实现各自那一支
    def produce(self, ctx: Ctx) -> list[Entry]:
        raise NotImplementedError

    def apply_batch(self, ctx: Ctx, entries: list[Entry]) -> list[Entry]:
        raise NotImplementedError

    def apply_one(self, ctx: Ctx, entry: Entry) -> dict | None:
        raise NotImplementedError

    def emit(self, ctx: Ctx, entries: list[Entry]) -> dict:
        raise NotImplementedError

    def usage(self) -> tuple[int, int]:
        """这一轮花了多少 token。默认 0；调模型的节点自己覆盖。"""
        return 0, 0

    def fresh(self) -> int:
        """这一轮**新入库**多少条。只有源节点有意义，默认 0。

        和 `entries_out` 的区别：源按 `days` 窗口读日志，输出的是窗口内全部条目；
        卡片上要的是「这次真的多了几条」，所以单独报一个。
        """
        return 0

    def emitted(self) -> tuple[int, int]:
        """出口这一轮写了多少：`(新增, 修改)`。只有 sink 有意义，默认 `(0, 0)`。

        「修改」= 同一条 id、但渲染出来的标题或正文变了（重译、摘要换了模型）。
        """
        return 0, 0


class Source(Node):
    pass


class Batch(Node):
    pass


class Map(Node):
    """逐条变换。`apply_one` 的返回值有三档，区别是「这条还留不留、要不要记住」：

    dict        → payload，会被塞进 `entry.derived[node_id]`，并写进派生表（原文永远不改）
    None        → 这条不要了（节点自己判断丢弃）
    ``PASS``    → 这次没有产物，条目**原样**往下走，而且**不写缓存**（网络失败下轮重试）
    """

    def usage(self) -> tuple[int, int]:
        return 0, 0


class Reduce(Node):
    """按桶综合：[Entry] → 一条新 Entry。

    和 Map 的区别不只是基数：Map 是「逐条改写」，Reduce 是「一次看完全部再下判断」。
    把 reduce 写成 map 再把结果拼起来，得到的是 20 句开头，不是综合。
    """

    def bucket_key(self, ctx: Ctx, entry: Entry) -> str:
        raise NotImplementedError

    def reduce(self, ctx: Ctx, members: list[Entry]) -> dict:
        raise NotImplementedError

    def usage(self) -> tuple[int, int]:
        return 0, 0

    def make_entry(self, ctx: Ctx, bucket: str, members: list[Entry], payload: dict) -> Entry:
        from .contract import entry_id
        from .llm import sha
        return Entry(
            id=entry_id("digest", f"{ctx.node_id}|{bucket}|{sha(*sorted(m.id for m in members))[:8]}"),
            source="digest",
            url=payload.get("url") or "",
            title=payload.get("title") or "综合",
            body=payload.get("body_html") or "",
            # 产物自己说了用什么语言就听它的（digest 可切目标语言）；老产物没有这个键
            lang=payload.get("lang") or "zh",
            published=max(m.published for m in members),
            fetched=ctx.now,
            author="FeedGraph", source_label="FeedGraph · 综合",
            derived={ctx.node_id: payload},
        )


class Sink(Node):
    pass


def canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def body_of(entry: Entry, node_id: str = "") -> str:
    """这一条用来处理的正文取自哪里。

    给了 `node_id` 就取那个上游节点的产物——视频/播客这类条目，原文只是一段几十词的描述，
    真正的正文在转录节点的 payload 里。

    **不给就沿连线自己推断**：`entry.derived` 是按执行顺序插进去的（上游在前、下游在后），
    所以「最后一份带正文的产物」就是这条链上离我最近的那份。链上一个带正文的都没有，
    才用 `entry.body`（原文）。

    为什么要推断而不是让人指定：绝大多数图里只有一个候选，让人填一个节点 id 是白问。
    真要指定（比如上游有翻译、这里偏偏要翻原文），把 `body_from` 填上就行。

    为什么不直接改写 `entry.body`：由 contract.py 定的「原文永不改写」是整张图的基础，
    破了它，`entry_hash` 就不再能回答「这条内容变没变」。
    """
    if node_id:
        payload = entry.derived.get(node_id) or {}
        return payload.get("body_html") or payload.get("text") or entry.body
    for payload in reversed(list(entry.derived.values())):
        body = payload.get("body_html") or payload.get("text")
        if body:
            return body
    return entry.body
