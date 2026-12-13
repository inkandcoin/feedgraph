"""OPML：批量导入/导出一张图的 RSS 源。

读的时候宽松（嵌套分组、大小写 `xmlUrl`、文件夹节点都认），写的时候规范（OPML 2.0，
`xmlUrl`/`text`/`title` 三个属性）。**只认 http(s) 的 feed 地址**：本地文件、`javascript:`
这类地址导进来只会在第一次抓取时失败，不如当场丢掉并在结果里报出来。
"""
from __future__ import annotations

import datetime as dt
import xml.etree.ElementTree as ET

from .contract import canonical_url

MAX_BYTES = 4 * 1024 * 1024


def parse(text: str) -> list[dict]:
    """OPML → [{"title", "url"}]，按 canonical URL 去重，保持原顺序。"""
    if len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise ValueError("OPML 太大了（> 4MB）")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise ValueError(f"OPML 解析失败：{e}") from e
    if root.tag.lower() != "opml":
        raise ValueError("不是 OPML 文件（根元素不是 <opml>）")

    out: list[dict] = []
    seen: set[str] = set()
    for el in root.iter():
        if el.tag.lower() != "outline":
            continue
        url = (el.get("xmlUrl") or el.get("xmlurl") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue                       # 分组节点、本地文件、javascript: 都跳过
        key = canonical_url(url)
        if key in seen:
            continue
        seen.add(key)
        title = (el.get("title") or el.get("text") or "").strip()
        out.append({"title": title or url, "url": url})
    return out


def build(rows: list[dict], title: str = "FeedGraph 订阅源") -> str:
    """[{"title", "url"}] → OPML 2.0 文本（带 XML 声明）。"""
    root = ET.Element("opml", version="2.0")
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = title
    ET.SubElement(head, "dateCreated").text = dt.datetime.now(dt.UTC).strftime(
        "%a, %d %b %Y %H:%M:%S GMT")
    body = ET.SubElement(root, "body")
    for row in rows:
        url = (row.get("url") or "").strip()
        if not url:
            continue
        name = (row.get("title") or url).strip()
        ET.SubElement(body, "outline", {
            "type": "rss", "text": name, "title": name, "xmlUrl": url,
        })
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")


def list_file_lines(raw: str) -> list[str]:
    """清单文件的一行 → 一个 URL（`#` 之后是注释，空行跳过）。

    `source.rsslist` 读文件时用同一套规则；这里单放一份是为了导出时也能读。
    """
    out = []
    for line in raw.splitlines():
        s = line.split("#", 1)[0].strip()
        if s:
            out.append(s)
    return out


def _host(url: str) -> str:
    """`https://www.example.com/feed` → `example.com`。"""
    import urllib.parse

    h = (urllib.parse.urlsplit(url or "").hostname or "").lower()
    return h[4:] if h.startswith("www.") else h


def sources_of(graph, show: dict[str, str] | None = None) -> list[dict]:
    """一张图里的**全部**源，导出用：`source.rss` 的 url + `source.rsslist` 的 urls + 它引用的清单文件。

    按 canonical URL 去重，保持节点顺序。清单文件读不到就跳过——导出不该因为
    一个丢了的文件而失败（那个问题应该在「运行」时报，不是在「导出」时）。

    **标题**：`source.rss` 用节点名（一个节点就是一个源，名字是给它起的）；
    `rsslist` 里的每个源没有单独名字，用 host——否则 62 条会全是同一个节点名，
    导进别的工具就是 62 个同名条目，re-import 回来也分不出谁是谁。
    """
    import pathlib

    from .paths import root

    out: list[dict] = []
    seen: set[str] = set()
    names = show or {}
    for nid, n in graph.nodes.items():
        params = n.params or {}
        node_name = names.get(nid) or n.name or nid
        if n.type == "source.rss":
            pairs = [(params.get("url") or "", node_name)]
        elif n.type == "source.rsslist":
            urls = [str(u) for u in (params.get("urls") or [])]
            raw = (params.get("file") or "").strip()
            if raw:
                p = pathlib.Path(raw).expanduser()
                if not p.is_absolute():
                    p = root() / p
                try:
                    urls += list_file_lines(p.read_text(encoding="utf-8"))
                except OSError:
                    pass
            pairs = [(u, _host(u) or node_name) for u in urls]
        else:
            continue
        for url, title in pairs:
            url = (url or "").strip()
            if not url:
                continue
            key = canonical_url(url)
            if key in seen:
                continue
            seen.add(key)
            out.append({"title": title, "url": url})
    return out
