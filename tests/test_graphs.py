"""图册：三个名字各管一件事（id 生成不可变 / name 随便改 / slug 是 URL 别名）。

    id      生成、不可变   URL / layout / preview / schedule / sync_from
    name    必填、随便改   给人看的
    slug    可选、可改      `/graph/<id>/` 这个地址

"""
from __future__ import annotations

import json
import tomllib

import pytest

from feedgraph import graphs, paths, tomledit
from feedgraph.graph import Graph


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


def _id(name: str) -> str:
    return graphs.resolve(graphs.create(name).stem)["id"]


def test_file_without_id_falls_back_to_the_file_name(root):
    """手写的文件可以不带 id——文件名顶上。带了 id 就按 id 来（改文件名不换身份）。"""
    (root / "graphs").mkdir()
    (root / "graphs" / "hand.toml").write_text('[graph]\nname = "手写"\n')
    (root / "graphs" / "named.toml").write_text('[graph]\nid = "abcd1234"\nname = "带 id"\n')
    assert sorted(graphs.ids()) == ["abcd1234", "hand"]


def test_deleting_a_graph_also_drops_its_previews(root):
    """运行预览是这张图的东西；图没了它就没意义了。日志与派生缓存不删（站点级、要钱）。"""
    row = graphs.resolve(graphs.create("daily").stem)
    shots = root / "data" / "preview" / row["id"]
    shots.mkdir(parents=True)
    (shots / "n.json").write_text("[]")
    (root / "data" / "log").mkdir(parents=True, exist_ok=True)
    (root / "data" / "log" / "keep.jsonl").write_text("{}\n")
    graphs.delete(row["id"])
    assert not shots.exists()
    assert (root / "data" / "log" / "keep.jsonl").exists()


def test_graphs_live_in_the_graphs_directory_only(root):
    """根目录的 graph.toml 不再被当成一张图（那是多图之前的布局）。"""
    (root / "graph.toml").write_text('[graph]\nname = "不在册"\n')
    assert graphs.ids() == []
    p = graphs.create("图")
    assert graphs.ids() == [graphs.gid_of(p)]
    assert p.parent == root / "graphs"


# ---------------------------------------------------------------- 三个名字
def test_id_is_generated_and_name_is_required(root):
    p = graphs.create("每日摘要")
    meta = tomllib.loads(p.read_text())["graph"]
    assert len(meta["id"]) == 8 and meta["id"] != "每日摘要"
    assert meta["name"] == "每日摘要"
    with pytest.raises(graphs.GraphError):
        graphs.create("")


def test_renaming_the_file_does_not_change_the_identity(root):
    """id 写在文件里，文件名只是存储细节。"""
    (root / "graphs").mkdir()
    p = root / "graphs" / "a.toml"
    p.write_text('[graph]\nid = "abcd1234"\nname = "图"\n', encoding="utf-8")
    gid = graphs.ids()[0]
    p.rename(root / "graphs" / "renamed.toml")
    assert graphs.ids() == [gid]
    assert graphs.resolve(gid)["path"].name == "renamed.toml"


def test_create_makes_an_empty_graph(root):
    """新图是**白纸**：出口节点没了之后，模板里不该再塞一个没上游的占位节点。"""
    p = graphs.create("每日", "daily")
    row = graphs.resolve(p.stem)
    assert tomllib.loads(p.read_text())["graph"]["name"] == "每日"
    g = Graph.load(p)                              # 空图也要能读（画布上是空画布）
    assert g.id == row["id"] and g.nodes == {}
    assert "[[node]]" not in p.read_text()


def test_duplicate_copies_content_and_layout(root):
    src = graphs.resolve(graphs.create("daily").stem)
    graphs.save_layout(src["id"], {"in": {"x": 1, "y": 2}})
    p = graphs.duplicate(src["id"], "副本")
    row = graphs.resolve(p.stem)
    assert row["id"] != src["id"] and row["name"] == "副本"
    assert graphs.load_layout(row["id"]) == {"in": {"x": 1, "y": 2}}


def test_duplicate_gets_its_own_output_directory(root):
    """复制出来的图 id 是新的，出口又落在 out/<图 id>/<节点 id>/，所以产物天然分开——
    再也没有「两张图写同一个 out/ 互相覆盖」这回事（dir 参数已经删了）。"""
    src = graphs.resolve(graphs.create("daily").stem)
    p = graphs.duplicate(src["id"])
    row = graphs.resolve(p.stem)
    assert row["id"] != src["id"]
    assert paths.node_out(row["id"], "out") != paths.node_out(src["id"], "out")


def test_delete_removes_file_and_layout(root):
    row = graphs.resolve(graphs.create("daily").stem)
    graphs.save_layout(row["id"], {"x": 1})
    assert graphs.delete(row["id"]) is True
    assert not row["path"].exists()
    assert not graphs.layout_path(row["id"]).exists()
    assert graphs.ids() == []


def test_unknown_graph_says_what_exists(root):
    row = graphs.resolve(graphs.create("daily").stem)
    with pytest.raises(graphs.GraphError) as e:
        graphs.path_of("nope")
    assert "nope" in str(e.value) and row["id"] in str(e.value)


def test_default_only_answers_when_there_is_exactly_one(root):
    """多图之后「默认」是个猜谜：猜错了你会在别人的图上跑一趟，所以只在一张时替用户选。"""
    with pytest.raises(graphs.GraphError):
        graphs.default_id()                        # 一张都没有
    row = graphs.resolve(graphs.create("aaa").stem)
    assert graphs.default_id() == row["id"]        # 只有一张
    graphs.create("bbb")
    with pytest.raises(graphs.GraphError) as e:
        graphs.default_id()                        # 两张就要求指定
    assert "--graph" in str(e.value)


# ---------------------------------------------------------------- 布局
def test_layout_roundtrip(root):
    gid = _id("daily")
    assert graphs.load_layout(gid) == {}
    graphs.save_layout(gid, {"a": {"x": 3, "y": 4}})
    assert json.loads(graphs.layout_path(gid).read_text()) == {"a": {"x": 3, "y": 4}}


def test_broken_layout_json_does_not_crash(root):
    gid = _id("daily")
    p = graphs.layout_path(gid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{坏的")
    assert graphs.load_layout(gid) == {}


# ---------------------------------------------------------------- 复制
def test_duplicate_keeps_node_ids(root):
    """复制 = 同一套节点（连 id 都一样）：两张图共用同一批源，本来就是同一份数据。"""
    src = graphs.create("clips")
    tomledit.add_node(src, "aaaa1111", "source.rss", [], {"url": "https://e.com/feed"})
    before = tomllib.loads(src.read_text())
    copy = graphs.duplicate(graphs.gid_of(src), "clips2")
    after = tomllib.loads(copy.read_text())
    assert [n["id"] for n in before["node"]] == [n["id"] for n in after["node"]]
    assert before["node"][0]["params"] == after["node"][0]["params"]
    assert before["graph"]["id"] != after["graph"]["id"]
