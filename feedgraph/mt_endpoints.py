"""翻译引擎端点（如 DeepL / DeepLX）：一份全局列表，翻译节点按 id 选一个。

和 `endpoints.py` 同理：
    data/mt_endpoints.json   界面管理的翻译端点列表（0600，含密钥）
    config.toml 的 [mt]      没有任何端点时，作为隐式的「默认（config.toml）」端点兜底

密钥只进不出：`public()` 给浏览器的版本没有 api_key，只有「有没有配」和尾四位。
"""
from __future__ import annotations

import json
import os
import pathlib
import re

from . import conf
from .paths import data

ID_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
ENGINES = ("deepl",)


class MTEndpointError(ValueError):
    """翻译端点不存在 / 地址不合法 / id 重复。"""


def path() -> pathlib.Path:
    return data("mt_endpoints.json")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:32] or "mt"


def _from_config() -> dict | None:
    """`config.toml` 的 `[mt]` / 环境变量 `FG_DEEPL_KEY` → 隐式只读端点。"""
    key = (os.environ.get("FG_DEEPL_KEY")
           or str(conf.section("mt").get("deepl_key") or "")).strip()
    url = str(conf.section("mt").get("deepl_url") or "").strip().rstrip("/")
    if not key and not url:
        return None
    return {
        "id": "default",
        "label": "默认（config.toml）",
        "engine": "deepl",
        "base_url": url,
        "api_key": key,
        "default": True,
        "readonly": True,
    }


def load() -> list[dict]:
    """全部翻译端点（含密钥）。磁盘上没有时退回到 config.toml 那一条。"""
    p = path()
    if p.exists():
        try:
            rows = json.loads(p.read_text()).get("endpoints") or []
        except json.JSONDecodeError as e:
            raise MTEndpointError(f"{p.name} 不是合法 JSON：{e}") from e
        if rows:
            return rows
    one = _from_config()
    return [one] if one else []


def save(rows: list[dict]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"endpoints": rows}, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def public() -> list[dict]:
    """给浏览器看的：没有 api_key，只有「配没配」和尾四位。"""
    out = []
    for e in load():
        key = e.get("api_key") or ""
        out.append({
            "id": e["id"],
            "label": e.get("label") or e["id"],
            "engine": e.get("engine") or "deepl",
            "base_url": e.get("base_url", ""),
            "default": bool(e.get("default")),
            "readonly": bool(e.get("readonly")),
            "has_key": bool(key),
            "key_hint": ("…" + key[-4:]) if len(key) > 8 else "",
        })
    return out


def _normalize(ep: dict, rows: list[dict]) -> dict:
    engine = (ep.get("engine") or "deepl").strip().lower()
    if engine not in ENGINES:
        raise MTEndpointError(f"不支持的翻译端点类型：{engine}")
    base = (ep.get("base_url") or "").strip().rstrip("/")
    if base and not base.lower().startswith(("http://", "https://")):
        raise MTEndpointError("地址要 http(s):// 开头（或留空用官方免费版）")
    label = (ep.get("label") or "").strip()
    eid = (ep.get("id") or "").strip().lower() or _slug(label or base or engine)
    if not ID_OK.match(eid):
        raise MTEndpointError(f"id 只能是小写字母/数字/-/_，收到 {eid!r}")
    one = {
        "id": eid,
        "label": label or eid,
        "engine": engine,
        "base_url": base,
        "default": bool(ep.get("default")),
    }
    old = next((r for r in rows if r["id"] == eid), None)
    if "api_key" in ep and ep["api_key"] is not None:
        one["api_key"] = str(ep["api_key"]).strip()
    elif old is not None:
        one["api_key"] = old.get("api_key", "")
    else:
        one["api_key"] = ""
    return one


def upsert(ep: dict) -> list[dict]:
    rows = [r for r in load() if not r.get("readonly")]
    one = _normalize(ep, rows)
    idx = next((i for i, r in enumerate(rows) if r["id"] == one["id"]), None)
    if idx is None:
        if not rows:
            one["default"] = True
        rows.append(one)
    else:
        if "default" not in ep:
            one["default"] = rows[idx].get("default", False)
        rows[idx] = one
    if one["default"]:
        for r in rows:
            r["default"] = (r["id"] == one["id"])
    save(rows)
    return rows


def set_default(eid: str) -> list[dict]:
    rows = [r for r in load() if not r.get("readonly")]
    if not any(r["id"] == eid for r in rows):
        raise MTEndpointError(f"没有这个翻译端点：{eid}")
    for r in rows:
        r["default"] = (r["id"] == eid)
    save(rows)
    return rows


def remove(eid: str) -> list[dict]:
    rows = [r for r in load() if not r.get("readonly")]
    kept = [r for r in rows if r["id"] != eid]
    if len(kept) == len(rows):
        raise MTEndpointError(f"没有这个翻译端点：{eid}")
    if kept and not any(r.get("default") for r in kept):
        kept[0]["default"] = True
    save(kept)
    return kept


def resolve(eid: str = "", engine: str = "deepl") -> dict | None:
    """按 id 解析翻译端点；空 id 返回该引擎的默认端点（可能为 None）。"""
    rows = [r for r in load() if (r.get("engine") or "deepl") == engine]
    if not rows:
        return None
    if eid:
        for r in rows:
            if r["id"] == eid:
                return r
        raise MTEndpointError(f"找不到翻译端点：{eid}")
    for r in rows:
        if r.get("default"):
            return r
    return rows[0]
