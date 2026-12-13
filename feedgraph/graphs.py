"""图册：一个站点可以挂多张，一张图一个文件（`graphs/<id>.toml`）。

图默认可编辑、可单次运行调试。

两个名字，职责分明：

    id    系统生成、不可变   文件名的全部、URL 的全部、layout / preview / 缓存 / 订阅的键
    name  人改、随便改        只显示在画布、图册、订阅页里；不参与任何 URL 或逻辑判定

**id 写在文件里，也用在文件名里**（`graphs/<id>.toml`）。手写的文件没写 id 就用文件名顶上。
改名只动 `[graph] name` 一行——URL、缓存、订阅地址、运行记录全部不受影响。

`out/` 只有 `publish` 会写，按 `<图 id>/<节点 id>/` 分开，复制图不会互相覆盖。
"""
from __future__ import annotations

import pathlib
import re
import shutil
import tomllib

from . import ids as _ids
from .paths import data, root

ID_OK = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
SEED = """[graph]
id = "{gid}"
name = "{name}"
description = "新建的图"

# 图 = 加工线。源从画布上「+ 节点 → source.rss」加（可以一次粘多条 URL）。
#
# 没有「出口」节点：每个跑过的节点都有 /feed/<图 id>/<节点 id>.atom，
# 订阅点 = 你关心的那个节点。要把产物导出成静态文件用 `feedgraph publish --node <id>`。
"""


class GraphError(ValueError):
    """id 不合法 / 图不存在 / 重名。消息要能直接给用户看。"""


def root_of(graph_path: pathlib.Path | str) -> pathlib.Path:
    """图文件 → 项目根。

    `data/`、`web/`、`out/` 都在根上，而多图之后图文件住在 `<root>/graphs/` 里。
    直接取 parent 会把根推到 `graphs/`，于是日志目录凭空换了一个——所有源都变 0 条。
    """
    p = pathlib.Path(graph_path).expanduser().resolve()
    return p.parent.parent if p.parent.name == "graphs" else p.parent


def graphs_dir() -> pathlib.Path:
    return root() / "graphs"


def _meta(path: pathlib.Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8")).get("graph") or {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def new_id() -> str:
    """图 id：系统生成、不可改。与节点/源共用一个算法，见 ids.py。"""
    return _ids.new_graph_id()


def _gid_of(path: pathlib.Path) -> str:
    """图的身份：优先文件里的 `[graph] id`，没写就用文件名（一个文件总得有个身份）。"""
    return str(_meta(path).get("id") or "").strip() or path.stem


def gid_of(path: pathlib.Path | str) -> str:
    """某个图文件的身份。`--graph /path/x.toml` 与 `Graph.load` 用它。"""
    return _gid_of(pathlib.Path(path).expanduser().resolve())


def _files() -> list[pathlib.Path]:
    d = graphs_dir()
    return sorted(d.glob("*.toml")) if d.is_dir() else []


def _scan() -> list[dict]:
    """所有图：id / name / path。一次读全部文件——图通常不超过十几张。"""
    rows, seen = [], {}
    for path in _files():
        meta = _meta(path)
        gid = _gid_of(path)
        if gid in seen:
            raise GraphError(f"id 撞车：{gid} 同时出现在 {seen[gid].name} 和 {path.name}")
        seen[gid] = path
        rows.append({
            "id": gid,
            "name": str(meta.get("name") or "").strip() or gid,
            "path": path,
        })
    return rows


def ids() -> list[str]:
    return [r["id"] for r in _scan()]


def resolve(key: str) -> dict:
    """`/graph/<id>/` 或命令行里给的东西 → 一张图。只按 id，name 不参与查找。"""
    key = (key or "").strip()
    if not key:
        raise GraphError("没有指定图")
    for row in _scan():
        if row["id"] == key:
            return row
    raise GraphError(f"没有这张图：{key}（现有: {', '.join(r['id'] for r in _scan()) or '无'}）")


def path_of(key: str) -> pathlib.Path:
    return resolve(key)["path"]


def default_id() -> str:
    """没指定是哪张图时用谁：只有一张就用它，一张都没有或多张就报错。

    故意不搞「默认第一张」——多图之后「默认」是个猜谜，猜错了你会在别人的图上跑一趟。
    """
    rows = _scan()
    if not rows:
        raise GraphError(f"{graphs_dir()} 里还没有图：`feedgraph graph new 每日摘要`")
    if len(rows) == 1:
        return rows[0]["id"]
    raise GraphError("图不止一张，用 `--graph` 指定（现有: "
                     + ", ".join(r["id"] for r in rows) + "）")


def listing() -> list[dict]:
    """图册里有哪些图：`graphs/*.toml` 一个个读（图通常不超过十几张）。"""
    out = []
    for row in _scan():
        path = row["path"]
        try:
            nodes = len(tomllib.loads(path.read_text(encoding="utf-8")).get("node") or [])
        except (OSError, tomllib.TOMLDecodeError):
            nodes = 0
        out.append({"id": row["id"], "title": row["name"],
                    "path": str(path), "nodes": nodes,
                    "bytes": path.stat().st_size if path.exists() else 0})
    return out


def create(name: str, gid: str = "") -> pathlib.Path:
    """建一张图。默认可编辑、可单次运行调试。"""
    name = (name or "").strip()
    if not name:
        raise GraphError("图要有名字（name）；id 会自动生成")
    rows = _scan()
    gid = (gid or "").strip() or new_id()
    if gid in {r["id"] for r in rows}:
        raise GraphError(f"id {gid} 已经存在")
    d = graphs_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{gid}.toml"
    path.write_text(SEED.format(gid=gid, name=name, out_id=_ids.new_node_id()),
                    encoding="utf-8")
    return path


def duplicate(src: str, name: str = "", gid: str = "") -> pathlib.Path:
    """复制一张图。**输出目录不跟着改**——两张图写同一个 out/ 会互相覆盖，要自己改。"""
    row = resolve(src)
    rows = _scan()
    gid = (gid or "").strip() or new_id()
    if gid in {r["id"] for r in rows}:
        raise GraphError(f"id {gid} 已经存在")
    name = (name or "").strip() or f"{row['name']} 副本"

    d = graphs_dir()
    d.mkdir(parents=True, exist_ok=True)
    new_path = d / f"{gid}.toml"
    shutil.copy(row["path"], new_path)

    from . import tomledit
    tomledit.set_graph_meta(new_path, {"id": gid, "name": name})
    src_layout = layout_path(row["id"])
    if src_layout.exists():
        layout_path(gid).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src_layout, layout_path(gid))     # 位置也一起复制，省得重摆
    return new_path


def delete(key: str) -> bool:
    """删一张图：它的文件、布局、运行快照。

    **日志和派生缓存不动**——那是站点级的，别的图还在用同一批源；删了等于让它们重抓、
    重翻一遍（要钱）。
    """
    row = resolve(key)
    row["path"].unlink()
    lay = layout_path(row["id"])
    if lay.exists():
        lay.unlink()
    shots = data("preview") / _safe(row["id"])
    if shots.is_dir():
        shutil.rmtree(shots)
    return True


def set_meta(key: str, **fields) -> dict:
    """只改 name。id 是身份，不给改；name 不参与任何 URL 或逻辑判定。"""
    row = resolve(key)
    name = (fields.get("name") or "").strip() if "name" in fields else None
    if name is not None:
        if not name:
            raise GraphError("名字不能为空")
        from . import tomledit
        tomledit.set_graph_meta(row["path"], {"name": name})
    return resolve(row["id"])




# ---------------------------------------------------------------- 布局
def layout_path(gid: str) -> pathlib.Path:
    """按 **id** 存：改名不影响布局。"""
    return data("layout") / f"{_safe(gid)}.json"


def _safe(gid: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]", "_", gid or "_")


def load_layout(gid: str) -> dict:
    """布局是视图状态，按图的 id 存在 `data/layout/<id>.json`。"""
    p = layout_path(gid)
    if not p.exists():
        return {}
    try:
        import json
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_layout(gid: str, pos: dict) -> pathlib.Path:
    import json
    p = layout_path(gid)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(pos, ensure_ascii=False, indent=1), encoding="utf-8")
    return p
