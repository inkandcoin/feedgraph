"""source.rsslist：一个节点读一份**源清单**，每个 feed 各自一份状态。

为什么不是一个源一个节点：62 条 feed 就是 62 个 source 节点，加上下游一共一百多个方块，
画布上读不出形状（程序化布局只是把混乱排整齐）。清单进参数——文件路径或 URL 数组——
图变成「源 → 全文 → 长文闸 → 选篇 → 翻译 → 留档 → 发布」，一眼能读。

**但身份仍按 URL 派生**（`rss_source_id`）：每个 feed 有自己的 `data/state/<id>.json`
（ETag、失败计数、暂停到期），日志也按源分区。所以和单个 `source.rss` 共用同一份
state 与历史——把一条 feed 从清单搬进一个独立节点（或反过来）不会重抓、不会换条目 id。

三条边界：
1. **失败隔离**：抓取出错只记一行、计入死源，其余 feed 照常出条目；一条挂掉不影响别的。
2. **暂停按源**：连续失败到 `pause_after` 就按 2 倍递增暂停抓取（规则与 `source.rss` 同一份），
   但暂停的只是抓取——日志里的历史照常出，读者不会突然看到空 feed。
3. **输出是合并流**：条目自带 `source`（数据身份）与 `source_label`（源名），
   下游按源去重/去背书都靠这两样。
"""
from __future__ import annotations

import pathlib
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from ..contract import Entry, canonical_url
from ..fetch import fetch as do_fetch
from ..fetch import read_state
from ..node import Ctx, Source, register
from ..paths import data, root
from ..store import Log
from .source_rss import maybe_pause, paused_until, rss_source_id


def _lines(path: pathlib.Path) -> list[str]:
    """清单文件：一行一个 URL，`#` 之后是注释（分组标题也这么写）。"""
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        s = raw.split("#", 1)[0].strip()
        if s:
            out.append(s)
    return out


# 链接包装域名：这些不是「原文站」，出现在条目 URL 里只说明中间过了一道跳转
WRAPPERS = ("feedproxy.google.com", "feeds.feedburner.com", "t.co", "dlvr.it", "bit.ly")


def _host(url: str) -> str:
    host = (urlsplit(url or "").hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


@register
class SourceRSSList(Source):
    type = "source.rsslist"
    LABEL = "RSS 清单"
    SCHEMA = {
        "type": "object",
        "properties": {
            # 二选一（都给就合并）：文件比数组好在能加注释、能 diff、能放在仓库里
            "file": {"type": "string", "default": ""},
            "urls": {"type": "array", "default": []},
            "days": {"type": "integer", "default": 2},          # 窗口：这轮看最近几天
            "per_feed": {"type": "integer", "default": 4},      # 每源最多取最新几条（0 = 不限）
            "kinds": {"type": "string", "default": ""},         # 逗号分隔，空 = 全部
            "timeout": {"type": "integer", "default": 30},
            "workers": {"type": "integer", "default": 6},       # 并发抓几条 feed
            "pause_after": {"type": "integer", "default": 5},
            "pause_hours": {"type": "number", "default": 6},
        },
    }
    # 只影响抓取节奏，不进条目内容哈希：改并发/暂停策略不该让下游重算
    DISPLAY_ONLY = ("workers", "pause_after", "pause_hours")

    def _feed_urls(self, ctx: Ctx) -> list[str]:
        urls = [str(u).strip() for u in (self.params.get("urls") or []) if str(u).strip()]
        raw = (self.params.get("file") or "").strip()
        if raw:
            p = pathlib.Path(raw).expanduser()
            if not p.is_absolute():
                p = root() / p
            if not p.exists():
                raise ValueError(f"[{ctx.node_id}] source.rsslist 的清单文件不存在：{p}")
            urls += _lines(p)
        out, seen = [], set()
        for u in urls:
            key = canonical_url(u)
            if key not in seen:               # 同一个 feed 写两次只抓一次
                seen.add(key)
                out.append(u)
        if not out:
            raise ValueError(f"[{ctx.node_id}] source.rsslist 需要 file 或 urls（一个源都没有）")
        return out

    def fresh(self) -> int:
        return getattr(self, "_fresh", 0)

    def produce(self, ctx: Ctx) -> list[Entry]:
        urls = self._feed_urls(ctx)
        state_dir = data("state")
        timeout = int(self.params["timeout"])
        workers = max(1, int(self.params["workers"]))

        def one(url: str) -> dict:
            sid = rss_source_id(url)
            st = read_state(state_dir, sid)
            row = {"url": url, "sid": sid, "state": st, "status": "", "meta": {},
                   "entries": [], "error": ""}
            if (until := paused_until(st)) and until > ctx.now:
                row["status"] = "paused"
                return row
            try:
                entries, status, meta = do_fetch(
                    {"id": sid, "url": url, "lang": ""}, state_dir, ctx.now, timeout=timeout)
            except Exception as e:            # do_fetch 自己兜网络错，这一层兜意料外
                row["status"] = f"error:{type(e).__name__}"
                row["error"] = str(e)[:120]
                return row
            row.update(status=status, meta=meta, entries=entries)
            return row

        with ThreadPoolExecutor(max_workers=min(workers, len(urls))) as pool:
            rows = list(pool.map(one, urls))

        # 暂停要写状态文件：放在主线程里做，别让 62 个线程抢同一个源的 state
        paused_new = 0
        for row in rows:
            if row["status"].startswith("error:") and maybe_pause(
                    ctx, row["sid"], row["status"], int(self.params["pause_after"]),
                    float(self.params["pause_hours"]), state_dir):
                paused_new += 1

        log = Log(data("log"))
        pushed = [e for row in rows for e in row["entries"]]
        fresh = [e for e in pushed if e.id not in log.seen()]
        self._fresh = len(fresh)
        if fresh:
            log.append(fresh)

        # 读日志一次（不是每个源读一次）：62 次全量扫 ndjson 会把这一步变成瓶颈
        window = log.load(int(self.params["days"]), ctx.now)
        by_source: dict[str, list[Entry]] = {}
        for e in window:
            by_source.setdefault(e.source, []).append(e)

        kinds = {k.strip().lower() for k in (self.params.get("kinds") or "").split(",") if k.strip()}
        cap = int(self.params["per_feed"])
        out: list[Entry] = []
        for row in rows:
            got = by_source.get(row["sid"], [])
            meta, st = row["meta"], row["state"]
            label = (meta.get("title") or st.get("title") or "").strip()
            lang = (meta.get("lang") or st.get("lang") or "").strip()
            icon = (meta.get("icon") or st.get("icon") or "").strip()
            site = _host(meta.get("site") or st.get("site") or "")
            for e in got:                     # 渲染永远用当前源名/图标，不回填日志
                e.source_label = label or e.source_label
                e.lang = lang or e.lang
                e.source_icon = icon or e.source_icon
                # 条目链到了别的站（聚合站/策展 feed）：来源写原文站，别把 Longreads 当作者。
                # 同一站点不同路径不算（/blog/… 那种），只有域名变了才改写。
                host = _host(e.url)
                if label and site and host and host != site and host not in WRAPPERS:
                    e.source_label = f"{host} (via {label})"
            if kinds:
                got = [e for e in got if (e.kind or "article") in kinds]
            got.sort(key=lambda e: e.published, reverse=True)
            out.extend(got[:cap] if cap > 0 else got)

        dead = [r for r in rows if r["status"].startswith("error:")]
        paused = [r for r in rows if r["status"] == "paused"]
        for r in dead[:8]:
            ctx.say(f"死源 {r['status']:<14} {r['url']}")
        if len(dead) > 8:
            ctx.say(f"…另有 {len(dead) - 8} 条死源（详见 data/state/ 与日志）")
        out.sort(key=lambda e: e.published, reverse=True)
        ctx.say(f"源 {len(urls)} 条：活 {len(rows) - len(dead) - len(paused)}，"
                f"死 {len(dead)}，暂停 {len(paused)}（新暂停 {paused_new}）；"
                f"抓回 {len(pushed)} 条，新入库 {len(fresh)}，"
                f"窗口（{self.params['days']} 天）{len(window)} 条 → 输出 {len(out)} 条")
        return out
