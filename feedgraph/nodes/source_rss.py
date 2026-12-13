"""source.rss：拉一条 feed，把窗口内的条目交给下游。

**核心只认识这一种源**：一个 URL。外部博客、别人的 Atom、自己发的静态文件，对它都一样——
所以图和"谁产生的数据"完全解耦，只通过 URL 说话。

`days` 窗口取自**本地日志**（不是 feed 自己给多少）：
  - 抓 → 写日志（`data/log`，按源分区，身份由 URL 派生）
  - 读 → 按窗口从日志里读
这样 304（feed 没变）时也不会「这一轮突然没有任何条目」——那是纯读 feed 的经典坑。

`source_id` 由 URL 确定性派生（`rss_source_id`）：同一地址永远是同一个源，换域名/换别名
就是另一个源（历史不跟，这是刻意的：那是另一个 feed）。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import pathlib

from ..contract import Entry, canonical_url
from ..fetch import fetch as do_fetch
from ..fetch import read_state, write_state
from ..node import Ctx, Source, register
from ..paths import data
from ..store import Log


def rss_source_id(url: str) -> str:
    """URL → 数据身份。稳定、无前缀；同一个 feed 的**不同地址**就是两个源（历史各走各的）。

    末尾斜杠归一到同一个（`/feed` 和 `/feed/` 是同一份东西，不该因此多一个日志分区）。
    """
    return hashlib.sha1(canonical_url(url).rstrip("/").encode()).hexdigest()[:12]


def paused_until(state: dict) -> dt.datetime | None:
    """这个源被暂停抓取到什么时候（没暂停 / 时间戳坏了 → None）。"""
    raw = state.get("paused_until") or ""
    if not raw:
        return None
    try:
        t = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def maybe_pause(ctx: Ctx, sid: str, status: str, pause_after: int, pause_hours: float,
                state_dir: pathlib.Path | None = None) -> dt.datetime | None:
    """连续失败到阈值就按 2 倍递增暂停抓取（最多 24 小时）。

    单源（`source.rss`）和清单源（`source.rsslist`）共用这一份规则：暂停是**源**的属性，
    不是节点的属性——否则把一条 feed 从清单里搬到一个独立节点，它的失败计数就断了。
    返回新的暂停时间（没暂停返回 None）。
    """
    if int(pause_after or 0) <= 0:
        return None
    state_dir = state_dir or data("state")
    st = read_state(state_dir, sid)
    streak = int(st.get("fail_streak") or 0)
    if streak < int(pause_after):
        return None
    hours = min(24.0, float(pause_hours or 6) * (2 ** min(4, streak - int(pause_after))))
    until = ctx.now + dt.timedelta(hours=hours)
    st["paused_until"] = until.astimezone(dt.UTC).isoformat()
    write_state(state_dir, sid, st)
    ctx.say(f"{st.get('title') or sid} 连续失败 {streak} 次（{status}），暂停抓取到 "
            f"{until.astimezone(ctx.now.tzinfo):%Y-%m-%d %H:%M}")
    return until


@register
class SourceRSS(Source):
    type = "source.rss"
    LABEL = "RSS 源"
    SCHEMA = {
        "type": "object",
        "required": ["url"],
        "properties": {
            "url": {"type": "string"},                        # 就这一个必填：feed 地址
            "days": {"type": "integer", "default": 7},        # 窗口：这条链看多久
            "kinds": {"type": "string", "default": ""},       # 逗号分隔，空 = 全部
            "lang": {"type": "string", "default": ""},        # 空 = 用 feed 声明的
            "timeout": {"type": "integer", "default": 30},
            # 连续失败几次后暂停抓取（0 = 永不暂停）；暂停按 2 倍递增，最多 24 小时
            "pause_after": {"type": "integer", "default": 5},
            "pause_hours": {"type": "number", "default": 6},
        },
    }
    # 只影响标注/抓取节奏，不进条目内容哈希：改暂停策略不该让整条下游重算
    DISPLAY_ONLY = ("lang", "pause_after", "pause_hours")

    @staticmethod
    def _until(state: dict) -> dt.datetime | None:
        return paused_until(state)

    def _maybe_pause(self, ctx: Ctx, sid: str, status: str) -> None:
        maybe_pause(ctx, sid, status, int(self.params.get("pause_after") or 0),
                    float(self.params.get("pause_hours") or 6))

    def fresh(self) -> int:
        return getattr(self, "_fresh", 0)

    def produce(self, ctx: Ctx) -> list[Entry]:
        url = (self.params.get("url") or "").strip()
        if not url:
            raise ValueError(f"[{ctx.node_id}] source.rss 需要一个 url")
        sid = rss_source_id(url)

        state = read_state(data("state"), sid)
        if state.get("url") and state["url"] != url:
            ctx.say(f"地址已更新：{state['url']} → {url}（id 保持 {sid}）")

        entries: list[Entry] = []
        paused = self._until(state)
        if paused and paused > ctx.now:
            # 暂停的是**抓取**，不是内容：日志里的历史照常出，读者不会突然看到空 feed
            status = "paused"
            meta = {"title": state.get("title", "") or url,
                    "lang": state.get("lang", ""), "icon": state.get("icon", "")}
            ctx.say(f"暂停抓取到 {paused.astimezone(ctx.now.tzinfo):%Y-%m-%d %H:%M}"
                    f"（连续失败 {state.get('fail_streak') or 0} 次："
                    f"{state.get('last_error') or '未知'}）")
        else:
            entries, status, meta = do_fetch(
                {"id": sid, "url": url, "lang": self.params.get("lang", "")},
                data("state"), ctx.now, timeout=int(self.params.get("timeout") or 30))
            if status.startswith("error:"):
                self._maybe_pause(ctx, sid, status)

        log = Log(data("log"))
        fresh = [e for e in entries if e.id not in log.seen()]
        self._fresh = len(fresh)
        if fresh:
            log.append(fresh)

        window = log.load(self.params["days"], ctx.now, source=sid)
        kinds = {k.strip().lower() for k in (self.params.get("kinds") or "").split(",") if k.strip()}
        if kinds:
            window = [e for e in window if (e.kind or "article") in kinds]

        label = meta.get("title") or url
        lang = self.params.get("lang") or meta.get("lang") or ""
        icon = meta.get("icon") or ""
        for e in window:                      # 渲染永远用当前源名/图标，不回填日志
            if label:
                e.source_label = label
            if lang:
                e.lang = lang
            if icon:
                e.source_icon = icon

        if window:
            newest = max(e.fetched for e in window)
            ctx.say(f"status={status} items={len(entries)} new={len(fresh)} "
                    f"window={len(window)} kinds={','.join(sorted(kinds)) or '-'} "
                    f"newest={newest.astimezone(ctx.now.tzinfo):%Y-%m-%d %H:%M}")
        else:
            everything = log.load(days=None, source=sid)
            if not everything:
                ctx.say(f"这个 feed 没取到条目（status={status}）：检查 URL、或者 feed 本身是空的")
            else:
                newest = max(e.fetched for e in everything)
                ctx.say(f"日志里有 {len(everything)} 条，最新一条是 "
                        f"{newest.astimezone(ctx.now.tzinfo):%Y-%m-%d}，"
                        f"不在最近 {self.params['days']} 天（days={self.params['days']}）")
        return window
