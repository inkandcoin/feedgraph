"""项目根目录的解析：一份数据目录、一个入口，别在四个模块里各写一遍 parents[1]。

优先级：显式 set_root（CLI 从 --graph 推出）→ FG_ROOT → 从 cwd 向上找 `graphs/`
→ 包自身所在目录（`uv run feedgraph` 在项目里跑时就落到这里）。
"""
from __future__ import annotations

import os
import pathlib

_root: pathlib.Path | None = None


def set_root(p: str | pathlib.Path) -> pathlib.Path:
    global _root
    _root = pathlib.Path(p).expanduser().resolve()
    return _root


def root() -> pathlib.Path:
    global _root
    if _root is not None:
        return _root
    env = os.environ.get("FG_ROOT")
    if env:
        _root = pathlib.Path(env).expanduser().resolve()
        return _root
    cur = pathlib.Path.cwd().resolve()
    for d in (cur, *cur.parents):
        if (d / "graphs").is_dir():
            _root = d
            return _root
    _root = pathlib.Path(__file__).resolve().parents[1]
    return _root


def data(*parts: str) -> pathlib.Path:
    return root().joinpath("data", *parts)


def out(*parts: str) -> pathlib.Path:
    return root().joinpath("out", *parts)


def node_out(graph_id: str, node_id: str) -> pathlib.Path:
    """一个出口节点往哪儿写：`out/<图 id>/<节点 id>/`。

    地址、文件、目录三者由这一个函数对齐——以前是用户在 `dir` 参数里自己写，
    于是「改目录把订阅地址改坏」这种副作用不会发生：地址只由身份决定。
    """
    return out(graph_id, node_id)


def web(*parts: str) -> pathlib.Path:
    return root().joinpath("web", *parts)
