"""事实日志：按日期分桶的 append-only JSONL。

没有独立状态文件——「已抓过哪些条目」= 读日志本身。

两个容易被误以为是细节的约定：
1. **分桶的日期**默认是 published（数据的时间，不按跑的时刻）；推送源改用 fetched，
   因为客户端给的 published 不可信——推一篇 2019 年的文章，它仍显示 2019，
   但得落在今天的目录里，否则 `load(days=30)` 的目录剪枝会把它静默剪掉。
2. **同一个 id 可以有多行**（推送端改了正文再推一次）。`load` 按 fetched 取最新一行，
   这就是 Atom 的 id/updated 模型：读者那一条会被更新，已读状态不丢。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import sys

from .contract import Entry


def _bucket_day(entry: Entry, bucket_by: str) -> str:
    stamp = entry.fetched if bucket_by == "fetched" else entry.published
    return stamp.astimezone(dt.UTC).date().isoformat()


class Log:
    def __init__(self, root: pathlib.Path | str):
        self.root = pathlib.Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _file(self, day: str) -> pathlib.Path:
        d = self.root / day
        d.mkdir(parents=True, exist_ok=True)
        return d / "entries.jsonl"

    def append(self, entries: list[Entry], bucket_by: str = "published") -> int:
        by_day: dict[str, list[Entry]] = {}
        for e in entries:
            by_day.setdefault(_bucket_day(e, bucket_by), []).append(e)
        n = 0
        for day, group in by_day.items():
            with self._file(day).open("a", encoding="utf-8") as f:
                for e in group:
                    f.write(json.dumps(e.to_json(), ensure_ascii=False) + "\n")
                    n += 1
        return n

    def seen(self) -> set[str]:
        ids = set()
        for f in sorted(self.root.glob("*/entries.jsonl")):
            for line in f.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    try:
                        ids.add(json.loads(line)["id"])
                    except Exception:
                        continue
        return ids

    def load(self, days: int | None = 30, now: dt.datetime | None = None,
             source: str | None = None) -> list[Entry]:
        """窗口内的条目，同一 id 取 fetched 最新的那一行（换过正文的推送不重复出现）。

        days=None 表示整个日志（算历史、看某个源到底有没有进来过时用）。
        """
        now = now or dt.datetime.now(dt.UTC)
        cut = "" if days is None else (now - dt.timedelta(days=days)).date().isoformat()
        out: dict[str, Entry] = {}
        skipped = 0
        for f in sorted(self.root.glob("*/entries.jsonl")):
            if cut and f.parent.name < cut:
                continue
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    e = Entry.from_json(json.loads(line))
                except Exception:
                    skipped += 1      # schema 变过 / 坏行：计数，不要静默清零
                    continue
                if source and e.source != source:
                    continue
                prev = out.get(e.id)
                if prev is None or e.fetched >= prev.fetched:
                    out[e.id] = e
        if skipped:
            print(f"[log] 跳过 {skipped} 行无法解析的条目（schema 变过？）", file=sys.stderr)
        return list(out.values())

    def latest(self, source: str | None = None) -> dict[str, Entry]:
        """每个 id 的最新一条，不管窗口。推送端要拿它判断「这条是不是同一版本」。"""
        return {e.id: e for e in self.load(days=None, source=source)}
