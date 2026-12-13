"""两个过滤节点：关键词（纯规则）和 AI 逐条裁决（带判定缓存）。

要钉住的：
1. 空关键词 = 不筛（include + 空名单不能把整条链清空）。
2. 关键词匹配大小写、标题/正文范围、分隔符（中文词里有空格，不能按空格拆）。
3. AI 判定落缓存：内容没变就不重复花钱；标准/模型/内容一变就重判。
4. AI 失败按 `keep_on_error` 处理，且**不写缓存**（下一轮重试）。
"""
from __future__ import annotations

import datetime as dt
import json

import pytest

from feedgraph import paths
from feedgraph.contract import Entry, entry_id
from feedgraph.derive import Derive
from feedgraph.node import Ctx
from feedgraph.nodes.filter_ai import FilterAI
from feedgraph.nodes.filter_keyword import FilterKeyword

NOW = dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.UTC)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "endpoints.json").write_text(json.dumps({"endpoints": [
        {"id": "fake", "label": "fake", "base_url": "http://127.0.0.1:1/v1",
         "api_key": "k", "models": ["m"], "default": True}]}), encoding="utf-8")
    return tmp_path


def _e(title: str, body: str = "正文", n: str = "1", derived: dict | None = None) -> Entry:
    return Entry(id=entry_id("s", title + n), source="s", url=f"https://e.com/{n}",
                 title=title, body=f"<p>{body}</p>", lang="zh", published=NOW,
                 fetched=NOW, source_label="示例源", derived=derived or {})


def _kw(**over) -> FilterKeyword:
    params = {k: v["default"] for k, v in FilterKeyword.SCHEMA["properties"].items()
              if "default" in v}
    return FilterKeyword({**params, **over})


def _ai(**over) -> FilterAI:
    params = {k: v["default"] for k, v in FilterAI.SCHEMA["properties"].items()
              if "default" in v}
    return FilterAI({**params, **over})


def _ctx(node, chain: str = "c", derive=None) -> Ctx:
    ctx = Ctx(node_id="f", chain=chain, params=node.params, now=NOW,
              log=lambda _m: None, graph_id="g", derive=derive)
    return ctx


# ---------------------------------------------------------------- 关键词
def test_keyword_exclude_drops_matching_entries():
    node = _kw(mode="exclude", keywords="促销,广告")
    out = node.apply_batch(_ctx(node), [_e("促销活动"), _e("正常新闻"), _e("这广告真硬")])
    assert [e.title for e in out] == ["正常新闻"]


def test_keyword_include_keeps_only_matches():
    node = _kw(mode="include", keywords="AI,芯片")
    out = node.apply_batch(_ctx(node), [_e("AI 进展"), _e("足球"), _e("芯片战争")])
    assert [e.title for e in out] == ["AI 进展", "芯片战争"]


def test_keyword_empty_list_passes_everything_even_in_include_mode():
    node = _kw(mode="include", keywords="   ")
    entries = [_e("甲"), _e("乙")]
    assert node.apply_batch(_ctx(node), entries) == entries


def test_keyword_separators_do_not_split_on_spaces():
    """「AI 芯片」是一个词：按空格拆的话它会同时命中 AI 和 芯片，include 变成假阳性。"""
    node = _kw(mode="include", keywords="AI 芯片\n量子")
    assert [e.title for e in node.apply_batch(
        _ctx(node), [_e("AI 芯片进展"), _e("AI 应用")])] == ["AI 芯片进展"]


def test_keyword_case_folding_and_fields():
    node = _kw(mode="exclude", keywords="openai")
    assert node.apply_batch(_ctx(node), [_e("OpenAI 新模型")]) == []
    node = _kw(mode="exclude", keywords="openai", case_sensitive=True)
    assert len(node.apply_batch(_ctx(node), [_e("OpenAI 新模型")])) == 1
    node = _kw(mode="exclude", keywords="正文", fields="title")
    assert len(node.apply_batch(_ctx(node), [_e("标题", body="正文里有这个词")])) == 1


def test_keyword_can_read_an_upstream_body():
    node = _kw(mode="include", keywords="译文", body_from="zh")
    e = _e("English title", body="original", derived={"zh": {"body_html": "<p>这是译文</p>"}})
    assert node.apply_batch(_ctx(node), [e]) == [e]


# ---------------------------------------------------------------- AI
class FakeLLM:
    def __init__(self, decide, reply=None):
        self.decide = decide
        self.reply = reply
        self.calls: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0

    def complete(self, system, user, **kw):
        self.calls.append(user)
        self.tokens_in += 100
        self.tokens_out += 10
        if self.reply is not None:
            return self.reply, {}
        keep, reason = self.decide(user)
        return json.dumps({"keep": keep, "reason": reason}), {}


def test_ai_filter_blocks_and_keeps(root):
    node = _ai()
    node.llm = FakeLLM(lambda u: ("这是广告" not in u, "营销" if "这是广告" in u else "有信息"))
    out = node.apply_batch(_ctx(node), [_e("正常新闻"), _e("这是广告")])
    assert [e.title for e in out] == ["正常新闻"]
    assert node.usage() == (200, 20)


def test_ai_verdicts_are_cached_and_only_paid_once(root, tmp_path):
    derive = Derive(tmp_path / "data" / "derive.sqlite")
    node = _ai()
    node.llm = FakeLLM(lambda u: (True, "保留"))
    entries = [_e("甲"), _e("乙")]
    first = node.apply_batch(_ctx(node, "chain-a", derive), entries)
    assert len(first) == 2 and len(node.llm.calls) == 2

    node.llm = FakeLLM(lambda u: (False, "不该再问"))
    again = node.apply_batch(_ctx(node, "chain-a", derive), entries)
    assert len(again) == 2                 # 命中缓存：仍按上一次的判定保留
    assert node.llm.calls == []            # 一次都没再问
    assert node.usage() == (0, 0)


def test_ai_rejudges_when_the_chain_changes(root, tmp_path):
    derive = Derive(tmp_path / "data" / "derive.sqlite")
    node = _ai()
    node.llm = FakeLLM(lambda u: (True, "保留"))
    node.apply_batch(_ctx(node, "chain-a", derive), [_e("甲")])
    node.llm = FakeLLM(lambda u: (False, "新标准不要"))
    out = node.apply_batch(_ctx(node, "chain-b", derive), [_e("甲")])
    assert out == [] and len(node.llm.calls) == 1


def test_ai_rejudges_when_the_content_changes(root, tmp_path):
    derive = Derive(tmp_path / "data" / "derive.sqlite")
    node = _ai()
    node.llm = FakeLLM(lambda u: (True, "保留"))
    node.apply_batch(_ctx(node, "same-chain", derive), [_e("甲", body="旧正文")])
    node.llm = FakeLLM(lambda u: (True, "保留"))
    node.apply_batch(_ctx(node, "same-chain", derive), [_e("甲", body="新正文")])
    assert len(node.llm.calls) == 1


def test_ai_failure_keeps_the_entry_and_is_not_cached(root, tmp_path):
    derive = Derive(tmp_path / "data" / "derive.sqlite")

    def boom(*a, **kw):
        raise RuntimeError("网关 502")

    node = _ai(keep_on_error=True)
    node.llm = FakeLLM(lambda u: (True, "x"))
    node.llm.complete = boom
    out = node.apply_batch(_ctx(node, "c", derive), [_e("甲")])
    assert len(out) == 1                  # 保留
    node.llm = FakeLLM(lambda u: (True, "这次通了"))
    node.apply_batch(_ctx(node, "c", derive), [_e("甲")])
    assert len(node.llm.calls) == 1       # 上次没写缓存，所以会重试


def test_ai_failure_can_drop_if_asked(root):
    node = _ai(keep_on_error=False)

    def boom(*a, **kw):
        raise RuntimeError("x")

    node.llm = FakeLLM(lambda u: (True, "x"))
    node.llm.complete = boom
    assert node.apply_batch(_ctx(node, "c"), [_e("甲")]) == []


def test_ai_invalid_json_is_a_failure_not_a_verdict(root, tmp_path):
    derive = Derive(tmp_path / "data" / "derive.sqlite")
    node = _ai()
    node.llm = FakeLLM(lambda u: (True, "x"), reply="我觉得可以留")
    out = node.apply_batch(_ctx(node, "c", derive), [_e("甲")])
    assert len(out) == 1                       # 没判定 → 保留
    node.llm = FakeLLM(lambda u: (True, "这次是 JSON"))
    node.apply_batch(_ctx(node, "c", derive), [_e("甲")])
    assert len(node.llm.calls) == 1            # 没写缓存，重试
