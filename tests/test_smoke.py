"""冒烟测试：不联网、不调模型，只锁住最容易静默错的那几处。"""
from __future__ import annotations

import datetime as dt
import pathlib
import shutil
import tomllib

import pytest

from feedgraph.blocks import render, segment
from feedgraph.contract import Entry, canonical_url, entry_id
from feedgraph.fetch import clean_title, detect_lang, normalize_lang
from feedgraph.tomledit import (
    TomlEditError,
    add_edge,
    add_node,
    delete_node,
    params_of,
    rename_node,
    set_params,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests" / "sample.toml"     # 测试用的图（不在 graphs/ 下，不是真图）


def test_entry_id_is_stable_and_not_url():
    a = entry_id("cp", "https://example.com/post?utm_source=x")
    b = entry_id("cp", "https://example.com/post?utm_source=x")
    assert a == b and a.startswith("rss:") and "example" not in a


def test_canonical_url_drops_tracking():
    assert canonical_url("https://Ex.com/p?utm_source=a&id=1&fbclid=z#frag") == "https://ex.com/p?id=1"


def test_blocks_keep_links_as_sentinels():
    html = '<p>See <a href="https://e.com/x">this report</a> for numbers.</p>'
    blocks = segment(html)
    assert len(blocks) == 1
    assert "⟦1⟧" in blocks[0].text
    out, ok = render(blocks[0], "参见[[1]]这份报告[[/1]]的数字。".replace("[[", "⟦").replace("]]", "⟧"))
    assert ok and 'href="https://e.com/x"' in out


def test_blocks_drop_per_word_link_soup():
    html = ('<p>A <a href="https://e.com/1">great</a> <a href="https://e.com/2">deal</a> '
            '<a href="https://e.com/3">of</a> <a href="https://e.com/4">effort</a>.</p>')
    blocks = segment(html)
    assert "⟦" not in blocks[0].text          # 一字一链接在中文里是噪音，整体拆掉


def test_tomledit_only_touches_the_line(tmp_path):
    src = SAMPLE
    dst = tmp_path / "graph.toml"
    shutil.copy(src, dst)
    set_params(dst, "pick", {"limit": 5})
    text = dst.read_text()
    assert tomllib.loads(text)["node"][1]["params"]["limit"] == 5
    assert text.count("[[node]]") == (src.read_text()).count("[[node]]")
    assert "# ---- 选材" in text                # 注释还在
    assert params_of(dst, "pick")["limit"] == 5


def test_tomledit_rejects_missing_node(tmp_path):
    dst = tmp_path / "g.toml"
    shutil.copy(SAMPLE, dst)
    with pytest.raises(TomlEditError):
        set_params(dst, "nope", {"x": 1})


def test_entry_hash_changes_with_upstream_payload():
    from feedgraph.derive import entry_hash

    e = Entry(id="rss:1", source="s", url="https://e.com/1", title="t", body="b",
              lang="en", published=dt.datetime.now(dt.UTC), fetched=dt.datetime.now(dt.UTC))
    before = entry_hash(e)
    e.derived["zh"] = {"body_html": "中文"}
    assert entry_hash(e) != before


def test_structural_edits_roundtrip(tmp_path):
    """加节点 → 连线 → 删节点，文件要能字节级还原（否则每次编辑都在污染 diff）。"""
    dst = tmp_path / "graph.toml"
    shutil.copy(SAMPLE, dst)
    before = dst.read_text()

    add_node(dst, "tmpnode", "filter.topn", ["zh"], {"limit": 1, "min_words": 1})
    assert "tmpnode" in dst.read_text()
    add_edge(dst, "tmpnode", "dig")
    nodes = {n["id"]: n for n in tomllib.loads(dst.read_text())["node"]}
    assert nodes["dig"]["inputs"] == ["zh", "tmpnode"]

    dependents = delete_node(dst, "tmpnode")
    assert "dig" in dependents
    assert dst.read_text() == before          # 字节级还原


def test_delete_node_cleans_references(tmp_path):
    dst = tmp_path / "graph.toml"
    shutil.copy(SAMPLE, dst)
    delete_node(dst, "zh")
    d = tomllib.loads(dst.read_text())
    ids = [n["id"] for n in d["node"]]
    assert "zh" not in ids
    for n in d["node"]:
        assert "zh" not in (n.get("inputs") or [])


def test_self_loop_makes_graph_invalid(tmp_path):
    """连成环要在写盘后被发现（服务端靠 Graph.load + topo 回滚）。"""
    from feedgraph.graph import Graph

    dst = tmp_path / "graph.toml"
    shutil.copy(SAMPLE, dst)
    add_edge(dst, "dig", "zh")
    with pytest.raises(ValueError):
        Graph.load(dst).topo()


# ---------------------------------------------------------------- 源身份与自动元数据
def test_clean_title_strips_wordpress_suffix():
    assert clean_title("Acme Blog » Feed") == "Acme Blog"
    assert clean_title("Acme – RSS Feed") == "Acme"
    assert clean_title("Construction Physics") == "Construction Physics"


def test_lang_normalisation_and_detection():
    assert normalize_lang("zh-CN") == "zh"
    assert normalize_lang("en_US") == "en"
    assert normalize_lang("") == ""
    assert detect_lang("这是一段中文标题，用来判断语种") == "zh"
    assert detect_lang("A long english title about building codes") == "en"
    assert detect_lang("123") == ""


def test_source_label_does_not_enter_hash():
    """源名只影响渲染：改它不该让翻译/摘要重算。"""
    from feedgraph.derive import entry_hash

    e = Entry(id="rss:1", source="s", url="https://e.com/1", title="t", body="b",
              lang="en", published=dt.datetime.now(dt.UTC), fetched=dt.datetime.now(dt.UTC))
    before = entry_hash(e)
    e.source_label = "某个站点"
    assert entry_hash(e) == before


def test_source_schema_is_just_a_url_plus_window():
    """核心只认识一种源：一个 URL。多出来的键必须报错，别静默忽略。"""
    import feedgraph.nodes  # noqa: F401
    from feedgraph.node import REGISTRY, coerce_params

    cls = REGISTRY["source.rss"]
    ok = coerce_params("source.rss", {"url": "https://e.com/f"}, cls.SCHEMA)
    assert ok == {"url": "https://e.com/f", "days": 7, "kinds": "", "lang": "",
                  "timeout": 30, "pause_after": 5, "pause_hours": 6}
    with pytest.raises(ValueError):
        coerce_params("source.rss", {"url": "https://e.com/f", "sources": []}, cls.SCHEMA)


def test_rename_node_updates_references(tmp_path):
    """不写死下游名单：图会变，测试要跟着图算期望值。"""
    dst = tmp_path / "graph.toml"
    shutil.copy(SAMPLE, dst)
    before = {n["id"]: list(n.get("inputs") or [])
              for n in tomllib.loads(dst.read_text())["node"]}
    expected = sorted(k for k, v in before.items() if "zh" in v)

    touched = rename_node(dst, "zh", "zh-cn")
    after = {n["id"]: list(n.get("inputs") or [])
             for n in tomllib.loads(dst.read_text())["node"]}
    assert "zh-cn" in after and "zh" not in after
    assert sorted(touched) == expected
    for k, v in after.items():
        assert "zh" not in v, f"{k} 还引用着旧 id"
        if k in expected:
            assert "zh-cn" in v


def test_rename_node_also_fixes_params_that_point_at_it(tmp_path):
    """指向节点的参数写的也是节点 id：只改 inputs 会留下一个运行时才炸的引用。"""
    dst = tmp_path / "graph.toml"
    dst.write_text(
        '[graph]\nname = "t"\n\n[[node]]\nid = "aa"\ntype = "map.translate"\n\n'
        '[node.params]\nmodel = "m"\n\n[[node]]\nid = "bb"\ntype = "map.summarize"\n'
        'inputs = ["aa"]\n\n[node.params]\nbody_from = "aa"\n\n'
        '[[node]]\nid = "cc"\ntype = "filter.topn"\ninputs = ["aa"]\n\n'
        '[node.params]\nbody_from = "aa"\n')
    rename_node(dst, "aa", "zz")
    nodes = {n["id"]: n for n in tomllib.loads(dst.read_text())["node"]}
    assert set(nodes) == {"zz", "bb", "cc"}
    assert nodes["bb"]["params"]["body_from"] == "zz"
    assert nodes["cc"]["params"]["body_from"] == "zz"
    assert nodes["bb"]["inputs"] == ["zz"]


def test_rename_node_rejects_collision(tmp_path):
    dst = tmp_path / "graph.toml"
    shutil.copy(SAMPLE, dst)
    with pytest.raises(TomlEditError):
        rename_node(dst, "zh", "pick")


# ---------------------------------------------------------------- 摘要节点与出口拼装
def _entry_with(derived: dict) -> Entry:
    e = Entry(id="rss:9", source="cp", url="https://e.com/a", title="English Title",
              body="<p>body</p>", lang="en",
              published=dt.datetime.now(dt.UTC), fetched=dt.datetime.now(dt.UTC))
    e.derived.update(derived)
    return e


def test_summary_lead_is_escaped():
    from feedgraph.emit import summary_lead

    html = summary_lead({"summary": "结论 <script>x</script>", "points": ["a & b"]})
    assert "<script>" not in html and "&lt;script&gt;" in html and "a &amp; b" in html


def test_summary_is_used_as_lead_over_the_upstream_body():
    """摘要产物只有 summary，没有正文：正文要取上游译文，摘要当导语。"""
    from feedgraph.emit import compose_entry

    e = _entry_with({"zh": {"title": "中文标题", "body_html": "<p>中文正文</p>"},
                     "sum": {"summary": "一句话", "points": ["要点一"]}})
    rec = compose_entry(e)
    assert rec["title"] == "中文标题"                 # 标题取自正文那一份
    assert "中文正文" in rec["body_html"]
    assert "一句话" in rec["body_html"] and "要点一" in rec["body_html"]


def test_compose_uses_the_last_payload_when_it_has_a_body():
    """`derived` 按执行顺序插键：最后一份就是链上离终点最近的那份。"""
    from feedgraph.emit import compose_entry

    e = _entry_with({"zh": {"title": "中文标题", "body_html": "<p>中文正文</p>"}})
    rec = compose_entry(e)
    assert rec["title"] == "中文标题" and "中文正文" in rec["body_html"]

    # 链上什么都没有（源 → 终点）：回落原文
    plain_entry = _entry_with({})
    rec = compose_entry(plain_entry)
    assert rec["body_html"] == plain_entry.body


def test_compose_keeps_the_landing_page_of_a_digest_payload():
    """综合条目自带 `page`（落地页相对路径），一路带到渲染数据上。"""
    from feedgraph.emit import compose_entry

    e = _entry_with({"dig": {"title": "综合", "body_html": "<p>综合正文</p>",
                             "page": "d/x.html"}})
    rec = compose_entry(e)
    assert rec["title"] == "综合" and rec["page"] == "d/x.html"


def test_parse_json_object_tolerates_fences_and_noise():
    from feedgraph.llm import parse_json_object

    assert parse_json_object('```json\n{"summary":"x"}\n```')["summary"] == "x"
    assert parse_json_object('好的，结果：{"points":["a"]} 以上')["points"] == ["a"]
    assert parse_json_object("不是 JSON") == {}
