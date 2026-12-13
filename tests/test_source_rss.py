"""source.rss：核心唯一的源。

它只认一个 URL——外部博客、别人的 Atom、自己发的静态文件，对它都一样。
所以这里测三件事：抓回来的东西进了日志、窗口从日志读（不是 feed 给多少读多少）、
`kinds` 过滤对 feed 里带的 category 也生效。
"""
from __future__ import annotations

import datetime as dt

import pytest
from helpers import FeedServer, atom

from feedgraph import paths
from feedgraph.node import REGISTRY, Ctx
from feedgraph.nodes.source_rss import SourceRSS, rss_source_id
from feedgraph.store import Log

NOW = dt.datetime(2026, 11, 8, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


def _run(url: str, **params) -> list:
    p = {"url": url, "days": 30, "kinds": "", "lang": "", "timeout": 10, **params}
    node = SourceRSS(p)
    ctx = Ctx(node_id="src", chain="c", now=NOW, params=p, log=lambda _m: None)
    return node.produce(ctx)


def test_fetch_writes_the_log_then_reads_the_window(root, tmp_path):
    """抓到的条目先落日志，窗口再从日志读——所以第二次 304 也不会「这一轮突然空」。"""
    with FeedServer(atom(entries=[{"title": "甲"}, {"title": "乙"}])) as url:
        first = _run(url)
        assert [e.title for e in first] == ["甲", "乙"]
        assert len(Log(paths.data("log")).load(days=None, source=rss_source_id(url))) == 2

        # 第二次：服务端还是那条 feed（这里不模拟 304），条目不会重复入库
        again = _run(url)
        assert len(again) == 2
        assert len(Log(paths.data("log")).load(days=None, source=rss_source_id(url))) == 2


def test_window_comes_from_the_log_not_the_feed(root):
    """`days` 是图的策略：feed 只给最近几条也无所谓，日志里存着的照样能读。"""
    with FeedServer(atom()) as url:
        _run(url)
        assert _run(url, days=0) == []        # 窗口缩到 0 天 → 读不到（条目是今天的）
        assert len(_run(url, days=30)) == 1


def test_kinds_filters_on_the_feed_category(root):
    """`<category term="excerpt">` 这类形态标记按它过滤。"""
    body = atom(entries=[{"title": "长文", "kind": "article"},
                         {"title": "划词", "kind": "excerpt"}])
    with FeedServer(body) as url:
        assert [e.title for e in _run(url)] == ["长文", "划词"]
        assert [e.title for e in _run(url, kinds="article")] == ["长文"]


def test_source_id_is_derived_from_the_url(root):
    """一个 URL 一个身份：同一地址永远同一个源，换地址就是另一个源（历史不跟）。"""
    a = rss_source_id("https://e.com/feed")
    assert a == rss_source_id("https://e.com/feed/")      # 归一化后同一个
    assert a != rss_source_id("https://e.com/other")
    with FeedServer(atom()) as url:
        _run(url)
        assert Log(paths.data("log")).load(days=None, source=rss_source_id(url))


def test_missing_url_is_a_loud_error(root):
    node = SourceRSS({"url": "", "days": 7, "kinds": "", "lang": "", "timeout": 10})
    with pytest.raises(ValueError) as e:
        node.produce(Ctx(node_id="src", chain="c", now=NOW, params={}, log=lambda _m: None))
    assert "url" in str(e.value)


def test_schema_is_just_an_url_plus_window(root):
    from feedgraph.node import coerce_params

    cls = REGISTRY["source.rss"]
    ok = coerce_params("source.rss", {"url": "https://e.com/f"}, cls.SCHEMA)
    assert ok["days"] == 7 and ok["kinds"] == "" and ok["timeout"] == 30
    with pytest.raises(ValueError):
        coerce_params("source.rss", {"url": "https://e.com/f", "source_id": "x"}, cls.SCHEMA)
