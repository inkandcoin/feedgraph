"""定点改 TOML：只动目标那几行，其余原样保留（注释、空行、顺序）。

为什么不用「tomllib 读 → 整体重写」：那会把注释、空行、顺序全部抹掉，
一次参数修改就变成一份看不懂的 diff。这里按行改，改完再用 tomllib 回读验证。
"""
from __future__ import annotations

import json
import pathlib
import re
import tomllib

KEY_RE = re.compile(r"^(\s*)([A-Za-z0-9_.-]+)(\s*=\s*)(.*)$")


class TomlEditError(ValueError):
    pass


def format_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "[" + ", ".join(format_value(x) for x in v) + "]"
    raise TomlEditError(f"不支持的参数类型 {type(v).__name__}")


def _split_comment(rest: str) -> tuple[str, str]:
    """把 `700   # 注释` 拆成 ('700   ', ' # 注释')。粗略但够用：只认引号外的 #。"""
    in_str = False
    quote = ""
    for i, ch in enumerate(rest):
        if in_str:
            if ch == quote:
                in_str = False
        elif ch in "\"'":
            in_str, quote = True, ch
        elif ch == "#":
            start = i
            while start > 0 and rest[start - 1] in " \t":
                start -= 1
            return rest[:start], rest[start:]
    return rest, ""


def _node_spans(lines: list[str]) -> list[tuple[int, int, str]]:
    starts = [i for i, line in enumerate(lines) if line.strip() == "[[node]]"]
    out = []
    for k, s in enumerate(starts):
        e = starts[k + 1] if k + 1 < len(starts) else len(lines)
        nid = ""
        for j in range(s, e):
            m = KEY_RE.match(lines[j])
            if m and m.group(2) == "id":
                nid = json.loads(_split_comment(m.group(4))[0].strip() or '""')
                break
        out.append((s, e, nid))
    return out


def set_graph_meta(path: pathlib.Path | str, updates: dict) -> None:
    """改 `[graph]` 段里的键（例如 `every = "15m"`）。值为 None 表示删掉这一行。

    和 `set_params` 一样按行改：`[graph]` 里通常有你自己写的 description 和注释。
    """
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()

    hdr = next((i for i, ln in enumerate(lines) if ln.strip() == "[graph]"), None)
    if hdr is None:
        lines[0:0] = ["[graph]", ""]
        hdr, lines_shift = 0, 2
        del lines_shift
    end = next((i for i in range(hdr + 1, len(lines))
                if lines[i].lstrip().startswith("[")), len(lines))

    for key, value in updates.items():
        hit = None
        for j in range(hdr + 1, end):
            m = KEY_RE.match(lines[j])
            if m and m.group(2) == key:
                hit = (j, m)
                break
        if value is None:
            if hit:
                del lines[hit[0]]
                end -= 1
            continue
        new_val = format_value(value)
        if hit:
            j, m = hit
            _, comment = _split_comment(m.group(4))
            lines[j] = f"{m.group(1)}{m.group(2)}{m.group(3)}{new_val}{comment}"
        else:
            # 紧跟在 [graph] 里最后一个键后面，别落到下面那堆「# ---- 源 ----」注释底下
            at = max([hdr] + [j + 1 for j in range(hdr + 1, end) if KEY_RE.match(lines[j])])
            lines.insert(at, f"{key} = {new_val}")
            end += 1

    text = "\n".join(lines) + "\n"
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")


def set_params(path: pathlib.Path | str, node_id: str, updates: dict) -> None:
    path = pathlib.Path(path)
    original = path.read_text(encoding="utf-8")
    lines = original.splitlines()

    span = next(((s, e) for s, e, nid in _node_spans(lines) if nid == node_id), None)
    if span is None:
        raise TomlEditError(f"图里没有节点 {node_id}")
    s, e = span

    p_hdr = next((j for j in range(s, e) if lines[j].strip() == "[node.params]"), None)
    if p_hdr is None:
        # 没有参数段就补一个，放在该节点块末尾
        lines[e:e] = ["", "[node.params]"]
        p_hdr, e = e + 1, e + 2

    p_end = next((j for j in range(p_hdr + 1, e) if lines[j].lstrip().startswith("[")), e)

    for key, value in updates.items():
        new_val = format_value(value)
        hit = None
        for j in range(p_hdr + 1, p_end):
            m = KEY_RE.match(lines[j])
            if m and m.group(2) == key:
                hit = (j, m)
                break
        if hit:
            j, m = hit
            _, comment = _split_comment(m.group(4))
            lines[j] = f"{m.group(1)}{m.group(2)}{m.group(3)}{new_val}{comment}"
        else:
            pad = " " * 0
            lines.insert(p_end, f"{pad}{key} = {new_val}")
            p_end += 1
            e += 1

    text = "\n".join(lines) + "\n"
    tomllib.loads(text)              # 语法不通过就别落盘
    path.write_text(text, encoding="utf-8")


def _find_node(lines: list[str], node_id: str) -> tuple[int, int]:
    for s, e, nid in _node_spans(lines):
        if nid == node_id:
            return s, e
    raise TomlEditError(f"图里没有节点 {node_id}")


def _block_end(lines: list[str], start: int, end: int) -> int:
    """节点块的真实结束位置：去掉尾部的空行，删块时不留双空行。"""
    while end > start and not lines[end - 1].strip():
        end -= 1
    return end


def set_node_name(path: pathlib.Path | str, node_id: str, name: str) -> None:
    """改节点的**名字**（不是 id）。

    name 是 `[[node]]` 里的普通键（在 `[node.params]` 之前），值为空就删掉这一行——
    「没有名字」比「名字是空串」清楚。
    """
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    s, e = _find_node(lines, node_id)
    head = next((j for j in range(s + 1, e) if lines[j].lstrip().startswith("[")), e)
    hit = next((j for j in range(s, head)
                if (m := KEY_RE.match(lines[j])) and m.group(2) == "name"), None)
    name = (name or "").strip()

    if hit is not None:
        if name:
            m = KEY_RE.match(lines[hit])
            _, comment = _split_comment(m.group(4))
            lines[hit] = f"{m.group(1)}name = {format_value(name)}{comment}"
        else:
            del lines[hit]
            head -= 1
    elif name:
        at = next((j for j in range(s, head)
                   if (m := KEY_RE.match(lines[j])) and m.group(2) == "type"), s)
        lines.insert(at + 1, f"name = {format_value(name)}")

    text = "\n".join(lines) + "\n"
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")


def add_node(path: pathlib.Path | str, node_id: str, node_type: str,
             inputs: list[str], params: dict, comment: str = "", name: str = "") -> None:
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    if any(nid == node_id for _, _, nid in _node_spans(lines)):
        raise TomlEditError(f"节点 id 重复: {node_id}")

    block = ["[[node]]", f"id = {format_value(node_id)}", f"type = {format_value(node_type)}"]
    if name.strip():
        block.append(f"name = {format_value(name.strip())}")
    if inputs:
        block.append(f"inputs = {format_value(inputs)}")
    block += ["", "[node.params]"]
    block += [f"{k} = {format_value(v)}" for k, v in params.items()]

    body = ([""] + block) if lines else block
    text = "\n".join(lines + body) + "\n"
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")


def set_inputs(path: pathlib.Path | str, node_id: str, inputs: list[str]) -> None:
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    s, e = _find_node(lines, node_id)

    hit = next((j for j in range(s, e)
                if (m := KEY_RE.match(lines[j])) and m.group(2) == "inputs"), None)
    if hit is not None:
        m = KEY_RE.match(lines[hit])
        _, comment = _split_comment(m.group(4))
        lines[hit] = f"{m.group(1)}inputs = {format_value(inputs)}{comment}" if inputs \
            else f"{m.group(1)}inputs = []{comment}"
    else:
        at = next((j for j in range(s, e)
                   if (m := KEY_RE.match(lines[j])) and m.group(2) == "type"), s)
        lines.insert(at + 1, f"inputs = {format_value(inputs)}")

    text = "\n".join(lines) + "\n"
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")


def _node_span(lines: list[str], node_id: str) -> tuple[int, int]:
    """节点块连同它自己的注释：紧贴在上面的注释行一起算，下面「空行 + 注释」
    组成的下一节标题不算。抽取片段和删节点都用这一份，两边不会切得不一样。"""
    s, e = _find_node(lines, node_id)
    end = e
    while end > s and not lines[end - 1].strip():
        end -= 1
    k = end
    while k > s and lines[k - 1].lstrip().startswith("#"):
        k -= 1
    if k < end and k > s and not lines[k - 1].strip():
        end = k                      # 尾部那段注释是「下一节」，跟着下一个节点走
        while end > s and not lines[end - 1].strip():
            end -= 1
    while s > 0 and lines[s - 1].lstrip().startswith("#"):
        s -= 1                       # 紧贴上方的注释归这个节点
    while s > 0 and not lines[s - 1].strip() and s > 1 and lines[s - 2].lstrip().startswith("#"):
        s -= 1
    return s, end


def node_blocks(path: pathlib.Path | str, node_id: str) -> str:
    """这个节点在文件里的**原始文本块**（含注释、含 [[node]] 头）。

    抽取片段时用它而不是「tomllib 读出来再写回去」：那样会把参数上的注释全抹掉，
    而注释正是「为什么是 8 个 worker」这类信息唯一存在的地方。
    """
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    s, e = _node_span(lines, node_id)
    return "\n".join(lines[s:e])


def append_blocks(path: pathlib.Path | str, blocks: list[str]) -> None:
    """把几段节点原文追加到文件末尾。片段展开回图里用它，注释照样跟着走。"""
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    for b in blocks:
        lines.append("")
        lines.extend(b.splitlines())
    text = "\n".join(lines) + "\n"
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")


def cut_nodes(path: pathlib.Path | str, node_ids: list[str]) -> None:
    """把节点块从文件里挖掉，但**不动别人的 inputs**。

    和 `delete_node` 的区别就在这儿：抽取片段时，`dig.inputs = ["zh"]` 必须原样留着——
    zh 只是搬进了片段，合并之后它还在，接线不该断。
    """
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    for nid in node_ids:
        s, e = _node_span(lines, nid)
        while s > 0 and not lines[s - 1].strip():
            s -= 1                       # 再把前面的空行吞掉，别留双空行
        del lines[s:e]
    text = "\n".join(lines) + "\n"
    tomllib.loads(text)                    # 切坏了就别落盘
    path.write_text(text, encoding="utf-8")


def delete_node(path: pathlib.Path | str, node_id: str) -> list[str]:
    """删节点 + 把它从别人的 inputs 里摘掉。返回被摘掉引用的节点 id。"""
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    s, e = _find_node(lines, node_id)
    dependents = [nid for st, en, nid in _node_spans(lines)
                  if any(line.strip().startswith("inputs")
                         and f'"{node_id}"' in line for line in lines[st:en])]

    end = _block_end(lines, s, e)
    start = s
    while start > 0 and not lines[start - 1].strip():
        start -= 1
    del lines[start:end]

    for dep in dependents:
        ds, de = _find_node(lines, dep)
        for j in range(ds, de):
            m = KEY_RE.match(lines[j])
            if m and m.group(2) == "inputs":
                _, comment = _split_comment(m.group(4))
                current = json.loads(_split_comment(m.group(4))[0].strip() or "[]")
                rest = [x for x in current if x != node_id]
                lines[j] = f"{m.group(1)}inputs = {format_value(rest)}{comment}"
                break

    text = "\n".join(lines) + "\n"
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")
    return dependents


def add_edge(path: pathlib.Path | str, src: str, dst: str) -> list[str]:
    lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    _find_node(lines, src)
    s, e = _find_node(lines, dst)
    current: list[str] = []
    for j in range(s, e):
        m = KEY_RE.match(lines[j])
        if m and m.group(2) == "inputs":
            current = json.loads(_split_comment(m.group(4))[0].strip() or "[]")
            break
    if src in current:
        return current
    set_inputs(path, dst, current + [src])
    return current + [src]


def remove_edge(path: pathlib.Path | str, src: str, dst: str) -> list[str]:
    lines = pathlib.Path(path).read_text(encoding="utf-8").splitlines()
    s, e = _find_node(lines, dst)
    for j in range(s, e):
        m = KEY_RE.match(lines[j])
        if m and m.group(2) == "inputs":
            current = json.loads(_split_comment(m.group(4))[0].strip() or "[]")
            rest = [x for x in current if x != src]
            set_inputs(path, dst, rest)
            return rest
    return []


def _params_span(lines: list[str], node_id: str) -> tuple[int, int]:
    """`[node.params]` 那一段的行区间。参数级改名必须限定在这里——
    节点级的 `id = "cp"` 也在同一个块里，按 key 全局搜会把它改掉。"""
    s, e = _find_node(lines, node_id)
    hdr = next((j for j in range(s, e) if lines[j].strip() == "[node.params]"), None)
    if hdr is None:
        return s + 1, e
    end = next((j for j in range(hdr + 1, e) if lines[j].lstrip().startswith("[")), e)
    return hdr + 1, end


def rename_param(path: pathlib.Path | str, node_id: str, old: str, new: str) -> bool:
    """把一行 `old =` 改名成 `new =`（值、注释、缩进都不动），只动参数区。"""
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    s, e = _params_span(lines, node_id)
    for j in range(s, e):
        m = KEY_RE.match(lines[j])
        if m and m.group(2) == old:
            lines[j] = f"{m.group(1)}{new}{m.group(3)}{m.group(4)}"
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return True
    return False


def remove_param(path: pathlib.Path | str, node_id: str, key: str) -> bool:
    path = pathlib.Path(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    s, e = _params_span(lines, node_id)
    for j in range(s, e):
        m = KEY_RE.match(lines[j])
        if m and m.group(2) == key:
            del lines[j]
            text = "\n".join(lines) + "\n"
            tomllib.loads(text)
            path.write_text(text, encoding="utf-8")
            return True
    return False


def _ref_param_keys() -> set[str]:
    """哪些参数存的是节点 id（`body_from` 这种）。

    问注册表，不在这里写死。以前这份名单是硬编码的 `("variant", "body_from")`，
    结果 `variant` 随 `sink.atom` 一起没了它还留着，而以后新加的 `REF_PARAMS`
    又不会自动出现在这里——改名就会漏掉引用。
    """
    from . import nodes as _nodes  # noqa: F401  import 即注册
    from .node import REGISTRY

    keys: set[str] = set()
    for cls in REGISTRY.values():
        keys.update(getattr(cls, "REF_PARAMS", ()))
    return keys


def rename_node(path: pathlib.Path | str, old: str, new: str) -> list[str]:
    """改节点 id，并把 `inputs` **和参数里的引用**一起改掉。返回受影响的下游节点。

    **画布不给用**（id 是身份，改名请用 `name`），这里只留给手改 TOML 的人。
    参数里那些值恰好等于节点 id 的（`body_from` 这类 `REF_PARAMS`）也要改——
    只改 `inputs` 的话，改完 id 会在运行时变成「参数指定的节点不存在」，比不改更难查。
    """
    path = pathlib.Path(path)
    ref_keys = _ref_param_keys()
    lines = path.read_text(encoding="utf-8").splitlines()
    if any(nid == new for _s, _e, nid in _node_spans(lines)):
        raise TomlEditError(f"节点 id 已存在: {new}")

    s, e = _find_node(lines, old)
    for j in range(s, e):
        m = KEY_RE.match(lines[j])
        if m and m.group(2) == "id":                 # 块里第一个 id 就是节点 id
            lines[j] = f"{m.group(1)}id{m.group(3)}{format_value(new)}"
            break

    touched = []
    for st, en, nid in _node_spans(lines):
        if nid == old:
            continue
        for j in range(st, en):
            m = KEY_RE.match(lines[j])
            if not m:
                continue
            key, raw = m.group(2), _split_comment(m.group(4))
            if key == "inputs":
                current = json.loads(raw[0].strip() or "[]")
                if old in current:
                    rest = [new if x == old else x for x in current]
                    lines[j] = f"{m.group(1)}inputs = {format_value(rest)}{raw[1]}"
                    touched.append(nid)
            elif key in ref_keys and raw[0].strip() == f'"{old}"':
                lines[j] = f"{m.group(1)}{key}{m.group(3)}{format_value(new)}{raw[1]}"
                if nid not in touched:
                    touched.append(nid)

    text = "\n".join(lines) + "\n"
    tomllib.loads(text)
    path.write_text(text, encoding="utf-8")
    return touched


def params_of(path: pathlib.Path | str, node_id: str) -> dict:
    d = tomllib.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    for n in d.get("node", []):
        if n.get("id") == node_id:
            return n.get("params", {})
    raise TomlEditError(f"图里没有节点 {node_id}")
