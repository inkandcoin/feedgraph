"""站点 baseURL：一处配置，所有对外 URL 都从它拼。

这一层的错都是静默的——配错了不报错，只是订阅地址打不开。所以测试要钉住三件事：
优先级（env > config）、没配时**不许编域名**、`out/` → `/feed/` 的路径映射只有一份。
"""
from __future__ import annotations

import datetime as dt

import pytest

from feedgraph import paths, site
from feedgraph.contract import Entry
from feedgraph.emit import atom_feed, compose_entry, feed_icon, feed_meta


@pytest.fixture
def proj(tmp_path, monkeypatch):
    """假项目根：graph.toml + out/，并把 HOME 挪开（别读真实 ~/.config）。"""
    monkeypatch.setattr(paths, "_root", tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv(site.ENV, raising=False)
    site.reset()
    (tmp_path / "out").mkdir()
    (tmp_path / "graph.toml").write_text('[graph]\nname = "t"\n', encoding="utf-8")
    yield tmp_path
    site.reset()


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_config_supplies_base_url(proj):
    _write(proj / "config.toml", '[site]\nbase_url = "https://fg.example/"\n')
    assert site.base_url() == "https://fg.example"          # 末尾斜杠去掉，拼的时候自己加
    assert site.url("/feed/x.atom") == "https://fg.example/feed/x.atom"
    assert site.source().startswith("config:")


def test_user_config_is_used_when_root_has_none(proj):
    _write(proj / "home" / ".config" / "feedgraph" / "config.toml",
           '[site]\nbase_url = "https://user.example"\n')
    assert site.base_url() == "https://user.example"


def test_env_beats_config(proj, monkeypatch):
    _write(proj / "config.toml", '[site]\nbase_url = "https://from-file"\n')
    monkeypatch.setenv(site.ENV, "http://127.0.0.1:8789")
    assert site.base_url() == "http://127.0.0.1:8789"
    assert site.source() == "env"


def test_missing_config_does_not_invent_a_domain(proj):
    assert site.base_url() == ""
    assert site.url("/feed/x.atom") == "/feed/x.atom"       # 只给路径，别拼出 //feed/…
    assert site.source() == ""
    assert site.problem() == ""


def test_bad_scheme_is_ignored_but_explained(proj):
    _write(proj / "config.toml", '[site]\nbase_url = "feedgraph.example.com"\n')
    assert site.base_url() == ""                            # 不猜、不补 https://
    assert "不是 http" in site.problem()


def test_feed_addresses_hang_off_the_node(proj):
    """地址只由身份拼：/feed/<图 id>/<节点 id>.atom，跟磁盘布局无关。"""
    assert site.node_feed_path("aabbccdd", "11223344") == "/feed/aabbccdd/11223344.atom"
    assert site.node_file_path("aabbccdd", "11223344", "/d/x.html") == \
        "/feed/aabbccdd/11223344/d/x.html"


def _entry() -> Entry:
    now = dt.datetime(2026, 11, 8, 10, 0, tzinfo=dt.UTC)
    return Entry(id="rss:abc", source="cp", url="https://e.com/post", title="Post",
                 body="<p>hello</p>", lang="en", published=now, fetched=now,
                 derived={"zh": {"title": "帖子", "body_html": "<p>你好</p>", "lang": "zh"}})


def _feed_atom(proj, entries, icon_override: str = "", title: str = "订阅出口") -> str:
    """按发布时那套把 Atom 拼出来（不再落盘也算：元数据只有 `feed_meta` 一处）。"""
    recs = [compose_entry(e) for e in entries]
    icon = icon_override or feed_icon(recs)
    meta = feed_meta(title=title, base=site.base_url(), graph_id="aabbccdd",
                     node_id="out", icon=icon)
    return atom_feed(meta["title"], meta["page_link"], meta["self_link"], recs,
                     dt.datetime.now(dt.UTC), icon=meta["icon"])


def test_feed_self_link_follows_base_url(proj):
    _write(proj / "config.toml", '[site]\nbase_url = "https://fg.example"\n')
    atom = _feed_atom(proj, [_entry()])
    # <link rel="self"> 就是这个节点的地址：/feed/<图 id>/<节点 id>.atom
    assert 'href="https://fg.example/feed/aabbccdd/out.atom"' in atom
    # alternate → 这个节点的**页面**（不是站点根，也不是 XML）：读者点开该看到内容
    assert 'href="https://fg.example/feed/aabbccdd/out/"' in atom


def test_feed_links_are_relative_when_base_url_is_missing(proj):
    """没配 baseURL 时不许编域名：只给路径，宁可少一半也不写一个错的首页链接。"""
    atom = _feed_atom(proj, [_entry()])
    assert 'href="/feed/aabbccdd/out.atom"' in atom
    assert "fg.example" not in atom


# ---------------------------------------------------------------- feed 图标
def test_output_feed_inherits_the_upstream_icon(proj):
    """上游 feed 的图标（Substack 的 `<image><url>`）一路传到 feed 的 `<icon>`。"""
    e = _entry()
    e.source_icon = "https://cdn.example/a.png"
    assert "<icon>https://cdn.example/a.png</icon>" in _feed_atom(proj, [e])


def test_mixed_sources_fall_back_to_the_site_icon(proj):
    """把几个号合进一条 feed 时，硬挑其中一个的头像当整条 feed 的图标是在撒谎。"""
    _write(proj / "config.toml",
           '[site]\nbase_url = "https://fg.example"\nicon = "https://fg.example/i.png"\n')
    a, b = _entry(), _entry()
    a.source_icon, b.source_icon = "https://cdn.example/a.png", "https://cdn.example/b.png"
    assert "<icon>https://fg.example/i.png</icon>" in _feed_atom(proj, [a, b])


def test_no_icon_anywhere_means_no_icon_element(proj):
    """没有就干脆不写：别猜 favicon.ico——那多半是 404，读者显示破图标更难看。"""
    assert "<icon>" not in _feed_atom(proj, [_entry()])


def test_icon_override_wins(proj):
    e = _entry()
    e.source_icon = "https://cdn.example/a.png"
    atom = _feed_atom(proj, [e], icon_override="https://mine.example/x.png")
    assert "<icon>https://mine.example/x.png</icon>" in atom
    assert "cdn.example" not in atom


def test_feed_icon_is_parsed_from_rss_and_atom(proj):
    """抓取侧：RSS 2.0 的 `<image><url>`、Atom 的 `<icon>` / `<logo>` 都要认。"""
    import xml.etree.ElementTree as ET

    from feedgraph import fetch

    rss = ("<?xml version='1.0'?><rss version='2.0'><channel><title>t</title>"
           "<image><url>https://e.com/i.png</url></image></channel></rss>")
    assert fetch._feed_meta(ET.fromstring(rss))["icon"] == "https://e.com/i.png"

    atom_xml = ("<?xml version='1.0'?><feed xmlns='http://www.w3.org/2005/Atom'>"
                "<title>t</title><icon>https://e.com/i.png</icon></feed>")
    assert fetch._feed_meta(ET.fromstring(atom_xml))["icon"] == "https://e.com/i.png"

    # 播客那种 <itunes:image href>
    pod = ("<?xml version='1.0'?><rss version='2.0' "
           "xmlns:itunes='http://www.itunes.com/dtds/podcast-1.0.dtd'><channel>"
           "<title>t</title><itunes:image href='https://e.com/p.png'/></channel></rss>")
    assert fetch._feed_meta(ET.fromstring(pod))["icon"] == "https://e.com/p.png"
