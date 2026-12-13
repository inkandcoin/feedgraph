"""站点的对外地址（baseURL）：一处配置，所有对外 URL 都从它拼。

谁在用：`sink.rss` 的 feed 自链接、`reduce.merge` 日报的落地页、
`/feed/<图 id>/<节点 id>.atom` 的自链接、`/feeds` 上给的订阅路径、启动日志与设置页。

优先级：

    FG_BASE_URL                     环境变量（容器里改 compose 就行，不必动文件）
    config.toml 的 [site] base_url  仓库根或 ~/.config/feedgraph/config.toml

**没配就不要编一个域名出来。** 相对路径照旧能出，但 Atom 里要的是绝对 URI，
所以没配时启动日志会喊、sink 也会在运行日志里喊——「以为配了其实没配」和
「以为没配其实配了」是这个项目里最常见的两种故障，两个方向都要说。

只认 `http(s)://` 开头的地址：写成 `feedgraph.example.com`（少了 scheme）时
不猜、不补，返回空并在 `problem()` 里说清楚哪儿写错了。
"""
from __future__ import annotations

import os
import re

from . import conf

ENV = "FG_BASE_URL"
_SCHEME = re.compile(r"^https?://", re.I)

_override: str | None = None


def set_base_url(value: str | None) -> None:
    """显式设置（测试用）；`None` 表示回到 env/config。"""
    global _override
    _override = None if value is None else str(value)


def reset() -> None:
    set_base_url(None)


def _raw() -> tuple[str, str]:
    """(写下来的值, 来源)。来源取 `env` / `override` / `config:<路径>` / ``。"""
    if _override is not None:
        return _override.strip(), "override"
    env = (os.environ.get(ENV) or "").strip()
    if env:
        return env, "env"
    value, path = conf.source("site")
    url = str(value.get("base_url") or "").strip()
    return (url, f"config:{path}") if url else ("", "")


def base_url() -> str:
    """站点对外地址，末尾不带 `/`；`''` 表示没配置（别拿它去拼 `//feed/...`）。"""
    url, _ = _raw()
    return url.rstrip("/") if _SCHEME.match(url) else ""


def source() -> str:
    """当前生效值来自哪儿（给日志和设置页看）。"""
    raw, src = _raw()
    return src if raw and _SCHEME.match(raw) else ""


def icon() -> str:
    """站点图标：config.toml 的 `[site] icon`（绝对 URL）。

    没配就空着——别拿"站点域名/favicon.ico"去猜：那条地址十有八九是 404，
    阅读器显示一个破图标比没有更难看。
    """
    value, _ = conf.source("site")
    icon = str(value.get("icon") or "").strip()
    return icon if _SCHEME.match(icon) else ""


def problem() -> str:
    """配了但不合法时的说明；一切正常返回 `''`。"""
    raw, src = _raw()
    if not raw or _SCHEME.match(raw):
        return ""
    where = {"env": ENV, "override": "调用方传的值"}.get(src, src or "config.toml 的 [site]")
    return f"{where} 里的 {raw!r} 不是 http:// 或 https:// 开头，已忽略"


def url(path: str) -> str:
    """base + path。没配 base 时只给 path（相对），调用方要自己说清代价。"""
    base = base_url()
    p = "/" + str(path).lstrip("/") if path else ""
    return (base + p) if base else p


FEED_PREFIX = "/feed/"


def node_feed_path(graph_id: str, node_id: str, ext: str = ".atom") -> str:
    """一个节点的订阅地址：`/feed/<图 id>/<节点 id>.atom`（`ext=".json"` 是 JSON Feed）。

    用**图 id**：链接只由身份决定，改名字不会失效。
    """
    return f"{FEED_PREFIX}{graph_id}/{node_id}{ext}"


def node_page_path(graph_id: str, node_id: str) -> str:
    """一个节点的**页面**：`/feed/<图 id>/<节点 id>/`。

    订阅地址点开先给人看内容，加 `.atom` 才是 XML（见 `serve._feed`）。
    """
    return f"{FEED_PREFIX}{graph_id}/{node_id}/"


def node_file_path(graph_id: str, node_id: str, rel: str) -> str:
    """同一个节点的其它产物（落地页、可读页面）：`/feed/<图 id>/<节点 id>/<rel>`。"""
    rel = str(rel or "").lstrip("/")
    return f"{FEED_PREFIX}{graph_id}/{node_id}/{rel}" if rel else node_page_path(graph_id, node_id)
