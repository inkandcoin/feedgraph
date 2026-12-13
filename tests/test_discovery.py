"""从网页找 feed：只认页面声明的链接，并且每个候选都真的拉一次验证。"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from feedgraph.discovery import DiscoveryError, discover

PAGE = """<!doctype html><html><head><title>示例站点</title>
<link rel="alternate" type="application/rss+xml" title="主 RSS" href="/a.xml">
<link rel="alternate" type="application/atom+xml" href="b.rss">
<link rel="alternate" type="application/rss+xml" href="/a.xml?utm_source=x">
<link rel="stylesheet" href="/style.css">
</head><body>
<a href="/c.xml">看起来像 feed 其实不是</a>
<a href="/about">关于</a>
</body></html>"""

RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>A 频道</title><link>https://e.com</link><description>d</description>
<item><title>一</title><link>https://e.com/1</link></item></channel></rss>"""

ATOM = """<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<title>B 频道</title><id>urn:b</id><updated>2026-01-01T00:00:00Z</updated>
<entry><title>二</title><id>urn:2</id><updated>2026-01-01T00:00:00Z</updated></entry></feed>"""


@pytest.fixture
def page_server():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):                       # noqa: N802
            path = self.path.split("?")[0]
            body, ctype = {
                "/page": (PAGE, "text/html; charset=utf-8"),
                "/a.xml": (RSS, "application/rss+xml"),
                "/b.rss": (ATOM, "application/atom+xml"),
                "/c.xml": ("<html><body>not a feed</body></html>", "text/html"),
            }.get(path, ("not found", "text/plain"))
            code = 200 if path in ("/page", "/a.xml", "/b.rss", "/c.xml") else 404
            raw = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_finds_declared_feeds_and_skips_fake_ones(page_server):
    rep = discover(page_server + "/page")
    assert rep["title"] == "示例站点"
    urls = [f["url"] for f in rep["feeds"]]
    assert urls == [page_server + "/a.xml", page_server + "/b.rss"]
    assert rep["feeds"][0]["title"] == "主 RSS"       # 链接自己的 title 优先
    assert rep["feeds"][0]["type"] == "rss"
    assert rep["feeds"][1]["title"] == "B 频道"       # 没有就取 feed 自己的
    assert rep["feeds"][1]["type"] == "atom"


def test_relative_urls_are_resolved(page_server):
    # 页面里写的是 `b.rss`，返回的必须是绝对地址
    rep = discover(page_server + "/page")
    assert any(f["url"].endswith("/b.rss") for f in rep["feeds"])


def test_rejects_bad_input_and_http_errors(page_server):
    with pytest.raises(DiscoveryError):
        discover("example.com/feed")
    with pytest.raises(DiscoveryError):
        discover(page_server + "/missing")
