"""跑一趟图。CLI、画布的「运行」、定时器都走这一个入口。

**一次 run 就是整趟重放**：拓扑序把每个节点走一遍，靠派生缓存跳过算过的。
所以「多久跑一次」跟成本关系不大，跟「窗口里有多少条没缓存」关系很大。
这也是这里不需要任务队列的原因——重跑是安全的。
"""
from __future__ import annotations

import datetime as dt
import pathlib

from .derive import Derive
from .graph import Graph, run
from .labels import graph_labels
from .paths import data


def run_graph(graph_path: pathlib.Path | str, now: dt.datetime | None = None,
              log=print, overrides: dict[str, dict] | None = None,
              progress=None, labels: dict[str, str] | None = None) -> dict:
    g = Graph.load(graph_path)
    dr = Derive(data("derive.sqlite"))
    now = now or dt.datetime.now(dt.UTC)
    res = run(g, dr, now, log=log, overrides=overrides,
              preview_dir=data("preview") / g.id, progress=progress,
              labels=labels if labels is not None else graph_labels(g))
    return {"graph": g, "id": g.id, "name": g.name, "metrics": res["metrics"],
            "results": res["results"], "now": now}
