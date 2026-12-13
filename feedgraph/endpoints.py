"""多个大模型端点：一份列表，节点按 id 选一个。

**为什么不写进 `config.toml`**：那个文件是你手写的（带注释、带你说得清的理由），
而这份是**界面在写**的运行时状态。混在一起的话，在界面上点一下「保存」就把你的
注释全抹了。所以分两处：

    data/endpoints.json   界面管理的端点列表（0600，含密钥）
    config.toml 的 [llm]  没有任何端点时，作为唯一的「默认」端点兜底

节点参数 `endpoint` 留空 = 用默认端点。**换端点必须进 chain**：不同的网关就是不同
的模型，沿用旧译文等于「改了没生效」。

密钥只进不出：`public()` 给浏览器的版本没有 api_key，只有「有没有配」和尾四位。
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import urllib.error
import urllib.request

from .llm import config as file_config
from .paths import data

ID_OK = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class EndpointError(ValueError):
    """端点不存在 / 地址不合法 / id 重复。消息要能直接给用户看。"""


def path() -> pathlib.Path:
    return data("endpoints.json")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:32] or "endpoint"


def _from_config() -> dict | None:
    """`config.toml` 的 `[llm]` / 环境变量 → 一条隐式端点。

    这个文件是你手写的（带注释），所以界面**只读不写**；界面上增删的端点进
    `data/endpoints.json`。两者都在时以 json 那份为准。
    """
    try:
        c = file_config()
    except (SystemExit, Exception):
        return None
    if not c.get("base_url"):
        return None
    return {"id": "default", "label": "默认（config.toml）", "base_url": c["base_url"],
            "api_key": c.get("api_key") or "", "models": [c.get("model") or ""],
            "extra_headers": c.get("extra_headers") or {}, "default": True,
            "readonly": True}


def load() -> list[dict]:
    """全部端点（含密钥）。磁盘上没有时退回到 config.toml 那一条。"""
    p = path()
    if p.exists():
        try:
            rows = json.loads(p.read_text()).get("endpoints") or []
        except json.JSONDecodeError as e:
            raise EndpointError(f"{p.name} 不是合法 JSON：{e}") from e
        if rows:
            return rows
    one = _from_config()
    return [one] if one else []


def save(rows: list[dict]) -> None:
    p = path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"endpoints": rows}, ensure_ascii=False, indent=1))
    os.chmod(tmp, 0o600)                    # 里面有密钥
    tmp.replace(p)


def public() -> list[dict]:
    """给浏览器看的：没有 api_key，只有「配没配」和尾四位。"""
    out = []
    for e in load():
        key = e.get("api_key") or ""
        out.append({"id": e["id"], "label": e.get("label") or e["id"],
                    "base_url": e.get("base_url", ""), "models": e.get("models") or [],
                    "default": bool(e.get("default")), "readonly": bool(e.get("readonly")),
                    "has_key": bool(key), "key_hint": ("…" + key[-4:]) if len(key) > 8 else ""})
    return out


def _normalize(ep: dict, rows: list[dict]) -> dict:
    base = (ep.get("base_url") or "").strip().rstrip("/")
    if not base.lower().startswith(("http://", "https://")):
        raise EndpointError("地址要 http(s):// 开头")
    label = (ep.get("label") or "").strip()
    eid = (ep.get("id") or "").strip().lower() or _slug(label or base)
    if not ID_OK.match(eid):
        raise EndpointError(f"id 只能是小写字母/数字/-/_，收到 {eid!r}")
    models = ep.get("models") or []
    if isinstance(models, str):
        models = [m.strip() for m in models.replace(",", "\n").splitlines() if m.strip()]
    one = {"id": eid, "label": label or eid, "base_url": base,
           "models": models[:40], "extra_headers": ep.get("extra_headers") or {},
           "default": bool(ep.get("default"))}
    old = next((r for r in rows if r["id"] == eid), None)
    # 省略 api_key = 不改（界面上永远不会收到明文密钥，所以只能这样）
    if "api_key" in ep and ep["api_key"] is not None:
        one["api_key"] = str(ep["api_key"])
    elif old is not None:
        one["api_key"] = old.get("api_key", "")
    else:
        one["api_key"] = ""
    return one


def upsert(ep: dict) -> dict:
    rows = [r for r in load() if not r.get("readonly")]  # 只读的（config.toml）不落盘
    one = _normalize(ep, rows)
    rows = [r for r in rows if r["id"] != one["id"]] + [one]
    if one.get("default"):
        for r in rows:
            r["default"] = (r["id"] == one["id"])
    rows.sort(key=lambda r: (not r.get("default"), r["id"]))
    rows[0]["default"] = True               # 永远有一条默认，不留空
    save(rows)
    return one


def set_default(eid: str) -> bool:
    """只能改一份默认；`endpoint` 留空的节点跟着它走。"""
    rows = [r for r in load() if not r.get("readonly")]
    if not any(r["id"] == eid for r in rows):
        return False
    for r in rows:
        r["default"] = (r["id"] == eid)
    rows.sort(key=lambda r: (not r.get("default"), r["id"]))
    save(rows)
    return True


def remove(eid: str) -> bool:
    rows = [r for r in load() if not r.get("readonly")]
    keep = [r for r in rows if r["id"] != eid]
    if len(keep) == len(rows):
        return False
    if keep and not any(r.get("default") for r in keep):
        keep[0]["default"] = True
    save(keep)
    return True


def resolve(eid: str = "", model: str = "") -> dict:
    """节点要的那份 LLM 配置。`eid` 空 = 默认端点。

    找不到就直接报错并列出可用的 id——图里写错一个端点名，静默回落到默认网关
    比崩溃难查一个数量级。
    """
    rows = load()
    if not rows:
        raise EndpointError("还没有配置任何模型端点：去画布的「设置」里加一个，"
                            "或写 config.toml 的 [llm]")
    ep = next((r for r in rows if r["id"] == eid), None) if eid else \
        next((r for r in rows if r.get("default")), rows[0])
    if ep is None:
        raise EndpointError(f"没有端点 {eid!r}（可用: {', '.join(r['id'] for r in rows)}）")
    return {"id": ep["id"], "base_url": ep.get("base_url", ""),
            "api_key": ep.get("api_key") or "", "model": model,
            "extra_headers": ep.get("extra_headers") or {}}


def probe(eid: str = "", timeout: int = 15) -> dict:
    """连一下看通不通，顺手把模型列表捞回来（界面用它填下拉）。"""
    cfg = resolve(eid)
    headers = {"User-Agent": "feedgraph/0.1"}
    if cfg["api_key"]:
        headers["Authorization"] = "Bearer " + cfg["api_key"]
    headers.update(cfg.get("extra_headers") or {})
    req = urllib.request.Request(cfg["base_url"].rstrip("/") + "/models", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read())
    except urllib.error.HTTPError as e:
        detail = e.read()[:200].decode("utf-8", "replace").strip()
        return {"ok": False, "error": f"HTTP {e.code}：{detail}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    rows = payload.get("data") if isinstance(payload, dict) else None
    models = [m.get("id") for m in (rows or []) if isinstance(m, dict) and m.get("id")]
    return {"ok": True, "endpoint": cfg["id"], "models": models[:200],
            "count": len(models), "error": ""}
