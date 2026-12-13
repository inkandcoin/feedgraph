"""运行进度：一个进程内的登记簿。`run()` 往里写，画布轮询着读。

**为什么不改成异步任务队列**：`run()` 仍然是同步的、一趟跑完。这里只加一个「看得见」的窗口，
不动执行模型——所以这个对象是可丢的：进程重启它就没了，反正那次运行也没了。

三种状态够用：

    wait   还没轮到
    now    正在跑（带 done/total）
    done   跑完了（带秒数、进出条数）

`total = 0` 表示「不知道总数」（源节点要抓完才知道有多少条），画布那边显示成不定进度。
"""
from __future__ import annotations

import datetime as dt
import threading
import time

_LOCK = threading.Lock()
_CURRENT: dict[str, Progress] = {}


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


class Progress:
    def __init__(self, graph_id: str, plan: list[tuple]):
        """`plan` 是 `(节点 id, 类型)` 或 `(节点 id, 类型, 名字)`。

        名字只为了给人看：id 是生成的（`3f9a2c1b`），进度条上得显示 `name` 才有意义。
        后两样都可以缺，缺了界面上就退回 id。
        """
        self.graph_id = graph_id
        self.started = now_iso()
        self.t0 = time.time()
        self.status = "running"          # running | done | error
        self.error = ""
        self.current = ""
        self.nodes: list[dict] = [
            {"id": row[0], "type": row[1] if len(row) > 1 else "",
             "name": row[2] if len(row) > 2 else "",
             "state": "wait", "done": 0, "total": 0,
             "seconds": None, "entries_out": None}
            for row in plan
        ]

    # ---------------------------------------------------------------- 写
    def _node(self, node_id: str) -> dict | None:
        return next((n for n in self.nodes if n["id"] == node_id), None)

    def begin(self, node_id: str, total: int = 0) -> None:
        n = self._node(node_id)
        if n is None:
            return
        n.update(state="now", done=0, total=total, seconds=None)
        self.current = node_id

    def expect(self, node_id: str, total: int) -> None:
        """跑着跑着才知道总数（比如 reduce 要先分桶）。"""
        n = self._node(node_id)
        if n is not None:
            n["total"] = total

    def step(self, node_id: str, n: int = 1) -> None:
        node = self._node(node_id)
        if node is not None:
            node["done"] = min(node["done"] + n, node["total"]) if node["total"] else \
                node["done"] + n

    def finish(self, node_id: str, entries_out: int = 0, seconds: float = 0.0) -> None:
        n = self._node(node_id)
        if n is None:
            return
        n.update(state="done", seconds=round(seconds, 2), entries_out=entries_out)
        if n["total"] and not n["done"]:
            n["done"] = n["total"]
        self.current = ""

    def fail(self, node_id: str, error: str) -> None:
        n = self._node(node_id)
        if n is not None:
            n.update(state="now", seconds=None)
        self.status, self.error = "error", error

    def close(self, status: str = "done") -> None:
        if self.status == "running":
            self.status = status
        self.current = ""

    # ---------------------------------------------------------------- 读
    def snapshot(self) -> dict:
        return {
            "graph": self.graph_id,
            "status": self.status,
            "error": self.error,
            "started": self.started,
            "current": self.current,
            "elapsed": round(time.time() - self.t0, 1),
            "nodes": [dict(n) for n in self.nodes],
        }


def start(graph_id: str, plan: list[tuple[str, str]]) -> Progress | None:
    """登记一次运行。同一张图同时只允许一个「正在跑」的；上一趟的结果可以让位。"""
    with _LOCK:
        cur = _CURRENT.get(graph_id)
        if cur is not None and cur.status == "running":
            return None
        p = Progress(graph_id, plan)
        _CURRENT[graph_id] = p
        return p


def close(p: Progress | None, status: str = "done") -> None:
    if p is None:
        return
    p.close(status)
    with _LOCK:
        # 跑完之后留一小会儿，好让最后一次轮询看到 done；下一个请求会把它顶掉
        if _CURRENT.get(p.graph_id) is p:
            _CURRENT[p.graph_id] = p


def get(graph_id: str) -> dict | None:
    with _LOCK:
        p = _CURRENT.get(graph_id)
    return p.snapshot() if p else None
