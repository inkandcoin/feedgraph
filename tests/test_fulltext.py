"""网页 → 正文：零依赖的 readability-lite + 节点层的三条规矩。

每一条都对应一个会静默出错的坑：

1. **正文区认错**：挑到导航/侧栏/页脚，读者看到的是一堆菜单。用一段结构完整的假页面钉住。
2. **链接和图片没了**：正文里的 `<a>`/`<img>` 要绝对地址，否则在读者那儿是死链/破图。
3. **换成了更短的**：feed 本来就给全文时，「获取全文」必须是空操作；抓不到时条目要原样过，
   而不是从 feed 里消失（那就是 `PASS` 与 `None` 的区别）。
"""
from __future__ import annotations

import datetime as dt

import pytest

from feedgraph import fulltext, paths
from feedgraph.contract import Entry, entry_id
from feedgraph.derive import Derive
from feedgraph.graph import _map_cached
from feedgraph.node import PASS, Ctx, Map, body_of
from feedgraph.nodes.map_fulltext import MapFulltext

NOW = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.UTC)
BASE = "https://e.com/post/1"

ARTICLE = "<p>" + ("这是第一段正文，讲清楚一件事的来龙去脉，" * 30) + "</p>"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


def page(body: str, *, title: str = "正文测试 | 某站") -> str:
    """一个「像真的」的页面：页头导航、正文、侧栏推荐、页脚版权都在。"""
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title}</title></head><body>
<header class="site-header"><nav><a href="/">首页</a> <a href="/about">关于</a>
<a href="/tags">标签</a></nav></header>
<main><article class="post">
{body}
</article>
<aside class="sidebar"><p>侧栏推荐：这些文章也很好看，点进来看看，点进来看看，点进来看看。</p></aside>
</main><footer><p>版权所有 © 某站，保留所有权利，转载请联系，转载请联系。</p></footer>
</body></html>"""


def ex(html: str, base: str = BASE, **kw) -> dict:
    """默认用**自带引擎**（lite）：这些用例钉的是我们自己的规则，外部库升级不该把它们弄红。"""
    kw.setdefault("engine", "lite")
    return fulltext.extract(html, base, **kw)


def sized(html: str, src: str) -> str:
    """那个 img 上写着的尺寸：`24` / `16x16` / `""`（没写）。"""
    import re
    m = re.search(r'<img src="' + re.escape(src) + r'"([^>]*)>', html)
    if m is None:
        return "（没有这张图）"
    w = re.search(r'width="(\d+)"', m.group(1))
    h = re.search(r'height="(\d+)"', m.group(1))
    if w and h:
        return f"{w.group(1)}x{h.group(1)}"
    return w.group(1) if w else ""


def _entry(body: str = "<p>feed 里只有一小段摘要</p>", **kw) -> Entry:
    return Entry(id=entry_id("s", "u1"), source="s", url=BASE, title="一篇文章",
                 body=body, lang="en", published=NOW, fetched=NOW, **kw)


# ---------------------------------------------------------------- 1. 正文区
def test_keeps_the_article_and_drops_the_shell():
    got = ex(page(ARTICLE), BASE)
    assert "这是第一段正文" in got["body_html"]
    for junk in ("侧栏推荐", "版权所有", "首页", "标签"):
        assert junk not in got["body_html"], junk
    assert got["title"] == "正文测试 | 某站"


def test_links_and_images_are_absolute():
    body = (f"{ARTICLE}<p>第二段，里面<a href='/rel/link'>有一个相对链接</a>，"
            f"还有一张图。</p><figure><img src='/img/a.png' alt='图一'>"
            f"<figcaption>图注</figcaption></figure>")
    got = ex(page(body), BASE)
    assert 'href="https://e.com/rel/link"' in got["body_html"]
    assert '<img src="https://e.com/img/a.png"' in got["body_html"]
    assert got["images"] == 1


def test_image_only_blocks_survive():
    """只剩一张图的块不能被「太短」规则顺手删掉：周报、画廊全是这种块。"""
    body = f"{ARTICLE}<div class='shot'><a href='/x'><img src='/b.png' alt=''></a></div>"
    assert "b.png" in ex(page(body), BASE)["body_html"]


def test_missing_body_falls_back_to_whole_page():
    """没有明显正文区（首页/索引页）时退回 body，而不是只交出一段页脚。"""
    card = "<div class='card'><a href='/p/1'>一个应用的介绍，写了它做什么用，谁在维护。</a></div>"
    got = ex(f"<html><body>{card * 3}</body></html>")
    assert got["chars"] > 0


# ---------------------------------------------------------------- 2. 截断 / 解码
def test_max_chars_cuts_at_block_boundary():
    body = "".join(f"<p>{i} 号段落。" + "这一段有一百来个字，" * 8 + "</p>" for i in range(10))
    got = ex(page(body), BASE, max_chars=250)
    assert got["truncated"] and got["chars"] <= 250
    assert got["body_html"].count("<p>") == got["body_html"].count("</p>")


def test_charset_from_meta_wins_over_a_wrong_header():
    """声明 utf-8 其实是 GB18030 的中文站不少：信头就得一页乱码。"""
    raw = page(ARTICLE).encode("gb18030")
    assert "这是第一段正文" in fulltext._decode(raw, "utf-8")


# ---------------------------------------------------------------- 3. 节点
def test_accepts_the_full_text_and_leaves_the_entry_alone(root, monkeypatch):
    short = _entry()
    monkeypatch.setattr(fulltext, "fetch", lambda *a, **kw: (BASE, page(ARTICLE)))
    node = MapFulltext({"min_chars": 400, "max_chars": 40000, "timeout": 20,
                        "images": True, "user_agent": "", "engine": "lite"})
    payload = node.apply_one(Ctx(node_id="n1", chain="c1", params={}, now=NOW,
                                 log=lambda _: None), short)
    assert payload["chars"] > 400 and "这是第一段正文" in payload["body_html"]
    assert short.body == "<p>feed 里只有一小段摘要</p>"        # 原文不动
    # 下游拿正文：派生 payload 里有 body_html，body_of 就取它
    assert "这是第一段正文" in body_of(short.copy_with_derived("n1", payload))


def test_does_not_swap_a_long_body_for_a_shorter_one(root, monkeypatch):
    long_entry = _entry("<p>" + "原文已经是全文了。" * 40 + "</p>")
    monkeypatch.setattr(fulltext, "fetch", lambda *a, **kw: (BASE, page("<p>短公告</p>")))
    node = MapFulltext({"min_chars": 400, "max_chars": 40000, "timeout": 20,
                        "images": True, "user_agent": "", "engine": "lite"})
    payload = node.apply_one(Ctx(node_id="n1", chain="c1", params={}, now=NOW,
                                 log=lambda _: None), long_entry)
    assert payload["fallback"] in ("too-short", "no-gain")
    assert "body_html" not in payload            # 不留一份副本，下游自然回落到原文
    assert body_of(long_entry.copy_with_derived("n1", payload)) == long_entry.body


def test_fetch_failure_passes_the_entry_through_without_caching(root, monkeypatch):
    """抓不到 ≠ 这条不要了。用 None（丢弃）的话，读者那条内容会从 feed 里消失。"""

    def boom(*a, **kw):
        raise fulltext.FulltextError("HTTP 403")

    monkeypatch.setattr(fulltext, "fetch", boom)
    node = MapFulltext({"min_chars": 400, "max_chars": 40000, "timeout": 20,
                        "images": True, "user_agent": "", "engine": "lite"})
    calls = []

    inner = node.apply_one

    def apply_one(ctx, entry):
        calls.append(entry.id)
        return inner(ctx, entry)

    node.apply_one = apply_one
    dr = Derive(root / "data" / "derive.sqlite")
    ctx = Ctx(node_id="n1", chain="c1", params={}, now=NOW, log=lambda _: None)
    for _ in range(2):
        out, hits, miss = _map_cached(node, ctx, [_entry()], dr, NOW.isoformat())
        assert [x.id for x in out] == [_entry().id]
        assert not out[0].derived               # 原样过：没有 payload
    assert len(calls) == 2                      # 没写缓存 → 下一轮还会再试


def test_pipeline_version_is_part_of_the_cache_key():
    """提取算法改了却命中旧缓存，就是「改了没生效」——所以它必须进参数链。"""
    node = MapFulltext({"min_chars": 400, "max_chars": 40000, "timeout": 20,
                        "images": True, "user_agent": "", "engine": "lite"})
    assert node.param_hash_input()["_pipeline"] == fulltext.PIPELINE


def test_pass_is_not_none():
    """两个标记的语义天差地别，别哪天被谁改成同一个值。"""
    assert PASS is not None and PASS is not False
    assert isinstance(PASS, object)


def test_node_is_a_map_so_it_lands_between_source_and_sink():
    assert issubclass(MapFulltext, Map) and MapFulltext.type == "map.fulltext"
    assert MapFulltext.LABEL == "获取全文"


# ---------------------------------------------------------------- 4. 图：内容还是装饰
CARD = ("<p>" + "正文一段，讲清楚一件事的来龙去脉，" * 8 + "</p>"
        "<figure class='kg-bookmark-card'><a href='/x'>"
        "<img class='kg-bookmark-icon' src='/fav.png' alt=''>"
        "<span>一个外部链接的标题，作者和站点名</span>"
        "<img src='/thumb.png' alt=''></a></figure>")


def test_icons_are_kept_but_sized_small():
    """赞助商条、书签卡、应用列表里的图要留，但**必须带尺寸**。

    源站靠 CSS 把它们缩成 2em（`.sh-list-logo{height:2em}`），我们拿不到那条 CSS；
    不给尺寸，`max-width:100%` 的阅读器就按原图渲染——512×512 的 logo 一屏一个。
    这是「logo 在 RSS 里变得很大」的全部原因。
    """
    out = ex(page(CARD), BASE)["body_html"]
    assert sized(out, "https://e.com/fav.png") == "24"      # class 里写着 icon
    assert sized(out, "https://e.com/thumb.png") == "24"    # 在带文字的链接里
    assert "一个外部链接的标题" in out


def test_source_size_attributes_win_over_the_icon_default():
    """作者在 `<img width height>` 里写明的尺寸是意图，照抄——行内图标那条只是兜底。"""
    body = (f"{ARTICLE}<p>行内：<img class='icon' src='/i.png' width='16' height='16'></p>"
            f"<figure><img src='/p.jpg' width='1200' height='630'></figure>")
    out = ex(page(body), BASE)["body_html"]
    assert sized(out, "https://e.com/i.png") == "16x16"
    assert sized(out, "https://e.com/p.jpg") == "1200x630"


def test_plain_figures_get_no_size_so_they_can_scale():
    """正经插图不给尺寸：给了 1200 宽就等于把手机上的图钉死在桌面尺寸上。"""
    out = ex(page(f"{ARTICLE}<figure><img src='/photo.jpg'></figure>"), BASE)["body_html"]
    assert sized(out, "https://e.com/photo.jpg") == ""


def test_real_figures_survive():
    """反过来：独立插图、点开看大图的链接，都是内容，一张都不能少。"""
    body = (f"{ARTICLE}<figure><img src='/photo.jpg' alt='一张真的插图'>"
            f"<figcaption>图注</figcaption></figure>"
            f"<p><a href='/big.jpg'><img src='/inline.jpg' alt=''></a></p>")
    got = ex(page(body), BASE)
    assert "photo.jpg" in got["body_html"] and got["images"] == 2
    assert "<ul>" in ex(page("<ul><li>甲</li></ul>" + ARTICLE), BASE)["body_html"]


def test_span_sections_keep_a_boundary():
    """span 拆壳之后要留边界：不然 `AFFiNE` + `Privacy-first…` 变成 `AFFiNEPrivacy-first`。"""
    body = ("<p>" + "正文一段话，写得长一点，" * 10 + "</p>"
            "<div><span class='name'>AFFiNE</span><span class='line'>Privacy-first knowledge base</span></div>")
    out = ex(page(body), BASE)["body_html"]
    assert "AFFiNE Privacy-first knowledge base" in out


# ---------------------------------------------------------------- 5. 两个引擎
def test_default_engine_is_the_one_we_can_iterate_on():
    """默认是自带引擎：规则在我们手里，不必等别人发版。

    默认值写在 `ENGINE_NAMES[0]` 一处；`extract()` 的签名也照着它，别的地方再抄一份就会漂。
    """
    got = fulltext.extract(page(ARTICLE), BASE)
    assert got["engine"] == "lite"
    assert "这是第一段正文" in got["body_html"]
    assert got["pipeline"] == fulltext.PIPELINE


def test_trafilatura_reports_its_own_version():
    """选了哪个引擎、装的是哪个版本，payload 里得写清（日志、画布都看这个字段）。"""
    pytest.importorskip("trafilatura")
    got = fulltext.extract(page(ARTICLE), BASE, engine="trafilatura")
    assert got["engine"].startswith("trafilatura/")
    assert "这是第一段正文" in got["body_html"]


def test_trafilatura_still_gets_our_image_sizes():
    """第三方库会把 class / width / height 全剥掉——尺寸必须从**源页面**上取。

    不这么做，读者那边又是一屏 512px 的 logo（上一版就是这个坑）。
    """
    pytest.importorskip("trafilatura")
    got = fulltext.extract(page(CARD), BASE)
    assert sized(got["body_html"], "https://e.com/fav.png") == "24"
    assert sized(got["body_html"], "https://e.com/thumb.png") == "24"


def test_falls_back_to_lite_when_the_library_gives_nothing():
    """抽不出来（或者没装）就回落自带引擎：宁可给原文，也不要交出一张白纸。"""
    pytest.importorskip("trafilatura")
    got = fulltext.extract("<html><body></body></html>", BASE)
    assert got["engine"].startswith("lite")


def test_unknown_engine_falls_back_to_lite_instead_of_crashing():
    got = fulltext.extract(page(ARTICLE), BASE, engine="readability.js")
    assert got["engine"] == "lite" and "这是第一段正文" in got["body_html"]


# ---------------------------------------------------------------- 6. 图标不许单独占一行
def test_icon_only_block_joins_a_neighbour():
    """`<p><img class=logo></p>` 单独成段的话，一圈应用列表就是「小图标 / 一行字」交替。"""
    body = (f"{ARTICLE}<p><img class='logo' src='/a.png'></p>"
            f"<p>应用二的说明文字，写得够长以免被当成噪音丢掉。</p>")
    out = ex(page(body))["body_html"]
    assert '<img src="https://e.com/a.png" alt="" width="24"' in out
    # 图标进了某一段里面，而不是自己占一个 <p>
    assert "<p><img " not in out


def test_icons_attach_to_the_previous_block_when_the_engine_puts_them_after():
    """trafilatura 把行内图挪到卡片**之后**：贴错边的话 logo 会挂到下一个应用名下。"""
    from feedgraph.blocks import Block
    icon = Block(kind="p", text="⟦img1⟧", refs={1: ("img", {"src": "https://e.com/a.png",
                                                          "width": "24"})})
    first = Block(kind="p", text="应用一")
    second = Block(kind="p", text="应用二")
    pairs = [(first, ""), (icon, ""), (second, "")]
    out = fulltext._merge_icon_blocks(pairs, "prev")
    assert [b.text for b, _ in out] == ["应用一 ⟦img1⟧", "应用二"]


# ---------------------------------------------------------------- 7. 三个引擎
def test_node_schema_offers_exactly_the_engines_fulltext_knows():
    """引擎名单只能有一份：加了引擎却在节点里没有，等于这个引擎不存在。"""
    from feedgraph.nodes.map_fulltext import MapFulltext
    enum = MapFulltext.SCHEMA["properties"]["engine"]["enum"]
    assert tuple(enum) == fulltext.ENGINE_NAMES and enum[0] == "lite"
    assert MapFulltext.SCHEMA["properties"]["engine"]["default"] == fulltext.ENGINE_NAMES[0]


def test_magic_html_engine_works_and_keeps_our_postprocessing():
    """magic-html：引擎换掉，产物形状不变——尺寸、列表、块模型都还是我们这层的事。"""
    pytest.importorskip("magic_html")
    got = fulltext.extract(page(CARD), BASE, engine="magic-html")
    assert got["engine"].startswith("magic-html/")
    assert "正文一段" in got["body_html"] and "一个外部链接的标题" in got["body_html"]
    assert sized(got["body_html"], "https://e.com/fav.png") == "24"    # 尺寸还认得出来
    assert sized(got["body_html"], "https://e.com/thumb.png") == "24"
