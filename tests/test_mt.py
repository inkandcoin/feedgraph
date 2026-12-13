"""免费翻译引擎：Edge/必应、Google、DeepL（官方免费版 + DeepLX）。

三个容易静默错的地方，各有一条测试：
1. 换引擎不换缓存键 → 拿 llm 的译文冒充免费引擎的产出（所以 `cache_parts` 必须带引擎）；
2. 哨兵被免费端点吃掉 → 整段退化成纯文本，还记成「保位失败」（所以送出去之前就剥掉）；
3. 免费引擎的节点去解析 LLM 端点 → 没配 endpoints.json 的机器上直接跑不动。
"""
from __future__ import annotations

import datetime as dt
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from feedgraph import mt, paths
from feedgraph.contract import Entry, entry_id
from feedgraph.node import Ctx
from feedgraph.nodes.map_translate import MapTranslate
from feedgraph.translate import Cache, MTBackend, Translator, mt_code

NOW = dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.UTC)


class Server:
    """一个会说三种话的假端点：必应（网页版）、谷歌、DeepLX / DeepL 官方。

    翻译就是把原文加个前缀，这样「哪一段被谁翻了」一眼能看出来。
    """

    def __init__(self):
        self.requests: list[tuple[str, dict]] = []      # (path, 解析后的参数)
        self.page_hits = 0
        server = self

        class H(BaseHTTPRequestHandler):
            def _send(self, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):                            # noqa: N802
                url = urllib.parse.urlsplit(self.path)
                if url.path == "/translator":
                    server.page_hits += 1
                    raw = (b'<html><script>_G={IG:"TESTIG"};'
                           b'var params_AbusePreventionHelper = [1796480000000,"test-token",3600000];'
                           b'</script><div data-iid="translator.5023"></div></html>')
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                q = urllib.parse.parse_qs(url.query)
                server.requests.append((url.path, q))
                text = (q.get("q") or [""])[0]
                self._send([[[f"T:{text}", text, None, None, 10]], None, "en"])

            def do_POST(self):                           # noqa: N802
                url = urllib.parse.urlsplit(self.path)
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                if url.path == "/ttranslatev3":
                    form = urllib.parse.parse_qs(raw.decode())
                    q = urllib.parse.parse_qs(url.query)
                    server.requests.append((url.path, {**{k: v[0] for k, v in form.items()},
                                                       "IG": q.get("IG", [""])[0],
                                                       "IID": q.get("IID", [""])[0],
                                                       "SFX": q.get("SFX", [""])[0]}))
                    self._send([{"detectedLanguage": {"language": "en"},
                                 "translations": [{"text": f"T:{form['text'][0]}",
                                                   "to": form["to"][0]}]}])
                    return
                if url.path == "/deeplx/translate":
                    body = json.loads(raw)
                    server.requests.append((url.path, body))
                    self._send({"code": 200, "data": f"T:{body['text']}"})
                    return
                if url.path == "/deepl":
                    form = urllib.parse.parse_qs(raw.decode())
                    server.requests.append((url.path, form))
                    self._send({"translations": [{"text": f"T:{t}"}
                                                 for t in form.get("text", [])]})
                    return
                self._send({})

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def api(monkeypatch):
    s = Server()
    monkeypatch.setattr(mt, "BING_PAGE", s.url + "/translator")
    monkeypatch.setattr(mt, "BING_API", s.url + "/ttranslatev3?isVertical=1&")
    monkeypatch.setattr(mt, "GOOGLE_API", s.url + "/google")
    monkeypatch.setattr(mt, "DEEPL_FREE", s.url + "/deepl")
    mt._BING.update(token="", exp=0.0, sfx=0)      # 进程级票据缓存：测试之间要清
    yield s
    s.close()


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    return tmp_path


def _node(**over) -> MapTranslate:
    params = {k: v["default"] for k, v in MapTranslate.SCHEMA["properties"].items()
              if "default" in v}
    return MapTranslate({**params, **over})


def _entry(body: str = '<p>Read <a href="https://e.com/x">this essay</a> now.</p>') -> Entry:
    return Entry(id=entry_id("s", body), source="s", url="https://e.com/1",
                 title="Hello world", body=body, lang="en", published=NOW, fetched=NOW)


def _ctx(node) -> Ctx:
    return Ctx(node_id="zh", chain="c", params=node.params, now=NOW,
               log=lambda _m: None, graph_id="g")


# ---------------------------------------------------------------- 语言代码
def test_target_codes_follow_each_endpoints_own_spelling():
    assert mt_code("google", "简体中文") == "zh-CN"
    assert mt_code("google", "繁體中文") == "zh-TW"
    assert mt_code("edge", "简体中文") == "zh-Hans"
    assert mt_code("edge", "繁體中文") == "zh-Hant"
    assert mt_code("deepl", "简体中文") == "ZH"
    assert mt_code("deepl", "English") == "EN-US"
    assert mt_code("google", "English") == "en"


def test_unknown_target_language_is_refused_not_guessed():
    with pytest.raises(ValueError):
        mt_code("google", "世界语")


# ---------------------------------------------------------------- 三种端点
def test_edge_goes_through_the_web_page_session(api):
    backend = MTBackend("edge", "简体中文")
    assert backend.translate(["one", "two"]) == ["T:one", "T:two"]
    posts = [p for p in api.requests if p[0] == "/ttranslatev3"]
    assert len(posts) == 2                      # 网页版一次一段
    assert posts[0][1]["to"] == "zh-Hans"
    assert posts[0][1]["token"] == "test-token" and posts[0][1]["key"] == "1796480000000"
    assert posts[0][1]["IG"] == "TESTIG" and posts[0][1]["IID"] == "translator.5023"
    assert posts[0][1]["SFX"] == "1" and posts[1][1]["SFX"] == "2"
    assert api.page_hits == 1                   # 票据只在第一次取：别每段都去刷页面


def test_google_translates_one_segment_per_request(api):
    backend = MTBackend("google", "简体中文")
    assert backend.translate(["one"]) == ["T:one"]
    (path, q) = api.requests[-1]
    assert path == "/google" and q["tl"] == ["zh-CN"] and q["sl"] == ["auto"]


def test_deeplx_needs_no_key_and_takes_a_custom_url(api):
    backend = MTBackend("deepl", "简体中文", deepl_url=api.url + "/deeplx")
    assert backend.translate(["one"]) == ["T:one"]
    path, body = api.requests[-1]
    assert path == "/deeplx/translate" and body["target_lang"] == "ZH"


def test_deepl_official_needs_a_key_and_says_where_to_put_it():
    with pytest.raises(ValueError) as e:
        MTBackend("deepl", "简体中文")
    assert "deepl_key" in str(e.value)


def test_deepl_official_posts_form_with_the_key(api):
    backend = MTBackend("deepl", "简体中文", deepl_key="k-123")
    assert backend.translate(["one", "two"]) == ["T:one", "T:two"]
    path, form = api.requests[-1]
    assert path == "/deepl" and form["target_lang"] == ["ZH"]


def test_long_text_is_split_at_sentence_ends():
    text = "A" * 900 + ". " + "B" * 900 + "."
    parts = mt.split_text(text, 1000)
    assert all(len(p) <= 1000 for p in parts)
    assert "".join(parts) == text


def test_failed_request_falls_back_to_original(api, monkeypatch):
    monkeypatch.setattr(mt, "GOOGLE_API", "http://127.0.0.1:1/nothing")
    backend = MTBackend("google", "简体中文")
    assert backend.translate(["one"]) == [None]


# ---------------------------------------------------------------- 缓存键
def test_cache_key_separates_engines_and_models(api, tmp_path):
    cache = Cache(tmp_path / "d.sqlite")
    edge = Translator(cache=cache, backend=MTBackend("edge", "简体中文"))
    google = Translator(cache=cache, backend=MTBackend("google", "简体中文"))
    deepl = Translator(cache=cache, backend=MTBackend("deepl", "简体中文",
                                                      deepl_url=api.url + "/deeplx"))
    keys = {edge._key("p", "same text"), google._key("p", "same text"),
            deepl._key("p", "same text")}
    assert len(keys) == 3
    # 目标语言也进键：换语言必须重译
    en = Translator(cache=cache, backend=MTBackend("edge", "English"))
    assert en._key("p", "same text") not in keys


def test_llm_cache_key_is_still_the_old_formula(tmp_path):
    """默认引擎的段缓存键一个字都不能变：变了等于升级一次、全站重译一遍。"""
    from feedgraph.llm import sha
    from feedgraph.translate import LLMBackend, system_prompt

    class Fake:
        cfg = {"model": "m"}
        tokens_in = tokens_out = 0

    tr = Translator(cache=Cache(tmp_path / "d.sqlite"), backend=LLMBackend(Fake()))
    old = sha("m", sha("{}"), sha(system_prompt("简体中文")), "p", "hello")
    assert tr._key("p", "hello") == old


# ---------------------------------------------------------------- 节点
def test_mt_node_works_without_any_llm_endpoint(root, api):
    node = _node(engine="edge")                 # 没有 endpoints.json 也必须能建起来
    out = node.apply_one(_ctx(node), _entry())
    assert "T:Read this essay now." in out["body_html"]
    assert "<a " not in out["body_html"]        # 免费引擎不保行内链接
    assert node.tr.stats.sentinel_fallbacks == 0  # 别把「本来就不带标记」记成保位失败
    assert node.usage() == (0, 0)


def test_llm_node_still_requires_an_endpoint(root, monkeypatch):
    from feedgraph import endpoints
    from feedgraph.endpoints import EndpointError
    monkeypatch.setattr(endpoints, "load", lambda: [])   # 这台机器上什么端点都没配
    with pytest.raises(EndpointError):
        _node()                                 # 默认引擎仍是 llm


def test_engine_change_invalidates_the_chain(root, api, monkeypatch):
    monkeypatch.setenv("FG_LLM_BASE", "https://example.com/v1")
    monkeypatch.setenv("FG_LLM_KEY", "sk-test")
    llm = _node()
    edge = _node(engine="edge")
    google = _node(engine="google")
    assert llm.param_hash_input() != edge.param_hash_input()
    assert edge.param_hash_input() != google.param_hash_input()
    # 免费引擎不吃模型：换模型不该让它白重跑
    assert edge.param_hash_input() == _node(engine="edge", model="另一个").param_hash_input()
    assert edge.param_hash_input() == _node(engine="edge", glossary="").param_hash_input()


def test_default_engine_keeps_the_old_hash(root, monkeypatch):
    monkeypatch.setenv("FG_LLM_BASE", "https://example.com/v1")
    monkeypatch.setenv("FG_LLM_KEY", "sk-test")
    # engine 的默认值不该把老图的哈希改掉：写了 "llm" 和没写是同一份
    assert (_node().param_hash_input()
            == _node(engine="llm", deepl_url="").param_hash_input())
