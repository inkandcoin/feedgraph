"""JSON Feed 1.1：和 Atom 是同一批条目的另一种格式，不是另一套内容规则。

要钉住的三件事：
1. 结构合法（version/title/items，日期是 RFC 3339、id 和 Atom 一致）。
2. 标题、副标题、条目内容跟 Atom 完全一样（同一个 `compose_entry`）。
3. 落盘（feed.json）、现场路由（`/feed/<图>/<节点>.json`）都有。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib

import pytest

from feedgraph import paths, site
from feedgraph.contract import Entry
from feedgraph.emit import JSON_FEED_VERSION, feed_meta, json_feed
from feedgraph.node import Ctx
from feedgraph.nodes.sink_rss import SinkRSS
from feedgraph.serve import _node_json, _preview_rows

NOW = dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.UTC)


def _entry(n: int = 1, **over) -> Entry:
    base = dict(id=f"rss:{n}", source="s", url=f"https://e.com/{n}", title=f"标题 {n}",
                body="<p>正文</p>", lang="zh", published=NOW, fetched=NOW,
                author="作者", source_label="示例源")
    base.update(over)
    return Entry(**base)


def _rec(**over) -> dict:
    from feedgraph.emit import compose_entry

    return compose_entry(_entry(**over))


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    monkeypatch.setattr(site, "_override", None)
    site.set_base_url("https://feedgraph.example.com")
    (tmp_path / "graphs").mkdir()
    (tmp_path / "graphs" / "g.toml").write_text(
        '[graph]\nid = "g"\nname = "我的中文博客"\n\n'
        '[[node]]\nid = "pub"\ntype = "sink.rss"\n', encoding="utf-8")
    yield tmp_path
    site.reset()


def test_json_feed_has_the_spec_shape():
    meta = feed_meta(title="每日", base="https://e.com", graph_id="g", node_id="pub")
    doc = json.loads(json_feed(meta, [_rec()], subtitle="副标题"))
    assert doc["version"] == JSON_FEED_VERSION
    assert doc["title"] == "每日"
    assert doc["home_page_url"] == "https://e.com/feed/g/pub/"
    assert doc["feed_url"] == "https://e.com/feed/g/pub.json"
    assert doc["description"] == "副标题"
    (item,) = doc["items"]
    assert item["id"] == "rss:1" and item["url"] == "https://e.com/1"
    assert item["title"] == "标题 1" and "<p>正文</p>" in item["content_html"]
    assert item["date_published"] == "2026-12-04T09:00:00Z"
    assert item["language"] == "zh" and item["authors"] == [{"name": "作者"}]


def test_json_feed_dates_and_updated_only_when_it_changed():
    later = NOW + dt.timedelta(hours=2)
    rec = _rec(updated=later)
    item = json.loads(json_feed(feed_meta(title="t", base="", graph_id="g", node_id="n"),
                                [rec]))["items"][0]
    assert item["date_modified"] == "2026-12-04T11:00:00Z"
    plain_rec = _rec()
    item = json.loads(json_feed(feed_meta(title="t", base="", graph_id="g", node_id="n"),
                                [plain_rec]))["items"][0]
    assert "date_modified" not in item


def test_no_icon_or_feed_url_is_invented_when_not_configured():
    doc = json.loads(json_feed(feed_meta(title="t", base="", graph_id="g", node_id="n"),
                               [_rec()]))
    assert "icon" not in doc
    assert doc["feed_url"] == "/feed/g/n.json"


def test_sink_writes_feed_json_next_to_atom(root):
    params = {"title": "", "subtitle": "", "icon": ""}
    rep = SinkRSS(params).emit(Ctx(node_id="pub", chain="c", params=params, now=NOW,
                                   graph_id="g"), [_entry()])
    disk = json.loads(pathlib.Path(rep["json"]).read_text(encoding="utf-8"))
    assert disk["title"] == "我的中文博客"
    assert disk["feed_url"] == "https://feedgraph.example.com/feed/g/pub.json"
    assert disk["items"][0]["id"] == "rss:1"


def test_live_json_route_matches_the_written_one(root):
    params = {"title": "正式标题", "subtitle": "我的副标题", "icon": ""}
    written = SinkRSS(params).emit(Ctx(node_id="pub", chain="c", params=params, now=NOW,
                                       graph_id="g"), [_entry()])
    prev = root / "data" / "preview" / "g"
    prev.mkdir(parents=True)
    (prev / "pub.json").write_text(
        json.dumps([{**_entry().to_json(),
                     "derived": {"pub": {"body_html": "<p>正文</p>"}}}], ensure_ascii=False),
        encoding="utf-8")
    rows = _preview_rows("pub", "g")
    live = json.loads(_node_json("g", "pub", "我的中文博客", rows, "https://feedgraph.example.com",
                                 formal=True, params=params))
    disk = json.loads(pathlib.Path(written["json"]).read_text(encoding="utf-8"))
    assert live["title"] == disk["title"] == "正式标题"
    assert live["description"] == disk["description"] == "我的副标题"
    assert live["items"][0]["id"] == disk["items"][0]["id"]


def test_write_outputs_reports_the_json_path(root):
    params = {"title": "", "subtitle": "", "icon": ""}
    rep = SinkRSS(params).emit(Ctx(node_id="pub", chain="c", params=params, now=NOW,
                                   graph_id="g"), [_entry()])
    assert rep["json"].endswith("feed.json")
    assert pathlib.Path(rep["json"]).is_file()
