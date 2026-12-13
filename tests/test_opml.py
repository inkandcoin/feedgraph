"""OPML 导入/导出：宽松读、规范写、按 canonical URL 去重。"""
from __future__ import annotations

import io
import json

import pytest

from feedgraph import opml, paths
from feedgraph.cli import main
from feedgraph.graph import Graph

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0">
  <head><title>我的订阅</title></head>
  <body>
    <outline text="科技">
      <outline type="rss" text="示例源" xmlUrl="https://e.com/feed?utm_source=x"/>
      <outline type="rss" title="另一个" xmlUrl="https://b.com/rss"/>
    </outline>
    <outline type="rss" text="重复" xmlUrl="https://e.com/feed"/>
    <outline text="本地文件" xmlUrl="file:///tmp/x.xml"/>
    <outline text="分组而已"/>
  </body>
</opml>"""


def test_parse_nested_outlines_and_dedupe():
    rows = opml.parse(FEED)
    assert [r["title"] for r in rows] == ["示例源", "另一个"]
    assert rows[0]["url"].startswith("https://e.com/feed")


def test_parse_rejects_bad_input():
    with pytest.raises(ValueError):
        opml.parse("<rss></rss>")
    with pytest.raises(ValueError):
        opml.parse("not xml at all")


def test_build_roundtrips_and_escapes():
    rows = [{"title": "A & B", "url": "https://e.com/feed?x=1&y=2"}]
    xml = opml.build(rows, title="导出")
    assert "xmlUrl=" in xml and "&amp;" in xml
    assert opml.parse(xml) == rows


def _graph_file(tmp_path) -> str:
    p = tmp_path / "graphs" / "g.toml"
    p.parent.mkdir(parents=True)
    p.write_text('[graph]\nid = "g"\nname = "订阅"\n\n'
                 '[[node]]\nid = "src"\ntype = "source.rss"\n\n'
                 '[node.params]\nurl = "https://e.com/feed"\ndays = 7\n', encoding="utf-8")
    return str(p)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


def test_cli_import_builds_one_list_node_and_skips_existing(root, tmp_path, capsys):
    """OPML 拉平之后灌进**一个** `source.rsslist`，不是建 N 个 source.rss。"""
    path = _graph_file(tmp_path)
    feed = tmp_path / "subs.opml"
    feed.write_text(FEED, encoding="utf-8")
    assert main(["opml", "import", str(feed), "--graph", path]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["added"] == 1 and rep["skipped"] == 1     # e.com/feed 已存在
    g = Graph.load(path)
    lists = [n for n in g.nodes.values() if n.type == "source.rsslist"]
    assert len(lists) == 1 and rep["node"] == lists[0].id
    assert lists[0].params["urls"] == ["https://b.com/rss"]


def test_cli_export_writes_opml(root, tmp_path, capsys):
    path = _graph_file(tmp_path)
    out = tmp_path / "out.opml"
    assert main(["opml", "export", "--graph", path, "--out", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert "https://e.com/feed" in text
    assert opml.parse(text)[0]["url"] == "https://e.com/feed"


def test_export_includes_list_node_urls_and_files(root, tmp_path, capsys):
    """导出只看 source.rss 的话，清单节点里的源会整批蒸发。"""
    (tmp_path / "graphs").mkdir(exist_ok=True)
    (tmp_path / "sources").mkdir(exist_ok=True)
    (tmp_path / "sources" / "ai.txt").write_text(
        "# 分组注释\nhttps://file.example/feed\n\n", encoding="utf-8")
    path = tmp_path / "graphs" / "g.toml"
    path.write_text("""[graph]
id = "g"
name = "图"

[[node]]
id = "aa"
type = "source.rsslist"
[node.params]
urls = ["https://inline.example/feed"]
file = "sources/ai.txt"
""", encoding="utf-8")
    out = tmp_path / "out.opml"
    assert main(["opml", "export", "--graph", str(path), "--out", str(out)]) == 0
    rows = {r["url"]: r["title"] for r in opml.parse(out.read_text(encoding="utf-8"))}
    assert set(rows) == {"https://inline.example/feed", "https://file.example/feed"}
    # 清单里的源没有单独名字：标题用 host，否则 62 条会全是同一个节点名
    assert rows["https://inline.example/feed"] == "inline.example"
    assert rows["https://file.example/feed"] == "file.example"


def test_cli_import_from_stdin(root, tmp_path, monkeypatch, capsys):
    path = _graph_file(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO(FEED))
    assert main(["opml", "import", "--graph", path]) == 0
    assert json.loads(capsys.readouterr().out)["added"] == 1
