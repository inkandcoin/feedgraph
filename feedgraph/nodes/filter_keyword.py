"""filter.keyword：关键词黑白名单。纯规则，不花模型的钱。

和 `filter.topn` 的分工：topn 管「多少条、多久内、多长」，这个管「哪些词命中」。
两个都要，因为「我只想看 XX」和「我不想要标题党」是两种不同的判断。

关键词用逗号 / 顿号 / 换行分隔；中文词里通常没有空格，所以**不把空格当分隔符**
——「AI 芯片」是一个词，不是两个。
"""
from __future__ import annotations

import re

from ..blocks import plain
from ..contract import Entry
from ..node import Batch, Ctx, body_of, register

SEP = re.compile(r"[,，、\n]+")


@register
class FilterKeyword(Batch):
    type = "filter.keyword"
    LABEL = "关键词过滤"
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            "keywords": {"type": "string", "default": ""},
            "mode": {"type": "string", "default": "exclude",
                     "enum": ["include", "exclude"]},
            "fields": {"type": "string", "default": "both",
                       "enum": ["both", "title", "body"]},
            "case_sensitive": {"type": "boolean", "default": False},
            "body_from": {"type": "string", "default": ""},
        },
    }

    def apply_batch(self, ctx: Ctx, entries: list[Entry]) -> list[Entry]:
        words = [w.strip() for w in SEP.split(self.params["keywords"] or "") if w.strip()]
        if not words:
            # 空名单 = 不筛。include + 空名单把整条链清空，是最难查的那种「突然没内容」
            ctx.say("没有关键词，全部放行")
            return entries

        fold = (lambda x: x) if self.params["case_sensitive"] else (lambda x: x.casefold())
        words = [fold(w) for w in words]
        fields = self.params["fields"]
        include = self.params["mode"] == "include"
        kept: list[Entry] = []
        dropped: list[tuple[str, str]] = []

        for e in entries:
            parts = []
            if fields in ("title", "both"):
                parts.append(e.title or "")
            if fields in ("body", "both"):
                parts.append(plain(body_of(e, self.params["body_from"])))
            hay = fold(" ".join(parts))
            hit = next((w for w in words if w in hay), "")
            if bool(hit) == include:
                kept.append(e)
            else:
                dropped.append((e.title, hit or "未命中"))

        for title, why in dropped[:6]:
            ctx.say(f"{'drop' if include else 'skip':<5} {why[:12]:<12} {title[:40]}")
        ctx.say(f"in={len(entries)} kept={len(kept)} dropped={len(dropped)} "
                f"mode={self.params['mode']} words={len(words)}")
        return kept
