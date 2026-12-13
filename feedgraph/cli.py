"""CLI：一条命令跑一整张图。

    python -m feedgraph run --graph graphs/daily.toml
    python -m feedgraph run --set zh.model=gpt-4o-mini      # 只改这一轮，不碰文件
    python -m feedgraph show --graph graphs/daily.toml        # 拓扑与参数
    python -m feedgraph dump --graph graphs/daily.toml --node zh   # 看某节点的产物
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys

import feedgraph.nodes  # noqa: F401,E402  注册全部节点

from .derive import Derive
from .graph import Graph, format_metrics, run
from .graphs import root_of as _graphs_root
from .labels import graph_labels
from .node import REGISTRY
from .paths import data, root, set_root


def _now(s: str | None) -> dt.datetime:
    if not s:
        return dt.datetime.now(dt.UTC)
    t = dt.datetime.fromisoformat(s)
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def _resolve_node(graph: Graph, want: str) -> str:
    """`--node` / `--set` 收 id，也收画布上显示的名字（id 是生成的一串，没人记得住）。"""
    if want in graph.nodes:
        return want
    hits = [nid for nid, name in graph_labels(graph).items() if name == want]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SystemExit(f"{want!r} 撞上了 {len(hits)} 个节点，请用 id：{', '.join(hits)}")
    raise SystemExit(f"没有节点 {want}（现有: {', '.join(graph.nodes)}）")


def _overrides(pairs: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for p in pairs:
        left, _, val = p.partition("=")
        if "." not in left:
            raise SystemExit(f"--set 需要 node.key=value，收到 {p}")
        nid, key = left.split(".", 1)
        try:
            parsed = json.loads(val)
        except json.JSONDecodeError:
            parsed = val
        out.setdefault(nid, {})[key] = parsed
    return out


def _password(prompt: str) -> str:
    """终端里隐藏输入；非终端（管道/CI）就直接读一行，方便脚本。"""
    import getpass
    if sys.stdin.isatty():
        first = getpass.getpass(prompt)
        if first != getpass.getpass("再输一次："):
            raise SystemExit("两次不一致")
        return first
    return sys.stdin.readline().rstrip("\n")


def _auth_cmd(a) -> int:
    from .auth import Auth, AuthError

    path = data("auth.json")
    try:
        au = Auth.load(path)
        if a.cmd == "user":
            if a.action == "show":
                if not au.enabled:
                    print("还没有用户：`feedgraph user set <名字>`")
                else:
                    print(f"用户：{au.user}（建于 {au.d['user']['created']}）")
                    print(f"令牌：{len(au.tokens())} 条可用 / {len(au.d['tokens'])} 条共")
                return 0
            if not a.name:
                raise AuthError("要一个用户名：`feedgraph user set <名字>`")
            if a.action == "rename":
                au.rename_user(a.name)
                print(f"用户名改成 {a.name} 了（口令没变；已登录的会话会失效）")
                return 0
            pw = _password("口令：")
            if a.action == "set":
                au.set_user(a.name, pw)
                print(f"已设用户 {a.name}。现在所有入口都要登录了。")
                print("下一步：`feedgraph token add 手机`")
            else:
                au.set_password(pw)
                print("口令已改（已登录的会话不会掉线）")
            return 0

        if a.action == "add":
            tid, token = au.add_token(a.value)
            print(f"已创建令牌 {tid}（{a.value or '未命名'}）—— 只显示这一次：")
            print()
            print(f"  {token}")
            print()
            print("  订阅：https://<你的域名>/feed/<图 id>/<出口节点 id>.atom?token=<token>")
            print("        （地址在 /feeds 页直接复制，不用记）")
            return 0
        if a.action == "list":
            rows = au.tokens()
            if not rows:
                print("还没有令牌：先用子命令 `token add <设备名>` 建一条")
            for t in rows:
                print(f"{t['id']}  {t['label']:<12} 建于 {t['created']}  "
                      f"最后使用 {t.get('last_used') or '从未'}")
            return 0
        if not a.value:
            raise AuthError("要一个令牌 id（或备注名）：`feedgraph token rm <id>`")
        gone = au.delete_token(a.value)
        if gone is None:
            raise AuthError(f"没有这个令牌：{a.value}")
        print(f"已删除 {gone['id']}（{gone.get('label') or '未命名'}）—— 用它连着的设备立刻失效")
        return 0
    except AuthError as e:
        print(f"失败：{e}", file=sys.stderr)
        return 2


def _graph_cmd(a) -> int:
    from . import graphs

    try:
        if a.action == "list":
            rows = graphs.listing()
            if not rows:
                print(f"还没有图：`feedgraph graph new 每日摘要`（{graphs.graphs_dir()}）")
            for g in rows:
                print(f"{g['id']:<10}{g['title']:<20}{g['nodes']:>3} 个节点")
            return 0

        if a.action == "new":
            if not a.value:
                raise graphs.GraphError("要一个名字：`feedgraph graph new 每日摘要`")
            p = graphs.create(a.value)
            row = graphs.resolve(p.stem)
            print(f"建好了 {p.name}：name = {row['name']}  id = {row['id']}")
            print(f"打开 /graph/{row['id']}/")
            return 0

        if a.action == "cp":
            if not a.value:
                raise graphs.GraphError("要一个源：`feedgraph graph cp daily --name 每日`")
            p = graphs.duplicate(a.value, a.name)
            row = graphs.resolve(p.stem)
            print(f"复制到 {p.name}：name = {row['name']}  id = {row['id']}")
            return 0

        if a.action == "set":
            if not a.value:
                raise graphs.GraphError("要一个 id：`feedgraph graph set <id> --name 周报`")
            if not a.name:
                raise graphs.GraphError("要给 --name")
            row = graphs.set_meta(a.value, name=a.name)
            print(f"{row['id']}：name = {row['name']}")
            return 0

        if not a.value:
            raise graphs.GraphError("要一个 id：`feedgraph graph rm <id>`")
        if not graphs.delete(a.value):
            raise graphs.GraphError(f"没有这张图：{a.value}")
        print(f"删掉了 {a.value}（日志与派生缓存不动）")
        return 0
    except (graphs.GraphError, ValueError) as e:
        print(f"失败：{e}", file=sys.stderr)
        return 2


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="feedgraph")
    ap.add_argument("--now", help="ISO 时间，固定窗口用于对账")
    ap.add_argument("--graph", dest="graph_global", default=None,
                    help="图文件路径（也可以写在子命令后面）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run")
    r.add_argument("--graph", default=None)
    r.add_argument("--set", action="append", default=[], metavar="NODE.KEY=VALUE")
    r.add_argument("--quiet", action="store_true")

    s = sub.add_parser("show")
    s.add_argument("--graph", default=None)

    c = sub.add_parser("cost", help="每个节点累计花了多少 token / 跑了多少次")
    c.add_argument("--graph", default=None)

    so = sub.add_parser("sources", help="每个源上次抓取成没成、连续失败几次")
    so.add_argument("--graph", default=None)

    ca = sub.add_parser("cache", help="派生缓存：清掉后下次运行重新算")
    ca.add_argument("action", choices=["clear"])
    ca.add_argument("--node", default="", help="只清这个节点；省略 = 整张图")
    ca.add_argument("--graph", default=None)

    d = sub.add_parser("dump")
    d.add_argument("--graph", default=None)
    d.add_argument("--node", required=True)
    d.add_argument("--entry", default="")

    pb = sub.add_parser("publish", help="把某个节点的产出落成静态文件（atom + 可读页）")
    pb.add_argument("--graph", default=None)
    pb.add_argument("--node", required=True, help="发布哪个节点（跑过的才有的发）")

    sv = sub.add_parser("serve")
    sv.add_argument("--graph", default=None,
                    help="可选：只服务这一张图（默认按 /graph/<id>/ 服务图册里的全部）")
    sv.add_argument("--port", type=int, default=8789)
    sv.add_argument("--no-schedule", dest="schedule", action="store_false",
                    help="不起定时器（只服务页面与手动运行）")
    sv.add_argument("--host", default="127.0.0.1",
                    help="默认只绑本机；放反代后面用 0.0.0.0（记得终结 TLS）")

    us = sub.add_parser("user", help="单用户登录：设置口令")
    us.add_argument("action", choices=["set", "passwd", "show", "rename"])
    us.add_argument("name", nargs="?", default="")

    gb = sub.add_parser("graph", help="图册：一张图一个文件")
    gb.add_argument("action",
                    choices=["list", "new", "rm", "cp", "set"])
    gb.add_argument("value", nargs="?", default="",
                    help="new 时是名字；cp/set/rm 时是 id")
    gb.add_argument("--name", default="", help="cp 时的新名字")
    gb.add_argument("--dry-run", dest="dry_run", action="store_true", help="只看不改")

    tk = sub.add_parser("token", help="令牌：给机器用（API 推送、RSS 阅读器）")
    tk.add_argument("action", choices=["add", "list", "rm", "revoke"])
    tk.add_argument("value", nargs="?", default="", help="add 时是备注名，rm 时是 id")

    op = sub.add_parser("opml", help="OPML 批量导入/导出订阅源")
    op.add_argument("action", choices=["import", "export"])
    op.add_argument("file", nargs="?", default="", help="import 读这个文件（省略 = stdin）")
    op.add_argument("--graph", default=None)
    op.add_argument("--out", default="", help="export 写到这个文件（省略 = stdout）")

    fd = sub.add_parser("feed", help="从网页找 feed 地址")
    fd.add_argument("action", choices=["find"])
    fd.add_argument("url")

    a = ap.parse_args(argv)
    explicit_graph = getattr(a, "graph", None) or getattr(a, "graph_global", None)
    now = _now(getattr(a, "now", None))

    # 根目录：显式 --graph 时跟着它走；否则交给 paths.root()（它认 FG_ROOT，也向上找 graph.toml / graphs/）
    if explicit_graph:
        a.graph = str(pathlib.Path(explicit_graph).expanduser().resolve())
        set_root(_graphs_root(a.graph))
    else:
        set_root(root())
        # 没给 --graph：只有需要「某一张图」的子命令才去挑，而且只在一张图时才替用户选
        from . import graphs as _graphs
        a.graph = ""
        if a.cmd in ("run", "show", "dump", "publish", "opml", "cost", "cache",
                     "sources"):
            try:
                a.graph = str(_graphs.path_of(_graphs.default_id()))
            except _graphs.GraphError as e:
                print(str(e), file=sys.stderr)
                return 2

    if a.cmd == "serve":
        from .serve import serve
        serve(a.port, explicit_graph or "", a.host, a.schedule)
        return 0

    if a.cmd in ("user", "token"):
        return _auth_cmd(a)

    if a.cmd == "graph":
        return _graph_cmd(a)


    if a.cmd == "publish":
        from .publish import publish
        try:
            rep = publish(a.graph, a.node, now=now)
        except ValueError as e:
            print(f"发布不了：{e}", file=sys.stderr)
            return 2
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0

    if a.cmd == "feed":
        from .discovery import DiscoveryError, discover

        try:
            rep = discover(a.url)
        except DiscoveryError as e:
            print(f"没找到：{e}", file=sys.stderr)
            return 2
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0

    if a.cmd == "opml":
        from . import opml as opml_mod
        from . import tomledit
        from .contract import canonical_url
        from .ids import new_node_id

        try:
            if a.action == "import":
                # 一个源一个节点才是对的形状：OPML 拉平之后灌进**一个**清单节点，
                # 而不是建 N 个 source.rss（62 个方块读不出形状，抓取还是串行的）。
                text = (pathlib.Path(a.file).read_text(encoding="utf-8")
                        if a.file and a.file != "-" else sys.stdin.read())
                rows = opml_mod.parse(text)
                g = Graph.load(a.graph)
                have = {canonical_url(x["url"]) for x in opml_mod.sources_of(g)}
                keep, skipped = [], []
                for row in rows:
                    key = canonical_url(row["url"])
                    if not key or key in have:
                        skipped.append(row["url"])
                        continue
                    have.add(key)
                    keep.append(row["url"])
                nid = ""
                if keep:
                    nid = new_node_id()
                    tomledit.add_node(a.graph, nid, "source.rsslist", [],
                                      {"urls": keep}, name="OPML 清单")
                rep = {"graph": g.id, "added": len(keep), "skipped": len(skipped),
                       "node": nid, "urls": keep, "skipped_urls": skipped}
            else:
                g = Graph.load(a.graph)
                rows = opml_mod.sources_of(g, graph_labels(g))
                xml = opml_mod.build(rows, title=f"{g.name} · 订阅源")
                if a.out:
                    pathlib.Path(a.out).write_text(xml, encoding="utf-8")
                    rep = {"graph": g.id, "written": a.out, "sources": len(rows)}
                else:
                    print(xml)
                    return 0
        except (ValueError, OSError) as e:
            print(f"OPML 失败：{e}", file=sys.stderr)
            return 2
        print(json.dumps(rep, ensure_ascii=False, indent=1))
        return 0

    if a.cmd == "show":
        g = Graph.load(a.graph)
        show = graph_labels(g)
        for nid in g.topo():
            n = g.nodes[nid]
            print(f"{show[nid]:<14}{nid:<10}{n.type:<16}"
                  f"inputs={','.join(n.inputs) or '-':<16} params={n.params}")
        print("\n已注册节点:", ", ".join(sorted(REGISTRY)))
        return 0

    if a.cmd == "sources":
        from .fetch import read_state
        from .nodes.source_rss import rss_source_id

        g = Graph.load(a.graph)
        show = graph_labels(g)
        head = (f"{'source':<16}{'id':<10}{'status':<20}{'items':>6}{'fail':>5}"
                f"  {'last_fetch':<20}url")
        print(head)
        print("-" * len(head))
        for nid, n in g.nodes.items():
            if n.type != "source.rss":
                continue
            url = (n.params.get("url") or "").strip()
            st = read_state(data("state"), rss_source_id(url)) if url else {}
            paused = st.get("paused_until") or ""
            status = st.get("last_status") or "never"
            if paused:
                status += " / paused"
            name = show.get(nid) or nid
            print(f"{name[:14]:<16}{nid:<10}{status[:20]:<20}"
                  f"{int(st.get('last_items') or 0):>6}{int(st.get('fail_streak') or 0):>5}"
                  f"  {(st.get('last_fetch') or '-')[:19]:<20}{url}")
        return 0

    if a.cmd == "cache":
        if a.action != "clear":
            return 2
        g = Graph.load(a.graph)
        dr = Derive(data("derive.sqlite"))
        if a.node:
            nid = _resolve_node(g, a.node)
            cleared = {nid: dr.clear_node(nid)}
        else:
            cleared = {nid: dr.clear_node(nid) for nid in g.nodes}
        total = sum(cleared.values())
        print(json.dumps({"graph": g.id, "cleared": cleared, "total": total},
                         ensure_ascii=False, indent=1))
        return 0

    if a.cmd == "cost":
        g = Graph.load(a.graph)
        show = graph_labels(g)
        tot = Derive(data("derive.sqlite")).totals(g.id)
        head = f"{'node':<16}{'id':<10}{'runs':>6}{'tok_in':>12}{'tok_out':>12}{'secs':>10}  last"
        print(head)
        print("-" * len(head))
        sums = [0, 0, 0, 0.0]
        for nid in g.topo():
            t = tot.get(nid)
            name = show.get(nid) or nid
            if not t:
                print(f"{name[:14]:<16}{nid:<10}{0:>6}{0:>12}{0:>12}{0.0:>10}  -")
                continue
            sums[0] += t["runs"]
            sums[1] += t["tokens_in"]
            sums[2] += t["tokens_out"]
            sums[3] += t["seconds"]
            print(f"{name[:14]:<16}{nid:<10}{t['runs']:>6}{t['tokens_in']:>12}"
                  f"{t['tokens_out']:>12}{t['seconds']:>10.1f}  {t['last'][:19]}")
        print("-" * len(head))
        print(f"{'合计':<16}{'':<10}{sums[0]:>6}{sums[1]:>12}{sums[2]:>12}{sums[3]:>10.1f}")
        return 0

    if a.cmd == "dump":
        g = Graph.load(a.graph)
        dr = Derive(data("derive.sqlite"))
        res = run(g, dr, now, log=lambda m: None, labels=graph_labels(g))
        entries = res["results"][_resolve_node(g, a.node)]
        if a.entry:
            entries = [e for e in entries if e.id == a.entry]
        print(json.dumps([{"id": e.id, "title": e.title, "derived": e.derived}
                          for e in entries], ensure_ascii=False, indent=1)[:8000])
        return 0

    g = Graph.load(a.graph)
    dr = Derive(data("derive.sqlite"))
    log = (lambda m: None) if a.quiet else (lambda m: print(m, file=sys.stderr))
    over = _overrides(a.set)
    over = {_resolve_node(g, nid): kv for nid, kv in over.items()}
    res = run(g, dr, now, log=log, overrides=over,
              preview_dir=data("preview") / g.id, labels=graph_labels(g))
    print(format_metrics(res["metrics"], graph_labels(g)))
    tot = sum(m.tokens_in + m.tokens_out for m in res["metrics"])
    hits = sum(m.cache_hits for m in res["metrics"])
    miss = sum(m.cache_miss for m in res["metrics"])
    print(f"\n派生命中 {hits} · 重算 {miss} · tokens {tot}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
