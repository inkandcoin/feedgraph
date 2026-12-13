"""LLM 客户端：网关说自己不收哪个参数时，别让整张图跟着跑不动。

真踩到的一次：部分网关对 `temperature` 直接回 400，
而另一些网关却照收——于是同一张图在开发机上好好的，部署完 AI 节点全炸。
现在客户端会去掉它重试一次，并按 (网关, 模型) 记住，别每个节点都去撞一遍。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from feedgraph import llm


class Gateway:
    """一个只会说两种话的网关：带 temperature 就 400，不带就 200。"""

    def __init__(self):
        self.seen: list[dict] = []
        self.strict = True
        gateway = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):                       # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                gateway.seen.append(body)
                if gateway.strict and "temperature" in body:
                    payload = {"error": {
                        "message": "Unsupported parameter: 'temperature' is not supported "
                                   "with this model.",
                        "type": "invalid_request_error"}}
                    code = 400
                else:
                    payload = {"choices": [{"message": {"content": "好"},
                                            "finish_reason": "stop"}],
                               "usage": {"prompt_tokens": 7, "completion_tokens": 3}}
                    code = 200
                raw = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/v1"

    def cfg(self, model: str = "strict-model") -> dict:
        return {"base_url": self.url, "api_key": "k", "model": model, "extra_headers": {}}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(llm, "_NO_TEMPERATURE", set())
    g = Gateway()
    yield g
    g.close()


def test_temperature_is_dropped_and_retried(gateway):
    client = llm.LLM(gateway.cfg())
    text, usage = client.complete("sys", "hi", max_tokens=10, temperature=0.7)
    assert text == "好"
    assert "temperature" in gateway.seen[0]          # 第一次带着它，被拒
    assert "temperature" not in gateway.seen[1]      # 去掉后成功
    assert client.tokens_in == 7 and client.tokens_out == 3
    assert usage["finish_reason"] == "stop"      # 调用方靠它判断「是不是被截断」


def test_the_fallback_is_remembered_across_nodes(gateway):
    llm.LLM(gateway.cfg()).complete("sys", "hi", max_tokens=10)
    assert len(gateway.seen) == 2
    # 第二个节点（新的 LLM 实例）一次就成，不再白撞 400
    llm.LLM(gateway.cfg()).complete("sys", "hi", max_tokens=10)
    assert len(gateway.seen) == 3 and "temperature" not in gateway.seen[2]


def test_error_detail_reads_the_provider_message():
    """只报 `HTTP 400: Bad Request` 等于没说——body 里早就写了是哪个参数。"""
    import io
    import urllib.error

    raw = json.dumps({"error": {"message": "model not found"}}).encode()
    err = urllib.error.HTTPError("http://x", 404, "Not Found", {}, io.BytesIO(raw))
    assert llm._error_detail(err) == "HTTP 404: model not found"
