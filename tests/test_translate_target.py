"""翻译节点的目标语言和双语对照。

三个点：
1. 目标语言进提示词、也进缓存键（换语言必须重译，不能拿旧译文冒充）。
2. 默认「简体中文 + 纯译文」的哈希跟老图一致，升级不会全量重译。
3. 双语是「译文 + 原文」，原文原样保留，顺序可选。
"""
from __future__ import annotations

import datetime as dt
import json

import pytest

from feedgraph import paths
from feedgraph.contract import Entry, entry_id
from feedgraph.node import Ctx
from feedgraph.nodes.map_translate import MapTranslate
from feedgraph.translate import Cache, Translator, system_prompt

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
    """把每个段原样加前缀返回，足够验证「译了什么、翻了哪段」。"""

    def __init__(self, prefix: str = "译"):
        self.cfg = {"model": "fake", "base_url": "http://x", "api_key": "k",
                    "extra_headers": {}}
        self.prefix = prefix
        self.systems: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0

    def complete(self, system, user, **kw):
        self.systems.append(system)
        data = json.loads(user)
        return json.dumps({k: f"{self.prefix}:{v}" for k, v in data.items()},
                          ensure_ascii=False), {}


def _node(**over) -> MapTranslate:
    params = {k: v["default"] for k, v in MapTranslate.SCHEMA["properties"].items()
              if "default" in v}
    node = MapTranslate({**params, **over})
    fake = FakeLLM()
    node.llm = fake
    node.tr.backend.llm = fake           # 换成不联网的假模型：段还是原样加前缀
    return node


def _entry(title: str = "Hello world",
           body: str = "<p>Hello world, this is the body.</p>") -> Entry:
    return Entry(id=entry_id("s", title), source="s", url="https://e.com/1",
                 title=title, body=body, lang="en", published=NOW, fetched=NOW)


def _ctx(node) -> Ctx:
    return Ctx(node_id="zh", chain="c", params=node.params, now=NOW,
               log=lambda _m: None, graph_id="g")


def test_default_target_is_simplified_chinese(root):
    node = _node()
    assert "简体中文" in node.tr.backend.system
    out = node.apply_one(_ctx(node), _entry())
    assert out["lang"] == "zh"


def test_target_language_reaches_the_prompt_and_the_payload(root):
    node = _node(target="English")
    assert "into English" in node.tr.backend.system
    node.apply_one(_ctx(node), _entry())
    assert all("into English" in s for s in node.llm.systems)
    out = node.apply_one(_ctx(node), _entry())
    assert out["lang"] == "en"


def test_changing_target_changes_the_cache_chain(root):
    zh = _node()
    en = _node(target="English")
    assert zh.param_hash_input() != en.param_hash_input()
    # 显式写「简体中文」等于默认：老图升级不该全量重译
    explicit = _node(target="简体中文")
    assert zh.param_hash_input() == explicit.param_hash_input()
    # 纯译文时 original_first 不参与哈希（它不影响产物）
    assert zh.param_hash_input() == _node(original_first=True).param_hash_input()


def test_translator_cache_key_includes_target(tmp_path):
    cache = Cache(tmp_path / "d.sqlite")
    a = Translator(FakeLLM(), cache, target="简体中文")
    b = Translator(FakeLLM(), cache, target="English")
    assert a._key("p", "hello") != b._key("p", "hello")


def test_bilingual_keeps_the_original_next_to_the_translation(root):
    node = _node(bilingual=True)
    out = node.apply_one(_ctx(node), _entry())
    body = out["body_html"]
    assert 'class="fg-translation"' in body and 'class="fg-original"' in body
    assert "Hello world" in body                 # 原文还在
    assert "译:" in body                          # 译文也在
    assert body.index("fg-translation") < body.index("fg-original")


def test_bilingual_can_put_the_original_first(root):
    node = _node(bilingual=True, original_first=True)
    body = node.apply_one(_ctx(node), _entry())["body_html"]
    assert body.index("fg-original") < body.index("fg-translation")


def test_system_prompt_exists_for_non_chinese_targets():
    assert "into 日本語" in system_prompt("日本語")
    assert "简体中文" in system_prompt("简体中文")
