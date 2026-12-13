"""emit 节点：译文 FeedDoc → Atom 1.0 + 一个手机能读的静态页。

id 与原文一致（rss:<hash>），所以下游阅读器里同一条目只会更新、不会重复。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
from xml.sax.saxutils import escape, quoteattr

from . import site
from .blocks import plain, wrap_stray_lists
from .contract import Entry, cjk_count, word_count

ATOM_NS = "http://www.w3.org/2005/Atom"
JSON_FEED_VERSION = "https://jsonfeed.org/version/1.1"
SUBTITLE = "机器翻译，仅供阅读；原文链接在每条 entry 内。"
SUBTITLE_EN = "Machine-translated for reading; original link in each entry."
NODE_SUBTITLE = "FeedGraph · 这一轮该节点的产出（快照），不是正式发布的 feed。"
NODE_SUBTITLE_EN = "FeedGraph · Snapshot output of this node for this run."


def _subtitle_for(subtitle: str, entries: list[dict]) -> str:
    if _entries_lang(entries).lower().startswith("zh"):
        return subtitle
    if subtitle == SUBTITLE:
        return SUBTITLE_EN
    if subtitle == NODE_SUBTITLE:
        return NODE_SUBTITLE_EN
    return subtitle


def feed_meta(*, title: str, base: str, graph_id: str, node_id: str,
              icon: str = "") -> dict:
    """一条节点 feed 的元数据：标题、自链接、**页面**地址、图标。

    只有一个地方决定这些。发布节点（`sink.rss`）和「任意节点的现场 feed」都从这里取——
    以前两边各算一份，标题、`alternate`、图标慢慢就漂了，读者那边「用浏览器打开」
    一会儿跳到画布、一会儿跳到站点首页。
    """
    base = (base or "").rstrip("/")
    return {
        "title": title,
        "self_link": base + site.node_feed_path(graph_id, node_id),
        "json_link": base + site.node_feed_path(graph_id, node_id, ".json"),
        # alternate 指**页面**：读者点「在浏览器里打开」应该看到内容，不是 XML
        "page_link": base + site.node_page_path(graph_id, node_id),
        "icon": icon,
    }


def _cdata_like(text: str) -> str:
    return escape(text)


def summary_lead(payload: dict, is_zh: bool = True) -> str:
    """摘要 + 要点 → 一段 HTML 导语。模型给的是纯文本，这里必须转义。"""
    summary = (payload.get("summary") or "").strip()
    points = [str(p).strip() for p in (payload.get("points") or []) if str(p).strip()]
    if not summary and not points:
        return ""
    out = []
    if summary:
        label = "摘要" if is_zh else "Summary"
        sep = "：" if is_zh else ": "
        out.append(f'<p><strong>{label}</strong>{sep}{escape(summary)}</p>')
    if points:
        out.append("<ul>" + "".join(f"<li>{escape(p)}</li>" for p in points) + "</ul>")
    return '<div class="fg-summary">' + "".join(out) + "</div>"


def feed_icon(recs: list[dict]) -> str:
    """这条 feed 的图标：上游条目一致就用它，混着就退回站点图标。

    「一致时才沿用」是刻意的：一张图可能把几个号合并成一条 feed，硬挑其中一个的头像
    当整条 feed 的图标是在撒谎。都没有就干脆不写——别猜 `favicon.ico`（那多半是 404，
    读者显示破图标更难看）。
    """
    found = {r.get("source_icon") or "" for r in recs}
    found.discard("")
    return found.pop() if len(found) == 1 else site.icon()


def compose_entry(entry: Entry) -> dict:
    """一条 entry → **读者看到的那份**渲染数据。纯函数，纯规则，只有这一份实现。

    规则（以前发布节点一份、现场 feed 一份，两边慢慢就漂了）：

    1. 正文取链上**最近一份带 `body_html` 的产物**（`derived` 按执行顺序插键：
       翻译 → 摘要 时拿到摘要那份的正文；只有翻译就拿译文；源没有产物就回落原文）。
    2. 最近那份产物带 `summary`/`points` 时，摘要当导语拼在正文前面——「摘要节点」只产摘要，
       不该把正文吞掉。
    3. 标题：最近产物自己的标题 → 带正文那份的标题（通常是译文）→ 原文标题。
    4. 长度按**渲染出来的正文**算（feed 里那条原文可能只有一段摘要，正文是后来抓的）。
    """
    derived = {k: v for k, v in (entry.derived or {}).items() if isinstance(v, dict)}
    last = next(iter(reversed(list(derived.values()))), {}) if derived else {}

    body_payload = {}
    for payload in reversed(list(derived.values())):
        if payload.get("body_html"):
            body_payload = payload
            break

    body = body_payload.get("body_html") or entry.body
    eff_lang = str(body_payload.get("lang") or entry.lang or "").strip().lower()
    lead = summary_lead(last, is_zh=(not eff_lang or eff_lang.startswith("zh")))
    body_html = (lead + body) if lead else body
    # 老产物里可能还是裸 <li>（列表外壳是后来才补的）：这里补一下，不用为了排版重花钱
    body_html = wrap_stray_lists(body_html)

    text = plain(body_html)
    return {
        "id": entry.id, "source": entry.source,
        "source_name": entry.source_label or entry.source,
        "url": entry.url,
        "title": last.get("title") or body_payload.get("title") or entry.title,
        "title_original": entry.title,
        "body_html": body_html,
        "lang": body_payload.get("lang") or entry.lang,      # 正文是译文就标 zh
        "author": entry.author,
        "published": entry.published, "updated": entry.updated or entry.published,
        "kind": entry.kind,
        "words": word_count(text), "cjk": cjk_count(text),
        "paywalled": bool(last.get("paywalled") or body_payload.get("paywalled")),
        "source_icon": entry.source_icon,      # 上游 feed 的图标：一路带到出口
        "page": last.get("page") or body_payload.get("page") or "",
    }


def entry_from_row(row: dict) -> Entry:
    """运行快照的一行 → `Entry`。

    为什么绕这一道：组合规则只认 `Entry`（它要 `derived` 里的上游产物），而磁盘上存的是
    JSON。重建一次比「再写一份简化版的渲染规则」便宜，也不会漂。
    """
    def when(key: str) -> dt.datetime:
        raw = row.get(key) or row.get("published")
        if isinstance(raw, str):
            try:
                return dt.datetime.fromisoformat(raw)
            except ValueError:
                pass
        return raw if isinstance(raw, dt.datetime) else dt.datetime.now(dt.UTC)

    updated = row.get("updated")
    return Entry(
        id=row.get("id") or "", source=row.get("source") or "", url=row.get("url") or "",
        title=row.get("title") or "", body=row.get("body") or "",
        lang=row.get("lang") or "", published=when("published"), fetched=when("fetched"),
        author=row.get("author") or "", kind=row.get("kind") or "",
        source_label=row.get("source_label") or "", source_icon=row.get("source_icon") or "",
        updated=dt.datetime.fromisoformat(updated) if isinstance(updated, str) else updated,
        derived={k: v for k, v in (row.get("derived") or {}).items() if isinstance(v, dict)},
    )


def _entries_lang(entries: list[dict], default: str = "zh-CN") -> str:
    """从条目推断 feed/页面语言；统一时用该语言（如 en / ja），混合或未知时回落 default。"""
    langs = {str(e.get("lang") or "").strip() for e in entries if str(e.get("lang") or "").strip()}
    if len(langs) == 1:
        one = next(iter(langs))
        return "zh-CN" if one.lower() == "zh" else one
    return default


def atom_feed(doc_title: str, feed_link: str, self_link: str, entries: list[dict],
              updated: dt.datetime, icon: str = "", subtitle: str = SUBTITLE) -> str:
    """一条 Atom。`icon` 是 feed 的图标（上游 feed 的 `<image>` 会一路传到这里）。

    `feed_link` 是 `alternate`：给人看的页面。发布节点指它的落地页，其它节点指节点页面。
    """
    feed_lang = _entries_lang(entries)
    sub = _subtitle_for(subtitle, entries)
    out = ['<?xml version="1.0" encoding="utf-8"?>',
           f'<feed xmlns="{ATOM_NS}" xmlns:fg="https://feedgraph.example.com/ns" xml:lang="{escape(feed_lang)}">',
           f"<title>{_cdata_like(doc_title)}</title>",
           (f"<icon>{_cdata_like(icon)}</icon>" if icon else ""),
           f"<subtitle>{_cdata_like(sub)}</subtitle>",
           f"<id>urn:feedgraph:translated:{_cdata_like(self_link)}</id>",
           f'<link rel="self" type="application/atom+xml" href={quoteattr(self_link)}/>',
           f'<link rel="alternate" type="text/html" href={quoteattr(feed_link)}/>',
           f"<updated>{updated.astimezone(dt.UTC).isoformat().replace('+00:00', 'Z')}</updated>",
           '<generator uri="https://inkandcoin.com/">feedgraph</generator>',
           "<author><name>feedgraph</name></author>"]

    for e in entries:
        ts = e["published"].astimezone(dt.UTC).isoformat().replace("+00:00", "Z")
        # <updated> 不是 <published>：推送端换了正文时它才前进，阅读器靠这个重新取正文；
        # id 不变，所以已读状态不会丢。rss 条目的 updated 为空 → 回落 published（稳定，不随重跑变）
        upd = (e.get("updated") or e["published"]).astimezone(dt.UTC)
        ups = upd.isoformat().replace("+00:00", "Z")
        summary = plain(e["body_html"]).strip()
        summary = " ".join(summary.split())[:180]
        out += [
            "<entry>",
            f"<id>{escape(e['id'])}</id>",
            f'<title type="text">{_cdata_like(e["title"])}</title>',
            f'<link rel="alternate" type="text/html" href={quoteattr(e["url"])}/>',
            f'<link rel="related" type="text/html" hreflang={quoteattr(e.get("lang", "en"))} '
            f'href={quoteattr(e.get("original_url") or e["url"])}/>',
            f"<published>{ts}</published><updated>{ups}</updated>",
            # 作者没有就用「源的名字」：读者最想知道的就是这条来自哪个号
            f"<author><name>{_cdata_like(e.get('author') or e.get('source_name') or 'unknown')}"
            "</name></author>",
            f"<fg:source>{_cdata_like(e.get('source_name') or e['source'])}</fg:source>",
            f"<fg:originalTitle>{_cdata_like(e.get('title_original') or '')}</fg:originalTitle>",
            f"<fg:words>{int(e.get('words') or 0)}</fg:words>",
            ("<fg:paywalled>true</fg:paywalled>" if e.get("paywalled") else ""),
            f'<summary type="text">{_cdata_like(summary)}</summary>',
            f'<content type="html">{escape(e["body_html"])}</content>',
            "</entry>",
        ]
    out.append("</feed>")
    return "\n".join(out)


PAGE = """<!doctype html><html lang="{html_lang}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<script>(function(){{try{{var t=localStorage.getItem('fg_theme');if(t==='dark'||t==='light')document.documentElement.setAttribute('data-theme',t);}}catch(_){{}}}})();</script>
<style>
:root{{--bg:#f6f3ec;--surface:#fcfaf6;--surface-2:#ece7dc;--fg:#1a1b1e;--fg-2:#43464e;--dim:#595d66;--line:#d8d2c5;--accent:#1c3b57;--coin:#a87424}}
[data-theme="dark"]{{--bg:#1a1b1e;--surface:#23252a;--surface-2:#2c2f36;--fg:#f6f3ec;--fg-2:#c8cdd4;--dim:#989fa9;--line:#343840;--accent:#9bb6cc;--coin:#d9a443}}
@media(prefers-color-scheme:dark){{:root:not([data-theme="light"]){{--bg:#1a1b1e;--surface:#23252a;--surface-2:#2c2f36;--fg:#f6f3ec;--fg-2:#c8cdd4;--dim:#989fa9;--line:#343840;--accent:#9bb6cc;--coin:#d9a443}}}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);
font:16.5px/1.8 -apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB",system-ui,sans-serif;-webkit-font-smoothing:antialiased}}
main{{max-width:40rem;margin:0 auto;padding:28px 20px 88px}}
.top-bar{{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;margin-bottom:26px}}
h1{{font-size:22px;line-height:1.35;margin:0 0 6px;letter-spacing:-0.015em}}
.sub{{color:var(--dim);font-size:13px}}
.theme-btn{{flex:0 0 auto;width:32px;height:32px;padding:0;display:inline-flex;align-items:center;justify-content:center;
border:1px solid var(--line);border-radius:6px;background:var(--surface);color:var(--fg-2);cursor:pointer}}
.theme-btn:hover{{color:var(--fg);background:var(--surface-2)}}
.theme-btn svg{{width:15px;height:15px;display:block}}
article{{border-top:1px solid var(--line);padding:28px 0}}
article h2{{font-size:19.5px;line-height:1.45;margin:0 0 8px;letter-spacing:-0.01em}}
.meta{{color:var(--dim);font-size:12.5px;margin-bottom:18px}}
.meta a{{color:var(--dim)}}
.meta a:hover{{color:var(--accent)}}
h3{{font-size:16.5px;margin:26px 0 8px}}
h4{{font-size:15px;margin:20px 0 6px}}
p{{margin:0 0 15px}}
ul,ol{{margin:0 0 15px;padding-left:22px}}
li{{margin:4px 0}}
blockquote{{margin:0 0 16px;padding:4px 0 4px 15px;border-left:3px solid var(--line);color:var(--fg-2)}}
blockquote p:last-child{{margin:0}}
figure{{margin:16px 0}}
figcaption{{color:var(--dim);font-size:12.5px;margin-top:5px}}
table{{width:100%;border-collapse:collapse;font-size:14px;margin:0 0 16px;display:block;overflow-x:auto}}
th,td{{border:1px solid var(--line);padding:7px 9px;text-align:left}}
code{{font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:.88em;background:var(--surface-2);
padding:1.5px 5px;border-radius:4px}}
pre{{overflow:auto;background:var(--surface-2);border:1px solid var(--line);color:var(--fg);padding:13px 14px;border-radius:8px;font-size:13px;line-height:1.6}}
pre code{{background:none;padding:0;font-size:13px}}
hr{{border:0;border-top:1px solid var(--line);margin:24px 0}}
img{{max-width:100%;height:auto;border-radius:6px;margin:10px 0;vertical-align:middle}}
img[width="24"]{{margin:0 2px 0 0;border-radius:3px}}
a{{color:var(--accent);text-decoration:none}}
a:hover{{text-decoration:underline}}
.fg-summary{{margin:0 0 18px;padding:12px 15px;border-left:3px solid var(--accent);
background:var(--surface-2);border-radius:0 8px 8px 0;font-size:.94em}}
.fg-summary p{{margin:0 0 8px}}
.fg-summary ul{{margin:0;padding-left:18px}}
.fg-summary li{{margin:3px 0;color:var(--fg-2)}}
.fg-foot{{margin-top:40px;padding-top:18px;border-top:1px solid var(--line);display:flex;align-items:center;justify-content:flex-end;font-size:12px;color:var(--dim)}}
.fg-foot a{{color:var(--dim)}}
.fg-foot a:hover{{color:var(--accent)}}
</style></head><body><main>
<div class="top-bar">
  <div><h1>{title}</h1><div class="sub">{sub}</div></div>
  <button type="button" class="theme-btn" id="fg-t" aria-label="{theme_aria}"></button>
</div>
{articles}
<footer class="fg-foot"><a href="https://inkandcoin.com/" target="_blank" rel="noopener">Ink &amp; Coin Studio</a></footer>
</main>
<script>(function(){{
var b=document.getElementById('fg-t');
var Z=document.documentElement.lang.toLowerCase().indexOf('zh')===0;
var S='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>';
var M='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';
function cur(){{var a=document.documentElement.getAttribute('data-theme');if(a)return a;return matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light';}}
function paint(){{var d=cur()==='dark';b.innerHTML=d?S:M;b.title=d?(Z?'切换到亮色模式':'Switch to light mode'):(Z?'切换到暗色模式':'Switch to dark mode');}}
b.onclick=function(){{var n=cur()==='dark'?'light':'dark';document.documentElement.setAttribute('data-theme',n);try{{localStorage.setItem('fg_theme',n);}}catch(_){{}}paint();}};
paint();
}})();</script>
</body></html>"""


def length_label(e: dict, is_zh: bool = True) -> str:
    """这条正文有多长。中文按字、英文按词——「1.3 万字」和「2,300 词」都得说得出口。"""
    cjk, words = int(e.get("cjk") or 0), int(e.get("words") or 0)
    if cjk and cjk >= words:
        if is_zh:
            return f"{cjk / 10000:.1f} 万字" if cjk >= 10000 else f"{cjk} 字"
        return f"{cjk:,} chars"
    return f"{words} 词" if is_zh else f"{words:,} words"


def json_feed(meta: dict, entries: list[dict], subtitle: str = SUBTITLE) -> str:
    """同一批条目 → JSON Feed 1.1。

    内容和 Atom 必须一模一样：读者选哪种格式是他的事，我们不该给出两份不同的东西。
    `feed_url` 指向自己的 `.json`（`meta["json_link"]`），`home_page_url` 仍是网页。
    """
    def stamp(value: dt.datetime | None) -> str:
        return value.astimezone(dt.UTC).isoformat().replace("+00:00", "Z") if value else ""

    items = []
    for e in entries:
        summary = " ".join(plain(e["body_html"]).split())[:180]
        item = {
            "id": e["id"],
            "url": e.get("url") or meta["page_link"],
            "title": e["title"],
            "content_html": e["body_html"],
            "summary": summary,
            "date_published": stamp(e.get("published")),
            "language": e.get("lang") or "",
        }
        if e.get("updated") and e["updated"] != e.get("published"):
            item["date_modified"] = stamp(e["updated"])
        if e.get("author"):
            item["authors"] = [{"name": e["author"]}]
        items.append(item)

    doc = {
        "version": JSON_FEED_VERSION,
        "title": meta["title"],
        "home_page_url": meta["page_link"],
        "feed_url": meta.get("json_link") or "",
        "description": _subtitle_for(subtitle, entries),
        "items": items,
    }
    if meta.get("icon"):
        doc["icon"] = meta["icon"]
    if not doc["feed_url"]:
        doc.pop("feed_url")
    return json.dumps(doc, ensure_ascii=False, indent=1)


def html_page(title: str, subtitle: str, entries: list[dict],
              machine: bool | None = None) -> str:
    """条目 → 一页能读的 HTML。

    `machine` 控制「机器译文」这个标记：`None` = 按语种猜（中文正文基本就是译出来的），
    **原样转发**的页面传 `False`——那本来就是这个号自己的中文。
    """
    html_lang = _entries_lang(entries)
    is_zh = html_lang.lower().startswith("zh")
    arts = []
    for e in entries:
        translated = ("机器译文" if (machine and is_zh) else
                      "Machine translated" if machine else "")
        paywall_txt = "付费墙：仅导语" if is_zh else "Paywalled: excerpt only"
        orig_txt = "查看原文" if is_zh else "Original"
        arts.append(
            f'<article><h2>{escape(e["title"])}</h2>'
            f'<div class="meta">{escape(e.get("source_name") or e.get("source") or "")} · '
            f'{e["published"].astimezone().strftime("%Y-%m-%d")} · {length_label(e, is_zh=is_zh)}'
            + (f' · <b>{paywall_txt}</b>' if e.get("paywalled") else '')
            + (f" · {translated}" if translated else "")
            + f' · <a href={quoteattr(e["url"])} target="_blank" rel="noreferrer">{orig_txt}</a></div>'
            f'{e["body_html"]}</article>')
    return PAGE.format(html_lang=escape(html_lang), title=escape(title),
                       sub=escape(subtitle), articles="\n".join(arts),
                       theme_aria="切换亮暗模式" if is_zh else "Toggle theme")


def write_outputs(out_dir: pathlib.Path, meta: dict, entries: list[dict],
                  now: dt.datetime, subtitle: str = SUBTITLE) -> dict:
    """落地：`feed.atom` + 可读页。`meta` 来自 `feed_meta()`（跟现场 feed 同一处）。

    这是 `feedgraph publish` 和 `sink.rss` 的产物——静态副本，可以丢给反代/CDN。
    在线订阅走 `/feed/<图>/<节点>.atom`（现渲染），跟这份内容一样；所以 `subtitle`
    和现场渲染用的是同一个参数，sink 节点自定义副标题时两边必须一起变。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    atom = atom_feed(meta["title"], meta["page_link"], meta["self_link"], entries, now,
                     icon=meta["icon"], subtitle=subtitle)
    (out_dir / "feed.atom").write_text(atom, encoding="utf-8")
    (out_dir / "feed.json").write_text(json_feed(meta, entries, subtitle), encoding="utf-8")
    is_zh = _entries_lang(entries).lower().startswith("zh")
    page_sub = (f"{len(entries)} 篇 · 生成于 {now.astimezone():%Y-%m-%d %H:%M}"
                if is_zh else
                f"{len(entries)} items · Generated {now.astimezone():%Y-%m-%d %H:%M}")
    page = html_page(meta["title"], page_sub, entries)
    (out_dir / "index.html").write_text(page, encoding="utf-8")
    return {"atom": str(out_dir / "feed.atom"), "json": str(out_dir / "feed.json"),
            "html": str(out_dir / "index.html"),
            "entries": len(entries), "bytes": len(atom.encode())}
