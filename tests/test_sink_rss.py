"""sink.rss：把产物正式发布成 Atom + 可读页。

三个要钉住的点：
1. 它写静态文件，且现场 `.atom` 和落盘那份用同一套组合规则（标题/副标题/图标）。
2. 它是 pass-through：不改条目、不产 payload，下游拿到的还是原样 FeedDoc。
3. 只有 sink 节点进 /feeds；中间节点的调试 feed 留在画布上（test_feeds.py 钉着）。
"""
from __future__ import annotations

import datetime as dt
import pathlib

import pytest

from feedgraph import paths
from feedgraph.contract import Entry
from feedgraph.emit import SUBTITLE
from feedgraph.node import REGISTRY, Ctx, Sink
from feedgraph.nodes.sink_rss import SinkRSS
from feedgraph.serve import _node_atom, _preview_rows

NOW = dt.datetime(2026, 11, 8, 12, 0, tzinfo=dt.UTC)


def _entry(title="原文", body="<p>正文</p>", translated=False):
    derived = ({"zh": {"title": "译名", "body_html": "<p>译文</p>", "lang": "zh"}}
               if translated else {})
    return Entry(id="rss:1", source="s", url="https://e.com/a", title=title,
                 body=body, lang="en", published=NOW, fetched=NOW, derived=derived)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "graphs").mkdir()
    (tmp_path / "graphs" / "g.toml").write_text(
        '[graph]\nid = "g"\nname = "我的中文博客"\n\n'
        '[[node]]\nid = "pub"\ntype = "sink.rss"\n\n[node.params]\ntitle = "正式标题"\n')
    return tmp_path


def test_sink_rss_is_registered_as_a_sink(root):
    assert issubclass(REGISTRY["sink.rss"], Sink)
    # 先只做 RSS：没有别的发布节点类型冒充「正式发布」
    assert {t for t, c in REGISTRY.items() if issubclass(c, Sink)} == {"sink.rss"}


def test_emit_writes_atom_and_page_with_the_formal_title(root):
    logs = []
    ctx = Ctx(node_id="pub", chain="c", params=SinkRSS({
        "title": "", "subtitle": "", "icon": ""}).params,
        now=NOW, log=logs.append, graph_id="g")
    rep = SinkRSS({"title": "", "subtitle": "", "icon": ""}).emit(ctx, [_entry(translated=True)])
    assert rep["title"] == "我的中文博客"         # 标题空 → 回落图名
    atom = pathlib.Path(rep["atom"]).read_text(encoding="utf-8")
    assert "<title>我的中文博客</title>" in atom
    assert SUBTITLE in atom                        # 正式副标题，不是「这一轮产出」
    assert "正式标题" not in atom
    assert pathlib.Path(rep["html"]).is_file()


def test_emitted_counts_new_and_changed_against_the_last_write(root):
    """出口报「新增 / 改动」：跟上一次落盘的 feed.json 比，不是跟条目的 updated 比。

    重新翻译不会动 `entry.updated`，那样「译文改进了」会被当成「没变」。
    """
    node = SinkRSS({"title": "", "subtitle": "", "icon": ""})
    ctx = Ctx(node_id="pub", chain="c", params=node.params, now=NOW, graph_id="g")

    node.emit(ctx, [_entry()])
    assert node.emitted() == (1, 0)          # 第一次：全新

    node.emit(ctx, [_entry()])
    assert node.emitted() == (0, 0)          # 一模一样：没变

    node.emit(ctx, [_entry(translated=True)])
    assert node.emitted() == (0, 1)          # 同一条 id，译文换了 → 改动

    second = _entry(title="第二条")
    second.id = "rss:2"
    node.emit(ctx, [_entry(translated=True), second])
    assert node.emitted() == (1, 0)          # 多了一条


def test_explicit_title_and_subtitle_override(root):
    p = {"title": "正式标题", "subtitle": "我自己写的副标题", "icon": ""}
    rep = SinkRSS(p).emit(Ctx(node_id="pub", chain="c", params=p, now=NOW, graph_id="g"),
                          [_entry()])
    atom = pathlib.Path(rep["atom"]).read_text(encoding="utf-8")
    assert "<title>正式标题</title>" in atom and "我自己写的副标题" in atom


def test_live_atom_matches_the_written_one(root):
    """点 `/feed/g/pub.atom` 看到的，和落盘的 feed.atom 必须是同一份内容规则。"""
    p = {"title": "正式标题", "subtitle": "", "icon": ""}
    written = SinkRSS(p).emit(Ctx(node_id="pub", chain="c", params=p, now=NOW, graph_id="g"),
                              [_entry(translated=True)])
    prev = root / "data" / "preview" / "g"
    prev.mkdir(parents=True)
    (prev / "pub.json").write_text(
        '[{"id":"rss:1","source":"s","url":"https://e.com/a","title":"原文",'
        '"body":"<p>正文</p>","published":"2026-11-08T12:00:00+00:00",'
        '"fetched":"2026-11-08T12:00:00+00:00","derived":{"zh":{"title":"译名",'
        '"body_html":"<p>译文</p>","lang":"zh"}}}]', encoding="utf-8")
    rows = _preview_rows("pub", "g")
    live = _node_atom("g", "pub", "我的中文博客", rows, "https://example.com",
                      formal=True, params=p).decode()
    disk = pathlib.Path(written["atom"]).read_text(encoding="utf-8")
    for piece in ("<title>正式标题</title>", SUBTITLE, "译文", "译名"):
        assert piece in live and piece in disk


def test_middle_node_atom_is_still_marked_as_a_snapshot(root):
    """中间节点的 feed 没消失，但副标题老实说「不是正式发布的 feed」。"""
    prev = root / "data" / "preview" / "g"
    prev.mkdir(parents=True)
    (prev / "zh.json").write_text(
        '[{"id":"rss:1","source":"s","url":"https://e.com/a","title":"原文",'
        '"body":"<p>正文</p>","published":"2026-11-08T12:00:00+00:00",'
        '"fetched":"2026-11-08T12:00:00+00:00","derived":{}}]', encoding="utf-8")
    live = _node_atom("g", "zh", "我的中文博客", _preview_rows("zh", "g"),
                      "https://example.com").decode()
    assert "不是正式发布的 feed" in live and SUBTITLE not in live
