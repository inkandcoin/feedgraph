"""AI 产物（摘要 / 合并 / 综合）也能选目标语言。

和翻译节点同一套规则：默认简体中文的提示词与哈希**不变**，所以老图不会因为这次
升级全量重算；换语言则提示词、缓存链、条目 lang 一起变。
"""
from __future__ import annotations

import datetime as dt
import json

import pytest

from feedgraph import paths
from feedgraph.contract import Entry, entry_id
from feedgraph.node import Ctx
from feedgraph.nodes.map_summarize import MapSummarize
from feedgraph.nodes.reduce_merge import ReduceMerge

NOW = dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.UTC)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "endpoints.json").write_text(json.dumps({"endpoints": [
        {"id": "fake", "label": "fake", "base_url": "http://127.0.0.1:1/v1",
         "api_key": "k", "models": ["m"], "default": True}]}), encoding="utf-8")
    return tmp_path


class FakeLLM:
    def __init__(self, reply: dict):
        self.reply = reply
        self.systems: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0

    def complete(self, system, user, **kw):
        self.systems.append(system)
        return json.dumps(self.reply, ensure_ascii=False), {}


def _defaults(cls) -> dict:
    return {k: v["default"] for k, v in cls.SCHEMA["properties"].items()
            if "default" in v}


def _e(title: str = "A title", n: str = "1") -> Entry:
    return Entry(id=entry_id("s", title + n), source="s", url=f"https://e.com/{n}",
                 title=title, body="<p>" + "正文内容。" * 60 + "</p>", lang="en",
                 published=NOW, fetched=NOW, source_label="源")


def _ctx(node, gid: str = "g") -> Ctx:
    return Ctx(node_id="n", chain="c", params=node.params, now=NOW,
               log=lambda _m: None, graph_id=gid)


def test_summary_writes_in_the_target_language(root):
    node = MapSummarize({**_defaults(MapSummarize), "target": "English"})
    node.llm = FakeLLM({"summary": "one line", "points": []})
    out = node.apply_one(_ctx(node), _e())
    assert out["summary"] == "one line"
    assert "English" in node.llm.systems[0]
    assert "English" in node.system


def test_merge_ai_review_writes_in_the_target_language(root):
    node = ReduceMerge({**_defaults(ReduceMerge), "mode": "ai_review",
                        "target": "English"})
    node.llm = FakeLLM({"title": "Weekly", "body_html": "<p>body</p>"})
    payload = node.reduce(_ctx(node), [_e()])
    assert "English" in node.review_system
    assert "periodic thematic digest in English" in node.review_system
    entry = node.make_entry(_ctx(node), "2026-12-04", [_e()], payload)
    assert entry.lang == "en"


def test_merge_supports_traditional_chinese(root):
    node = ReduceMerge({**_defaults(ReduceMerge), "mode": "ai_summary",
                        "target": "繁體中文"})
    assert "繁體中文" in node.summary_system
    entry = node.make_entry(_ctx(node), "2026-12-04", [_e()],
                            {"body_html": "<p>x</p>", "mode": "ai_summary"})
    assert entry.lang == "zh-Hant"


def test_default_target_keeps_the_same_cache_chain(root):
    for cls in (MapSummarize, ReduceMerge):
        extra = {"mode": "ai_review"} if cls is ReduceMerge else {}
        a = cls({**_defaults(cls), **extra})
        b = cls({**_defaults(cls), **extra, "target": "简体中文"})
        assert a.param_hash_input() == b.param_hash_input(), cls.type
