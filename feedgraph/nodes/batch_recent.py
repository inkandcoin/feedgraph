"""batch.recent：把本轮产出并进一份**滚动留档**，出口拿到的永远是最近 N 篇。

叫 recent 而不是 archive：它做的不是「归档」（冷存、不删），是「只管最近 N 篇」——
旧的条目会被挤掉，账本不无限长大。

为什么需要它：日报型图每天只产一条，`sink.rss` 会照本轮的输入写 feed——第二天
feed 里就只剩新的那一条，昨天的译文从订阅里消失（读者那边还在，但新读者看不到历史），
而且**选不出稿的那天会把 feed 写成空的**。

留档解决的是这两件事，代价是一份 JSONL：

    data/archive/<图 id>.<节点 id>.jsonl      一行一条，含 derived（译文）

三件事要写清楚：

1. **derived 必须一起存**。`Entry.to_json()` 故意丢掉 derived（日志里只有原文），
   这里不能照抄：只存原文的话，出口拼出来的就是英文原文，等于白翻。
2. **按 id 合并，新的赢**。重跑同一天不该多一条，改过译文（换模型/改术语）要能覆盖。
3. **顺序按 published**，和别人订不订阅这一篇无关——留档不是时间线，是「最近 N 篇」。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib

from ..contract import Entry
from ..node import Batch, Ctx, register
from ..paths import data


@register
class BatchRecent(Batch):
    type = "batch.recent"
    LABEL = "留档"
    SCHEMA = {
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "default": 20},      # 留最近几篇
            "store": {"type": "string", "default": ""},       # 空 = data/archive/<图>.<节点>.jsonl
        },
    }

    def _path(self, ctx: Ctx) -> pathlib.Path:
        raw = (self.params.get("store") or "").strip()
        # 目录名沿用 `archive/`：改类型名不该把已有的账本弄丢（丢了等于把历史全删了，
        # 读者的订阅里会只剩本轮这一篇）。
        return pathlib.Path(raw).expanduser() if raw else data(
            "archive", f"{ctx.graph_id}.{ctx.node_id}.jsonl")

    @staticmethod
    def _when(row: dict) -> dt.datetime:
        try:
            return dt.datetime.fromisoformat(str(row.get("published") or ""))
        except ValueError:
            return dt.datetime.min.replace(tzinfo=dt.UTC)

    @staticmethod
    def _read(path: pathlib.Path) -> tuple[dict[str, dict], int]:
        rows: dict[str, dict] = {}
        bad = 0
        if not path.exists():
            return rows, 0
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                rows[str(row["id"])] = row
            except (json.JSONDecodeError, KeyError, TypeError):
                bad += 1
        return rows, bad

    def apply_batch(self, ctx: Ctx, entries: list[Entry]) -> list[Entry]:
        path = self._path(ctx)
        rows, bad = self._read(path)
        if bad:
            ctx.say(f"留档有 {bad} 行读不了，已跳过（其余照用）：{path}")

        for e in entries:
            rows[e.id] = {**e.to_json(), "derived": e.derived}

        limit = max(1, int(self.params["limit"]))
        ordered = sorted(rows.values(), key=self._when, reverse=True)[:limit]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in ordered),
                        encoding="utf-8")

        out = [Entry.from_json(r) for r in ordered]
        ctx.say(f"留档 {len(out)} 条（本轮进 {len(entries)}，账本原有 {len(rows) - len(entries)}）"
                f" → {path}")
        return out
