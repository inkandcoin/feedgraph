"""sink.rss：把这一轮产出正式发布成一条 Atom feed + 可读页。

**为什么又有了发布节点**：每个节点的 `/feed/<图>/<节点>.atom` 是**上次运行产物的只读视图**
（调试、细分订阅都用得上），但它没有「哪条是正式产品」这层意思。`sink.rss` 是显式声明：
把接进来的产物写成静态文件，标题、副标题、图标都是正式的——读者订这一条就够了。

它不产生 payload、不改条目，只是把 `FeedDoc` 落盘；下游拿到的还是原样条目。
所以边的契约、`entry_hash`、缓存身份全都不动——这是「加一个节点」，不是「换一套引擎」。

和 `feedgraph publish` 的关系：同一套 `emit.compose_entry` + `write_outputs`，
区别只是 publish 是**人主动跑的一次动作**，sink.rss 是**图里每次运行自动做的事**。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib

from ..contract import Entry
from ..emit import SUBTITLE, compose_entry, feed_icon, feed_meta, html_page, write_outputs
from ..graphs import path_of
from ..node import Ctx, Sink, register
from ..paths import node_out
from ..site import base_url


def _prev_items(path: pathlib.Path) -> dict[str, tuple[str, str]]:
    """上一次写下的 `feed.json` → `{id: (标题, 正文)}`。

    这是「出口这一轮到底变了什么」的唯一可靠依据：条目的 `updated` 只在重推时变，
    重新翻译并不会动它——那样「译文改进了」会被当成「没变」。
    """
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for it in doc.get("items") or []:
        if isinstance(it, dict) and it.get("id"):
            out[str(it["id"])] = (str(it.get("title") or ""),
                                  str(it.get("content_html") or ""))
    return out


@register
class SinkRSS(Sink):
    type = "sink.rss"
    LABEL = "RSS 发布"
    SCHEMA = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "default": ""},       # 空 = 用图名
            "subtitle": {"type": "string", "default": ""},    # 空 = emit.SUBTITLE
            "icon": {"type": "string", "default": ""},        # 空 = 上游 feed 图标（一致才沿用）
            # 顺手再写一份**按日**的可读页（`d/<日期>.html`）：日报型栏目一天一篇，
            # 每篇的地址要固定（跟桶走），否则改一次参数就把往期链接换成死链。
            # 默认关：老图的行为一个字节都不变。
            "daily_page": {"type": "boolean", "default": False},
            # 本轮 0 条时怎么办。`write` = 照常写一份空 feed（老行为，一个字节不变）；
            # `keep` = 什么都不动，上一版产物继续在线。日报型图该用 keep：源全挂/选不出稿
            # 那一轮把读者的订阅写成空的，是比「今天没更新」严重得多的事故。
            "on_empty": {"type": "string", "default": "write",
                         "enum": ["write", "keep"]},
        },
    }
    # 这两个只影响「这一轮写成什么」，不影响产物内容
    DISPLAY_ONLY = ("subtitle", "on_empty")

    def emit(self, ctx: Ctx, entries: list[Entry]) -> dict:
        if not entries and self.params.get("on_empty") == "keep":
            # 不回落到旧条目：那是 `batch.recent` 的职责（它本来就该把往期捧着）。
            # 这里只做一件事——不覆盖。
            ctx.say("本轮 0 条：保留上一版产物，没有覆盖（on_empty=keep）")
            return {"skipped": "empty", "entries": 0}
        # 局部 import：graph.py 顶部会 import 所有节点，模块级 import Graph 会成环
        from ..graph import Graph
        graph = Graph.load(path_of(ctx.graph_id))
        title = (self.params.get("title") or "").strip() or graph.name
        subtitle = (self.params.get("subtitle") or "").strip() or SUBTITLE
        icon = (self.params.get("icon") or "").strip()

        recs = [compose_entry(e) for e in entries]
        recs.sort(key=lambda r: r["published"], reverse=True)

        # 跟上一次落盘的产物比：新增几条、有几条内容变了
        prev = _prev_items(node_out(ctx.graph_id, ctx.node_id) / "feed.json")
        self._out_new = sum(1 for r in recs if r["id"] not in prev)
        self._out_changed = sum(
            1 for r in recs
            if r["id"] in prev and (r["title"], r["body_html"]) != prev[r["id"]])
        meta = feed_meta(title=title, base=base_url(),
                         graph_id=ctx.graph_id, node_id=ctx.node_id,
                         icon=icon or feed_icon(recs))
        rep = write_outputs(node_out(ctx.graph_id, ctx.node_id), meta, recs,
                            ctx.now or dt.datetime.now(dt.UTC), subtitle=subtitle)
        ctx.say(f"已发布 {len(recs)} 条 → {rep['atom']}")
        if self.params.get("daily_page"):
            # 桶 = 这一趟的日期（容器里 TZ=Asia/Shanghai）；slug 只跟桶走，不跟参数链走，
            # 所以改提示词/换模型都不会让往期链接 404。
            day = (ctx.now or dt.datetime.now(dt.UTC)).astimezone().date().isoformat()
            d = node_out(ctx.graph_id, ctx.node_id) / "d"
            d.mkdir(parents=True, exist_ok=True)
            page = html_page(title, f"{len(recs)} 篇 · {day}", recs)
            (d / f"{day}.html").write_text(page, encoding="utf-8")
            rep["daily"] = str(d / f"{day}.html")
            ctx.say(f"按日页面 → {rep['daily']}")
        return {**rep, "title": title, "subtitle": subtitle}

    def emitted(self) -> tuple[int, int]:
        return getattr(self, "_out_new", 0), getattr(self, "_out_changed", 0)

    @classmethod
    def feed_title(cls, graph_name: str, params: dict) -> str:
        """给现场渲染的 `.atom` 用：和落盘那份必须是同一个标题。"""
        return (params.get("title") or "").strip() or graph_name

    @classmethod
    def feed_subtitle(cls, params: dict) -> str:
        return (params.get("subtitle") or "").strip() or SUBTITLE
