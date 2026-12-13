"""测试共用的小工具：造「源」和 sources.json。

源是站点级对象（`feedgraph/sources.py`），图里的收件箱只声明"读哪几个"，
所以凡是要跑收件箱的测试，都得先把源登记进去——这也正好反映了真实用法。
"""
from __future__ import annotations

import json
import pathlib


def src(sid: str, name: str, kind: str = "push", **extra) -> dict:
    """一条源记录（字段跟 sources.py 里 create() 造出来的一致）。"""
    row = {"id": sid, "name": name, "kind": kind, "created": "2026-11-08T00:00:00+00:00",
           "disabled": False, "last_status": "", "last_count": None}
    row["last_fetch" if kind == "rss" else "last_push"] = None
    row.update(extra)
    return row


def write_sources(root: pathlib.Path, rows: list[dict]) -> pathlib.Path:
    d = root / "data"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "sources.json"
    p.write_text(json.dumps({"sources": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    return p


ATOM = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>{title}</title>
  <link href="https://e.com/"/>
{entries}</feed>
"""

ATOM_ENTRY = """  <entry>
    <id>tag:e.com,{vid}</id>
    <title>{title}</title>
    <link href="https://e.com/{vid}"/>
    <updated>2026-11-06T10:00:00Z</updated>
    <content type="html">{body}</content>
{extra}  </entry>
"""


def atom(title="示例源", entries=None) -> str:
    """拼一条最小可用的 Atom。entries: [{title, body, kind?, id?}]"""
    rows = []
    for i, e in enumerate(entries or [{"title": "第一篇", "body": "正文"}]):
        extra = f'    <category term="{e["kind"]}"/>\n' if e.get("kind") else ""
        rows.append(ATOM_ENTRY.format(vid=e.get("id") or i + 1, title=e["title"],
                                      body=e.get("body") or "&lt;p&gt;正文&lt;/p&gt;",
                                      extra=extra))
    return ATOM.format(title=title, entries="".join(rows))


class FeedServer:
    """起一个只服务一条 Atom 的本地 HTTP 服务：`with FeedServer(atom()) as url: …`

    `source.rss` 要真的发一次 HTTP，所以测试里得有个能连的地址（不碰外网）。
    """

    def __init__(self, body: str):
        self.body = body

    def __enter__(self) -> str:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        body = self.body.encode("utf-8")

        class H(BaseHTTPRequestHandler):
            def do_GET(self):                       # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "application/atom+xml; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):              # 测试里不要刷屏
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.srv.server_address[1]}/feed.atom"

    def __exit__(self, *a):
        self.srv.shutdown()
        self.srv.server_close()
