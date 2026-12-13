"""运行进度：状态机、边界，以及 run() 是不是真的往里写。

这个功能的失败方式很安静——画布上一条进度都不动，看上去和「跑得很慢」一模一样。
所以测试盯的是「谁在跑、第几条、跑完了没」这三个数。
"""
from __future__ import annotations

import datetime as dt
import re

import pytest
from helpers import src, write_sources

from feedgraph import paths, progress
from feedgraph.derive import Derive
from feedgraph.graph import Graph, run


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    for p in list(progress._CURRENT):
        progress._CURRENT.pop(p, None)
    return tmp_path


def test_states_walk_from_wait_to_done():
    p = progress.Progress("g", [("a", "source.rss"), ("b", "map.translate")])
    assert [n["state"] for n in p.snapshot()["nodes"]] == ["wait", "wait"]

    p.begin("a")
    assert p.snapshot()["current"] == "a"
    assert p.snapshot()["nodes"][0]["state"] == "now"

    p.begin("b", 4)
    p.step("b")
    p.step("b")
    snap = p.snapshot()
    assert snap["nodes"][1]["done"] == 2 and snap["nodes"][1]["total"] == 4
    assert snap["current"] == "b"

    p.finish("b", entries_out=3, seconds=1.25)
    n = p.snapshot()["nodes"][1]
    assert n["state"] == "done" and n["seconds"] == 1.25 and n["entries_out"] == 3


def test_expect_replaces_an_unknown_total():
    """reduce 要先分桶才知道要综合几次。"""
    p = progress.Progress("g", [("d", "reduce.merge")])
    p.begin("d")                       # total=0：不知道
    assert p.snapshot()["nodes"][0]["total"] == 0
    p.expect("d", 3)
    p.step("d")
    assert p.snapshot()["nodes"][0]["total"] == 3


def test_failure_is_recorded():
    p = progress.Progress("g", [("a", "source.rss")])
    p.begin("a")
    p.fail("a", "HTTP 502")
    snap = p.snapshot()
    assert snap["status"] == "error" and "502" in snap["error"]


def test_only_one_running_tracker_per_graph():
    first = progress.start("g", [("a", "source.rss")])
    assert first is not None
    assert progress.start("g", [("a", "source.rss")]) is None     # 还在跑
    progress.close(first, "done")
    again = progress.start("g", [("a", "source.rss")])
    assert again is not None                                       # 上一趟跑完了，可以让位


def test_step_never_exceeds_total():
    p = progress.Progress("g", [("a", "map.translate")])
    p.begin("a", 2)
    for _ in range(5):
        p.step("a")
    assert p.snapshot()["nodes"][0]["done"] == 2


# ---------------------------------------------------------------- run() 真的往里写
GRAPHT = """[graph]
id = "gid00001"
name = "demo"
slug = "demo"

[[node]]
id = "in"
type = "source.rss"

[node.params]
url = "https://e.com/feed"
days = 30

[[node]]
id = "out"
type = "filter.topn"
inputs = ["in"]

[node.params]
{extra}
"""


def _graph_with_entries(root, n: int = 3, extra: str = ""):
    """手写一张两节点的图 + 往日志里塞几条，别去改 SEED 的输出（容易改坏 TOML）。"""
    import json
    gdir = root / "graphs"
    gdir.mkdir(parents=True, exist_ok=True)
    path = gdir / "demo.toml"
    path.write_text(GRAPHT.format(extra=extra), encoding="utf-8")
    write_sources(root, [src("push-test", "推送测试")])   # 收件箱只读登记过的源
    now = dt.datetime.now(dt.UTC).isoformat()
    log = root / "data" / "log" / dt.datetime.now(dt.UTC).date().isoformat()
    log.mkdir(parents=True, exist_ok=True)
    rows = [{"id": f"push:{i}", "source": "push-test", "url": f"https://e.com/{i}",
             "title": f"第 {i} 条", "body": "<p>" + "词 " * 200 + "</p>", "lang": "zh",
             "published": now, "fetched": now} for i in range(n)]
    (log / "entries.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    return path, "gid00001"


def test_run_reports_every_node(root):
    path, gid = _graph_with_entries(root)
    g = Graph.load(path)
    p = progress.start(gid, [(nid, g.nodes[nid].type) for nid in g.topo()])
    run(g, Derive(root / "data" / "derive.sqlite"), dt.datetime.now(dt.UTC),
        log=lambda _: None, progress=p)
    snap = p.snapshot()
    assert [n["state"] for n in snap["nodes"]] == ["done", "done"]
    assert all(n["seconds"] is not None for n in snap["nodes"])


def test_run_marks_the_failing_node(root):
    """跑到第二个节点炸掉：那个节点要标红，整趟标 error，前面的节点保持 done。"""
    # 一个非法的正则（`skip_title`）在应用参数时就会抛——比造磁盘错误更直接
    path, gid = _graph_with_entries(root, extra='skip_title = "(["')
    g = Graph.load(path)
    p = progress.start(gid, [(nid, g.nodes[nid].type) for nid in g.topo()])
    with pytest.raises(re.error):
        run(g, Derive(root / "data" / "derive.sqlite"), dt.datetime.now(dt.UTC),
            log=lambda _: None, progress=p)
    snap = p.snapshot()
    assert snap["status"] == "error" and snap["error"]
    assert snap["nodes"][0]["state"] == "done"        # 前面的节点确实跑完了
