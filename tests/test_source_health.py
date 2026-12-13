"""源健康 + 失败暂停：抓取结果要落盘，连续失败要停下来，成功要清掉。"""
from __future__ import annotations

import datetime as dt
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from helpers import atom

from feedgraph import paths
from feedgraph.fetch import fetch, read_state
from feedgraph.labels import source_meta
from feedgraph.node import Ctx
from feedgraph.nodes.source_rss import SourceRSS, rss_source_id

NOW = dt.datetime(2026, 12, 4, 9, 0, tzinfo=dt.UTC)


class Flaky:
    """一个能切换 200/500 的 feed 服务，顺手数请求次数。"""

    def __init__(self):
        self.code = 200
        self.hits = 0
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):                       # noqa: N802
                outer.hits += 1
                body = (atom(entries=[{"title": "一"}, {"title": "二"}])
                        if outer.code == 200 else "boom").encode()
                self.send_response(outer.code)
                self.send_header("Content-Type", "application/atom+xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/feed.xml"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


@pytest.fixture
def flaky():
    s = Flaky()
    yield s
    s.close()


def _node(url: str, **over) -> SourceRSS:
    p = {k: v["default"] for k, v in SourceRSS.SCHEMA["properties"].items() if "default" in v}
    p.update({"url": url, "days": 7, **over})
    return SourceRSS(p)


def _ctx(node, now: dt.datetime = NOW) -> Ctx:
    return Ctx(node_id="src", chain="c", params=node.params, now=now,
               log=lambda _m: None, graph_id="g")


def test_success_writes_health_to_state(root, flaky):
    entries, status, _ = fetch({"id": rss_source_id(flaky.url), "url": flaky.url},
                               paths.data("state"), NOW)
    assert status == "fetched" and len(entries) == 2
    st = read_state(paths.data("state"), rss_source_id(flaky.url))
    assert st["last_status"] == "fetched"
    assert st["last_items"] == 2 and st["fail_streak"] == 0
    assert st["last_fetch"].startswith("2026-12-04T09:00")
    assert st["paused_until"] == ""


def test_failures_accumulate_and_success_resets(root, flaky):
    flaky.code = 500
    sid = rss_source_id(flaky.url)
    fetch({"id": sid, "url": flaky.url}, paths.data("state"), NOW)
    fetch({"id": sid, "url": flaky.url}, paths.data("state"), NOW)
    st = read_state(paths.data("state"), sid)
    assert st["fail_streak"] == 2 and st["last_status"].startswith("error:")
    assert "HTTP 500" in st["last_error"]

    flaky.code = 200
    fetch({"id": sid, "url": flaky.url}, paths.data("state"), NOW)
    st = read_state(paths.data("state"), sid)
    assert st["fail_streak"] == 0 and st["last_status"] == "fetched"


def test_source_pauses_after_the_threshold_and_keeps_serving_history(root, flaky):
    flaky.code = 500
    node = _node(flaky.url, pause_after=1, pause_hours=6)
    node.produce(_ctx(node))
    st = read_state(paths.data("state"), rss_source_id(flaky.url))
    assert st["paused_until"]
    assert flaky.hits == 1

    # 暂停期内：不再打网络，也不报错（日志里的历史照常出）
    node.produce(_ctx(node, NOW + dt.timedelta(hours=1)))
    assert flaky.hits == 1

    # 过了暂停点：再试一次（服务还是 500 → 继续暂停）
    node.produce(_ctx(node, NOW + dt.timedelta(hours=7)))
    assert flaky.hits == 2
    st = read_state(paths.data("state"), rss_source_id(flaky.url))
    assert st["fail_streak"] == 2 and st["paused_until"]


def test_success_clears_the_pause(root, flaky):
    flaky.code = 500
    node = _node(flaky.url, pause_after=1, pause_hours=6)
    node.produce(_ctx(node))
    flaky.code = 200
    node.produce(_ctx(node, NOW + dt.timedelta(hours=7)))
    st = read_state(paths.data("state"), rss_source_id(flaky.url))
    assert st["paused_until"] == "" and st["fail_streak"] == 0
    assert st["last_status"] == "fetched"


def test_labels_expose_health_and_feed_title(root, flaky):
    fetch({"id": rss_source_id(flaky.url), "url": flaky.url}, paths.data("state"), NOW)
    meta = source_meta("source.rss", {"url": flaky.url})
    assert meta["last_status"] == "fetched" and meta["last_items"] == 2
    assert meta["last_fetch"] and meta["fail_streak"] == 0
    assert meta["label"]                                    # feed 自己的标题


class Conditional(Flaky):
    """带 ETag 的 feed：第二次带 If-None-Match 就回 304。"""

    def __init__(self):
        super().__init__()
        outer = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):                       # noqa: N802
                outer.hits += 1
                if self.headers.get("If-None-Match") == '"v1"':
                    self.send_response(304)
                    self.end_headers()
                    return
                body = atom(entries=[{"title": "一"}, {"title": "二"}]).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/atom+xml")
                self.send_header("ETag", '"v1"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv.shutdown()
        self.srv.server_close()
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/feed.xml"


def test_304_updates_health_and_does_not_crash(root):
    srv = Conditional()
    try:
        sid = rss_source_id(srv.url)
        state_dir = paths.data("state")
        entries, status, _ = fetch({"id": sid, "url": srv.url}, state_dir, NOW)
        assert status == "fetched" and len(entries) == 2

        again, status, _ = fetch({"id": sid, "url": srv.url}, state_dir,
                                 NOW + dt.timedelta(hours=1))
        assert status == "not_modified" and again == []
        st = read_state(state_dir, sid)
        assert st["last_status"] == "not_modified" and st["fail_streak"] == 0
        assert st["last_items"] == 2                 # 上一次成功抓到的条数保留
    finally:
        srv.close()
