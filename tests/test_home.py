"""图册首页、全站订阅，以及「删掉当前那张图」这三件事的 HTTP 层。

`/` 就是图册：有哪些图、各自跑成什么样，能新建 / 运行 / 改节奏。
画布挪到 `/graph/<key>/`；`--graph x.toml` 那种单图模式仍然把画布放在 `/`。
以前 `/` 是「概览」、`/graphs` 是「图册」，两页功能还切开了（运行在概览、改节奏在图册），
已合并——`/graphs` 现在只是 303 到 `/`。
"""
from __future__ import annotations

import json
import pathlib
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from feedgraph import paths
from feedgraph.auth import Auth
from feedgraph.serve import Handler

A = """
[graph]
id = "aaaaaaaa"
name = "第一张"

[[node]]
id = "s1"
type = "source.rss"
name = "入口"

[node.params]
url = "https://e.com/feed"

[[node]]
id = "o1"
type = "sink.rss"
name = "第一张的 feed"
inputs = ["s1"]
"""

B = """
[graph]
id = "bbbbbbbb"
name = "第二张"

[[node]]
id = "s2"
type = "source.rss"

[node.params]
url = "https://e.com/feed"

[[node]]
id = "o2"
type = "sink.rss"
name = "第二张的 feed"
inputs = ["s2"]
"""


@pytest.fixture
def site(tmp_path, monkeypatch):
    """多图模式：`Handler.graph_path` 留给 `--graph` 用，这里保持 None。"""
    monkeypatch.setattr(paths, "_root", tmp_path)
    g = tmp_path / "graphs"
    g.mkdir()
    (g / "a.toml").write_text(A)
    (g / "b.toml").write_text(B)
    # 每个跑过的节点各有一份产出快照：它是 `/feeds` 预览和画布「看这一节点输出了什么」的来源
    for gid, nid in (("aaaaaaaa", "o1"), ("bbbbbbbb", "o2")):
        d = tmp_path / "data" / "preview" / gid
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{nid}.json").write_text(json.dumps([
            {"id": "rss:1", "source": "s", "source_label": "入口", "url": "https://e.com/x",
             "title": "一条", "body": "<p>正文</p>",
             "published": "2026-11-08T00:00:00+00:00", "derived": {}}]), encoding="utf-8")
    (tmp_path / "web").symlink_to(pathlib.Path(__file__).resolve().parents[1] / "web")

    old = Handler.graph_path
    Handler.graph_path = None                    # 多图模式：首页不是画布
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    Handler.graph_path = old


PASSWORD = "pw-" + "0" * 8


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _logged_in(site) -> str:
    """建一个用户并登录：站级接口（令牌、端点）要有人才能用。"""
    au = Auth.load(paths.data("auth.json"))
    if not au.enabled:
        au.set_user("tester", PASSWORD)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(urllib.request.Request(
            site + "/login", method="POST",
            data=b"name=tester&password=" + PASSWORD.encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"}))
    except urllib.error.HTTPError as e:
        return e.headers["Set-Cookie"].split(";")[0]
    raise AssertionError("登录没被重定向")


def _post(url, payload: bytes, cookie=None):
    req = urllib.request.Request(url, data=payload, method="POST")
    req.add_header("Content-Type", "application/json")
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _get(url, cookie=None):
    req = urllib.request.Request(url)
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _delete(url):
    req = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_home_is_the_gallery_not_a_canvas(site):
    """`/` 不加载画布：它是图册。"""
    code, body = _get(site + "/")
    assert code == 200 and 'id="fg-nav"' in body
    assert 'id="world"' not in body                 # 画布独占的元素
    assert "api/graph'" not in body                 # 画布才拉当前图（`api/graphs` 是新建，不算）
    assert "app.js" not in body
    assert "<title>FeedGraph</title>" in body


def test_nav_has_the_three_entries(site):
    """顶栏是 JS 挂的：「首页」就是 `/`（图册那张页），「概览」那一项没了。"""
    ui = (pathlib.Path(__file__).resolve().parents[1] / "web" / "ui.js").read_text(encoding="utf-8")
    assert "id: 'graphs', href: '/'" in ui
    assert "id: 'home'" not in ui
    for href in ("/feeds", "/settings"):
        assert f"href: '{href}'" in ui


def test_graphs_url_is_a_redirect(site):
    """合并后的老地址：`/graphs` 不该 404，也不要维护第二份实现。"""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(urllib.request.Request(site + "/graphs"))
    except urllib.error.HTTPError as e:
        assert e.code in (301, 302, 303, 307, 308)
        assert e.headers["Location"].endswith("/")
        return
    raise AssertionError("/graphs 没有重定向")


def test_canvas_is_still_per_graph(site):
    code, body = _get(site + "/graph/aaaaaaaa/")
    assert code == 200 and 'id="world"' in body and "app.js" in body


def test_home_lists_every_graph_with_its_entry_points(site):
    """一张图一行：名字、几个节点几个源、以及「打开画布 / 订阅」两个入口。

    页面上没有标题也没有指标行：一页就是几张卡片，数得出来的东西不再单独报一遍。
    **「立即运行」不在这一页**：跑一趟是调试动作，在画布上。
    """
    code, body = _get(site + "/")
    assert code == 200
    assert "第一张" in body and "第二张" in body
    for word in ("<h1>", "fg-metrics", "data-run=", "立即运行"):
        assert word not in body
    for gid in ("aaaaaaaa", "bbbbbbbb"):
        assert f'href="/graph/{gid}/"' in body
        assert f'href="/feeds?graph={gid}"' in body


def test_home_works_with_no_graph_at_all(tmp_path, monkeypatch):
    """一张图都没有时首页还得能开——它就是你去建图的那个入口。"""
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "web").symlink_to(pathlib.Path(__file__).resolve().parents[1] / "web")
    old = Handler.graph_path
    Handler.graph_path = None
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        code, body = _get(base + "/")
        assert code == 200
        assert "还没有图" in body                     # 空状态得说清下一步
        assert 'id="toggle-new"' in body             # 建图入口就在这页上
    finally:
        srv.shutdown()
        srv.server_close()
        Handler.graph_path = old


def test_every_station_wide_call_works_without_a_graph(site, tmp_path):
    """把「站级接口」一张表列全，逐个打一遍。

    这类 bug 长一个样：接口排在 `_need_graph()` 后面，于是首页/图册/订阅/设置一点就回
    「这里没有「当前图」」。列表比记忆可靠——加一个站级接口忘了挪位置，这条测试会红。
    """
    cookie = _logged_in(site)
    cases = [
        ("GET", "/api/settings", None),
        ("GET", "/api/graphs", None),
        ("POST", "/api/graphs", json.dumps({"name": "新建的图"})),
        ("GET", "/api/schedule", None),
        ("GET", "/api/tokens", None),
        ("POST", "/api/tokens", json.dumps({"label": "ipad"})),
        ("GET", "/api/endpoints", None),
        ("POST", "/api/graphs/aaaaaaaa/meta", json.dumps({"name": "改了名"})),
    ]
    for method, path, payload in cases:
        if method == "GET":
            code, body = _get(site + path, cookie=cookie)
        else:
            code, body = _post(site + path, (payload or "{}").encode(), cookie=cookie)
        assert code != 404 or "当前图" not in body, f"{path} 被 _need_graph 拦了：{body[:120]}"
        assert code < 400, f"{method} {path} → {code} {body[:120]}"


def test_each_graph_has_its_own_canvas(site):
    """多图模式下每张图有自己的画布：`/graph/<key>/`。壳是同一份，图从 `/api/graph` 拿。"""
    for key, name in (("aaaaaaaa", "第一张"), ("bbbbbbbb", "第二张")):
        code, body = _get(site + f"/graph/{key}/")
        assert code == 200 and "app.js" in body
        code, body = _get(site + f"/graph/{key}/api/graph")
        assert code == 200 and json.loads(body)["name"] == name


def test_station_wide_apis_do_not_need_a_current_graph(site, tmp_path):
    """令牌、端点、图的 meta 都是站级的：从 /settings、/feeds、/ 调时没有 /graph/ 前缀。

    以前这几条排在 `_need_graph()` 后面，于是在「生成令牌」时回一句
    「这里没有「当前图」」——把跟图无关的事也拦了。
    """
    cookie = _logged_in(site)
    code, body = _post(site + "/api/tokens", b'{"label":"myphone"}', cookie=cookie)
    j = json.loads(body)
    assert code == 200 and len(j["token"]) > 20, body               # 真的生成了
    code, body = _get(site + "/api/tokens", cookie=cookie)
    assert code == 200 and json.loads(body)["tokens"][0]["label"] == "myphone"
    assert _get(site + "/api/endpoints", cookie=cookie)[0] == 200
    code, body = _post(site + "/api/graphs/aaaaaaaa/meta",
                       json.dumps({"name": "改个名"}).encode(), cookie=cookie)
    assert code == 200 and json.loads(body)["name"] == "改个名", body


def test_graph_apis_need_a_graph_in_the_url(site):
    """首页不再有「当前图」：跟图有关的接口都在 /graph/<key>/ 下，裸调用要明说是少了哪一段。"""
    code, body = _get(site + "/api/graph")
    assert code == 404 and "/graph/<id>/" in body


def test_feeds_without_prefix_covers_every_graph(site):
    """`/feeds` 是全站；`/graph/<key>/feeds` 才是单张图。"""
    code, body = _get(site + "/feeds")
    assert code == 200
    assert "第一张的 feed" in body and "第二张的 feed" in body
    code, body = _get(site + "/graph/aaaaaaaa/feeds")
    assert code == 200
    assert "第一张的 feed" in body and "第二张的 feed" not in body


def test_a_graph_can_be_deleted_from_its_own_page(site, tmp_path):
    """在图上（而不是图册）也能把它删掉：删完首页照开，列表里少一张。"""
    assert _get(site + "/graph/aaaaaaaa/")[0] == 200
    code, body = _delete(site + "/graph/aaaaaaaa/api/graphs/aaaaaaaa")
    assert code == 200, body
    assert not (tmp_path / "graphs" / "a.toml").exists()
    assert _get(site + "/")[0] == 200
    code, body = _get(site + "/")
    assert "第二张" in body and "第一张" not in body
