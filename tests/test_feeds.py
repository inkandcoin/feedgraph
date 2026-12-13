"""订阅列表的发现逻辑：**只有正式发布节点（sink.*）**才进这里。

中间节点的 feed 仍在画布上（点节点看产出、复制地址），但不在这里冒充产品。
"""
from __future__ import annotations

import json

import pytest

from feedgraph import feeds, paths


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


def _graph(root, extra=""):
    (root / "graph.toml").write_text(f"""
[graph]
name = "g"

[[node]]
id = "src"
type = "source.rss"

[node.params]
url = "https://e.com/feed"

[[node]]
id = "pick"
type = "filter.topn"
name = "挑三条"
inputs = ["src"]

[[node]]
id = "pub"
type = "sink.rss"
name = "正式发布"
inputs = ["pick"]
{extra}
""")


def _preview(root, nid, rows, gid="graph"):
    """模拟一次运行写出来的快照：data/preview/<图 id>/<节点 id>.json。"""
    d = root / "data" / "preview" / gid
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{nid}.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


ROWS = [
    {"id": "rss:1", "title": "原文标题", "url": "https://e.com/a",
     "published": "2026-11-06T00:00:00+00:00", "body": "<p>" + "字" * 300 + "</p>",
     "derived": {"zh": {"title": "译名", "body_html": "<p>" + "译" * 300 + "</p>",
                        "lang": "zh"}}},
    {"id": "rss:2", "title": "B", "url": "https://e.com/b",
     "published": "2026-11-05T00:00:00+00:00", "body": "<p>b</p>", "derived": {}},
]


def test_only_the_publish_node_is_a_feed(site):
    _graph(site)
    _preview(site, "src", ROWS)                          # 中间节点：画布上有，不进这里
    _preview(site, "pub", ROWS)
    got = feeds.discover(site / "graph.toml")
    (one,) = got["nodes"]
    assert one["title"] == "正式发布"
    assert one["path"] == "/feed/graph/pub.atom"          # 不是 src 的那条
    assert one["count"] == 2 and one["updated"].startswith("2026-11-06")
    assert got["total"] == 2 and got["has_sink"] is True


def test_middle_node_feed_is_not_offered_to_readers(site):
    """中间节点的调试 feed 只出现在图里：/feeds 上一条都不给。"""
    _graph(site)
    _preview(site, "src", ROWS)
    _preview(site, "pick", ROWS)
    got = feeds.discover(site / "graph.toml")
    assert got["nodes"] == [] and got["has_sink"] is True   # 有 sink 但还没跑 → 空


def test_graph_without_a_sink_says_so(site):
    """没有发布节点的图：has_sink=False，页面据此说「还没放发布节点」而不是「还没跑」。"""
    (site / "graph.toml").write_text(
        '[graph]\nname = "g"\n\n[[node]]\nid = "src"\ntype = "source.rss"\n\n'
        '[node.params]\nurl = "https://e.com/feed"\n')
    got = feeds.discover(site / "graph.toml")
    assert got["nodes"] == [] and got["has_sink"] is False


def test_feed_body_uses_the_published_composition_rules(site):
    """有译文就用译文当正文、标题也取译名——跟发布时是同一套规则（`emit.compose_entry`）。"""
    _graph(site)
    _preview(site, "pub", ROWS)
    entry = feeds.discover(site / "graph.toml")["nodes"][0]["entries"][0]
    assert entry["title"] == "译名"
    assert entry["excerpt"].endswith("…")               # 长正文要截断
    assert "译" in entry["excerpt"]


def test_node_without_a_snapshot_is_not_listed(site):
    """还没跑过的发布节点不占位：地址点了也是空的，别让人订一个 404。"""
    _graph(site)
    assert feeds.discover(site / "graph.toml")["nodes"] == []


def test_empty_preview_is_skipped(site):
    _graph(site)
    _preview(site, "pub", [])
    assert feeds.discover(site / "graph.toml")["nodes"] == []


def test_node_feeds_follow_the_id_not_the_name(site):
    """快照目录是 <图 id>。用 name 找的话，名字和 id 不一样的新图一条都列不出来
    （`name = "周报"`、`id = "7f3a91c2"` 是常态）。"""
    d = site / "graphs"
    d.mkdir()
    (d / "weekly.toml").write_text(
        '[graph]\nid = "7f3a91c2"\nname = "周报"\n\n[[node]]\nid = "pub"\n'
        'type = "sink.rss"\n')
    _preview(site, "pub", ROWS, gid="7f3a91c2")
    (node,) = feeds.discover(d / "weekly.toml")["nodes"]
    assert node["path"] == "/feed/7f3a91c2/pub.atom"


def test_broken_preview_json_does_not_crash(site):
    _graph(site)
    d = site / "data" / "preview" / "graph"
    d.mkdir(parents=True)
    (d / "pub.json").write_text("{坏的", encoding="utf-8")
    assert feeds.discover(site / "graph.toml")["nodes"] == []
