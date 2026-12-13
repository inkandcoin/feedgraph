"""多端点：密钥不外泄、默认端点唯一、错了要吵、节点选哪个就解析哪个。

这里最容易静默错的三种：把 api_key 一起发给浏览器、端点名写错了静默回落到默认、
界面上「留空=不改密钥」被当成「把密钥清空」。
"""
from __future__ import annotations

import json

import pytest

from feedgraph import endpoints as eps
from feedgraph import paths

# 测试用的假密钥：不在源码里写一个「看起来像真凭据」的字面量
KEY = "testkey"[:4] + "9" * 8 + "6789"


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


def _add(**kw) -> dict:
    base = {"label": "主网关", "base_url": "http://127.0.0.1:1/v1", "api_key": KEY}
    return eps.upsert({**base, **kw})


# ---------------------------------------------------------------- 存与取
def test_first_endpoint_becomes_default(root):
    one = _add(id="main")
    assert one["id"] == "main" and one["default"] is True
    assert eps.resolve("")["id"] == "main"


def test_id_derived_from_label_when_missing(root):
    one = _add(label="Open Router")
    assert one["id"] == "open-router"


def test_bad_url_is_refused(root):
    with pytest.raises(eps.EndpointError):
        _add(id="x", base_url="不合法")
    with pytest.raises(eps.EndpointError):
        _add(id="Bad ID!", base_url="https://e.com/v1")


def test_file_is_owner_only(root):
    _add(id="main")
    assert oct(eps.path().stat().st_mode)[-3:] == "600"


# ---------------------------------------------------------------- 密钥只进不出
def test_public_never_leaks_the_key(root):
    _add(id="main")
    blob = json.dumps(eps.public(), ensure_ascii=False)
    assert KEY not in blob
    (one,) = eps.public()
    assert one["has_key"] is True and one["key_hint"] == "…" + KEY[-4:]


def test_omitting_api_key_keeps_the_old_one(root):
    """界面上永远拿不到明文，所以「留空」必须是「不改」，不是「清空」。"""
    _add(id="main")
    eps.upsert({"id": "main", "base_url": "https://new.example/v1", "label": "改名了"})
    assert eps.resolve("main")["api_key"] == KEY
    assert eps.resolve("main")["base_url"] == "https://new.example/v1"


def test_explicit_empty_key_clears_it(root):
    _add(id="main")
    eps.upsert({"id": "main", "base_url": "http://127.0.0.1:1/v1", "api_key": ""})
    assert eps.resolve("main")["api_key"] == ""


# ---------------------------------------------------------------- 默认与删除
def test_only_one_default(root):
    _add(id="a")
    _add(id="b")
    eps.set_default("b")
    rows = eps.load()
    assert [r["id"] for r in rows if r.get("default")] == ["b"]
    assert eps.resolve("")["id"] == "b"


def test_removing_the_default_promotes_another(root):
    _add(id="a")
    _add(id="b")
    eps.set_default("b")
    assert eps.remove("b") is True
    assert eps.resolve("")["id"] == "a"          # 永远留一条默认，不留空


def test_remove_unknown_is_false(root):
    _add(id="a")
    assert eps.remove("nope") is False


# ---------------------------------------------------------------- 解析
def test_unknown_endpoint_is_loud_not_silent(root):
    _add(id="main")
    with pytest.raises(eps.EndpointError) as e:
        eps.resolve("typo")
    assert "typo" in str(e.value) and "main" in str(e.value)


def test_no_endpoints_at_all_is_a_clear_error(root, monkeypatch):
    monkeypatch.setattr(eps, "_from_config", lambda: None)
    with pytest.raises(eps.EndpointError) as e:
        eps.resolve("")
    assert "还没有配置" in str(e.value)


def test_node_model_wins_over_endpoint_default_model(root):
    _add(id="main", models=["a", "b"])
    assert eps.resolve("main", "b")["model"] == "b"


def test_config_toml_llm_is_the_implicit_default_endpoint(root, monkeypatch):
    """没有任何端点时，config.toml 的 [llm] 仍然是那条默认端点（只读）。"""
    monkeypatch.setattr(eps, "_from_config", lambda: {
        "id": "default", "label": "默认（config.toml）", "base_url": "https://from-config/v1",
        "api_key": "k", "models": [], "default": True, "readonly": True})
    rows = eps.load()
    assert rows[0]["readonly"] is True
    assert eps.resolve("")["base_url"] == "https://from-config/v1"
    # 只读端点不会被界面的保存覆盖掉
    _add(id="main")
    assert all(r["id"] != "default" for r in eps.load())


def test_extra_headers_survive(root):
    eps.upsert({"id": "h", "label": "h", "base_url": "https://e.com/v1",
                "api_key": "k", "extra_headers": {"X-Trace": "gl"}})
    assert eps.resolve("h")["extra_headers"] == {"X-Trace": "gl"}
