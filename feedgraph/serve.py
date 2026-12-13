"""看图/跑图服务：stdlib http.server，零依赖。

    python3.13 -m feedgraph serve --port 8789

默认只绑 127.0.0.1；`--host 0.0.0.0` 是为了放在反代后面。画布获取的是 JSON 快照，
布局位置存在 `data/layout/<图 id>.json`——**布局是视图状态，不是图的一部分**，绝不回写图的 TOML。

鉴权（单用户）见 `auth.py`：

    /login  /logout     会话 cookie（浏览器）
    /api/*              cookie 或 Bearer 令牌（画布、推送都走这里）
    /feed/*             `?token=` 或 Bearer 或 cookie（RSS 阅读器只认 query）

**没建用户时一律放行**，并把这个状态显著地说出来（画布底部 + 启动日志）——
不这么做的话，升级后要么把自己锁在外面，要么以为自己受保护了。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html as _html
import json
import pathlib
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import blog as blog_pages
from . import endpoints as eps
from . import feeds as feed_list
from . import graphs as graphbook
from . import labels, schedule, site, tomledit
from . import mt_endpoints as mt_eps
from . import progress as prog
from .auth import Auth, AuthError, Throttle
from .derive import Derive
from .fetch import fetch as fetch_feed
from .fetch import read_state
from .graph import Graph, _write_preview
from .ids import new_node_id
from .node import REGISTRY, Batch, Ctx, Map, Reduce, Sink, Source, coerce_params
from .nodes.source_rss import rss_source_id
from .paths import data, node_out, root, set_root, web
from .tomledit import TomlEditError, set_params


def graph_json(path: pathlib.Path) -> dict:
    g = Graph.load(path)
    ep_list = eps.public()
    dr = Derive(data("derive.sqlite"))
    last = dr.conn.execute(
        "SELECT node, metrics FROM runs ORDER BY rowid DESC LIMIT 60").fetchall()
    metrics: dict[str, dict] = {}
    for node, m in last:
        metrics.setdefault(node, json.loads(m))
    totals = dr.totals(g.id)

    # 深度：从源出发的最长路径，画布按列排
    depth: dict[str, int] = {}
    for nid in g.topo():
        ups = g.nodes[nid].inputs
        depth[nid] = 0 if not ups else max(depth[u] for u in ups) + 1

    nodes = []
    for nid in g.topo():
        n = g.nodes[nid]
        cls = REGISTRY[n.type]
        try:
            params = coerce_params(n.type, n.params, cls.SCHEMA)
        except Exception:
            params = n.params
        resolved = _resolved_meta(n.type, params)
        schema = cls.SCHEMA
        if "endpoint" in (schema.get("properties") or {}):
            # 只给浏览器用的下拉：服务端校验不看 enum（端点可以在运行时增删）
            schema = {**schema, "properties": {
                **schema["properties"],
                "endpoint": {**schema["properties"]["endpoint"],
                             "enum": [e["id"] for e in ep_list]}}}
        for key in getattr(cls, "REF_PARAMS", ()):
            props = schema.get("properties") or {}
            if key not in props:
                continue
            cand = ref_candidates(g, nid, key)          # [(id, 显示名)]
            ids, names = [x for x, _ in cand], dict(cand)
            cur = params.get(key) or ""
            if cur and cur not in ids:
                ids.append(cur)                        # 已经指歪了：留着它，看得见才改得掉
            schema = {**schema, "properties": {
                **props, key: {**props[key], "enum": ids, "enum_labels": names,
                               # 留空时界面上默认选谁：链上最近的那个上游。
                               # 只是**显示**的默认值——参数存空就等于「跟着连线走」。
                               "auto": cand[-1][0] if cand else ""}}}
        nodes.append({
            "id": nid, "type": n.type, "inputs": n.inputs, "params": params,
            "name": n.name,
            "schema": schema, "depth": depth[nid],
            "display_only": list(getattr(cls, "DISPLAY_ONLY", ())),
            "resolved": resolved,
            "display": labels.of(nid, n.type, n.name, resolved.get("label", "")),
            "metrics": metrics.get(nid),
            "totals": totals.get(nid),
        })
    try:
        a = Auth.load(data("auth.json"))
        auth = {"enabled": a.enabled, "user": a.user, "tokens": len(a.tokens())}
    except AuthError:
        auth = {"enabled": False, "user": "", "tokens": 0, "broken": True}
    return {"id": g.id, "key": g.id,
            "name": g.name, "every": (g.meta or {}).get("every") or "",
            "state": (g.meta or {}).get("state") or "run",
            "nodes": nodes, "auth": auth,
            "endpoints": [{"id": e["id"], "label": e["label"],
                           "models": e["models"], "default": e["default"]}
                          for e in ep_list],
            "mt_endpoints": [{"id": e["id"], "label": e["label"],
                              "engine": e["engine"], "default": e["default"]}
                             for e in mt_eps.public()],
            "graphs": [{"id": x["id"], "key": x["id"], "title": x["title"]}
                       for x in _safe_listing()],
            "layout": graphbook.load_layout(g.id),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def _dir_size(p: pathlib.Path) -> int:
    if not p.exists():
        return 0
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


def _ago(iso: str) -> str:
    """「11 小时前」这类粗粒度时间。`_feeds_page` 和节点页面都用它。"""
    if not iso:
        return ""
    try:
        t = dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso[:16]
    mins = int((dt.datetime.now(dt.UTC) - t).total_seconds() // 60)
    if mins < 1:
        return "刚刚"
    if mins < 60:
        return f"{mins} 分钟前"
    if mins < 60 * 24:
        return f"{mins // 60} 小时前"
    return t.astimezone().strftime("%Y-%m-%d %H:%M")


def _run_line(sc: dict) -> str:
    """卡片第二行：上一次跑成什么样。

    三段**同一套分隔**：`时间 · 成功/失败 · 详情`。成功与失败只在第三段不同——
    以前一个是 `·` 一个是 `：`，两行并排看着像两种东西。
    时间用跟「下次」一样精确的写法（`12-04 12:04`），不是「16 小时前」：
    两个时间挨着读，一个相对一个绝对，很难对得上。
    """
    last = str(sc.get("last") or "")
    if not last:
        return '<span class="dim-text" data-i18n="graphs.never_run">还没跑过</span>'
    when = _html.escape(str(sc.get("last_text") or _ago(last)))
    last_span = (f'<span data-i18n="graphs.last_run" '
                 f'data-i18n-vars=\'{{"when":{json.dumps(when)}}}\'>上次 {when}</span>')
    if sc.get("ok") is False:
        err = _html.escape(str(sc.get("error") or "").strip()[:90])
        return (f'{last_span} · <span class="bad-text" data-i18n="graphs.err">失败</span>'
                + (f' · <span class="bad-text">{err}</span>' if err else ""))
    if sc.get("ok") is True:
        bits = []
        # 漏斗：源新入库几条 → 出口新增几条（有改动再补一句）
        if sc.get("src_new") is not None:
            bits.append(
                f'<span data-i18n="graphs.src_delta" '
                f'data-i18n-vars=\'{{"n":{sc["src_new"]}}}\'>源 +{sc["src_new"]}</span>'
            )
        if sc.get("out_new") is not None:
            tail = (f'<span data-i18n="graphs.out_delta" '
                    f'data-i18n-vars=\'{{"n":{sc["out_new"]}}}\'>出 +{sc["out_new"]}</span>')
            if sc.get("out_changed"):
                tail += (f'<span data-i18n="graphs.out_mod" '
                         f'data-i18n-vars=\'{{"n":{sc["out_changed"]}}}\'>（改 {sc["out_changed"]}）</span>')
            bits.append(tail)
        if sc.get("seconds") is not None:
            bits.append(f'{sc["seconds"]}s')
        return (f'{last_span} · <span class="ok-text" data-i18n="graphs.ok">成功</span>'
                + (f' · {" · ".join(bits)}' if bits else ""))
    return f'{last_span} · <span data-i18n="graphs.unrecorded">结果未记录</span>'


def _settings_json() -> dict:
    """把终端里能看能做的事攒成一份：用户、令牌、磁盘占用。"""
    a = Auth.load(data("auth.json"))
    log_dir = data("log")
    # 日志按条目的**发布日期**分桶（store._bucket_day），所以目录数不是「留存天数」，
    # 而是「这些源一共送来过多少个日期的内容」——曾经显示成「1364 天」就是这样来的。
    days = sorted(p.name for p in log_dir.iterdir() if p.is_dir()) if log_dir.is_dir() else []
    return {
        "user": {"name": a.user, "since": (a.d.get("user") or {}).get("created", "")}
        if a.enabled else None,
        "tokens": [{"id": t["id"], "label": t.get("label", ""), "created": t.get("created"),
                    "last_used": t.get("last_used")}
                   for t in a.tokens()],
        "data": {
            "log_days": len(days),
            "log_from": days[0] if days else "",
            "log_to": days[-1] if days else "",
            "log_mb": round(_dir_size(log_dir) / 1e6, 1),
            "derive_mb": round(_dir_size(data("derive.sqlite")) / 1e6, 1),
            "out_mb": round(_dir_size(root() / "out") / 1e6, 1),
        },
        "graphs": _graph_count(),
        # 站点对外地址：设置页要能看见「当前用的是哪个域名、来自哪儿」，
        # 因为 feed 里的绝对链接全由它拼，配错了现象是「订阅地址打不开」而不是报错
        "site": {"base_url": site.base_url(), "source": site.source(),
                 "problem": site.problem(), "env": site.ENV},
    }


def _guard_local(g: Graph, *node_ids: str) -> None:
    """占位：include 清理后所有节点都归本图管。"""
    return None


def _key_of(gid: str) -> str:
    """URL 里的 key 就是 id——没有 slug 了。"""
    return gid


def ref_candidates(graph: Graph, node_id: str, key: str) -> list[tuple[str, str]]:
    """某个「指向别的节点」的参数能选哪些节点：返回 [(id, 显示名)]。

    只能是**自己的上游**：指向节点的参数（`body_from` 这类 `REF_PARAMS`）都从上游那条链上流下来，
    指到一个不相干的节点上，运行时只会静默回落到原文——那种错最难查，所以干脆不让选。

    **不排除源**：`body_from` 指向源是常见且正确的用法（「直接翻原文」），
    出口会回落到 `entry.body`。真正没意义的是指向不相干的节点。
    """
    cls = REGISTRY.get(graph.nodes[node_id].type) if node_id in graph.nodes else None
    if cls is None or key not in getattr(cls, "REF_PARAMS", ()):
        return []
    seen, order = set(), []

    def walk(x: str) -> None:
        if x in seen or x not in graph.nodes:      # 片段里可能引用了片段外的节点
            return
        seen.add(x)
        for up in graph.nodes[x].inputs:
            walk(up)
        order.append(x)

    for up in graph.nodes[node_id].inputs:
        walk(up)
    return [(x, labels.source_of(x, graph.nodes[x].type, graph.nodes[x].name,
                                graph.nodes[x].params or {})) for x in order]


def _graph_count() -> int:
    """图册里有几张。`--graph x.toml` 单图模式下至少算 1（那张不在图册里）。"""
    rows = _safe_listing()
    return len(rows) or (1 if Handler.graph_path is not None else 0)


def _safe_listing() -> list[dict]:
    try:
        return graphbook.listing()
    except graphbook.GraphError:
        return []


def _default_params(cls) -> dict:
    """按 schema 造一份能通过校验的初始参数：有默认值用默认值，必填的给占位。"""
    props = cls.SCHEMA.get("properties", {})
    out: dict = {}
    for k, spec in props.items():
        if "default" in spec:
            out[k] = spec["default"]
        else:
            out[k] = {"string": "", "integer": 0, "number": 0.0,
                      "boolean": False}.get(spec.get("type"), "")
    return out


def _slug(text: str) -> str:
    """Construction Physics → construction-physics。中文标题会是空串，交给调用方兜底。"""
    import re as _re
    return _re.sub(r"^-+|-+$", "", _re.sub(r"[^a-z0-9]+", "-", (text or "").lower()))


def _new_node_id(graph: Graph) -> str:
    """节点 id 由系统生成（`ids.new_node_id()`）；`preferred` 只在显式指定时用。

    为什么不再从类型/标题派生可读 id（`translate2`、`steph-ango`）：那些 id 会出现在
    `inputs` / `body_from` / layout / preview / 派生缓存的键里，人一旦想
    「给我把这节点改个名」就得动 id，于是下游全断（以前真的断过）。名字归 `name`。

    **不接「人指定的 id」**：一个生成策略比两个好，接口只留一条路。想要可读 id 就手改 TOML。
    """
    ids = set(graph.nodes)
    for _ in range(64):
        cand = new_node_id()
        if cand not in ids:
            return cand
    raise TomlEditError("id 用完了")


def _resolved_meta(node_type: str, params: dict) -> dict:
    """节点「实际生效」的展示名与语种（算这一份的地方在 labels.py，别在这儿重写）。"""
    return labels.source_meta(node_type, params)


def _last_metrics(node_id: str, gid: str) -> dict | None:
    """按 **id** 查：name 可以随便改，只有 id 不会变。

    老的行是按 name 记的，改完之后查不到——计量只是展示，丢了不影响任何计算。
    """
    dr = Derive(data("derive.sqlite"))
    row = dr.conn.execute(
        "SELECT metrics FROM runs WHERE graph=? AND node=? ORDER BY rowid DESC LIMIT 1",
        (gid, node_id)).fetchone()
    return json.loads(row[0]) if row else None


def _source_history(source_id: str, by: str = "published") -> tuple[int, str]:
    """这个源在全部日志里有多少条、最新一条是哪天。

    用来区分三种「0 条」：没抓过 / 抓过但都在窗口外 / 抓到了被过滤掉。
    推送源按 fetched 看（它才是入账时间），rss 源按 published 看。
    """
    if not source_id:
        return 0, ""
    n, newest = 0, ""
    for f in sorted(data("log").glob("*/entries.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("source") == source_id:
                n += 1
                newest = max(newest, (d.get(by) or "")[:10])
    return n, newest


def _empty_hint(g: Graph, node_id: str, last: dict | None) -> str:
    """「没跑过」和「跑了但没产出」是两件事，别混成一句话。"""
    if last is None:
        return "这个节点还没跑过，先点「运行」"
    node = g.nodes.get(node_id)
    if node and node.type == "source.rss":
        days = node.params.get("days", 7)
        url = node.params.get("url", "")
        total, newest = _source_history(rss_source_id(url), by="published")
        if total:
            return (f"上次运行产出 0 条：这个 feed 一共取到过 {total} 条，最新一条 {newest}，"
                    f"都不在最近 {days} 天（days={days}）——把 days 调大，或者让它多抓几次")
        return (f"这个 feed 还没取到条目：确认 URL 能直接打开（{url}），"
                "或者看运行日志里那句 status=")
    came = last.get("entries_in", 0)
    if came == 0:
        return "上次运行上游没有条目进来——先看它上面那个节点为什么是 0"
    return f"上次运行进来 {came} 条、产出 0 条（被 filter 或节点规则挡掉了）"


def _preview_file(node_id: str, gid: str) -> pathlib.Path:
    return data("preview") / gid / f"{node_id}.json"


def _preview_rows(node_id: str, gid: str) -> list[dict]:
    f = _preview_file(node_id, gid)
    if not f.exists():
        return []
    return json.loads(f.read_text(encoding="utf-8"))


# 推送 feed 的页面预览最多渲染几条：一页塞 60 篇正文能到 1.7MB，手机上白白费流量
PUSH_PAGE_LIMIT = 20


def _row_render(row: dict, node_id: str) -> dict:
    """预览行 → 渲染用的 payload。

    走的是**发布时那套组合规则**（`emit.compose_entry`）：谁的产物当正文、摘要当导语、
    标题怎么回落。以前这里有个简化版（只看节点自己的 payload），于是同一个节点
    「页面」「feed」「发布」三处内容可以不一样。
    """
    from .emit import compose_entry, entry_from_row

    return compose_entry(entry_from_row(row))


def _json_default(o):
    """JSON 出口的最后一道网：datetime 按 ISO 写出去。

    `published` / `updated` 在渲染侧（atom、页面）要的是真 datetime，所以不能一刀切成字符串；
    但漏转一个就是整个请求 500，而屏幕上只有一句
    「Object of type datetime is not JSON serializable」——兜住它比查它便宜。
    只兜 datetime，其他类型照样 TypeError：静默序列化未知对象比崩更难查。
    """
    if isinstance(o, dt.datetime):
        return o.isoformat()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


# 「运行周期」的频次模式。前四个由「模式 + 1~2 个小控件」拼出来，剩下的走「自定义」。
# 间隔只给 60 / 24 的约数：cron 的 `*/45` 在跨小时时会重置，间隔其实不均匀。
RHYTHM_MINUTE_STEPS = [5, 10, 15, 20, 30]
RHYTHM_HOUR_STEPS = [1, 2, 3, 4, 6, 8, 12]

_DAILY = re.compile(r"^(\d{1,2}) (\d{1,2}(?:,\d{1,2})*) \* \* \*$")
_WEEKLY = re.compile(r"^(\d{1,2}) (\d{1,2}) \* \* ([0-7](?:,[0-7])*)$")
_MONTHLY = re.compile(r"^(\d{1,2}) (\d{1,2}) (\d{1,2}) \* \*$")
_HOURLY = re.compile(r"^(\d{1,2}) \*/(\d{1,2}) \* \* \*$")
_MINUTELY = re.compile(r"^\*/(\d{1,2}) \* \* \* \*$")


def _rhythm_state(every: str, cron: str) -> dict:
    """把文件里那一行反解成「模式 + 控件的值」。

    认不出来的落到 `custom`，原样放进文本框——**不要猜**：猜错一个 cron，
    就是一条从此在错误时间跑的图。
    """
    cur = (cron or "").strip()
    st = {"mode": "", "raw": cur, "every": (every or "").strip(),
          "nm": RHYTHM_MINUTE_STEPS[1], "nh": RHYTHM_HOUR_STEPS[2],
          "min": "0", "hours": "8", "dmin": "0", "days": "1",
          "time": "08:00", "wd": "1"}
    if not cur and not st["every"]:
        return st

    # 老写法 `every = 3h`：没有钟点，映射到最接近的档位，并在界面上说明会变
    ev = st["every"]
    if ev:
        m = re.match(r"^(\d+)\s*([smhd])$", ev, re.I)
        if m:
            n, unit = int(m.group(1)), m.group(2).lower()
            if unit == "m":
                st.update(mode="minute", nm=n if n in RHYTHM_MINUTE_STEPS else RHYTHM_MINUTE_STEPS[1])
            elif unit == "h":
                st.update(mode="hour", nh=n if n in RHYTHM_HOUR_STEPS else RHYTHM_HOUR_STEPS[2])
            elif unit == "d":
                st.update(mode="day", hours="0", dmin="0")
        return st

    m = _MINUTELY.match(cur)
    if m:
        n = int(m.group(1))
        st.update(mode="minute", nm=n if n in RHYTHM_MINUTE_STEPS else RHYTHM_MINUTE_STEPS[1])
        return st
    m = _HOURLY.match(cur)
    if m:
        n = int(m.group(2))
        st.update(mode="hour", min=m.group(1),
                  nh=n if n in RHYTHM_HOUR_STEPS else RHYTHM_HOUR_STEPS[2])
        return st
    m = _DAILY.match(cur)
    if m:
        st.update(mode="day", dmin=m.group(1), hours=m.group(2))
        return st
    m = _WEEKLY.match(cur)
    if m:
        st.update(mode="week", time=f"{int(m.group(2)):02d}:{int(m.group(1)):02d}",
                  wd=",".join(str(int(d) % 7) for d in m.group(3).split(",")))
        return st
    m = _MONTHLY.match(cur)
    if m:
        st.update(mode="month", days=m.group(3),
                  time=f"{int(m.group(2)):02d}:{int(m.group(1)):02d}")
        return st
    st["mode"] = "custom"
    return st


def _rhythm_field(gid: str, every: str, cron: str) -> str:
    """卡片上那个「运行周期」：一个频次模式 + 按模式露出来的 1~2 个小控件。

    全部拼成 cron 存盘。`every = 3h`（距上次跑完 3 小时）是旧写法，读的时候
    映射到最接近的档位，并在提示里说清「保存后会变成按钟点」。
    """
    esc = _html.escape
    st = _rhythm_state(every, cron)
    mode = st["mode"]

    def sel_option(value: str, label: str, i18n_key: str) -> str:
        return (f'<option value="{value}" data-i18n="{i18n_key}"'
                f'{" selected" if value == mode else ""}>{esc(label)}</option>')

    def num_opts(values, cur, suffix="", i18n_key="") -> str:
        out = []
        for v in values:
            attr = f' data-i18n="{i18n_key}" data-i18n-vars=\'{{"n":{v}}}\'' if i18n_key else ""
            sel = " selected" if str(v) == str(cur) else ""
            out.append(f'<option value="{v}"{attr}{sel}>{v}{suffix}</option>')
        return "".join(out)

    modes = (sel_option("", "不自动运行", "graphs.mode.off")
             + sel_option("minute", "每 N 分钟", "graphs.mode.minute")
             + sel_option("hour", "每 N 小时", "graphs.mode.hour")
             + sel_option("day", "每天", "graphs.mode.day")
             + sel_option("week", "每周", "graphs.mode.week")
             + sel_option("month", "每月", "graphs.mode.month")
             + sel_option("custom", "自定义…", "graphs.mode.raw"))

    def hide(show: bool) -> str:
        return "" if show else " hidden"

    weekdays = "".join(
        f'<button type="button" class="rh-wk" data-d="{i}"'
        f' aria-pressed="{"true" if str(i) in st["wd"].split(",") else "false"}">'
        f'{schedule.WEEK_NAMES[i][1]}</button>'
        for i in range(7))

    return (
        f'<select class="fg-select rh-mode" data-for="{esc(gid, quote=True)}">{modes}</select>'
        # 每 N 分钟
        f'<select class="fg-select rh-nm"{hide(mode == "minute")}>'
        f'{num_opts(RHYTHM_MINUTE_STEPS, st["nm"], " 分钟", "graphs.unit_min")}</select>'
        # 每 N 小时 + 第 M 分钟
        f'<select class="fg-select rh-nh"{hide(mode == "hour")}>'
        f'{num_opts(RHYTHM_HOUR_STEPS, st["nh"], " 小时", "graphs.unit_hour")}</select>'
        f'<select class="fg-select rh-min"{hide(mode == "hour")}>'
        f'{num_opts(range(60), st["min"], " 分", "graphs.unit_m")}</select>'
        # 每天：小时（可多个）+ 第几分
        f'<input class="fg-input rh-hours" value="{esc(st["hours"], quote=True)}"'
        f' placeholder="8,20" title="小时，多个用逗号分隔"{hide(mode == "day")}>'
        f'<select class="fg-select rh-dmin"{hide(mode == "day")}>'
        f'{num_opts(range(60), st["dmin"], " 分", "graphs.unit_m")}</select>'
        # 每周：星期几（可多个）+ 时间
        f'<span class="rh-wks"{hide(mode == "week")}>{weekdays}</span>'
        # 每月：几号（放在时间左边；每周模式下它是隐藏的，所以两用不打架）
        f'<select class="fg-select rh-day"{hide(mode == "month")}>'
        f'{num_opts(range(1, 29), st["days"], " 号", "graphs.unit_day")}</select>'
        # 每周 / 每月 共用的时间
        f'<input type="time" class="fg-input rh-time"{hide(mode in ("week", "month"))}'
        f' value="{esc(st["time"], quote=True)}">'
        # 自定义
        f'<input class="fg-input mono rh-raw" value="{esc(st["raw"], quote=True)}"'
        f' placeholder="0 20 * * 5"{hide(mode == "custom")}>'
    )


class Handler(BaseHTTPRequestHandler):
    # `--graph x.toml` 时指向那一张（单图模式）；否则 None，每次请求按 /graph/<key>/ 解析
    graph_path: pathlib.Path | None = None
    graph_id: str = ""
    graph_key: str = ""       # URL 里用的那段：就是 id
    graph_from_url = False    # 这次请求是 /graph/<key>/… 进来的
    graph_error: str = ""
    who: str = ""             # 闸门给的身份证（"token:<id>" / "cookie:<名字>" / "local"）
    lock = threading.Lock()
    throttle = Throttle()
    COOKIE = "fg_session"

    # ---------------------------------------------------------------- 图
    def _pick_graph(self) -> None:
        """`/graph/<id>/rest` → 把 self.path 改写成 `/rest`，并把图定下来。

        为什么要改写 self.path：整站的路由都只认 `/api/...`、`/feed/...` 这些相对路径，
        在入口处剥掉图的段，下面一行都不用动。画布那边 `fetch('api/graph')`（相对路径）
        从 `/graph/main/` 出发自然就落到 `/graph/main/api/graph`，也不用改。
        """
        u = urllib.parse.urlparse(self.path)
        parts = u.path.split("/")
        self.graph_error = ""
        self.graph_from_url = len(parts) >= 3 and parts[1] == "graph"

        if len(parts) >= 3 and parts[1] == "graph":
            gid = urllib.parse.unquote(parts[2])
            if len(parts) == 3:                      # /graph/main 没有斜杠：相对路径会解析错
                return self._redirect(f"/graph/{gid}/")
            try:
                row = graphbook.resolve(gid)
                self.graph_path, self.graph_id = row["path"], row["id"]
                self.graph_key = row["id"]
            except graphbook.GraphError as e:
                self.graph_path, self.graph_id, self.graph_error = None, "", str(e)
            self.path = "/" + "/".join(parts[3:]) + (("?" + u.query) if u.query else "")
            return

        # 没有 /graph/ 前缀的请求：只有 `--graph x.toml`（单图模式）才有「当前图」。
        # 多图模式下首页、图册、订阅、设置都不属于某一张图，所以这里是空的。
        explicit = type(self).graph_path
        if explicit is not None:
            self.graph_path = explicit
            try:
                self.graph_id = graphbook.gid_of(explicit)
                self.graph_key = self.graph_id
            except graphbook.GraphError:
                self.graph_id, self.graph_key = "", ""
            return
        self.graph_path, self.graph_id, self.graph_key = None, "", ""

    def _need_graph(self) -> bool:
        if self.graph_path is not None:
            return True
        if self.graph_error:
            self._json({"error": self.graph_error, "graphs": "/"}, 404)
        else:
            self._json({"error": "这里没有「当前图」：跟图有关的接口都在 /graph/<id>/ 下",
                        "graphs": "/"}, 404)
        return False

    # ---------------------------------------------------------------- 鉴权
    def _load_auth(self) -> Auth | None:
        """每次请求重读：CLI 在另一个进程里加令牌，不该要求重启服务。"""
        try:
            self.A = Auth.load(data("auth.json"))
            self.auth_error = ""
        except AuthError as e:
            self.A, self.auth_error = None, str(e)
        return self.A

    def _session(self) -> str | None:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == self.COOKIE and v and self.A:
                return self.A.check_session(v)
        return None

    def _token(self) -> str:
        """机器用的那条路：先看 Bearer 头，再看 `?token=`（阅读器只能做到这个）。"""
        head = self.headers.get("Authorization") or ""
        if head.lower().startswith("bearer "):
            return head[7:].strip()
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (q.get("token") or [""])[0]

    # 反代会从 127.0.0.1 连过来，所以「对端是回环」不足以说明是本机
    PROXY_HEADERS = ("X-Forwarded-For", "Forwarded", "X-Real-IP",
                     "X-Forwarded-Host", "X-Forwarded-Proto", "X-Forwarded-Server")

    def _local_only(self) -> bool:
        """请求是不是「本机直连」：回环地址、且不是反代转发过来的。"""
        if any(self.headers.get(h) for h in self.PROXY_HEADERS):
            return False
        return self.client_address[0] in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

    def _gate(self) -> tuple[bool, str]:
        """返回 (放行?, 身份或拒绝原因)。

        没建用户时**不再全放行**：只伺候本机直连，从反代/外网进来的一律 403。
        「没用户就开放」听起来省事，但它和「外面套了个反代」一叠加就是裸奔，
        而且本地打开画布时你根本看不出来。
        """
        a = self._load_auth()
        if a is None:                                # auth.json 坏了：拒绝，不要静默开放
            return False, "broken"
        if not a.enabled:
            return (True, "open-local") if self._local_only() else (False, "nouser")
        who = self._session()
        if who:
            return True, f"cookie:{who}"
        tok = a.check_token(self._token())
        if tok:
            return True, f"token:{tok['id']}"
        return False, ""

    def _gate_for(self, path: str) -> tuple[bool, str]:
        """每个入口的闸门：会话 cookie 或令牌，一套就够。

        留这一个函数而不是直接调 `_gate()`：将来再长出机器入口时，
        选择闸门的地方应该只有一处。
        """
        return self._gate()

    NOUSER_MSG = ("还没有用户。在这台机器的终端里跑 `feedgraph user set <名字>`；"
                  "在那之前只允许本机直连访问（这个请求看起来是从反代或外网进来的）。")

    def _deny_nouser(self):
        """没建用户 + 不是本机：403，不给登录入口（登录也没用，没有账号）。"""
        path = urllib.parse.urlparse(self.path).path
        if path.startswith(("/api/", "/feed/")):
            return self._json({"error": self.NOUSER_MSG, "reason": "no-user"}, 403)
        page = ("<!doctype html><html lang=zh-CN><meta charset=utf-8>"
                "<title>FeedGraph · 未初始化</title>"
                "<body style=\"margin:0;display:grid;place-items:center;min-height:100dvh;"
                "background:#0d1016;color:#e8e8ee;font:15px/1.7 -apple-system,system-ui,sans-serif\">"
                "<div style=\"max-width:30rem;padding:24px\">"
                "<h1 style=\"font-size:18px;margin:0 0 10px\">还没有用户</h1>"
                "<p style=\"color:#8d93a3;margin:0\">在这台机器的终端里跑 "
                "<code>feedgraph user set &lt;名字&gt;</code>。在那之前只允许本机直连访问——"
                "这个请求是从反代或外网进来的，所以被挡住了。</p></div></body></html>")
        self._send(403, page.encode(), "text/html; charset=utf-8")

    def _deny(self, why: str = "未登录"):
        path = urllib.parse.urlparse(self.path).path
        # 机器端点不要重定向：阅读器收到一张登录页 HTML 会当成坏 feed
        if path.startswith(("/api/", "/feed/")):
            return self._json({"error": why, "login": "/login"}, 401)
        nxt = path if path not in ("", "/") else "/"
        self.send_response(303)
        self.send_header("Location", "/login?next=" + urllib.parse.quote(nxt, safe="/"))
        self.send_header("Content-Length", "0")
        self.end_headers()

    # ---------------------------------------------------------------- 登录页
    def _login_page(self, err: str = "", next_: str = "/"):
        f = web() / "login.html"
        if not f.exists():
            return self._send(500, b"\xe7\xbc\xba\xe5\xb0\x91 web/login.html",
                              "text/plain; charset=utf-8")
        page = (f.read_text(encoding="utf-8")
                .replace("<!--ERR-->", _html.escape(err))
                .replace("<!--NAME-->", _html.escape(self.A.user if self.A else ""))
                .replace("<!--NEXT-->", _html.escape(next_, quote=True)))
        self._send(200, page.encode(), "text/html; charset=utf-8")

    def _do_login(self, raw: bytes):
        form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"))
        name = (form.get("name") or [""])[0]
        pw = (form.get("password") or [""])[0]
        nxt = (form.get("next") or ["/"])[0] or "/"
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"                                  # 别给 open redirect 留口

        key = self.address_string()
        wait = self.throttle.blocked(key)
        if wait:
            return self._login_page(f"错太多次了，{wait} 秒后再试", nxt)
        if not self.A or not self.A.verify_password(name, pw):
            self.throttle.fail(key)
            return self._login_page("用户名或口令不对", nxt)

        self.throttle.clear(key)
        cookie = f"{self.COOKIE}={self.A.new_session()}; Path=/; HttpOnly; SameSite=Lax; " \
                 f"Max-Age={30 * 86400}"
        if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
            cookie += "; Secure"                        # 反代终结 TLS 时带上，明文就永远不上网
        self.send_response(303)
        self.send_header("Location", nxt)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        # `?token=` 会进请求行，日志里必须抹掉：一份日志泄漏 = 一份长期凭据泄漏
        line = (fmt % args)
        if "token=" in line:
            import re
            line = re.sub(r"token=[^&\s\"]*", "token=***", line)
        print(f"[serve] {self.address_string()} {line}")

    def _send(self, code: int, body: bytes, ctype="application/json; charset=utf-8",
              headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        headers = headers or {}
        if "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False, default=_json_default).encode())

    def do_GET(self):
        self._pick_graph()
        try:
            return self._get()
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def _get(self):
        p = urllib.parse.urlparse(self.path).path
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

        if p in ("/base.css", "/ui.js", "/i18n.js", "/favicon.svg"):
            if p.endswith(".css"):
                ctype = "text/css; charset=utf-8"
            elif p.endswith(".js"):
                ctype = "text/javascript; charset=utf-8"
            else:
                ctype = "image/svg+xml"
            return self._file(web() / p.lstrip("/"), ctype)

        if p == "/login":
            self._load_auth()
            if self.A is None:
                return self._send(500, f"auth.json 读不得：{self.auth_error}".encode(),
                                  "text/plain; charset=utf-8")
            if self.A.enabled and self._session():
                return self._redirect("/")
            hint = "" if self.A.enabled else \
                "还没有用户：在这台机器的终端里跑 `feedgraph user set <名字>`"
            return self._login_page(err=hint, next_=(q.get("next") or ["/"])[0])

        if p == "/logout":
            self.send_response(303)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie", f"{self.COOKIE}=; Path=/; Max-Age=0; HttpOnly")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None

        allowed, who = self._gate_for(urllib.parse.urlparse(self.path).path)
        self.who = who
        if not allowed:
            return self._deny_nouser() if who == "nouser" else self._deny()

        if p == "/graphs":
            # 图册已经并进首页（以前两页是同一个需求的两次实现）。老书签还能用。
            return self._redirect("/")

        if p == "/settings":
            f = web() / "settings.html"
            if not f.exists():
                return self._json({"error": "缺少 web/settings.html"}, 500)
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")

        if p == "/api/graphs":
            return self._json({"graphs": _safe_listing(), "active": self.graph_id or ""})

        if p == "/api/settings":           # 不依赖「当前图」：一张图都没有时也要能打开设置
            return self._json(_settings_json())



        if p == "/api/progress":
            # 只读：画布在 /api/run 挂着的时候轮询它，看谁跑完了、谁在跑第几条
            snap = prog.get(self.graph_id) if self.graph_id else None
            return self._json(snap or {"status": "idle", "nodes": []})

        if p == "/api/schedule":
            try:
                rows = schedule.plan()
            except Exception as e:
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            return self._json({"schedule": rows, "now": schedule._iso(schedule._now()),
                               "running": schedule.running_now()})

        if p.startswith("/feed/"):
            return self._feed(p)          # 产物文件：跟「哪张图」无关，认令牌就行

        if p == "/feeds":
            return self._feeds_page()     # 订阅一览：没有 /graph/ 前缀时列出全站

        if p in ("/", "/index.html") and not self.graph_from_url \
                and type(self).graph_path is None:
            # 首页 = 图册 = 入口，不是一张画布。画布在 /graph/<key>/。
            # 两个例外：`/graph/<key>/` 进来的是画布（graph_from_url）；
            # `--graph x.toml` 是单图模式，那种情况下 / 也是画布（见下）。
            return self._gallery_page()

        if p == "/api/tokens":
            # 令牌是站级的：设置页、订阅页都不带 /graph/<图>/ 前缀
            return self._tokens_api("GET", b"")

        if p == "/api/endpoints":
            try:
                return self._json({"endpoints": eps.public()})
            except eps.EndpointError as e:
                return self._json({"error": str(e)}, 500)

        if p == "/api/mt-endpoints":
            try:
                return self._json({"endpoints": mt_eps.public()})
            except mt_eps.MTEndpointError as e:
                return self._json({"error": str(e)}, 500)

        if p.startswith("/api/endpoints/"):
            eid = urllib.parse.unquote(p[len("/api/endpoints/"):].strip("/"))
            try:
                return self._json({**eps.probe(eid), "endpoints": eps.public()})
            except eps.EndpointError as e:
                return self._json({"error": str(e)}, 400)

        if p == "/api/types":
            out = []
            for name, cls in sorted(REGISTRY.items()):
                base = ("source" if issubclass(cls, Source) else
                        "batch" if issubclass(cls, Batch) else
                        "map" if issubclass(cls, Map) else
                        "reduce" if issubclass(cls, Reduce) else "sink")
                import sys as _sys
                doc_src = cls.__doc__ or getattr(_sys.modules.get(cls.__module__), "__doc__", "") or ""
                doc = doc_src.strip().splitlines()
                out.append({"type": name, "base": base, "schema": cls.SCHEMA,
                            "display_only": list(getattr(cls, "DISPLAY_ONLY", ())),
                            "doc": doc[0].strip() if doc else ""})
            return self._json(out)

        if not self._need_graph():
            return

        if p == "/api/graph":
            try:
                return self._json(graph_json(self.graph_path))
            except Exception as e:
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        if p.startswith("/api/node/"):
            rest = p[len("/api/node/"):].strip("/").split("/")
            node_id = urllib.parse.unquote(rest[0])
            try:
                graph = Graph.load(self.graph_path)
                gid = graph.id
                rows = _preview_rows(node_id, gid)
            except Exception as e:
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            if len(rest) == 1:
                last = _last_metrics(node_id, gid)
                suggest = None
                node = graph.nodes.get(node_id)
                if not rows and node and node.type == "source.rss":
                    import datetime as _dt
                    newest = _source_history(rss_source_id(node.params.get("url", "")),
                                             by="published")[1]
                    if newest:
                        try:
                            age = (_dt.date.today() - _dt.date.fromisoformat(newest)).days
                            suggest = max(node.params.get("days", 7), age + 7)
                        except ValueError:
                            suggest = None
                return self._json({
                    "node": node_id, "count": len(rows), "ran": last is not None,
                    "last": last, "suggest_days": suggest,
                    "feed": site.node_feed_path(gid, node_id),
                    "hint": "" if rows else _empty_hint(graph, node_id, last),
                    "entries": [{
                        **{k: v for k, v in r.items() if k not in ("body", "derived", "title")},
                        "title": _display_title(r, node_id),
                        "title_original": r["title"],
                        "excerpt": _excerpt(r, node_id),
                    } for r in rows],
                })
            if len(rest) >= 3 and rest[1] == "entry":
                eid = urllib.parse.unquote(rest[2])
                hit = next((r for r in rows if r["id"] == eid), None)
                if not hit:
                    return self._json({"error": "没有这条"}, 404)
                # published / updated 在这里是 datetime（渲染与 atom 那条路要的就是时间对象），
                # 出 JSON 必须自己转——json.dumps 不认识 datetime。
                row = _row_render(hit, node_id)
                row["published"] = row["published"].isoformat()
                row["updated"] = row["updated"].isoformat()
                return self._json(row)
            return self._json({"error": "not found"}, 404)

        if p in ("/", "/index.html"):
            return self._file(web() / "index.html", "text/html; charset=utf-8")
        if p.startswith("/layout/"):
            p = p[len("/layout"):]
        if p in ("/app.js", "/app.css"):
            ctype = {"app.js": "text/javascript; charset=utf-8",
                     "app.css": "text/css; charset=utf-8"}.get(p[1:], "application/json")
            return self._file(web() / p.lstrip("/"), ctype)
        return self._json({"error": "not found"}, 404)

    def _fetch_source(self, node_id: str):
        """`POST api/node/<源>/fetch`：只跑这个源（抓 feed → 写日志），不碰下游。

        加完一个 URL 想立刻看看有没有内容，或者某个 feed 想单独刷一下时用。
        """
        import time

        try:
            g = Graph.load(self.graph_path)
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        node = g.nodes.get(node_id)
        if node is None:
            return self._json({"error": f"没有节点 {node_id}"}, 404)
        cls = REGISTRY[node.type]
        if not issubclass(cls, Source):
            return self._json({"error": f"{node.type} 不是源，没有「抓取」这回事"}, 400)
        _guard_local(g, node_id)

        params = coerce_params(node.type, node.params, cls.SCHEMA)
        show = labels.source_of(node_id, node.type, node.name, params)
        lk = schedule.lock_for(g.id)
        if not lk.acquire(blocking=False):
            return self._json({"error": f"图 {g.id} 正在运行，等它跑完再抓"}, 409)
        tracker = None
        try:
            logs: list[str] = []
            tracker = prog.start(g.id, [(node_id, node.type, show)])
            t0 = time.time()
            ctx = Ctx(node_id=node_id, chain="", params=params,
                      now=dt.datetime.now(dt.UTC), log=logs.append, label=show,
                      graph_id=g.id)
            try:
                entries = cls(params).produce(ctx)
            except Exception as e:
                prog.close(tracker, "error")
                return self._json({"error": f"{type(e).__name__}: {e}", "logs": logs}, 500)
            prog.close(tracker, "done")
            _write_preview(data("preview") / g.id, node_id, entries)
            return self._json({"ok": True, "count": len(entries),
                               "seconds": round(time.time() - t0, 1),
                               "logs": logs[-10:], "graph": graph_json(self.graph_path)})
        finally:
            lk.release()

    def _probe(self, url: str) -> dict:
        """试抓一个地址：标题、语种、站点、条目数，以及「是不是已经加过源」。

        **只读**：用临时 state 目录，不写日志、不建源、不动正式源的 ETag。
        加源之后点「抓一次」才是真的写日志。
        """
        import tempfile

        if not url.lower().startswith(("http://", "https://")):
            return {"error": "需要一个 http(s) 地址"}
        with tempfile.TemporaryDirectory() as td:
            entries, status, meta = fetch_feed(
                {"id": "_probe", "url": url}, pathlib.Path(td),
                __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
                timeout=20)
        if status.startswith("error"):
            return {"error": f"取不到这个 feed：{status}"}

        from urllib.parse import urlsplit

        from .contract import canonical_url

        def host(u: str) -> str:
            h = urlsplit(u or "").netloc.lower()
            return h[4:] if h.startswith("www.") else h

        # 判重：同一个地址（或同一个站点）已经在这张图的某个 source.rss 节点里了
        dup = None
        try:
            g = Graph.load(self.graph_path) if self.graph_path else None
        except Exception:
            g = None
        if g:
            for n in g.nodes.values():
                if n.type != "source.rss":
                    continue
                same_url = canonical_url(n.params.get("url") or "") == canonical_url(url)
                st = read_state(data("state"), rss_source_id(n.params.get("url") or ""))
                same_site = bool(meta.get("site")) and host(st.get("site", "")) == host(meta["site"])
                if same_url or same_site:
                    who = labels.source_of(n.id, n.type, n.name, n.params or {})
                    dup = {"node": n.id, "node_name": who,
                           "reason": "同一个地址" if same_url else "同一个站点（可能是同一份 feed 的另一个地址）"}
                    break

        return {"url": url, "title": meta.get("title") or "",
                "lang": meta.get("lang") or "", "site": meta.get("site") or "",
                "items": len(entries), "status": status,
                "sample": [e.title for e in entries[:5]],
                "duplicate": dup}

    def _redirect(self, to: str):
        self.send_response(303)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _gallery_page(self):
        """GET /：图册。有哪些图、各自跑成什么样，以及新建 / 运行 / 改节奏。

        它同时是首页。站点的第一件事是「挑一张图进去」——产物有自己的地址
        （`/feed/<图>/<节点>/`），看图和搭图都从这里开始。以前 `/` 是「概览」、
        `/graphs` 是「图册」，两页是同一个需求的两次实现，功能还切开了：
        运行在概览、改节奏在图册。合成一页后 `/graphs` 只是 303 过来。
        """
        import html as _html

        f = web() / "graphs.html"
        if not f.exists():
            return self._json({"error": "缺少 web/graphs.html"}, 500)
        rows = _safe_listing()
        # 「当前」= 你正站在那张图的 URL 上。首页不是画布，所以默认图不算「当前」。
        cur = (self.graph_id or "") if self.graph_from_url else ""
        sched = {r["id"]: r for r in schedule.plan()} if rows else {}
        try:
            running = set(schedule.running_now() or [])
        except Exception:                            # 锁表读不到不该让首页打不开
            running = set()

        # 每张图再读一次，只为数出「几个源、几条正式 feed」。指标行和卡片都要这两个数，
        # 而 `listing()` 只数节点数（它读原始 TOML，不建图）。坏图算 0 个，不拖垮整页。
        kinds: dict[str, list[str]] = {}
        for g in rows:
            try:
                kinds[g["id"]] = [n.type for n in Graph.load(pathlib.Path(g["path"])).nodes.values()]
            except Exception:
                kinds[g["id"]] = []
        # 每张卡片要「几个源」。指标行撤了（「几张图几条 feed」就在下面数得出来），
        # 所以入口节点的总数也不用再算。

        def row(g: dict) -> str:
            esc = _html.escape
            tag = ""
            here = '<span class="fg-badge accent" data-i18n="graphs.badge_current">当前</span>' if g["id"] == cur else ""
            sc = sched.get(g["id"]) or {}
            # 没有节奏就没有「暂停」这回事：不自动运行的图，暂停 / 继续都是无意义的状态
            has_rhythm = bool(sc.get("kind"))
            paused = bool(sc.get("paused")) and has_rhythm
            is_run = g["id"] in running
            # 徽标挂在「上次」那行开头：它们在说这张图此刻的状态，不是在说配置
            flags = ""
            if is_run:
                flags = '<span class="fg-badge ok" data-i18n="graphs.badge_running">运行中</span> '
            elif paused:
                flags = '<span class="fg-badge" data-i18n="graphs.badge_paused">已暂停</span> '
            run_line = flags + _run_line(sc)
            # 不显示时区：跑在默认时区上的图，它跟本机是同一个钟，写出来只是噪音。
            # 「万一有图用了别的时区」这件事，由「控件里的钟点和预览的时间属于同一个时区」
            # 兜着——两者都按图的 tz 算，所以至少自己内部一致。
            key = g["id"]
            srcs = sum(1 for t in kinds.get(g["id"], []) if t.startswith("source."))
            # 红停绿行：暂停 → 浅红边；有节奏且没暂停 → 浅绿边；正在跑 → 强调边
            state = (" g-running" if is_run else
                     " g-paused" if paused else (" g-live" if sc.get("kind") else ""))
            # 没有节奏时这颗按钮**留在原位、置灰**，不抽走：抽走会让这一行右边少一块，
            # 相邻两张卡的按钮对不齐。禁用比消失更像「现在不能用」而不是「没有这回事」。
            pause_btn = ('<button type="button" class="btn sm go" data-act="pause" '
                         'data-paused="1" data-i18n="graphs.resume">继续</button>' if paused else
                         '<button type="button" class="btn sm danger" data-act="pause" '
                         'data-paused="0" data-i18n="graphs.pause">暂停</button>')
            if not has_rhythm:
                pause_btn = ('<button type="button" class="btn sm danger" data-act="pause" '
                             'data-paused="0" disabled data-i18n="graphs.pause">暂停</button>')
            return (f'<div class="fg-card g{state}" data-id="{esc(g["id"], quote=True)}">'
                    f'<div class="g-head"><div class="g-info">'
                    f'<div class="g-top"><a class="gn" href="/graph/{esc(key)}/">{esc(g["title"])}</a>'
                    f'{tag}{here}</div>'
                    f'<div class="gm" data-i18n="graphs.meta" '
                    f'data-i18n-vars=\'{{"nodes":{g["nodes"]},"srcs":{srcs}}}\'>'
                    f'{g["nodes"]} 个节点 · {srcs} 个源</div>'
                    f'<div class="gm gm-run">{run_line}</div></div>'
                    f'<div class="ga-main">'
                    f'<a class="btn sm" href="/graph/{esc(key)}/" data-i18n="graphs.open_canvas">打开画布</a>'
                    f'<a class="btn sm" href="/feeds?graph={esc(g["id"], quote=True)}" data-i18n="graphs.subs">订阅</a>'
                    f'</div></div>'
                    f'<div class="g-rhythm">'
                    f'<label class="fg-label" data-i18n="graphs.rhythm">运行周期</label>'
                    f'{_rhythm_field(g["id"], sc.get("every_text") or "", sc.get("cron") or "")}'
                    # 预览在按钮左边、三个一起靠右：左边是「在配什么」，右边是「配完会怎样 + 动作」
                    f'<span class="rh-tail">'
                    f'<span class="fg-status-inline" data-msg="{esc(g["id"], quote=True)}"></span>'
                    f'<button type="button" class="btn sm" data-act="rh" data-i18n="common.save">保存</button>'
                    f'{pause_btn}'
                    f'</span>'
                    f'</div></div>')

        body = "".join(row(g) for g in rows) or '<div class="fg-empty" data-i18n="graphs.empty">还没有图。点下面的「+ 新建图」开始。</div>'
        page = (f.read_text(encoding="utf-8").replace("<!--GRAPHS-->", body))
        self._send(200, page.encode(), "text/html; charset=utf-8")

    def _graphs_api(self, method: str, body: dict):
        try:
            if method == "POST":
                name = (body.get("name") or "").strip()
                src = (body.get("from") or "").strip()
                if src:
                    p = graphbook.duplicate(src, name)
                    # 输出目录不再需要提醒：出口的落点是 out/<图 id>/<节点 id>/，
                    # 复制出来的图 id 是新的，所以产物天然分开。
                    warn = ""
                    row = graphbook.resolve(p.stem)
                    return self._json({"ok": True, "id": row["id"],
                                       "key": row["id"],
                                       "warning": warn, "graphs": graphbook.listing()})
                path = graphbook.create(name)
                row = graphbook.resolve(path.stem)
                return self._json({"ok": True, "id": row["id"], "key": row["id"],
                                   "warning": "", "graphs": graphbook.listing()})
            return self._json({"error": "不支持的请求"}, 405)
        except graphbook.GraphError as e:
            return self._json({"error": str(e)}, 400)
        except OSError as e:
            return self._json({"error": f"写文件失败：{e}"}, 500)

    def _feeds_page(self):
        """GET /feeds：可订阅的东西一览 + 预览。

        带 `/graph/<key>/` 前缀时只看那张图；`?graph=<id>` 也一样（图册卡片上的「订阅」）；
        都不带时是**全站**（首页那个「订阅」入口）。
        只渲染**路径**，不渲染令牌：令牌只存 sha256，服务端拼不出来（这是故意的）。
        带令牌的完整地址由页面里的 JS 拼，令牌存在使用者的 localStorage。
        """
        import html as _html

        f = web() / "feeds.html"
        if not f.exists():
            return self._json({"error": "缺少 web/feeds.html"}, 500)

        only = (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                .get("graph") or [""])[0].strip()
        if self.graph_from_url:
            if not self._need_graph():          # 图不存在就别悄悄给全站列表
                return
            targets = [(self.graph_key or self.graph_id, self.graph_path)]
        elif only:                              # ?graph=<id>：只看这一张
            try:
                row = graphbook.resolve(only)
            except graphbook.GraphError as e:
                return self._json({"error": str(e)}, 404)
            targets = [(row["id"], row["path"])]
        elif type(self).graph_path is not None:
            targets = [("", self.graph_path)]   # `--graph x.toml`：只有这一张，路径不带前缀
        else:                                  # 全站：每张图各来一段
            targets = [(r["id"], r["path"]) for r in _safe_listing()]

        esc = _html.escape
        node_cards, errs, any_sink = [], [], False

        for key, path in targets:
            try:
                listing = feed_list.discover(pathlib.Path(path))
            except Exception as e:             # 一张坏图不该让整页打不开
                errs.append(f'<div class="none">/graph/{esc(key)}/ 读不到：'
                            f'{esc(type(e).__name__)}: {esc(str(e))}</div>')
                continue
            who = listing["graph"]
            who_key = key or listing.get("graph_id") or ""
            any_sink = any_sink or listing.get("has_sink", False)

            def card(fe: dict, who=who, who_key=who_key) -> str:
                # 订阅地址是绝对路径（/feed/<图>/<节点>.atom），不再拼 /graph/ 前缀。
                # **不把地址印出来**：一长串 URL 看着像要让手抄，实际只有「点开」和「复制」
                # 两种动作用得上。完整地址（带令牌）由页面 JS 拼进按钮里。
                path_ = fe.get("path") or ""
                json_path = fe.get("json_path") or ""
                rows = "".join(
                    f'<li><a href="{esc(e["url"], quote=True)}" target="_blank" rel="noreferrer">'
                    f'{esc(e["title"])}</a><span class="d">{esc(e["published"])}</span>'
                    f'<div class="x">{esc(e["excerpt"])}</div></li>'
                    for e in fe.get("entries") or [])
                acts = ""
                if path_:
                    acts += (f'<button type="button" class="btn sm" '
                             f'data-copy="{esc(path_, quote=True)}" data-i18n="feeds.copy_atom">复制 Atom</button>')
                if json_path:
                    acts += (f'<button type="button" class="btn sm" '
                             f'data-copy="{esc(json_path, quote=True)}" data-i18n="feeds.copy_json">复制 JSON</button>')
                # 图名点回画布：这条 feed 是哪张图发布的，一眼能看到出处
                who_html = (f'<a href="/graph/{esc(who_key, quote=True)}/">{esc(who)}</a>'
                            if who_key else esc(who))
                page_url = esc(path_.removesuffix(".atom") + "/", quote=True) if path_ else ""
                head = (f'<a class="preview" href="{page_url}" target="_blank" '
                        f'rel="noreferrer">{esc(fe["title"])}</a>') if page_url \
                    else esc(fe["title"])
                return (f'<div class="fg-card feed"><div class="top"><h2>{head}</h2>'
                        f'<div class="meta">{who_html} · <span data-i18n="feeds.meta" '
                        f'data-i18n-vars=\'{{"count":{fe["count"]},"date":{json.dumps(fe["updated"][:10])}}}\'>'
                        f'{fe["count"]} 条 · 最近 {esc(fe["updated"][:10])}</span></div></div>'
                        f'<div class="acts">{acts}</div><ul>{rows}</ul></div>')

            node_cards += [card(fe) for fe in listing["nodes"]]

        if node_cards or errs:
            nodes = "".join(errs + node_cards)
        else:
            nodes = ('<div class="none" data-i18n="feeds.empty_run">发布节点还没跑过。到画布上点一次「运行」。</div>'
                     if any_sink else
                     '<div class="none" data-i18n-html="feeds.empty_sink">还没有正式发布的 feed。'
                     '在画布上加一个 <code>sink.rss</code> 节点，把想发布的产物接进去。</div>')
        page = (f.read_text(encoding="utf-8")
                .replace("<!--FEEDS-->", nodes))
        self._send(200, page.encode(), "text/html; charset=utf-8")

    def _tokens_api(self, method: str, raw: bytes):
        a = self.A or self._load_auth()
        if a is None or not a.enabled:
            return self._json({"error": "还没有用户：先 `feedgraph user set <名字>`"}, 403)
        if method == "GET":
            return self._json({"tokens": [
                {"id": t["id"], "label": t.get("label", ""), "created": t.get("created"),
                 "last_used": t.get("last_used")}
                for t in a.tokens()]})
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "bad json"}, 400)
        tid, token = a.add_token(str(body.get("label") or ""))
        # 明文只在这一个响应里出现一次，之后任何接口都不会再给
        return self._json({"ok": True, "id": tid, "token": token})

    def _feed(self, p: str):
        """`GET /feed/<图>/<节点>.atom`（这个节点的订阅源）或 `/feed/<图>/<节点>/<文件>`。

        地址挂在**节点**上，不挂磁盘路径：`out/` 里怎么放是实现细节，改布局不该改坏订阅地址。
        出口节点给的是它渲染好的成品（磁盘上那份）；其它节点现场生成「这一轮产出了什么」。
        `?token=` / Bearer / cookie 三种凭据都由 `_gate()` 在前面处理。
        """
        parts = [urllib.parse.unquote(x) for x in p[len("/feed/"):].split("/") if x]
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if not parts:
            return self._json({"error": "缺图中的节点：/feed/<图>/<节点>.atom"}, 404)
        key = parts[0]
        rest = parts[1:]
        explicit = type(self).graph_path
        if explicit is not None:                      # `--graph x.toml`：只有这一张
            try:
                graph = Graph.load(explicit)
            except (OSError, ValueError) as e:
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            gid = graph.id
            if key != gid:
                return self._json({"error": f"这个站点只有一张图：{gid}"}, 404)
        else:
            try:
                row = graphbook.resolve(key)
                graph = Graph.load(row["path"])
            except (graphbook.GraphError, ValueError) as e:
                return self._json({"error": f"{key}: {e}"}, 404)
            gid = graph.id

        # 订阅地址只有两种后缀：`.atom` 与 `.json`（同一批条目的两种格式）
        suffix = rest[0][-5:] if len(rest) == 1 and rest[0].endswith((".atom", ".json")) else ""
        node_id = rest[0][:-5] if suffix else (rest[0] if rest else "")
        node = graph.nodes.get(node_id)
        if node is None:
            return self._json({"error": f"这张图里没有节点 {node_id}（{gid}）"}, 404)

        # 1) <节点>.atom / <节点>.json：订阅地址。任何节点都有，内容按组合规则现场生成。
        #    但**呈现**分两种：sink 节点是正式发布（正式标题/副标题），其它是调试快照。
        #    （sink 落盘的静态副本只是同一份数据的另一种存在形式）
        if suffix:
            rows = _preview_rows(node_id, gid)
            if not rows:
                return self._json({"error": "这个节点还没跑过，没有产出可以出 feed"
                                            "（先运行一次，或对源用「抓一次」）"}, 404)
            show = labels.source_of(node_id, node.type, node.name, node.params or {})
            base_url = site.base_url() or _origin(self)
            is_sink = issubclass(REGISTRY[node.type], Sink)
            build = _node_json if suffix == ".json" else _node_atom
            if is_sink:
                body = build(gid, node_id, graph.name, rows, base_url, show,
                             formal=True, params=node.params or {})
            else:
                body = build(gid, node_id, graph.name, rows, base_url, show)
            ctype = ("application/feed+json; charset=utf-8" if suffix == ".json"
                     else "application/atom+xml; charset=utf-8")
            # 阅读器是轮询的：正文没变就别重下。ETag 用内容哈希，304 不带 body。
            etag = 'W/"' + hashlib.sha256(body).hexdigest()[:16] + '"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                return None
            return self._send(200, body, ctype,
                              headers={"ETag": etag, "Cache-Control": "no-cache"})
        else:
            # 2) <节点>/…：**先**是阅读页（列表 / 单篇），再看磁盘上的静态产物。
            #    顺序很重要：sink 节点会把 out/<图>/<节点>/index.html 落盘（整页正文），
            #    要是先找文件，点开订阅地址看到的就是那份静态页，而不是统一的列表页。
            base = node_out(gid, node_id).resolve()
            if len(rest) == 1:
                return self._node_page(gid, node_id, graph, node, q=query)
            if len(rest) == 2 and not rest[1].startswith("d"):
                # 单篇：`/feed/<图>/<节点>/<条目 id>`（列表页点进去的那一条）
                return self._node_page(gid, node_id, graph, node,
                                       entry_id=rest[1], q=query)
            target = (base / "/".join(rest[1:])).resolve()
            if not target.is_relative_to(base):       # 路径穿越
                return self._json({"error": "not found"}, 404)
            if target.is_dir():
                target = target / "index.html"
            if not target.is_file() and len(rest) >= 3 and rest[1] == "d":
                # 综合条目的落地页（`reduce.merge` 给的是 `d/<slug>.html`）：现渲染
                return self._digest_page(gid, node_id, "/".join(rest[1:]))

        if not target.is_file():
            return self._json({"error": f"还没有产出：先跑一次这张图（{gid}/{node_id}）"}, 404)

        ctype = {".atom": "application/atom+xml; charset=utf-8",
                 ".html": "text/html; charset=utf-8",
                 ".json": "application/json; charset=utf-8",
                 ".xml": "application/xml; charset=utf-8"}.get(
            target.suffix.lower(), "application/octet-stream")
        st = target.stat()
        etag = f'W/"{int(st.st_mtime)}-{st.st_size}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return None
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("ETag", etag)
        # 阅读器是轮询的：给 no-cache + ETag，它就会发条件请求，而不是每次重下全文
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _node_page(self, gid: str, node_id: str, graph: Graph, node,
                   entry_id: str = "", q: dict | None = None) -> None:
        """`/feed/<图>/<节点>/`：这个节点产出的阅读页面（列表 + 分页 + 单篇）。

        和 feed 用的是同一份条目（`emit.compose_entry`），所以"点开网页看到的"和
        "阅读器拿到的"不会是两样东西。
        """
        from .labels import source_of

        q = q or {}
        show = source_of(node_id, node.type, node.name, node.params or {})
        entries = [_row_render(r, node_id) for r in _preview_rows(node_id, gid)]
        entries.sort(key=lambda e: e["published"], reverse=True)
        token = (q.get("token") or [""])[0]
        if entry_id:
            entry = next((e for e in entries if e.get("id") == entry_id), None)
            if entry is None:
                return self._json({"error": "没有这条产出"}, 404)
            body = blog_pages.article_page(gid, node_id, entry, token)
            return self._send(200, body.encode(), "text/html; charset=utf-8")
        try:
            page = max(1, int((q.get("page") or ["1"])[0]))
        except ValueError:
            page = 1
        title = f"{graph.name} · {show}" if show else graph.name
        body = blog_pages.index_page(title, gid, node_id, entries, page, token,
                                     base=site.base_url() or _origin(self))
        self._send(200, body.encode(), "text/html; charset=utf-8")

    def _digest_page(self, gid: str, node_id: str, rel: str) -> None:
        """综合条目的落地页：`/feed/<图>/<节点>/d/<slug>.html`。

        以前是发布节点写进 `out/` 的文件，现在按 `derived[node]['page']` 现找现渲染——
        地址不变，也不用为了让链接不 404 而留一份磁盘副本。
        """
        from .emit import html_page

        for row in _preview_rows(node_id, gid):
            payload = (row.get("derived") or {}).get(node_id) or {}
            if payload.get("page") != rel:
                continue
            rec = _row_render(row, node_id)
            page = html_page(rec["title"], f'{rec.get("source") or ""} · 综合', [rec])
            return self._send(200, page.encode(), "text/html; charset=utf-8")
        return self._json({"error": f"没有落地页 {rel}"}, 404)

    def _file(self, path: pathlib.Path, ctype: str):
        if not path.exists():
            return self._json({"error": f"缺少 {path.name}"}, 404)
        self._send(200, path.read_bytes(), ctype)

    def do_DELETE(self):
        self._pick_graph()
        try:
            return self._delete()
        except Exception as e:
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)

    def _delete(self):
        allowed, who = self._gate_for(urllib.parse.urlparse(self.path).path)
        self.who = who
        if not allowed:
            return self._deny_nouser() if who == "nouser" else self._deny()
        p = urllib.parse.urlparse(self.path).path

        if p.startswith("/api/graphs/"):
            gid = urllib.parse.unquote(p[len("/api/graphs/"):].strip("/"))
            try:
                if not graphbook.delete(gid):
                    return self._json({"error": f"没有这张图 {gid}"}, 404)
            except graphbook.GraphError as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True, "deleted": gid, "graphs": graphbook.listing()})

        if p.startswith("/api/tokens/"):
            tid = urllib.parse.unquote(p[len("/api/tokens/"):].strip("/"))
            a = self.A or self._load_auth()
            if a is None or not a.enabled:
                return self._json({"error": "还没有用户"}, 403)
            gone = a.delete_token(tid)
            if gone is None:
                return self._json({"error": f"没有令牌 {tid}"}, 404)
            # 删除是个事件：审计在日志里，不在列表里
            print(f"[serve] 令牌「{gone.get('label') or gone['id']}」({gone['id']}) 已删除",
                  flush=True)
            return self._json({"ok": True, "deleted": tid})

        if p.startswith("/api/endpoints/"):
            eid = urllib.parse.unquote(p[len("/api/endpoints/"):].strip("/"))
            try:
                if not eps.remove(eid):
                    return self._json({"error": f"没有端点 {eid}"}, 404)
                return self._json({"ok": True, "endpoints": eps.public()})
            except eps.EndpointError as e:
                return self._json({"error": str(e)}, 400)

        if p.startswith("/api/mt-endpoints/"):
            eid = urllib.parse.unquote(p[len("/api/mt-endpoints/"):].strip("/"))
            try:
                mt_eps.remove(eid)
                return self._json({"ok": True, "endpoints": mt_eps.public()})
            except mt_eps.MTEndpointError as e:
                return self._json({"error": str(e)}, 400)
        parts = [urllib.parse.unquote(x) for x in p.strip("/").split("/")]
        if len(parts) == 3 and parts[:2] == ["api", "node"]:
            nid = parts[2]
            return self._edit_local(nid, lambda: {
                "removed": nid,
                "dependents": tomledit.delete_node(self.graph_path, nid)})
        if len(parts) == 4 and parts[:2] == ["api", "edge"]:
            src, dst = parts[2], parts[3]
            return self._edit_local(dst, lambda: {
                "inputs": tomledit.remove_edge(self.graph_path, src, dst)})
        return self._json({"error": "not found"}, 404)

    def _edit_local(self, node_id: str, fn):
        """改图，但先确认这个节点归这张图管（include 进来的不归）。"""
        def run():
            _guard_local(Graph.load(self.graph_path), node_id)
            return fn()
        return self._edit(run)

    def _edit(self, fn):
        """改图 = 改文件，但每次改完都要能被 Graph.load 接受；不通过就整份回滚。"""
        backup = self.graph_path.read_text(encoding="utf-8")
        try:
            with self.lock:
                extra = fn()
                g = Graph.load(self.graph_path)
                g.topo()                     # 环只能在这里挡住：Graph.load 不查环
                gj = graph_json(self.graph_path)
        except (TomlEditError, ValueError, TypeError, KeyError) as e:
            self.graph_path.write_text(backup, encoding="utf-8")
            return self._json({"error": f"{type(e).__name__}: {e}"}, 400)
        except Exception as e:               # 任何意外都不许把坏图留在磁盘上
            self.graph_path.write_text(backup, encoding="utf-8")
            return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
        return self._json({"ok": True, **(extra or {}), "graph": gj})

    def _parse_sources(self, raw: bytes) -> None:
        """`POST /api/source/parse`：把一段文本解析成 URL 列表，**一个字节都不写**。

        「导入」是清单节点自己的动作：解析放服务端（canonical URL 在这里才算得准），
        追加放浏览器那一侧——用户看到的就是输入框里的行，没点「保存参数」什么都没变。
        `.opml` 拉平，`.txt` 一行一个（`#` 之后是注释）。
        """
        from . import opml as opml_mod
        from .contract import canonical_url

        text = raw.decode("utf-8", "replace").strip()
        if not text:
            return self._json({"error": "空文件"}, 400)
        kind = "opml" if text.lstrip().startswith("<") else "list"
        try:
            if kind == "opml":
                rows = opml_mod.parse(text)
            else:
                rows = [{"title": u, "url": u} for u in opml_mod.list_file_lines(text)]
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        if not rows:
            return self._json({"error": "里面没有可用的 feed 地址"}, 400)
        g = Graph.load(self.graph_path)
        have = {canonical_url(x["url"]) for x in opml_mod.sources_of(g)}
        items = [{"url": r["url"], "title": r["title"],
                  "dup": canonical_url(r["url"]) in have} for r in rows]
        return self._json({"kind": kind, "total": len(items), "items": items})

    def do_POST(self):
        self._pick_graph()
        p = urllib.parse.urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"

        if p == "/login":                       # 登录本身不需要登录
            self._load_auth()
            if self.A is None:
                return self._login_page("auth.json 读不得，看启动日志")
            return self._do_login(raw)

        allowed, who = self._gate_for(urllib.parse.urlparse(self.path).path)
        self.who = who
        if not allowed:
            return self._deny_nouser() if who == "nouser" else self._deny()

        # 裸文本，不能先当 JSON 解一遍
        if p == "/api/source/parse":
            if not self._need_graph():
                return
            return self._parse_sources(raw)

        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._json({"error": "bad json"}, 400)

        if p == "/api/feed/find":
            from .discovery import DiscoveryError, discover

            try:
                return self._json(discover(str(body.get("url") or "")))
            except DiscoveryError as e:
                return self._json({"error": str(e)}, 400)

        # 站级的东西（令牌、端点）和按 id 指定的操作（改名 / meta）跟「当前图」无关，
        # 必须排在 _need_graph 之前——设置页、订阅页、图册页都没有 /graph/<图>/ 前缀。
        if p.startswith("/api/graphs/") and p.endswith("/meta"):
            key = urllib.parse.unquote(p[len("/api/graphs/"):-len("/meta")].strip("/"))
            if "name" not in body:
                return self._json({"error": "要给 name"}, 400)
            try:
                row = graphbook.set_meta(key, name=body["name"])
            except graphbook.GraphError as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True, "id": row["id"], "name": row["name"],
                               "key": row["id"], "graphs": graphbook.listing()})

        if p == "/api/tokens":
            return self._tokens_api("POST", raw)

        if p.startswith("/api/tokens/") and p.endswith("/label"):
            tid = urllib.parse.unquote(p[len("/api/tokens/"):-len("/label")].strip("/"))
            a = self.A or self._load_auth()
            if a is None or not a.enabled:
                return self._json({"error": "还没有用户"}, 403)
            try:
                one = a.rename_token(tid, str(body.get("label") or ""))
            except AuthError as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True, "id": one["id"], "label": one["label"]})

        if p == "/api/endpoints":
            try:
                one = eps.upsert(body.get("endpoint") if isinstance(body.get("endpoint"), dict)
                                 else body)
                return self._json({"ok": True, "id": one["id"], "endpoints": eps.public()})
            except eps.EndpointError as e:
                return self._json({"error": str(e)}, 400)

        if p.startswith("/api/endpoints/") and p.endswith("/test"):
            eid = urllib.parse.unquote(p[len("/api/endpoints/"):-len("/test")].strip("/"))
            try:
                return self._json(eps.probe(eid))
            except eps.EndpointError as e:
                return self._json({"error": str(e)}, 400)

        if p.startswith("/api/endpoints/") and p.endswith("/default"):
            eid = urllib.parse.unquote(p[len("/api/endpoints/"):-len("/default")].strip("/"))
            try:
                if not eps.set_default(eid):
                    return self._json({"error": f"没有可改的端点 {eid}（config.toml 里那条是只读的）"}, 400)
                return self._json({"ok": True, "endpoints": eps.public()})
            except eps.EndpointError as e:
                return self._json({"error": str(e)}, 400)

        if p == "/api/mt-endpoints":
            try:
                mt_eps.upsert(body.get("endpoint") if isinstance(body.get("endpoint"), dict)
                              else body)
                return self._json({"ok": True, "endpoints": mt_eps.public()})
            except mt_eps.MTEndpointError as e:
                return self._json({"error": str(e)}, 400)

        if p.startswith("/api/mt-endpoints/") and p.endswith("/default"):
            eid = urllib.parse.unquote(p[len("/api/mt-endpoints/"):-len("/default")].strip("/"))
            try:
                mt_eps.set_default(eid)
                return self._json({"ok": True, "endpoints": mt_eps.public()})
            except mt_eps.MTEndpointError as e:
                return self._json({"error": str(e)}, 400)

        if p == "/api/user/password":
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return self._json({"error": "bad json"}, 400)
            a = self.A or self._load_auth()
            if a is None or not a.enabled:
                return self._json({"error": "还没有用户"}, 403)
            # 旧口令必验：会话被别的标签页/设备看着、或 cookie 落到不对的人手里时，
            # 「改口令」就是改这个账号本身。只靠“已登录”不够。
            if not a.verify_password(a.user, str(body.get("old") or "")):
                return self._json({"error": "旧口令不对"}, 400)
            try:
                a.set_password(str(body.get("password") or ""))
            except AuthError as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True, "note": "口令已改（已登录的会话不会掉线）"})

        if p == "/api/schedule" or p.startswith("/api/schedule/"):
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                return self._json({"error": "bad json"}, 400)
            rest = p[len("/api/schedule/"):].strip("/") if p != "/api/schedule" else ""
            # `/api/schedule/preview`（单图模式，路径里没有图 id）
            # 和 `/api/schedule/<id>/preview` 都算预览，其余是「设置节奏」
            if rest == "preview":
                want_preview, target = True, ""
            elif rest.endswith("/preview"):
                want_preview, target = True, rest[:-len("/preview")].strip("/")
            else:
                want_preview, target = False, rest
            try:
                gpath = graphbook.path_of(target) if target else self.graph_path
            except graphbook.GraphError as e:
                return self._json({"error": str(e)}, 404)
            if gpath is None:
                return self._json({"error": self.graph_error or "没有可用的图"}, 500)
            if "paused" in body:            # 暂停/继续：只写 false 时删掉这一行
                try:
                    tomledit.set_graph_meta(gpath, {"paused": True if body["paused"] else None})
                except tomledit.TomlEditError as e:
                    return self._json({"error": str(e)}, 400)
                return self._json({"ok": True, "paused": bool(body["paused"]),
                                   "schedule": schedule.plan()})
            raw = str(body.get("rhythm") if "rhythm" in body
                      else (body.get("cron") or body.get("every") or "")).strip()
            if want_preview:
                # 只是算「接下来几次什么时候跑」，不写盘：改动还没保存时也要能预览
                tz = schedule.tz_of(Graph.load(gpath).meta or {})
                return self._json(schedule.preview(raw, tz=tz))
            try:
                kind, value = schedule.parse_rhythm(raw)
                # 一个输入框收两种写法：写进哪个键、另一个键就删掉
                tomledit.set_graph_meta(gpath, {
                    "every": value if kind == "every" else None,
                    "cron": value if kind == "cron" else None})
            except (schedule.ScheduleError, tomledit.TomlEditError) as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True, "kind": kind, "rhythm": value,
                               "schedule": schedule.plan()})

        if p == "/api/graphs":
            try:
                return self._graphs_api("POST", json.loads(raw or b"{}"))
            except json.JSONDecodeError:
                return self._json({"error": "bad json"}, 400)

        if p == "/api/sources/probe":
            res = self._probe(body.get("url") or "")
            return self._json(res, 400 if res.get("error") else 200)

        if p == "/api/run":
            # 可以显式指定跑哪张图（图册、脚本没有「当前图」）；不传就用当前图
            gid = str(body.get("graph") or "").strip() or self.graph_id
            if not gid:
                return self._json({"error": "没有指定要跑的图"}, 400)
            lk = schedule.lock_for(gid)          # 每张图一把：别的图不该被挡住
            if not lk.acquire(blocking=False):
                return self._json({"error": f"图 {gid} 已有一次运行在跑",
                                   "running": True}, 409)
            tracker = None
            try:
                from .runner import run_graph
                g = Graph.load(graphbook.path_of(gid))
                show = labels.graph_labels(g)          # 进度、日志、画布同一套名字
                tracker = prog.start(gid, [(nid, g.nodes[nid].type, show[nid])
                                           for nid in g.topo()])
                logs: list[str] = []
                t0 = time.time()
                res = run_graph(graphbook.path_of(gid), log=logs.append, progress=tracker,
                                labels=show)
                prog.close(tracker, "done")
                return self._json({
                    "ok": True, "seconds": round(time.time() - t0, 1),
                    "logs": logs[-40:],
                    "metrics": [m.as_dict() for m in res["metrics"]],
                })
            except Exception as e:
                prog.close(tracker, "error")
                return self._json({"error": f"{type(e).__name__}: {e}"}, 500)
            finally:
                lk.release()


        if not self._need_graph():
            return

        if p == "/api/nodes/params" and self.command == "POST":
            ids = body.get("ids") if isinstance(body.get("ids"), list) else []
            updates = body.get("params") if isinstance(body.get("params"), dict) else {}
            if not ids or not updates:
                return self._json({"error": "需要 ids 和 params"}, 400)

            def apply_params():
                g = Graph.load(self.graph_path)
                updated, skipped = [], []
                for nid in ids:
                    n = g.nodes.get(nid)
                    if n is None:
                        skipped.append({"id": nid, "why": "没有这个节点"})
                        continue
                    cls = REGISTRY[n.type]
                    props = cls.SCHEMA.get("properties") or {}
                    missing = [k for k in updates if k not in props]
                    if missing:
                        skipped.append({"id": nid, "why": f"没有参数 {', '.join(missing)}"})
                        continue
                    # 指向节点的参数要按「这个节点的上游」校验，批量设置也不能绕过
                    bad = ""
                    for key in getattr(cls, "REF_PARAMS", ()):
                        if key not in updates:
                            continue
                        want = str(updates.get(key) or "").strip()
                        if want and want not in {x for x, _ in ref_candidates(g, nid, key)}:
                            bad = f"{key} 指向上游的节点"
                            break
                    if bad:
                        skipped.append({"id": nid, "why": bad})
                        continue
                    try:
                        coerce_params(n.type, {**n.params, **updates}, cls.SCHEMA)
                    except (ValueError, TypeError) as e:
                        skipped.append({"id": nid, "why": str(e)})
                        continue
                    tomledit.set_params(self.graph_path, nid, updates)
                    updated.append(nid)
                # 0 个成功也回 200：批量操作里「为什么没设置上」比一个 400 有用，
                # 前端会把 skipped 的名单和原因直接列出来。
                return {"updated": updated, "skipped": skipped}
            return self._edit(apply_params)

        if p == "/api/nodes/delete" and self.command == "POST":
            ids = body.get("ids") if isinstance(body.get("ids"), list) else []
            if not ids:
                return self._json({"error": "需要 ids"}, 400)

            def apply_delete():
                g = Graph.load(self.graph_path)
                removed, dependents = [], []
                for nid in ids:
                    if nid not in g.nodes:
                        continue
                    dependents += tomledit.delete_node(self.graph_path, nid)
                    removed.append(nid)
                if not removed:
                    raise ValueError("没有可删除的节点")
                return {"removed": removed, "dependents": sorted(set(dependents))}
            return self._edit(apply_delete)

        if p.startswith("/api/node/") and p.endswith("/cache"):
            node_id = p[len("/api/node/"):-len("/cache")].strip("/")
            try:
                g = Graph.load(self.graph_path)
            except (OSError, ValueError) as e:
                return self._json({"error": str(e)}, 400)
            if node_id not in g.nodes:
                return self._json({"error": f"没有节点 {node_id}"}, 404)
            cleared = Derive(data("derive.sqlite")).clear_node(node_id)
            return self._json({"ok": True, "cleared": cleared})

        if p.startswith("/api/node/") and p.endswith("/fetch"):
            return self._fetch_source(p[len("/api/node/"):-len("/fetch")].strip("/"))

        if p == "/api/node" and self.command == "POST":
            node_type = body.get("type") or ""
            inputs = body.get("inputs") or []
            cls = REGISTRY.get(node_type)
            if cls is None:
                return self._json({"error": f"未知节点类型 {node_type}"}, 400)
            if issubclass(cls, Source):
                # 源没有上游。画布「在选中的节点后面加」会把当前选中的那个带进 inputs，
                # 于是画出一条「推送入口 → 新 RSS 源」的假线：运行时被忽略，
                # 但拓扑深度、entries_in、派生链的哈希都会跟着这个不存在的上游变。
                inputs = []

            def create():
                g = Graph.load(self.graph_path)
                # id 只有一种生成方式。想指定 id 就去手改 TOML（那是你的文件，系统不拦）
                nid = _new_node_id(g)
                params = {**_default_params(cls), **(body.get("params") or {})}
                name = str(body.get("name") or "").strip()

                # 上游是谁都能接：每个节点本身就能被订阅，没有「出口」这种终点
                coerce_params(node_type, params, cls.SCHEMA)
                tomledit.add_node(self.graph_path, nid, node_type, inputs, params, name=name)
                return {"id": nid, "name": name}
            return self._edit(create)

        if p.startswith("/api/node/") and p.endswith("/name"):
            node_id = p[len("/api/node/"):-len("/name")].strip("/")

            def rename():
                g = Graph.load(self.graph_path)
                if node_id not in g.nodes:
                    raise ValueError(f"没有节点 {node_id}")
                _guard_local(g, node_id)
                tomledit.set_node_name(self.graph_path, node_id, str(body.get("name") or ""))
                return {"id": node_id, "name": str(body.get("name") or "").strip()}
            return self._edit(rename)

        if p.startswith("/api/node/") and p.endswith("/rename"):
            # id 是身份：`inputs` / `body_from` / layout / preview / 缓存键都指着它。
            # 「想改个名」这条需求由 name 承担，所以这里直接拒，并说清去哪儿改。
            return self._json({"error": "节点 id 是系统生成的、不能改。想改名字用 name"
                                        "（侧栏「改名字」）"}, 400)

        if p.startswith("/api/node/") and p.endswith("/fetch"):
            node_id = p[len("/api/node/"):-len("/fetch")].strip("/")
            return self._fetch_source(node_id)

        if p.startswith("/api/node/") and p.endswith("/params"):
            node_id = p[len("/api/node/"):-len("/params")].strip("/")
            updates = body.get("params") if isinstance(body.get("params"), dict) else body

            def apply():
                g = Graph.load(self.graph_path)
                node = g.nodes.get(node_id)
                if node is None:
                    raise ValueError(f"没有节点 {node_id}")
                _guard_local(g, node_id)
                if "source_id" in updates:
                    # 界面上它标着「自动 · 不可改」，服务端也得认这条：
                    # entry_id 由 source_id 算出来，改了等于换一个源，历史条目全成孤儿。
                    raise ValueError(
                        "source_id 是数据的身份（条目 id 由它算），不能改——改了历史就断了。"
                        "要换源请新建一个节点；真要换就在图的 TOML 里手改")
                cls = REGISTRY[node.type]
                coerce_params(node.type, {**node.params, **updates}, cls.SCHEMA)
                for key in getattr(cls, "REF_PARAMS", ()):
                    if key not in updates:
                        continue
                    want = (updates.get(key) or "").strip()
                    allowed = {x: name for x, name in ref_candidates(g, node_id, key)}
                    if want and want not in allowed:
                        hint = "、".join(f"{name}（{x}）" for x, name in allowed.items()) or "（它没有上游）"
                        raise ValueError(f"{key} 要指向上游的某个节点，能选的是：{hint}")
                for k in updates:
                    if k not in (cls.SCHEMA.get("properties") or {}):
                        raise ValueError(f"{node.type} 没有参数 {k}")
                set_params(self.graph_path, node_id, updates)
                return {"updated": sorted(updates)}
            return self._edit(apply)

        if p == "/api/edge":
            src, dst = body.get("from"), body.get("to")
            if not src or not dst:
                return self._json({"error": "需要 from / to"}, 400)

            def link():
                g = Graph.load(self.graph_path)
                _guard_local(g, src, dst)          # 片段里的节点不归这张图管
                return {"inputs": tomledit.add_edge(self.graph_path, src, dst)}
            return self._edit(link)

        if p == "/api/layout":
            try:
                path = graphbook.save_layout(self.graph_id, body)
            except graphbook.GraphError as e:
                return self._json({"error": str(e)}, 400)
            return self._json({"ok": True, "saved": str(path)})

        return self._json({"error": "not found"}, 404)


def _payload_of(row: dict, node_id: str) -> dict:
    """这个节点自己的产物；摘要节点没有正文，别退回英文原文。"""
    derived = row.get("derived") or {}
    return derived.get(node_id) or {}


def _excerpt(row: dict, node_id: str, n: int = 90) -> str:
    from .blocks import plain
    d = _payload_of(row, node_id)
    if d.get("summary"):
        text = " ".join(str(d["summary"]).split())
        return text[:n] + ("…" if len(text) > n else "")
    body = d.get("body_html") or row.get("body") or ""
    text = " ".join(plain(body).split())
    return text[:n] + ("…" if len(text) > n else "")


def _display_title(row: dict, node_id: str) -> str:
    """标题：自己那份 → 上游任一带标题的产物（通常是译文）→ 原文标题。"""
    d = _payload_of(row, node_id)
    if d.get("title"):
        return d["title"]
    for payload in (row.get("derived") or {}).values():
        if payload.get("title") and payload.get("body_html"):
            return payload["title"]
    return row["title"]





def _feed_updated(ents: list[dict]):
    """feed 级 `<updated>`：取条目里最新的那个，**不用 now**。

    用 now 的话每次请求正文都不一样：ETag 永远变、阅读器每次都得重下全文。
    条目没变，feed 的 updated 就不该变。
    """
    import datetime as dt

    return max((e.get("updated") or e["published"] for e in ents),
               default=dt.datetime.now(dt.UTC))


def _node_atom(graph_id: str, node_id: str, graph_name: str, rows: list[dict], base: str,
               show: str = "", formal: bool = False, params: dict | None = None) -> bytes:
    """节点的现场 feed。

    `formal=False`（默认）：中间节点的调试快照，副标题明说「不是正式发布的 feed」。
    `formal=True`：`sink.*` 节点，标题/副标题取自节点参数——和它落盘的那份一模一样。
    """
    from .emit import NODE_SUBTITLE, atom_feed, feed_icon, feed_meta

    ents = [_row_render(r, node_id) for r in rows]
    ents.sort(key=lambda r: r["published"], reverse=True)
    if formal:
        from .nodes.sink_rss import SinkRSS
        title = SinkRSS.feed_title(graph_name, params or {})
        subtitle = SinkRSS.feed_subtitle(params or {})
    else:
        title = f"{graph_name} · {show or node_id}"
        subtitle = NODE_SUBTITLE
    meta = feed_meta(title=title, base=base, graph_id=graph_id, node_id=node_id,
                     icon=feed_icon(ents))
    xml = atom_feed(meta["title"], meta["page_link"], meta["self_link"], ents,
                    _feed_updated(ents), subtitle=subtitle)
    return xml.encode("utf-8")


def _node_json(graph_id: str, node_id: str, graph_name: str, rows: list[dict], base: str,
               show: str = "", formal: bool = False, params: dict | None = None) -> bytes:
    """`_node_atom` 的 JSON 版：同样的标题、副标题、条目，只是格式不同。"""
    from .emit import NODE_SUBTITLE, feed_icon, feed_meta, json_feed

    ents = [_row_render(r, node_id) for r in rows]
    ents.sort(key=lambda r: r["published"], reverse=True)
    if formal:
        from .nodes.sink_rss import SinkRSS
        title = SinkRSS.feed_title(graph_name, params or {})
        subtitle = SinkRSS.feed_subtitle(params or {})
    else:
        title = f"{graph_name} · {show or node_id}"
        subtitle = NODE_SUBTITLE
    meta = feed_meta(title=title, base=base, graph_id=graph_id, node_id=node_id,
                     icon=feed_icon(ents))
    return json_feed(meta, ents, subtitle).encode("utf-8")


def _origin(h) -> str:
    """没配站点 baseURL 时按请求头推一个：反代必须给对 X-Forwarded-Proto / Host。

    这是**兜底**，不是正式方案：一旦前面有反代，猜错就会把 http 地址写进 feed，
    所以配了 base_url 就永远用配置那份。
    """
    def first(name: str, default: str) -> str:
        return (h.headers.get(name) or default).split(",")[0].strip() or default
    proto = first("X-Forwarded-Proto", "http")
    host = first("X-Forwarded-Host", h.headers.get("Host") or "127.0.0.1")
    return f"{proto}://{host}".rstrip("/")


def serve(port: int = 8789, graph: str = "", host: str = "127.0.0.1",
          scheduler: bool = True) -> None:
    if graph:
        Handler.graph_path = pathlib.Path(graph).expanduser().resolve()
        set_root(graphbook.root_of(Handler.graph_path))
    else:
        set_root(root())
        Handler.graph_path = None          # 每次请求按 /graph/<id>/ 解析
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"[serve] http://{host}:{port}/", flush=True)
    try:
        known = graphbook.listing()
    except graphbook.GraphError as e:
        known = []
        print(f"[serve] ！{e}")
    for g in known:
        print(f"[serve]   {g['id']:<10}{g['title']:<22}"
              f"{g['nodes']:>3} 个节点  /graph/{g['id']}/", flush=True)
    if known:
        print("[serve] 首页 = 图册 / · 画布 /graph/<id>/（订阅 /feeds，设置 /settings）",
              flush=True)
    try:
        a = Auth.load(data("auth.json"))
    except AuthError as e:
        print(f"[serve] ！auth.json 读不得（{e}）：所有请求都会被拒")
        a = None
    if a is None or not a.enabled:
        # 不喷这句，最常见的故障就是「以为开了鉴权，其实外面谁都能推能读」
        print("[serve] ！还没有用户：只允许**本机直连**（反代/外网一律 403）。"
              "要远程用就先跑 `feedgraph user set <名字>`，再 `feedgraph token add <设备名>`",
              flush=True)
    else:
        print(f"[serve] 鉴权已开：user={a.user} 令牌 {len(a.tokens())} 条；"
              f"/feed 需要 ?token=…，/api 接受 cookie 或 Bearer")
    site_base = site.base_url()
    if site_base:
        print(f"[serve] 站点地址：{site_base}（来自 {site.source()}）"
              "——feed 自链接、落地页、订阅地址都用它拼", flush=True)
    else:
        print("[serve] ！站点 baseURL 没配：feed 里的绝对链接只有路径、没有域名（阅读器多半不认）。"
              f"写到 config.toml 的 [site] base_url，或设 {site.ENV}", flush=True)
    if site.problem():
        print(f"[serve] ！{site.problem()}", flush=True)
    if host != "127.0.0.1":
        print(f"[serve] ！绑在 {host}：请放在反代后面终结 TLS，否则 cookie 和令牌会明文上网")
    if scheduler:
        rows = [r for r in schedule.plan() if r.get("kind")]
        if rows:
            print("[serve] 定时（[graph] 的 every / cron 说了算；--no-schedule 可关）：", flush=True)
            for r in rows:
                print(f"[serve]   {r['id']:<16}{r['rhythm_text']:<22}"
                      f"上次 {(r['last'] or '从未')[:16]}  下次 {r['next_text'] or '马上'} {r['tz']}",
                      flush=True)
        else:
            print("[serve] 没有图声明节奏，定时器空转（在图册首页里填「每」）", flush=True)
        schedule.Scheduler(log=lambda m: print(m, flush=True)).start()
    srv.serve_forever()

