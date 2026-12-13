"""filter.topn：纯规则、跨条目的选材。不做价值判断，只做预算与形态判断。

放在 map 之前是刻意的：它决定「哪些条值得花模型的钱」，而这件事不该问模型。
"""
from __future__ import annotations

import datetime as dt
import re

from ..blocks import plain
from ..contract import Entry, text_size
from ..node import Batch, Ctx, body_of, register


@register
class FilterTopN(Batch):
    type = "filter.topn"
    LABEL = "取前几条"          # 没起名字时画布/日志/进度用这一行
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            "max_age_days": {"type": "integer", "default": 30},
            "limit": {"type": "integer", "default": 3},
            "max_words": {"type": "integer", "default": 20000},
            "min_words": {"type": "integer", "default": 350},
            "skip_title": {"type": "string", "default": ""},
            "body_from": {"type": "string", "default": ""},   # 长度看哪个节点的产物
        },
    }

    def apply_batch(self, ctx: Ctx, entries: list[Entry]) -> list[Entry]:
        cutoff = ctx.now - dt.timedelta(days=self.params["max_age_days"])
        pattern = re.compile(self.params["skip_title"], re.I) if self.params["skip_title"] else None
        kept: list[Entry] = []
        budget = self.params["max_words"]
        skipped: list[tuple[str, str]] = []

        for e in sorted(entries, key=lambda x: x.published, reverse=True):
            w = text_size(plain(body_of(e, self.params["body_from"])))
            if e.published < cutoff:
                skipped.append((e.title, "too-old"))
            elif pattern and pattern.match(e.title.strip()):
                skipped.append((e.title, "title-rule"))
            elif w < self.params["min_words"]:
                skipped.append((e.title, f"short({w}w)"))
            elif len(kept) >= self.params["limit"]:
                skipped.append((e.title, "over-limit"))
            elif w > budget:
                skipped.append((e.title, f"over-budget({w}w)"))
            else:
                kept.append(e)
                budget -= w

        for t, why in skipped[:6]:
            ctx.say(f"skip {why:<18} {t[:44]}")
        ctx.say(f"in={len(entries)} kept={len(kept)} skipped={len(skipped)} "
                f"剩余预算={budget}w")
        return kept
