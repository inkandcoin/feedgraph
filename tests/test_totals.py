"""累计花费：按节点聚合 runs 表，不是只看最后一轮。"""
from __future__ import annotations

import pytest

from feedgraph import paths
from feedgraph.cli import main
from feedgraph.derive import Derive


def test_totals_sum_every_run_per_node(tmp_path):
    d = Derive(tmp_path / "d.sqlite")
    d.record_run("2026-12-01T10:00:00+00:00", "g", "a",
                 {"tokens_in": 10, "tokens_out": 2, "seconds": 1.5})
    d.record_run("2026-12-02T10:00:00+00:00", "g", "a",
                 {"tokens_in": 5, "tokens_out": 1, "seconds": 0.5})
    d.record_run("2026-12-02T10:00:00+00:00", "g", "b",
                 {"tokens_in": 0, "tokens_out": 0, "seconds": 0.2})
    d.record_run("2026-12-02T10:00:00+00:00", "other", "a",
                 {"tokens_in": 999, "tokens_out": 999, "seconds": 9})
    tot = d.totals("g")
    assert tot["a"] == {"runs": 2, "tokens_in": 15, "tokens_out": 3,
                        "seconds": 2.0, "last": "2026-12-02T10:00:00+00:00"}
    assert tot["b"]["runs"] == 1


def test_totals_ignore_broken_rows(tmp_path):
    d = Derive(tmp_path / "d.sqlite")
    d.conn.execute("INSERT INTO runs(ts,graph,node,metrics) VALUES(?,?,?,?)",
                   ("t", "g", "a", "not json"))
    d.conn.commit()
    d.record_run("2026-12-03T00:00:00+00:00", "g", "a",
                 {"tokens_in": 1, "tokens_out": 2, "seconds": 0})
    tot = d.totals("g")
    assert tot["a"]["runs"] == 1 and tot["a"]["tokens_in"] == 1


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "graphs").mkdir()
    (tmp_path / "graphs" / "g.toml").write_text(
        '[graph]\nid = "g"\nname = "花费"\n\n'
        '[[node]]\nid = "src"\ntype = "source.rss"\n\n[node.params]\nurl = "https://e.com/f"\n\n'
        '[[node]]\nid = "zh"\ntype = "map.translate"\ninputs = ["src"]\n\n'
        '[node.params]\nmodel = "m"\n', encoding="utf-8")
    (tmp_path / "data").mkdir()
    d = Derive(tmp_path / "data" / "derive.sqlite")
    d.record_run("2026-12-03T00:00:00+00:00", "g", "zh",
                 {"tokens_in": 1200, "tokens_out": 300, "seconds": 4.2})
    return tmp_path


def test_cli_cost_prints_totals(root, capsys):
    assert main(["cost", "--graph", str(root / "graphs" / "g.toml")]) == 0
    out = capsys.readouterr().out
    assert "tok_in" in out and "1200" in out and "300" in out
    assert "合计" in out


def test_graph_json_exposes_totals(root):
    from feedgraph.serve import graph_json

    node = next(n for n in graph_json(root / "graphs" / "g.toml")["nodes"]
                if n["id"] == "zh")
    assert node["totals"]["runs"] == 1
    assert node["totals"]["tokens_in"] == 1200


def test_clear_node_removes_only_that_nodes_rows(tmp_path):
    d = Derive(tmp_path / "d.sqlite")
    e = type("E", (), {"id": "rss:1"})()
    d.put_raw("a", "c1", e.id, "h1", {"keep": True})
    d.put_raw("a", "c2", e.id, "h1", {"keep": True})
    d.put_raw("b", "c1", e.id, "h1", {"keep": True})
    assert d.clear_node("a", "c1") == 1
    assert d.get("a", "c2", e.id, "h1") is not None
    assert d.clear_node("a") == 1
    assert d.get("a", "c2", e.id, "h1") is None
    assert d.get("b", "c1", e.id, "h1") is not None
