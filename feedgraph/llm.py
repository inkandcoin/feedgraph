"""LLM 客户端：零依赖，直连 OpenAI 兼容端点。

配置优先级：环境变量 > config.toml（仓库内或 ~/.config/feedgraph/config.toml）
（密钥不落仓库、不打印、不进日志）
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.request

from . import conf

# 哪些 (网关, 模型) 不接受 `temperature`。按进程记住：否则每个节点、每轮第一次都要
# 白撞一次 400。
_NO_TEMPERATURE: set[tuple[str, str]] = set()


def _from_toml() -> dict:
    """仓库内 config.toml（不进 git）→ 用户级 ~/.config/feedgraph/config.toml。"""
    return conf.section("llm")


def config() -> dict:
    c = _from_toml()
    base = os.environ.get("FG_LLM_BASE") or c.get("base_url")
    key = os.environ.get("FG_LLM_KEY") or c.get("api_key")
    model = os.environ.get("FG_LLM_MODEL") or c.get("model") or "deepseek-chat"
    if not (base and key):
        raise SystemExit("缺少 LLM 配置：设 FG_LLM_BASE/FG_LLM_KEY 或写 config.toml")
    return {"base_url": base.rstrip("/"), "api_key": key, "model": model,
            "extra_headers": c.get("extra_headers") or {}}


class LLM:
    def __init__(self, cfg: dict | None = None, retries: int = 3):
        self.cfg = cfg or config()
        self.retries = retries
        self.tokens_in = 0
        self.tokens_out = 0

    def complete(self, system: str, user: str, *, max_tokens: int = 4000,
                 temperature: float = 0.2, timeout: int = 180) -> tuple[str, dict]:
        key = (self.cfg.get("base_url", ""), self.cfg.get("model", ""))
        body = {
            "model": self.cfg["model"],
            "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }
        if key not in _NO_TEMPERATURE:
            body["temperature"] = temperature
        headers = {"Content-Type": "application/json", "User-Agent": "feedgraph/0.1"}
        if self.cfg.get("api_key"):
            headers["Authorization"] = "Bearer " + self.cfg["api_key"]
        headers.update(self.cfg.get("extra_headers") or {})

        last = None
        for attempt in range(self.retries):
            try:
                req = urllib.request.Request(self.cfg["base_url"] + "/chat/completions",
                                             data=json.dumps(body).encode(), headers=headers)
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.loads(r.read())
                usage = data.get("usage") or {}
                self.tokens_in += usage.get("prompt_tokens", 0)
                self.tokens_out += usage.get("completion_tokens", 0)
                choice = data["choices"][0]
                # 推理模型把思考也计进 completion_tokens：撞上 max_tokens 时 finish_reason
                # 是 length，JSON 会被截成半截。调用方靠这个字段决定要不要给更多预算。
                usage["finish_reason"] = choice.get("finish_reason") or ""
                return (choice["message"].get("content") or ""), usage
            except urllib.error.HTTPError as e:
                detail = _error_detail(e)
                # 有的网关/模型不收 temperature（报 400 invalid_request_error）。
                # 去掉它重试一次，并记住——为这一个参数让整张图跑不动不值得。
                if "temperature" in detail and "temperature" in body:
                    body.pop("temperature", None)
                    _NO_TEMPERATURE.add(key)
                    last = detail
                    continue
                last = detail
                time.sleep(0.8 * (attempt + 1))
            except Exception as e:                      # 网关抖动/限流
                last = e
                time.sleep(0.8 * (attempt + 1))
        raise RuntimeError(f"LLM 调用失败: {last}")


def _error_detail(e: urllib.error.HTTPError) -> str:
    """HTTPError → 一句能读懂的话。只报 `HTTP 400: Bad Request` 等于没说：
    网关早就把「哪个参数不对」写在 body 里了。"""
    try:
        raw = e.read().decode("utf-8", "replace")
    except Exception:
        return str(e)
    try:
        msg = (json.loads(raw).get("error") or {}).get("message")
        if msg:
            return f"HTTP {e.code}: {msg}"
    except (json.JSONDecodeError, AttributeError):
        pass
    return f"HTTP {e.code}: {raw.strip()[:300]}"


def parse_json_object(raw: str) -> dict:
    """模型输出 → dict。容忍代码围栏、前后废话；解析不了就返回空 dict。"""
    import re

    text = re.sub(r"^```(?:json)?|```$", "", (raw or "").strip(), flags=re.M).strip()
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return {}
        try:
            data = json.loads(m.group(0))
            return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}


def sha(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:16]
