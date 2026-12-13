"""节点产物的阅读页面：**一个节点一个地址** `/feed/<图>/<节点>/`。

两种形态：列表页（分页，标题 + 日期 + 摘要）和单篇页。**所有节点都用这一套**——
sink 节点的正式发布、中间节点的调试预览，读者看到的排版一致，只是数据来源不同。

"""
from __future__ import annotations

import html
import urllib.parse

from .blocks import plain

PAGE_SIZE = 30
FEED = "/feed"


def node_path(graph_id: str, node_id: str) -> str:
    """列表页：`/feed/<图>/<节点>/`。"""
    return f"{FEED}/{urllib.parse.quote(graph_id, safe='')}/{urllib.parse.quote(node_id, safe='')}/"


def entry_path(graph_id: str, node_id: str, entry_id: str) -> str:
    """单篇：`/feed/<图>/<节点>/<条目 id>`。"""
    return node_path(graph_id, node_id) + urllib.parse.quote(entry_id, safe="")


def with_token(url: str, token: str) -> str:
    if not token:
        return url
    return url + ("&" if "?" in url else "?") + urllib.parse.urlencode({"token": token})


def _date(entry: dict) -> str:
    value = entry.get("published")
    return value.astimezone().strftime("%Y-%m-%d") if value else ""


def _excerpt(entry: dict, limit: int = 220) -> str:
    text = " ".join(plain(entry.get("body_html") or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def index_page(title: str, graph_id: str, node_id: str, entries: list[dict],
               page: int = 1, token: str = "", base: str = "") -> str:
    from .emit import _entries_lang

    blog_lang = _entries_lang(entries)
    is_zh = blog_lang.lower().startswith("zh")
    total = len(entries)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    shown = entries[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    untitled = "（无标题）" if is_zh else "(Untitled)"
    fallback_src = "订阅源" if is_zh else "Feed"
    cards = []
    for entry in shown:
        href = with_token(entry_path(graph_id, node_id, entry["id"]), token)
        cards.append(
            f'<article><h2><a href="{html.escape(href, quote=True)}">'
            f'{html.escape(entry.get("title") or untitled)}</a></h2>'
            f'<div class="meta">{html.escape(_date(entry))} · '
            f'{html.escape(entry.get("source_name") or fallback_src)}</div>'
            f'<p>{html.escape(_excerpt(entry))}</p></article>')
    feed_path = (f"{FEED}/{urllib.parse.quote(graph_id, safe='')}/"
                 f"{urllib.parse.quote(node_id, safe='')}.atom")
    # 服务端只拼到「域名 + 路径」；令牌由浏览器补（它只存 sha256，服务端拼不出来）。
    feed_url = (base.rstrip("/") + feed_path) if base else feed_path
    feed_url = with_token(feed_url, token)
    # 地址不印出来：一长串 URL（还带令牌）印在正文顶上既抢眼又没人读，
    # 读者真正要的只有「复制」。完整地址留在 data-* 里给 JS 用。
    sub_label = "订阅这页" if is_zh else "Subscribe"
    copy_label = "复制 Atom 地址" if is_zh else "Copy Atom URL"
    copied_label = "已复制" if is_zh else "Copied"
    feed_box = (
        f'<div class="feedbox" id="fg-feed" data-feed="{html.escape(feed_url, quote=True)}">'
        f'<div class="feedlab">{sub_label}</div>'
        f'<button type="button" data-copy="{html.escape(feed_url, quote=True)}">'
        f'{copy_label}</button>'
        '</div>')
    nav = []
    def page_url(target: int) -> str:
        params = {"page": target}
        if token:
            params["token"] = token
        return "?" + urllib.parse.urlencode(params)
    if page > 1:
        nav.append(f'<a href="{page_url(page - 1)}">{"← 更新文章" if is_zh else "← Newer"}</a>')
    if page < pages:
        nav.append(f'<a href="{page_url(page + 1)}">{"更早文章 →" if is_zh else "Older →"}</a>')
    sub_line = (f"{total} 条 · 第 {page}/{pages} 页" if is_zh
                else f"{total} items · Page {page}/{pages}")
    empty_line = ("<p>还没有内容。回到 FeedGraph 运行一次这张图。</p>" if is_zh
                  else "<p>No entries yet. Run this graph in FeedGraph.</p>")
    return f'''<!doctype html><html lang="{html.escape(blog_lang)}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>
:root{{--bg:#f6f3ec;--surface:#fcfaf6;--fg:#1a1b1e;--muted:#595d66;--line:#d8d2c5;--accent:#1c3b57;--coin:#a87424}}
@media(prefers-color-scheme:dark){{:root{{--bg:#1a1b1e;--surface:#23252a;--fg:#f6f3ec;--muted:#989fa9;--line:#343840;--accent:#9bb6cc;--coin:#d9a443}}}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--fg);font:16px/1.8 system-ui,-apple-system,"PingFang SC",sans-serif}}
main{{max-width:720px;margin:auto;padding:36px 20px 72px}}h1{{font-size:25px;margin:0}}.sub,.meta{{color:var(--muted);font-size:13px}}
article{{padding:24px 0;border-top:1px solid var(--line)}}h2{{font-size:19px;line-height:1.45;margin:0 0 5px}}a{{color:var(--accent);text-decoration:none}}a:hover{{text-decoration:underline}}
article p{{color:var(--muted);font-size:14px;margin:10px 0 0}}.paging{{display:flex;justify-content:space-between;margin-top:22px}}
.feedbox{{display:inline-flex;align-items:center;gap:10px;margin:14px 0 4px;padding:6px 10px 6px 12px;
background:var(--surface);border:1px solid var(--line);border-radius:8px}}
.feedlab{{flex:0 0 auto;font-size:12px;color:var(--muted)}}
.feedbox button{{border:1px solid var(--line);background:none;color:var(--accent);border-radius:6px;
padding:5px 12px;font-size:12.5px;cursor:pointer}}
.feedbox button:hover{{border-color:var(--accent)}}
.fg-foot{{margin-top:44px;padding-top:18px;border-top:1px solid var(--line);display:flex;align-items:center;justify-content:flex-end;font-size:12px;color:var(--muted)}}
.fg-foot a{{color:var(--muted)}}
.fg-foot a:hover{{color:var(--accent)}}
</style></head><body><main><h1>{html.escape(title)}</h1>
<div class="sub">{sub_line}</div>
{feed_box}
{''.join(cards) or empty_line}
<nav class="paging">{'　'.join(nav)}</nav>
<footer class="fg-foot"><a href="https://inkandcoin.com/" target="_blank" rel="noopener">Ink &amp; Coin Studio</a></footer>
</main>
<script>(function(){{
var box=document.getElementById('fg-feed');
if(box){{
  var u=box.dataset.feed;
  if(u.charAt(0)==='/') u=location.origin+u;              // 没配 base_url 时用当前域名
  var t='';try{{t=localStorage.getItem('fg_feed_token')||'';}}catch(e){{}}
  if(t && u.indexOf('token=')<0) u+=(u.indexOf('?')<0?'?':'&')+'token='+encodeURIComponent(t);
  box.dataset.feed=u; box.querySelector('[data-copy]').dataset.copy=u;
}}
document.querySelectorAll('[data-copy]').forEach(function(b){{
function copy(u){{navigator.clipboard.writeText(u).then(function(){{
var o=b.textContent;b.textContent='{copied_label}';setTimeout(function(){{b.textContent=o;}},1200);}})
.catch(function(){{}});}}
b.onclick=function(){{copy(b.dataset.copy);}};
}});
}})();</script>
</body></html>'''


def article_page(graph_id: str, node_id: str, entry: dict, token: str = "") -> str:
    from .emit import _entries_lang, html_page

    is_zh = _entries_lang([entry]).lower().startswith("zh")
    back_url = with_token(node_path(graph_id, node_id), token)
    back_txt = "← 返回博客" if is_zh else "← Back to blog"
    back = f'<p><a href="{html.escape(back_url, quote=True)}">{back_txt}</a></p>'
    untitled = "（无标题）" if is_zh else "(Untitled)"
    sub = "原文链接见文末" if is_zh else "Original link at bottom"
    page = html_page(entry.get("title") or untitled, sub, [entry])
    return page.replace("<main>", f"<main>{back}", 1)
