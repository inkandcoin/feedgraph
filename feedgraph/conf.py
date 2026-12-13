"""运行时配置的读法：仓库外的一份 `config.toml`，按段取。

两个正式位置，就近优先：

    <root>/config.toml                    仓库根（gitignored；在项目目录里跑时用）
    ~/.config/feedgraph/config.toml        用户级（正式位置；容器里挂 $HOME/.config/feedgraph）

段之间互不相干：`[llm]` 是模型凭据、`[mt]` 是翻译引擎凭据（DeepL）、
`[site]` 是对外地址。一处写坏不该把另一处也带坏，
所以按段取、按段判「有没有」，缺段就返回 `{}`，不抛异常。
"""
from __future__ import annotations

import pathlib
import tomllib

from .paths import root


def candidates() -> list[pathlib.Path]:
    return [root() / "config.toml",
            pathlib.Path.home() / ".config" / "feedgraph" / "config.toml"]


def source(name: str) -> tuple[dict, pathlib.Path | None]:
    """(段内容, 命中的文件)。没有这个段就是 `({}, None)`。"""
    for p in candidates():
        if not p.exists():
            continue
        try:
            d = tomllib.loads(p.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        sec = d.get(name)
        if isinstance(sec, dict) and sec:
            return sec, p
    return {}, None


def section(name: str) -> dict:
    return source(name)[0]
