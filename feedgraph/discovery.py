"""从网页找 feed：粘一个页面地址，给出页面上声明的 RSS / Atom / JSON Feed。

RSSBox 有一个同类的抓取脚本；这件事本身很小，但能省掉「去页面源码里翻 `<link>`」。
只认页面**自己声明**的链接（`<link rel=alternate>`）和明显像 feed 的 `<a href>`，
不盲猜常见路径——猜出来的地址十有八九是 404，比没有候选更烦。

每个候选都会**真的拉一次**验证：返回 HTML 的 `.xml` 链接（sitemap、播放列表）不要。
"""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

from .contract import canonical_url
from .fetch import ua

FEED_TYPES = {
    "application/rss+xml", "application/atom+xml", "application/feed+json",
    "application/rss", "application/atom", "text/xml", "application/xml",
}
SUFFIX = re.compile(r"\.(rss|atom|xml)$|/(feed|rss|atom)(/|$)|[?&]format=(rss|atom)\b", re.I)
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_FEED_BYTES = 4 * 1024 * 1024
MAX_CANDIDATES = 12
TITLE = re.compile(r"<title[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.S | re.I)


class DiscoveryError(ValueError):
    pass


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []      # (href, title)
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "link":
            rel = (a.get("rel") or "").lower().split()
            typ = (a.get("type") or "").lower().split(";")[0].strip()
            href = a.get("href") or ""
            if "alternate" in rel and href and (typ in FEED_TYPES or SUFFIX.search(href)):
                self.links.append((href, (a.get("title") or "").strip()))
        elif tag == "a":
            href = a.get("href") or ""
            if href and SUFFIX.search(href):
                self.links.append((href, ""))
        elif tag == "title":
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data


def _get(url: str, timeout: int, limit: int) -> tuple[bytes, str, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": ua(),
        "Accept": "application/rss+xml, application/atom+xml, application/feed+json, "
                  "text/html;q=0.9, */*;q=0.5",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(limit + 1)
            final = r.geturl()
            ctype = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    except urllib.error.HTTPError as e:
        raise DiscoveryError(f"抓取失败：HTTP {e.code}") from e
    except Exception as e:
        raise DiscoveryError(f"抓取失败：{type(e).__name__}") from e
    if len(raw) > limit:
        raise DiscoveryError("页面太大了")
    return raw, final, ctype


def _feed_title(raw: bytes) -> str:
    text = raw[:20000].decode("utf-8", "replace")
    m = TITLE.search(text)
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def _is_feed(raw: bytes) -> bool:
    head = raw[:8000].decode("utf-8", "replace").lower()
    return ("<rss" in head or "<feed" in head or "<rdf:rdf" in head
            or ("jsonfeed.org" in head and '"version"' in head))


def discover(url: str, timeout: int = 15) -> dict:
    """页面地址 → {page, title, feeds: [{url, title, type}]}。"""
    url = (url or "").strip()
    if not url.lower().startswith(("http://", "https://")):
        raise DiscoveryError("要 http(s):// 开头的网页地址")
    raw, final, _ = _get(url, timeout, MAX_PAGE_BYTES)
    parser = _Page()
    try:
        parser.feed(raw.decode("utf-8", "replace"))
    except Exception as e:
        raise DiscoveryError(f"页面解析失败：{type(e).__name__}") from e

    seen: set[str] = set()
    feeds: list[dict] = []
    for href, link_title in parser.links:
        absolute = urllib.parse.urljoin(final, href)
        key = canonical_url(absolute)
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            body, _, ctype = _get(absolute, timeout, MAX_FEED_BYTES)
        except DiscoveryError:
            continue
        if not _is_feed(body):
            continue
        feeds.append({
            "url": absolute,
            "title": link_title or _feed_title(body),
            "type": ("json" if "json" in ctype or b'"version"' in body[:2000]
                     else "atom" if b"<feed" in body[:2000] else "rss"),
        })
        if len(feeds) >= MAX_CANDIDATES:
            break

    return {"page": final, "title": " ".join(parser.title.split()), "feeds": feeds}
