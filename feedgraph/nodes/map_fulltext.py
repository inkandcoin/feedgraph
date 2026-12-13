"""map.fulltext：RSS 只给了摘要，正文去文章页里拿。

**为什么是节点**：抓取失败怎么算、抓过没有、这轮花了多久、为什么这条没进来——
这四件事图里已经有了（派生表 / 计量 / 运行日志）。放到图外面去做，就得再造一份账本。

三条边界，每条都对应一个会静默出错的坑：

1. **原文永不改写**：结果进 `entry.derived[node_id]`，`entry.body` 还是 feed 里那段摘要。
   下游要正文就把 `body_from` 指向本节点（`filter.topn` / `map.translate` /
   `map.summarize` 都认这个参数）。
2. **抓不到不算丢**：网络失败 → 条目**原样**往下走、不写缓存，下轮自然重试（`PASS`）。
   宁可这轮读者看到摘要，也不要整条从 feed 里消失。
3. **不拿更短的换**：提到的东西必须比原文长（还要过 `min_chars`）才换。很多 feed
   本来就给全文，有些页面「正文区」认错了会返回一小段——两种情况下正确的动作都是
   **什么都不做**，而不是把好正文换成一段更烂的。

抓的是 `entry.url`，也就是 feed 自己说的地址——跟 `source.rss` 去抓你填的那个 feed 是同一份
信任，所以这里不再做「内网地址一律拒」那种假设：自托管的人会想让图去抓自己 LAN 上的站。
"""
from __future__ import annotations

from .. import fulltext
from ..blocks import plain
from ..contract import Entry
from ..fulltext import ENGINE_NAMES
from ..node import PASS, Ctx, Map, register

GROWTH = 1.1        # 至少比原文长 10% 才算「真的拿到了正文」，否则原文已经够了


@register
class MapFulltext(Map):
    type = "map.fulltext"
    LABEL = "获取全文"       # 没起名字时画布/日志/进度用这一行
    SCHEMA = {
        "type": "object",
        "properties": {
            # 提到的东西少于这么多字，就当没提到（短公告、纯图片页会落到这条）
            "min_chars": {"type": "integer", "default": 400},
            # 截断上限：一页 20 万字的小说会把下游的翻译账单变成事故，按块边界截
            "max_chars": {"type": "integer", "default": 40000},
            "timeout": {"type": "integer", "default": 20},
            "images": {"type": "boolean", "default": True},   # 正文里的图留不留
            # 谁来判断「哪一块是正文」，默认是自带的 lite（规则在我们手里，可以自己迭代）：
            #   lite         自带 readability-lite，纯 stdlib
            #   trafilatura  成熟库，多语种/语料最稳，怪页面更稳
            #   magic-html   中文新闻/论坛版式最准、最快，砍链接密集块也最狠
            # 名单跟 `fulltext.ENGINE_NAMES` 共用一份；选中的引擎没装 / 没抽出正文
            # 会自动回落到 lite，运行日志里会说清是谁干的
            "engine": {"type": "string", "default": ENGINE_NAMES[0],
                       "enum": list(ENGINE_NAMES)},
            # 空 = 用 FeedGraph 自己的 UA；有些站只放行浏览器 UA，留着这个口子
            "user_agent": {"type": "string", "default": ""},
        },
    }

    def param_hash_input(self) -> dict:
        # 后处理（尺寸规则 + 块模型）也是外部依赖：`fulltext.PIPELINE` 一变旧缓存必须重算。
        # 「用哪个引擎」不用写在这里——它是节点参数，本来就在链里。
        return {**super().param_hash_input(), "_pipeline": fulltext.PIPELINE}

    def apply_one(self, ctx: Ctx, entry: Entry) -> dict | object:
        url = (entry.url or "").strip()
        if not url.startswith(("http://", "https://")):
            ctx.say(f"没有可抓的地址，原样放行：{entry.title[:32]}")
            return PASS

        try:
            final, html = fulltext.fetch(url, timeout=self.params["timeout"],
                                         user_agent=self.params["user_agent"])
        except fulltext.FulltextError as e:
            ctx.say(f"抓不到（{e}），原样往下走，下轮再试：{url}")
            return PASS

        got = fulltext.extract(html, final, images=self.params["images"],
                               max_chars=self.params["max_chars"],
                               engine=self.params["engine"])
        old = len(plain(entry.body).strip())
        new = got["chars"]

        if new < self.params["min_chars"]:
            ctx.say(f"只提到 {new} 字（<{self.params['min_chars']}），用原文：{entry.title[:32]}")
            return {"engine": got["engine"], "chars": new, "fallback": "too-short"}
        if new <= old * GROWTH:
            ctx.say(f"提到 {new} 字，原文已有 {old} 字，用原文：{entry.title[:32]}")
            return {"engine": got["engine"], "chars": new, "fallback": "no-gain"}

        bits = [f"{new} 字（原文 {old}）", got["engine"]]
        if got["truncated"]:
            bits.append(f"截到 {self.params['max_chars']}")
        if got["images"]:
            bits.append(f"{got['images']} 图")
        ctx.say(" / ".join(bits) + f" ← {entry.title[:28]}")
        return {**got, "url": final, "original_chars": old}
