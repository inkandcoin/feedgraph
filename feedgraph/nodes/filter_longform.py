"""filter.longform：长文闸。只判形态与长度，不判价值——价值判断是下一个节点的事。

为什么单列一个节点：这几条判据全是**规则**（纯文本词数、付费墙尾巴、非文章地址），
放进一个要求模型「值不值得译」的节点里，模型的判断就说不清是被规则挡的还是被它否的。
挡掉的每一条都要能说清是哪一道闸挡的。

四条闸，每条对应一种会让栏目掉价的东西：

    kind      视频、播客、划词片段——不是文章，翻出来也没法当「一篇长文」读
    paywall   正文尾部是固定那几行（`Read more` / `继续阅读`）：那是导语，不是全文
    短        `< 800 词`：机构札记、周报、图表笔记撑不起一整篇译文的篇幅
    非文章    github.com 这类地址是仓库/代码，落地页（路径是 `/`）也一样

第五件事是**跨源去重**（`dedupe`）：Longreads / 3 Quarks Daily / Literary Hub 这类聚合站
会把别人的文章再发一遍，于是同一篇经「原站」和「聚合站」各进一次，entry id 不同、guid 不同，
只有 canonical URL 或标题对得上。留正文更长的那份（聚合站常常只给导语）。
`< 800 词` 只在这里判，意味着上游必须先抓过正文（feed 里的 body 可能只是导语）。

**词数一定数纯文本**：`<p class="x">` 的标签和属性也算词，同一篇 8,432 → 实际 2,599。
"""
from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlsplit

from ..blocks import plain
from ..contract import Entry, canonical_url, cjk_count, text_size
from ..node import Batch, Ctx, body_of, register

# 付费墙在 feed 里的固定尾巴（Substack / 中文平台 / 各家自有实现）
PAYWALL_TAIL = ("Read more", "Continue reading", "继续阅读", "阅读全文", "阅读原文",
                "This post is for paid subscribers", "Subscribe to read")
TAIL_CHARS = 500          # 只在正文最后这么多字里找：正文中间出现「阅读全文」是正常的
# 标题去重只认「够长」的标题：短标题（Weekly Roundup / 每日观察）撞名不算同一篇。
# 中文标题信息密度高，按字数算门槛要低一截，否则「同一篇长文的两种来源」永远并不到一起去。
TITLE_KEY = 20
TITLE_KEY_CJK = 6

_PUNCT = re.compile(r"[\s\W_]+", re.U)


def title_key(title: str) -> str:
    """标题的比对键：去标点、压空白、小写。同一篇被两个 feed 转载时原样标题往往一致。"""
    return _PUNCT.sub("", (title or "").casefold())


@register
class FilterLongform(Batch):
    type = "filter.longform"
    LABEL = "长文闸"
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            "min_words": {"type": "integer", "default": 800},
            "max_words": {"type": "integer", "default": 30000},
            "max_age_days": {"type": "integer", "default": 3},
            # **排除**的形态，不是允许清单：Atom 的 `<category term>` 常常是主题标签
            # （apple / inflation / weekly），把它当成「形态」会把正经文章整批挡掉。
            "drop_kinds": {"type": "string",
                           "default": "video,podcast,excerpt,image,youtube,tweet"},
            "skip_hosts": {"type": "string", "default": "github.com,gist.github.com,gitlab.com"},
            "paywall_tail": {"type": "string", "default": ",".join(PAYWALL_TAIL)},
            # 跨源去重：同一篇经聚合站与原站各进一次时只留一份（正文更长的那份）
            "dedupe": {"type": "boolean", "default": True},
            "body_from": {"type": "string", "default": ""},     # 长度看哪个节点的正文
        },
    }

    def apply_batch(self, ctx: Ctx, entries: list[Entry]) -> list[Entry]:
        cutoff = ctx.now - dt.timedelta(days=int(self.params["max_age_days"]))
        drop = {k.strip().lower() for k in (self.params["drop_kinds"] or "").split(",") if k.strip()}
        hosts = {h.strip().lower() for h in (self.params["skip_hosts"] or "").split(",") if h.strip()}
        tails = [t.strip().lower() for t in (self.params["paywall_tail"] or "").split(",")
                 if t.strip()]

        kept: list[tuple[Entry, int]] = []      # (条目, 纯文本词数)：去重时要比长短
        why_count, examples = {}, []
        for e in sorted(entries, key=lambda x: x.published, reverse=True):
            text = plain(body_of(e, self.params["body_from"]))
            words = text_size(text)
            parts = urlsplit(e.url or "")
            host = (parts.hostname or "").lower()
            path = (parts.path or "").strip("/")
            tail = " ".join(text[-TAIL_CHARS:].split()).lower()

            reason = ""
            if drop and (e.kind or "").strip().lower() in drop:
                reason = f"kind:{e.kind}"
            elif e.published < cutoff:
                reason = "too-old"
            elif host in hosts or (host.endswith(".github.com") if host else False):
                reason = "repo"
            elif not path or path in ("index.html", "index.htm"):
                reason = "landing"
            elif any(t in tail for t in tails):
                reason = "paywall"
            elif words < self.params["min_words"]:
                reason = f"short({words}w)"
            elif words > self.params["max_words"]:
                reason = f"over-long({words}w)"

            if reason:
                key = reason.split("(")[0]
                why_count[key] = why_count.get(key, 0) + 1
                if len(examples) < 6:
                    examples.append((reason, e.title))
            else:
                kept.append((e, words))

        if self.params["dedupe"]:
            kept, dups = self._dedupe(kept)
            if dups:
                why_count["dup"] = dups

        for reason, title in examples:
            ctx.say(f"挡掉 {reason:<18} {title[:40]}")
        tally = "，".join(f"{k} {v}" for k, v in sorted(why_count.items())) or "无"
        ctx.say(f"in={len(entries)} kept={len(kept)} 挡掉：{tally}")
        return [e for e, _w in kept]

    @staticmethod
    def _dedupe(items: list[tuple[Entry, int]]) -> tuple[list[tuple[Entry, int]], int]:
        """同一篇（canonical URL 相同，或标题归一化后相同且够长）只留正文最长的那份。"""
        picked: list[dict] = []
        index: dict[str, int] = {}
        dropped = 0
        for e, words in items:
            keys = ["url:" + canonical_url(e.url or "").rstrip("/")]
            k = title_key(e.title)
            if len(k) >= TITLE_KEY or cjk_count(k) >= TITLE_KEY_CJK:
                keys.append("title:" + k)
            hit = next((index[x] for x in keys if x in index), None)
            if hit is None:
                for x in keys:
                    index[x] = len(picked)
                picked.append({"e": e, "words": words})
            else:
                dropped += 1
                if words > picked[hit]["words"]:      # 留正文更长的那份（聚合站常只给导语）
                    picked[hit] = {"e": e, "words": words}
        return [(p["e"], p["words"]) for p in picked], dropped
