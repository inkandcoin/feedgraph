"""HTTP 这一层：/feeds 页面、令牌接口、以及「没登录就该被挡」的整条链路。

这个文件起一个真的 ThreadingHTTPServer（端口 0），用真的 urllib 打它。
理由：鉴权和路由的错法（少挡一个路径、令牌明文被二次返回）只有跑一遍才看得见。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from feedgraph import paths
from feedgraph.auth import Auth
from feedgraph.serve import Handler

GRAPH = """
[graph]
name = "t"

[[node]]
id = "src"
type = "source.rss"

[node.params]
url = "https://e.com/feed"
days = 7

[[node]]
id = "zh"
type = "map.translate"
inputs = ["src"]

[node.params]
model = "gpt-4o-mini"

[[node]]
id = "out"
type = "sink.rss"
name = "测试源"
inputs = ["zh"]
"""

PASSWORD = "pw-" + "0" * 8
# 一个假的 session cookie：拼出来，不在源码里写 name=value 的字面量
BOGUS_COOKIE = "fg_session" + "=" + "not-a-real-session"


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "graph.toml").write_text(GRAPH)
    # 快照目录按图的 **id** 分；这个 fixture 的图没有 `[graph] id`，id 就是文件名 graph。
    # 每个节点一条 feed，内容都从这里生成（不再有 out/ 落盘产物）。
    prev = tmp_path / "data" / "preview" / "graph"
    prev.mkdir(parents=True)
    rows = [
        {"id": "rss:1", "source": "s", "source_label": "入口",
         "title": "第一篇 <b>标题</b>", "url": "https://e.com/1",
         "published": "2026-11-06T10:00:00+00:00", "body": "<p>这是正文的摘要。</p>",
         "derived": {}},
        {"id": "rss:2", "source": "s", "source_label": "入口", "title": "第二篇",
         "url": "https://e.com/2", "published": "2026-11-05T10:00:00+00:00",
         "body": "<p>另一段。</p>", "derived": {}},
    ]
    for nid in ("src", "out"):
        (prev / f"{nid}.json").write_text(json.dumps(rows), encoding="utf-8")

    # 页面资源（login.html / app.js…）按 root()/web 找；给个符号链接，别让测试依赖仓库位置
    (tmp_path / "web").symlink_to(pathlib.Path(__file__).resolve().parents[1] / "web")

    old = Handler.graph_path
    Handler.graph_path = tmp_path / "graph.toml"
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    Handler.graph_path = old


def _get(url, cookie=None, token=None, headers=None):
    req = urllib.request.Request(url)
    if cookie:
        req.add_header("Cookie", cookie)
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def _post(url, body: bytes, cookie=None, ctype="application/json"):
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", ctype)
    if cookie:
        req.add_header("Cookie", cookie)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


def _get_noredirect(url, cookie=None, headers=None):
    req = urllib.request.Request(url)
    if cookie:
        req.add_header("Cookie", cookie)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>示例源</title>
  <link href="https://e.com/"/>
  <entry>
    <id>tag:e.com,2026:1</id>
    <title>第一篇</title>
    <link href="https://e.com/1"/>
    <updated>2026-11-06T10:00:00Z</updated>
    <content type="html">&lt;p&gt;正文&lt;/p&gt;</content>
  </entry>
</feed>
"""


def test_no_user_means_local_only(site):
    """没建用户时只伺候本机直连：本机能进，反代/外网进来的 403。

    「没用户就全开放」听起来省事，但它和「外面套个反代」一叠加就是裸奔——
    而且本地打开画布时你完全看不出来。
    """
    code, body = _get(site + "/api/graph")
    assert code == 200 and json.loads(body)["auth"]["enabled"] is False

    proxied = {"X-Forwarded-For": "203.0.113.9"}
    code, body = _get(site + "/api/graph", headers=proxied)
    assert code == 403 and json.loads(body)["reason"] == "no-user"

    code, _body = _get(site + "/feed/translated.atom", headers=proxied)
    assert code == 403

    # HTML 页面：给一张说明页，不重定向到登录（没有账号，登录也没用）
    code, body = _get_noredirect(site + "/", headers=proxied)
    assert code == 403 and "还没有用户" in body


def test_any_forwarded_header_means_behind_a_proxy(site):
    for h in ("Forwarded", "X-Real-IP", "X-Forwarded-Host", "X-Forwarded-Proto"):
        code, _ = _get(site + "/api/graph", headers={h: "x"})
        assert code == 403, h


def test_everything_is_gated_once_a_user_exists(site, tmp_path):
    Auth.load(paths.data("auth.json")).set_user("alice", PASSWORD)
    assert _get(site + "/api/graph")[0] == 401
    assert _get_noredirect(site + "/feeds")[0] == 303     # HTML 页面 → 去登录
    assert _get(site + "/feed/graph/out.atom")[0] == 401  # 机器端点 → JSON 401


def test_login_cookie_opens_the_feed_list(site):
    Auth.load(paths.data("auth.json")).set_user("alice", PASSWORD)
    opener = urllib.request.build_opener(NoRedirect)
    with pytest.raises(urllib.error.HTTPError) as e:
        opener.open(urllib.request.Request(
            site + "/login", method="POST",
            data=b"name=alice&password=" + PASSWORD.encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"}))
    resp = e.value
    assert resp.code == 303
    cookie = resp.headers["Set-Cookie"].split(";")[0]

    code, body = _get(site + "/feeds", cookie=cookie)
    assert code == 200
    assert "测试源" in body
    # 路径带图的段（/graph/main/…）：多图之后同一个 /feeds 页也要指向自己那张图
    assert "/feed/graph/out.atom" in body
    assert "第一篇 &lt;b&gt;标题&lt;/b&gt;" in body        # 标题必须转义
    assert "第一篇 <b>标题</b>" not in body
    assert "这是正文的摘要。" in body


def test_feed_needs_a_token_and_accepts_one_in_the_query(site, tmp_path):
    au = Auth.load(paths.data("auth.json"))
    au.set_user("alice", PASSWORD)
    _tid, token = au.add_token("阅读器")
    assert _get(site + "/feed/graph/out.atom")[0] == 401
    code, body = _get(site + "/feed/graph/out.atom?token=" + token)
    assert code == 200 and body.startswith("<?xml")


def test_token_can_be_minted_from_the_page_once(site):
    """令牌明文只在创建那个响应里出现一次，之后任何接口都不再给。"""
    au = Auth.load(paths.data("auth.json"))
    au.set_user("alice", PASSWORD)
    cookie = _login(site)
    code, body = _post(site + "/api/tokens", b'{"label":"iPhone"}', cookie=cookie)
    assert code == 200
    j = json.loads(body)
    token = j["token"]
    assert token and j["id"]

    code, body = _get(site + "/api/tokens", cookie=cookie)
    assert code == 200 and token not in body                # 列表里不会有明文
    assert json.loads(body)["tokens"][0]["label"] == "iPhone"

    assert _get(site + "/feed/graph/out.atom?token=" + token)[0] == 200


def test_rename_token_over_http(site, tmp_path):
    cookie = _logged_in(site, tmp_path)
    _code, body = _post(site + "/api/tokens", b'{"label":"iPad"}', cookie=cookie)
    tid = json.loads(body)["id"]
    _post(site + "/api/tokens", json.dumps({"label": "电脑"}).encode(), cookie=cookie)

    code, body = _post(site + f"/api/tokens/{tid}/label",
                       json.dumps({"label": "iPad 旧机"}).encode(), cookie=cookie)
    assert code == 200 and json.loads(body)["label"] == "iPad 旧机"

    # 重名 → 400，而且是 400 不是 500：前端要把这句话原样显示出来
    code, body = _post(site + f"/api/tokens/{tid}/label",
                       json.dumps({"label": "电脑"}).encode(), cookie=cookie)
    assert code == 400 and "已经有叫" in json.loads(body)["error"]


def test_deleted_token_stops_working_over_http(site, capsys):
    """删掉的令牌立刻失效：HTTP 这条路上也走同一个 check_token。

    删除还会打一行日志——审计在日志里，不在业务表里，所以这行不能悄悄消失。
    """
    au = Auth.load(paths.data("auth.json"))
    au.set_user("alice", PASSWORD)
    cookie = _login(site)
    _code, body = _post(site + "/api/tokens", b'{"label":"x"}', cookie=cookie)
    tid = json.loads(body)["id"]
    token = json.loads(body)["token"]
    req = urllib.request.Request(f"{site}/api/tokens/{tid}", method="DELETE")
    req.add_header("Cookie", cookie)
    urllib.request.urlopen(req, timeout=10).read()
    assert _get(site + "/feed/graph/out.atom?token=" + token)[0] == 401
    log = capsys.readouterr().out
    assert "令牌「x」" in log and "已删除" in log


def test_token_api_needs_a_user(site):
    code, _body = _post(site + "/api/tokens", b"{}", cookie=BOGUS_COOKIE)
    assert code in (401, 403)          # 没有用户时不能凭空发令牌


def _login(site) -> str:
    opener = urllib.request.build_opener(NoRedirect)
    try:
        opener.open(urllib.request.Request(
            site + "/login", method="POST",
            data=b"name=alice&password=" + PASSWORD.encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"}))
    except urllib.error.HTTPError as e:
        return e.headers["Set-Cookie"].split(";")[0]
    raise AssertionError("登录没被重定向")


# ---------------------------------------------------------------- 页面版终端
def _logged_in(site, tmp_path) -> str:
    au = Auth.load(paths.data("auth.json"))
    if not au.enabled:
        au.set_user("alice", PASSWORD)
    return _login(site)


def test_settings_page_reports_user_tokens_and_disk(site, tmp_path):
    cookie = _logged_in(site, tmp_path)
    _code, body = _get(site + "/api/settings", cookie=cookie)
    d = json.loads(body)
    assert d["user"]["name"] == "alice"
    assert d["tokens"] == []                      # 还没建
    assert set(d["data"]) >= {"log_days", "log_mb", "derive_mb", "out_mb"}
    assert d["graphs"] >= 1


def test_password_change_from_the_page(site, tmp_path):
    cookie = _logged_in(site, tmp_path)
    new = "pw-" + "1" * 8

    # 旧口令必填：只靠“已登录”不够，会话被别的标签页占着时那就是改整个账号
    code, body = _post(site + "/api/user/password",
                       json.dumps({"password": new}).encode(), cookie=cookie)
    assert code == 400 and "旧口令" in json.loads(body)["error"]

    code, body = _post(site + "/api/user/password",
                       json.dumps({"old": PASSWORD, "password": "short"}).encode(),
                       cookie=cookie)
    assert code == 400 and "8" in json.loads(body)["error"]

    code, body = _post(site + "/api/user/password",
                       json.dumps({"old": PASSWORD, "password": new}).encode(), cookie=cookie)
    assert code == 200
    assert Auth.load(paths.data("auth.json")).verify_password("alice", new)


def test_expanding_one_entry_gives_the_full_text(site):
    """点开节点输出里的一条看全文。

    published / updated 在渲染侧是 datetime 对象（/api/node/<n>/feed.atom 那条路
    要的真是时间对象），所以 JSON 出口必须自己转一次——json.dumps 不认识 datetime，
    漏一次就是「节点输出有错误：TypeError: Object of type datetime is not JSON serializable」。
    """
    code, body = _get(site + "/api/node/src/entry/rss:1")
    assert code == 200, body
    d = json.loads(body)
    assert d["body_html"] == "<p>这是正文的摘要。</p>"
    assert d["published"].startswith("2026-11-06T10:00:00")
    assert d["updated"].startswith("2026-11-06T10:00:00")   # 没有 updated 就回落 published


def test_node_feed_still_gets_real_timestamps(site):
    """顺手钉住上一条的反面：feed 那条路要 datetime 对象，别为了 JSON 把两边都改成字符串。

    地址是 /feed/<图>/<节点>.atom：非出口节点现场生成「这一轮产出了什么」。
    """
    code, body = _get(site + "/feed/graph/src.atom")
    assert code == 200, body
    assert "2026-11-06T10:00:00Z" in body


def test_new_node_gets_a_generated_id_and_keeps_its_name(site, tmp_path):
    """id 系统生成（不带可读前缀），名字人给——这是画布「+ 节点」那条路。"""
    cookie = _logged_in(site, tmp_path)
    code, body = _post(site + "/api/node",
                       json.dumps({"type": "filter.topn", "inputs": ["src"],
                                   "name": "取前几条"}).encode(),
                       cookie=cookie)
    j = json.loads(body)
    assert code == 200, body
    assert re.fullmatch(r"[0-9a-f]{8}", j["id"]), j["id"]
    d = json.loads(_get(site + "/api/graph", cookie=cookie)[1])
    node = next(n for n in d["nodes"] if n["id"] == j["id"])
    assert node["name"] == "取前几条" and node["display"] == "取前几条"


def test_saving_a_ref_param_that_is_not_upstream_is_refused(site, tmp_path):
    """指向节点的参数（`body_from` 这类）只能指向上游：指歪了运行时静默回落，比报错难查。"""
    cookie = _logged_in(site, tmp_path)
    code, body = _post(site + "/api/node/zh/params",
                       b'{"params":{"body_from":"nowhere"}}', cookie=cookie)
    assert code == 400 and "上游" in body, body
    ok = _post(site + "/api/node/zh/params", b'{"params":{"body_from":"src"}}', cookie=cookie)
    assert ok[0] == 200, ok[1]


def test_the_api_does_not_let_you_pick_a_node_id(site, tmp_path):
    """只有一种 id 生成方式。想指定 id 就手改 TOML——接口不给这条缝。"""
    cookie = _logged_in(site, tmp_path)
    code, body = _post(site + "/api/node",
                       b'{"type":"filter.topn","id":"translate2"}', cookie=cookie)
    j = json.loads(body)
    assert code == 200, body
    assert j["id"] != "translate2" and re.fullmatch(r"[0-9a-f]{8}", j["id"]), j["id"]


def test_a_source_never_gets_inputs(site, tmp_path):
    """画布「在选中的节点后面加」会把选中的那个塞进 inputs；源不该有上游。"""
    cookie = _logged_in(site, tmp_path)
    code, body = _post(site + "/api/node",
                       json.dumps({"type": "source.rss", "inputs": ["src"],
                                   "params": {"url": "https://e.com/feed"}}).encode(),
                       cookie=cookie)
    j = json.loads(body)
    assert code == 200, body
    d = json.loads(_get(site + "/api/graph", cookie=cookie)[1])
    assert next(n for n in d["nodes"] if n["id"] == j["id"])["inputs"] == []


def test_node_id_is_immutable_but_name_is_not(site, tmp_path):
    """「改个名」不该动 id：inputs / body_from / layout / 缓存键都指着 id。"""
    cookie = _logged_in(site, tmp_path)
    rename = _post(site + "/api/node/src/rename", b'{"id":"feed"}', cookie=cookie)
    assert rename[0] == 400 and "不能改" in rename[1]

    ok = _post(site + "/api/node/src/name",
               json.dumps({"name": "我的收件箱"}).encode(), cookie=cookie)
    assert ok[0] == 200, ok[1]
    d = json.loads(_get(site + "/api/graph", cookie=cookie)[1])
    node = next(n for n in d["nodes"] if n["id"] == "src")     # id 没变
    assert node["name"] == "我的收件箱" and node["display"] == "我的收件箱"
    # 清空名字：显示回落到 label / 类型标签，不是空
    _post(site + "/api/node/src/name", b'{"name":""}', cookie=cookie)
    d = json.loads(_get(site + "/api/graph", cookie=cookie)[1])
    assert next(n for n in d["nodes"] if n["id"] == "src")["display"]


def test_fetch_grabs_only_that_source(site, tmp_path):
    """「抓一次」只跑这个源：抓 feed → 写日志，不碰下游、不花模型的钱。"""
    import functools
    from http.server import SimpleHTTPRequestHandler

    feed_dir = tmp_path / "feedsrv"
    feed_dir.mkdir()
    # 日期跟着「今天」走：ATOM 里写死的那天迟早会滑出 days=7 的窗口，
    # 于是这条测试会毫无理由地变红（2026-11-21 就是这么红的）
    today = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    (feed_dir / "feed.xml").write_text(ATOM.replace("2026-11-06T10:00:00Z", today),
                                        encoding="utf-8")
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(feed_dir))
    fsrv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=fsrv.serve_forever, daemon=True).start()

    cookie = _logged_in(site, tmp_path)
    try:
        url = f"http://127.0.0.1:{fsrv.server_address[1]}/feed.xml"
        code, body = _post(site + "/api/node",
                           json.dumps({"type": "source.rss", "params": {"url": url}}).encode(),
                           cookie=cookie)
        node = json.loads(body)
        assert code == 200, body

        code, body = _post(site + f"/api/node/{node['id']}/fetch", b"{}", cookie=cookie)
        j = json.loads(body)
        assert code == 200 and j["count"] == 1, body
        # 抓完立刻能在侧栏看到条目（不用等整图跑一遍）
        got = json.loads(_get(site + f"/api/node/{node['id']}", cookie=cookie)[1])
        assert got["count"] == 1 and "第一篇" in json.dumps(got["entries"], ensure_ascii=False)
    finally:
        fsrv.shutdown()
        fsrv.server_close()


def test_feed_url_opens_a_page_and_atom_stays_by_adding_the_suffix(site, tmp_path):
    """`/feed/<图>/<节点>/` 点开是**页面**，加 `.atom` 才是给阅读器的。

    以前订阅地址点开是一屏 XML——人看到的第一眼应该是内容，不是标记语言。
    """
    cookie = _logged_in(site, tmp_path)

    code, body = _get(site + "/feed/graph/out/", cookie=cookie)
    assert code == 200 and body.lstrip().startswith("<!doctype html")
    assert "第一篇" in body and "这是正文的摘要。" in body

    # 非出口节点：没有落盘产物，就用运行快照现场渲染（同一个地址同样能看）
    code, body = _get(site + "/feed/graph/src/", cookie=cookie)
    assert code == 200 and body.lstrip().startswith("<!doctype html")
    assert "第一篇" in body

    # 订阅地址不变
    code, body = _get(site + "/feed/graph/out.atom", cookie=cookie)
    assert code == 200 and body.startswith("<?xml")


def test_feed_page_says_so_when_the_node_never_ran(site, tmp_path):
    """没跑过的节点也得给个页面，而不是 404 或一屏 JSON。"""
    (paths.data("preview") / "graph" / "src.json").unlink()
    cookie = _logged_in(site, tmp_path)
    code, body = _get(site + "/feed/graph/src/", cookie=cookie)
    assert code == 200 and "还没有内容" in body


def test_feed_list_links_to_the_page_not_the_xml(site, tmp_path):
    """订阅页上标题点开是页面；地址（代码那一行）仍然可复制。"""
    code, body = _get(site + "/feeds", cookie=_logged_in(site, tmp_path))
    assert code == 200
    assert 'href="/feed/graph/out/"' in body          # 标题 → 页面
    assert "/feed/graph/out.atom" in body             # 订阅地址还在


def test_node_feed_points_alternate_at_its_page(site, tmp_path):
    """现场 feed 的「在浏览器打开」指节点页面，不是画布。

    发布 feed 那份由 `test_site.py::test_sink_self_link_follows_base_url` 钉着；
    两边都走 `emit.feed_meta()`，所以这条测试同时保证它们想的是同一件事。
    """
    cookie = _logged_in(site, tmp_path)
    _code, body = _get(site + "/feed/graph/src.atom", cookie=cookie)
    assert 'href="http://127.0.0.1:' in body          # 绝对地址：阅读器点得开
    assert "/feed/graph/src/" in body                 # alternate → 页面
    assert "/graph/graph/?node=src" not in body           # 不再跳回画布


def test_digest_landing_page_is_rendered_on_demand(site, tmp_path):
    """日报条目自带 `d/<slug>.html`：以前是发布节点写进 out/ 的文件，现在现渲染。

    地址不变（`/feed/<图>/<节点>/d/<slug>.html`），所以老链接不会 404，
    也不用为了让链接不坏而留一份磁盘副本。
    """
    cookie = _logged_in(site, tmp_path)
    prev = paths.data("preview") / "graph"
    rows = [{
        "id": "digest:1", "source": "digest", "source_label": "FeedGraph · 综合",
        "title": "综合标题", "url": "https://e.com/d",
        "published": "2026-11-06T10:00:00+00:00", "body": "<p>综合正文</p>",
        "derived": {"out": {"title": "综合标题", "body_html": "<p>三篇合起来讲的事</p>",
                            "page": "d/x.html"}},
    }]
    (prev / "out.json").write_text(json.dumps(rows), encoding="utf-8")

    code, body = _get(site + "/feed/graph/out/d/x.html", cookie=cookie)
    assert code == 200 and body.lstrip().startswith("<!doctype html")
    assert "三篇合起来讲的事" in body

    code, _body = _get(site + "/feed/graph/out/d/nope.html", cookie=cookie)
    assert code == 404


def test_run_can_target_a_graph_by_id_without_a_current_graph(site, tmp_path):
    """没有「当前图」的入口（图册、脚本）也要能指定跑哪张，`/api/run {graph: id}`。"""
    cookie = _logged_in(site, tmp_path)
    code, body = _post(site + "/api/run", b'{"graph":"graph"}', cookie=cookie)
    assert code != 400, body
    assert "没有指定要跑的图" not in body
    # 不存在的图 → 明确报错，不是「没有当前图」那句
    code, body = _post(site + "/api/run", b'{"graph":"nope"}', cookie=cookie)
    assert code == 500 and "nope" in body


def test_node_page_is_the_list_even_when_a_static_copy_exists(site, tmp_path):
    """sink 节点会把 out/<图>/<节点>/index.html 落盘（整页正文）。
    点开订阅地址必须看到统一的列表页，而不是那份静态副本——否则摘要变成全文。"""
    cookie = _logged_in(site, tmp_path)
    out = paths.node_out("graph", "out")
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text("<html><body>STATIC FULL TEXT</body></html>",
                                    encoding="utf-8")
    code, body = _get(site + "/feed/graph/out/", cookie=cookie)
    assert code == 200 and "STATIC FULL TEXT" not in body
    assert "订阅这页" in body and "第一篇" in body      # 列表页（带订阅块）
    # 地址不印成可见文本，只留一个复制按钮（URL 只在 data-* 里）
    assert "复制 Atom 地址" in body and "订阅地址" not in body


# ---------------------------------------------------------------- 周期预览
def test_schedule_preview_says_when_it_will_run(site, tmp_path):
    """首页那行「下次 12-05 08:00 · …」：只算不写盘，改动还没保存也能看。"""
    cookie = _logged_in(site, tmp_path)
    # 这个 fixture 是单图模式（`--graph x.toml`），所以路径里不带图 id
    code, body = _post(site + "/api/schedule/preview",
                       json.dumps({"rhythm": "0 8,20 * * *"}).encode(), cookie=cookie)
    assert code == 200
    j = json.loads(body)
    assert j["ok"] is True and len(j["next"]) == 3
    assert j["text"].startswith("下次 ")

    # 写错的表达式：预览直接说清楚，别让人点了保存才发现
    code, body = _post(site + "/api/schedule/preview",
                       json.dumps({"rhythm": "30 7 * * 9"}).encode(), cookie=cookie)
    assert code == 200 and json.loads(body)["ok"] is False
    assert "周" in json.loads(body)["error"]


# ---------------------------------------------------------------- OPML 导入
# 导出（`feedgraph opml export`）还在命令行里，画布上那个按钮和 /api/opml 已经拆了：
# 导出是批量整理源的动作，不是画布上该天天看见的一颗按钮。
OPML_BODY = """<?xml version="1.0" encoding="UTF-8"?>
<opml version="2.0"><body>
  <outline type="rss" text="新源" xmlUrl="https://new.example/feed"/>
</body></opml>"""


def test_source_parse_flattens_opml_and_marks_duplicates(site):
    """导入是清单节点自己的动作：这里只解析，不写盘。"""
    code, body = _post(site + "/api/source/parse", OPML_BODY.encode(),
                       ctype="text/x-opml")
    assert code == 200, body
    rep = json.loads(body)
    assert rep["kind"] == "opml" and rep["total"] == 1
    assert rep["items"] == [{"url": "https://new.example/feed", "title": "新源",
                             "dup": False}]

    # 已经在图里的那条会被标成 dup，浏览器那边就不追加了
    code, body = _post(site + "/api/source/parse",
                       b'<opml version="2.0"><body><outline xmlUrl="https://e.com/feed"/>'
                       b'</body></opml>', ctype="text/x-opml")
    assert json.loads(body)["items"][0]["dup"] is True


def test_source_parse_accepts_a_plain_list(site):
    code, body = _post(site + "/api/source/parse",
                       b"# \xe5\x88\x86\xe7\xbb\x84\nhttps://a.example/feed\n\nhttps://b.example/feed\n",
                       ctype="text/plain")
    assert code == 200, body
    rep = json.loads(body)
    assert rep["kind"] == "list"
    assert [x["url"] for x in rep["items"]] == ["https://a.example/feed",
                                                "https://b.example/feed"]


def test_source_parse_rejects_garbage(site):
    code, body = _post(site + "/api/source/parse", b"<opml>broken", ctype="text/x-opml")
    assert code == 400 and "OPML" in body
    assert _post(site + "/api/source/parse", b"   ")[0] == 400


# ---------------------------------------------------------------- 批量动作
def test_batch_params_updates_only_nodes_that_have_the_key(site):
    code, body = _post(site + "/api/nodes/params",
                       json.dumps({"ids": ["src", "out"], "params": {"days": 3}}).encode())
    rep = json.loads(body)
    assert code == 200, body
    assert rep["updated"] == ["src"]
    assert rep["skipped"][0]["id"] == "out" and "days" in rep["skipped"][0]["why"]


def test_batch_params_rejects_a_ref_that_is_not_upstream(site):
    code, body = _post(site + "/api/nodes/params",
                       json.dumps({"ids": ["zh"], "params": {"body_from": "nope"}}).encode())
    rep = json.loads(body)
    assert code == 200, body
    assert rep["updated"] == [] and "上游" in rep["skipped"][0]["why"]


def test_batch_delete_removes_nodes_and_reports_dependents(site):
    code, body = _post(site + "/api/nodes/delete",
                       json.dumps({"ids": ["zh"]}).encode())
    rep = json.loads(body)
    assert code == 200, body
    assert rep["removed"] == ["zh"] and "out" in rep["dependents"]
    graph = json.loads(_get(site + "/api/graph")[1])
    assert "zh" not in {n["id"] for n in graph["nodes"]}


def test_json_feed_route_serves_the_same_items_as_atom(site):
    code, body = _get(site + "/feed/graph/out.json")
    assert code == 200
    doc = json.loads(body)
    assert doc["version"].startswith("https://jsonfeed.org/")
    assert doc["feed_url"].endswith("/feed/graph/out.json")
    assert [i["id"] for i in doc["items"]] == ["rss:1", "rss:2"]


def test_cache_clear_endpoint_reports_how_many_rows(site, tmp_path):
    from feedgraph.derive import Derive

    d = Derive(tmp_path / "data" / "derive.sqlite")
    d.put_raw("zh", "chain", "rss:1", "hash", {"body_html": "<p>x</p>"})
    code, body = _post(site + "/api/node/zh/cache", b"{}")
    rep = json.loads(body)
    assert code == 200 and rep["cleared"] == 1
    assert d.get("zh", "chain", "rss:1", "hash") is None


def test_feed_find_endpoint_wraps_discovery(site, monkeypatch):
    import feedgraph.discovery as discovery

    monkeypatch.setattr(discovery, "discover",
                        lambda url: {"page": url, "title": "站点",
                                     "feeds": [{"url": "https://e.com/a.xml",
                                                "title": "A", "type": "rss"}]})
    code, body = _post(site + "/api/feed/find", json.dumps({"url": "https://e.com/"}).encode())
    rep = json.loads(body)
    assert code == 200 and rep["feeds"][0]["title"] == "A"


def test_feed_find_endpoint_reports_discovery_errors(site, monkeypatch):
    import feedgraph.discovery as discovery

    def boom(url):
        raise discovery.DiscoveryError("抓取失败：HTTP 404")

    monkeypatch.setattr(discovery, "discover", boom)
    code, body = _post(site + "/api/feed/find", json.dumps({"url": "https://e.com/"}).encode())
    assert code == 400 and "抓取失败" in body
