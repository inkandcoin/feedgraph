"""`feedgraph publish`：把一个节点的产出落成静态文件。

以前这是 `sink.atom` 节点干的活。它不该是图里的一环（每个节点本身就有订阅地址），
但「导出一份能被反代/CDN 直接托管的文件」还是有用的——所以变成一个动作，而不是一条边。
"""
from __future__ import annotations

import datetime as dt
import json

import pytest

from feedgraph import paths, publish

NOW = dt.datetime(2026, 11, 21, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "graphs").mkdir()
    (tmp_path / "graphs" / "g.toml").write_text(
        '[graph]\nname = "周报"\n\n'
        '[[node]]\nid = "zh"\ntype = "map.translate"\ninputs = ["cp"]\n\n'
        '[node.params]\nmodel = "m"\n\n'
        '[[node]]\nid = "cp"\ntype = "source.rss"\n\n'
        '[node.params]\nurl = "https://e.com/feed"\n')
    return tmp_path


def _snapshot(root, rows, gid="g", nid="zh"):
    d = root / "data" / "preview" / gid
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{nid}.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")


ROWS = [{
    "id": "rss:1", "source": "cp", "source_label": "示例源", "url": "https://e.com/1",
    "title": "Original title", "body": "<p>original</p>",
    "published": "2026-11-20T10:00:00+00:00",
    "derived": {"zh": {"title": "译名", "body_html": "<p>译文</p>", "lang": "zh"}},
}]


def test_publish_writes_atom_and_page_from_the_snapshot(root):
    _snapshot(root, ROWS)
    rep = publish.publish(root / "graphs" / "g.toml", "zh", now=NOW)
    out = root / "out" / "g" / "zh"
    atom = (out / "feed.atom").read_text(encoding="utf-8")
    page = (out / "index.html").read_text(encoding="utf-8")
    assert rep["entries"] == 1
    assert "译名" in atom and "译名" in page          # 用的是组合规则，不是原文
    # alternate 指节点页面：读者点开看到内容，而不是 XML
    assert "/feed/g/zh/" in atom


def test_publish_refuses_a_node_that_never_ran(root):
    with pytest.raises(ValueError) as e:
        publish.publish(root / "graphs" / "g.toml", "zh", now=NOW)
    assert "还没跑过" in str(e.value)


def test_publish_refuses_an_unknown_node(root):
    _snapshot(root, ROWS)
    with pytest.raises(ValueError) as e:
        publish.publish(root / "graphs" / "g.toml", "nope", now=NOW)
    assert "没有节点" in str(e.value)
