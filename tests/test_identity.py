"""身份的两半：id 由系统生成、不可改；name 人随便改、什么都不会断。

这条约定是踩出来的：以前节点 id 是从类型/标题派生出来的可读串（`translate2`、
`steph-ango`），想给节点「改个名」就得改 id，而 id 被 `inputs` / `body_from` /
layout / preview / 派生缓存的键指着——改一次，下游全断。
现在 id 只做引用，名字归 `name`。
"""
from __future__ import annotations

import json
import re
import tomllib

import pytest

from feedgraph import feeds, ids, labels, paths, tomledit
from feedgraph.graph import Graph
from feedgraph.serve import graph_json, ref_candidates


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


NODES = """
[[node]]
id = "a1b2c3d4"
type = "source.rss"

[node.params]
url = "https://e.com/feed"

[[node]]
id = "d4c3b2a1"
type = "filter.topn"
inputs = ["a1b2c3d4"]

[node.params]
min_words = 20
"""


def _graph(root, extra: str = ""):
    p = root / "graph.toml"
    p.write_text(f'[graph]\nname = "测试"\n{NODES}{extra}')
    return p


# ---------------------------------------------------------------- ids
def test_generated_ids_have_no_readable_prefix():
    """连 `push-` 这种前缀都不要：前缀会被人当成语义，然后变成谎话。"""
    for make, n in ((ids.new_graph_id, 8), (ids.new_node_id, 8),
                    (ids.new_source_id, 12)):
        v = make()
        assert re.fullmatch(r"[0-9a-f]+", v), v
        assert len(v) == n
        assert "-" not in v


def test_generated_ids_do_not_repeat():
    made = {ids.new_node_id() for _ in range(200)}
    assert len(made) == 200


# ---------------------------------------------------------------- name 在 TOML 里
def test_add_node_writes_name_next_to_id(root):
    p = _graph(root)
    tomledit.add_node(p, "11112222", "map.translate", ["a1b2c3d4"], {"model": "m"},
                      name="  翻译  ")
    d = tomllib.loads(p.read_text())
    node = next(n for n in d["node"] if n["id"] == "11112222")
    assert node["name"] == "翻译"                     # 顺手 strip
    assert Graph.load(p).nodes["11112222"].name == "翻译"


def test_name_is_optional_and_absent_when_empty(root):
    p = _graph(root)
    tomledit.add_node(p, "11112222", "filter.topn", [], {})
    assert Graph.load(p).nodes["11112222"].name == ""
    assert "name" not in tomllib.loads(p.read_text())["node"][-1]


def test_set_node_name_replaces_and_removes(root):
    p = _graph(root)
    tomledit.set_node_name(p, "a1b2c3d4", "Sam Altman 的博客")
    assert Graph.load(p).nodes["a1b2c3d4"].name == "Sam Altman 的博客"
    # 再改一次：是替换，不是又加一行
    tomledit.set_node_name(p, "a1b2c3d4", "萨姆")
    node = tomllib.loads(p.read_text())["node"][0]
    assert node["name"] == "萨姆"                       # 替换，不是又加一行
    assert p.read_text().count('name = "') == 2         # 另一个是 [graph] 自己那行
    # 清空 = 删掉那一行（「没有名字」比「名字是空串」清楚）
    tomledit.set_node_name(p, "a1b2c3d4", "")
    assert "name" not in tomllib.loads(p.read_text())["node"][0]
    assert Graph.load(p).nodes["a1b2c3d4"].name == ""


def test_set_node_name_keeps_comments_and_wiring(root):
    """按行改的意义：手写的注释、顺序、inputs 都不该被一次改名重排。"""
    p = root / "graph.toml"
    p.write_text('[graph]\nname = "t"   # 手写的注释\n\n[[node]]\nid = "aa11"\n'
                 'type = "filter.topn"   # 保留我\ninputs = ["bb22"]\n\n[node.params]\n'
                 'min_words = 20   # 也别动\n\n[[node]]\nid = "bb22"\ntype = "source.rss"\n')
    tomledit.set_node_name(p, "aa11", "取前几条")
    text = p.read_text()
    assert "# 手写的注释" in text and "# 保留我" in text and "# 也别动" in text
    assert 'inputs = ["bb22"]' in text
    assert tomllib.loads(text)["node"][0]["name"] == "取前几条"


# ---------------------------------------------------------------- 画布上显示谁
def test_display_prefers_name_then_label_then_type(root):
    p = _graph(root)
    tomledit.set_node_name(p, "a1b2c3d4", "我的收件箱")
    got = {n["id"]: n for n in graph_json(p)["nodes"]}
    assert got["a1b2c3d4"]["display"] == "我的收件箱"
    # 没名字的节点用类型标签，至少别露出十六进制
    assert got["d4c3b2a1"]["display"] == "取前几条"
    assert got["d4c3b2a1"]["name"] == ""


def test_a_source_without_a_name_falls_back_to_the_type_label(root):
    """源节点没起名字时显示「RSS 源」，不露十六进制。"""
    p = root / "graph.toml"
    p.write_text('[graph]\nname = "t"\n\n[[node]]\nid = "aa11"\ntype = "source.rss"\n\n'
                 '[node.params]\nurl = "https://e.com/feed"\n')
    got = graph_json(p)["nodes"][0]
    assert got["display"] == "RSS 源"




# ---------------------------------------------------------------- 显示名：一条规则
def test_display_priority_is_one_rule():
    """name > label（源自带的标题）> 类型标签 > id。

    这个顺序只在 `labels.of()` 里写一次；画布、进度条、日志、订阅列表都调它。
    """
    assert labels.of("3f9a2c1b", "map.translate", "我的翻译", "feed 标题") == "我的翻译"
    assert labels.of("3f9a2c1b", "map.translate", "", "feed 标题") == "feed 标题"
    # 没人给它起名字：用类型标签，别把十六进制露给人
    assert labels.of("3f9a2c1b", "map.translate", "", "") == "翻译"
    assert labels.of("3f9a2c1b", "no.such.type", "", "") == "3f9a2c1b"   # 未知类型兜底
    assert labels.of("3f9a2c1b", "map.translate", "  翻译  ", "") == "翻译"   # 顺手 strip


def test_canvas_progress_and_feeds_agree_on_the_name(root):
    """同一个节点在画布、订阅列表、运行日志里必须是同一个名字。"""
    d = root / "graphs"
    d.mkdir()
    (d / "w.toml").write_text(
        '[graph]\nid = "7f3a91c2"\nname = "周报"\n\n[[node]]\nid = "e5f6a7b8"\n'
        'type = "sink.rss"\nname = "我的源"\ninputs = []\n\n'
        '[[node]]\nid = "11223344"\ntype = "filter.topn"\ninputs = ["e5f6a7b8"]\n')
    prev = root / "data" / "preview" / "7f3a91c2"
    prev.mkdir(parents=True)
    (prev / "e5f6a7b8.json").write_text(json.dumps([
        {"id": "rss:1", "title": "t", "url": "https://e.com/1", "body": "<p>x</p>",
         "published": "2026-11-06T00:00:00+00:00", "derived": {}}]), encoding="utf-8")

    shown = {n["id"]: n["display"] for n in graph_json(d / "w.toml")["nodes"]}
    assert shown["e5f6a7b8"] == "我的源"
    assert shown["11223344"] == "取前几条"            # 没名字 → 类型标签
    # 订阅列表、运行日志用的是同一份
    assert labels.graph_labels(Graph.load(d / "w.toml")) == shown
    node_feed = next(f for f in feeds.discover(d / "w.toml")["nodes"]
                     if f["node"] == "e5f6a7b8")
    assert node_feed["title"] == "我的源"


# ---------------------------------------------------------------- 指向节点的参数
def test_body_from_becomes_a_labelled_dropdown(root):
    """`body_from` 的值是节点 id，界面上得显示成「名字」的下拉，
    而且只能选自己的上游——产物只可能从上游流下来。"""
    # 出口节点已经删掉了（每个节点自己就是订阅点），这条规则现在只挂在 `body_from` 上
    p = root / "graph.toml"
    p.write_text('[graph]\nname = "t"\n\n'
                 '[[node]]\nid = "aaaa1111"\ntype = "source.rss"\nname = "入口"\n\n'
                 '[node.params]\nurl = "https://e.com/feed"\n\n'
                 '[[node]]\nid = "bbbb2222"\ntype = "map.translate"\nname = "翻译"\n'
                 'inputs = ["aaaa1111"]\n\n[node.params]\nmodel = "m"\nbody_from = ""\n\n'
                 '[[node]]\nid = "cccc3333"\ntype = "map.summarize"\nname = "摘要"\n'
                 'inputs = ["bbbb2222"]\n\n[node.params]\nbody_from = ""\n'
                 '')
    got = {n["id"]: n for n in graph_json(p)["nodes"]}

    tr = got["bbbb2222"]["schema"]["properties"]["body_from"]
    assert tr["enum"] == ["aaaa1111"]
    assert tr["enum_labels"] == {"aaaa1111": "入口"}      # 显示名字，不是 hex
    # 参数留空时下拉里默认选谁：链上最近的那个上游（不是额外的「自动」选项）
    assert tr["auto"] == "aaaa1111"

    deep = got["cccc3333"]["schema"]["properties"]["body_from"]
    assert deep["enum"] == ["aaaa1111", "bbbb2222"]       # 祖先都算候选
    assert deep["auto"] == "bbbb2222"


def test_a_stale_ref_value_is_still_shown_in_the_dropdown(root):
    """已经指歪的老数据仍然留在选项里（看得见才改得掉），但存的时候会被挡住。"""
    p = root / "graph.toml"
    p.write_text('[graph]\nname = "t"\n\n'
                 '[[node]]\nid = "aaaa1111"\ntype = "source.rss"\n\n[node.params]\n'
                 'url = "https://e.com/feed"\n\n'
                 '[[node]]\nid = "cccc3333"\ntype = "map.translate"\ninputs = ["aaaa1111"]\n\n'
                 '[node.params]\nbody_from = "deadbeef"\n')
    node = next(n for n in graph_json(p)["nodes"] if n["id"] == "cccc3333")
    assert node["schema"]["properties"]["body_from"]["enum"] == ["aaaa1111", "deadbeef"]
    assert ref_candidates(Graph.load(p), "cccc3333", "body_from") == [("aaaa1111", "RSS 源")]
