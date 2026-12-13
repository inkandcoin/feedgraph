"""派生表：全图的增量语义只落在这一张表上。

键 = (node_id, chain, entry_id, entry_hash)
    chain      = sha(本节点类型 + 影响输出的参数 + 所有祖先的 chain)
                 → 改提示词/换模型/改术语表，本节点与全部下游自动失效
    entry_hash = sha(条目原文 + 上游派生)
                 → 上游产出变了，下游重算；原文没变，上游没变，就永远命中

没有迁移：这是纯派生物，结构一变就 drop 重建。
"""
from __future__ import annotations

import json
import pathlib
import sqlite3

from .contract import Entry
from .llm import sha
from .node import canonical

DDL = """
CREATE TABLE IF NOT EXISTS derive (
  node TEXT NOT NULL,
  chain TEXT NOT NULL,
  entry TEXT NOT NULL,
  ehash TEXT NOT NULL,
  payload TEXT NOT NULL,
  tokens_in INTEGER DEFAULT 0,
  tokens_out INTEGER DEFAULT 0,
  ts TEXT NOT NULL,
  PRIMARY KEY (node, chain, entry, ehash)
);
CREATE TABLE IF NOT EXISTS runs (
  ts TEXT, graph TEXT, node TEXT, metrics TEXT
);
"""


def entry_hash(entry: Entry) -> str:
    """原文 + 上游派生。derived 里只有上游节点的 payload，所以这就是上游的影响面。"""
    return sha(entry.id, entry.title, entry.body, canonical(entry.derived))


class Derive:
    def __init__(self, path: pathlib.Path | str):
        self.path = pathlib.Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.executescript(DDL)
        self.conn.commit()

    def get(self, node: str, chain: str, entry_id: str, ehash: str) -> dict | None:
        row = self.conn.execute(
            "SELECT payload FROM derive WHERE node=? AND chain=? AND entry=? AND ehash=?",
            (node, chain, entry_id, ehash)).fetchone()
        return json.loads(row[0]) if row else None

    def put(self, node: str, chain: str, entry: Entry, ehash: str, payload: dict,
            tokens: tuple[int, int] = (0, 0), ts: str = "") -> None:
        self.put_raw(node, chain, entry.id, ehash, payload, tokens, ts)

    def put_raw(self, node: str, chain: str, entry_id: str, ehash: str, payload: dict,
                tokens: tuple[int, int] = (0, 0), ts: str = "") -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO derive(node,chain,entry,ehash,payload,tokens_in,tokens_out,ts)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (node, chain, entry_id, ehash, json.dumps(payload, ensure_ascii=False),
             tokens[0], tokens[1], ts))
        self.conn.commit()          # 短事务：单条一提交，绝不在 LLM 循环里攥锁

    def record_run(self, ts: str, graph: str, node: str, metrics: dict) -> None:
        self.conn.execute("INSERT INTO runs(ts,graph,node,metrics) VALUES(?,?,?,?)",
                          (ts, graph, node, json.dumps(metrics, ensure_ascii=False)))
        self.conn.commit()

    def totals(self, graph: str) -> dict[str, dict]:
        """这张图每个节点的**累计**花费（按 runs 表聚合，不是只看最后一轮）。

        画布上原来只有「这一轮」的数字：跑一百次以后，没人知道哪个节点最贵。
        按节点 id 聚合（改名不丢历史），`last` 取最近一次运行时间。
        """
        out: dict[str, dict] = {}
        rows = self.conn.execute(
            "SELECT node, ts, metrics FROM runs WHERE graph=?", (graph,)).fetchall()
        for node, ts, raw in rows:
            try:
                m = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue
            t = out.setdefault(node, {"runs": 0, "tokens_in": 0, "tokens_out": 0,
                                      "seconds": 0.0, "last": ""})
            t["runs"] += 1
            t["tokens_in"] += int(m.get("tokens_in") or 0)
            t["tokens_out"] += int(m.get("tokens_out") or 0)
            t["seconds"] += float(m.get("seconds") or 0)
            if (ts or "") > t["last"]:
                t["last"] = ts or ""
        for t in out.values():
            t["seconds"] = round(t["seconds"], 1)
        return out

    def clear_node(self, node: str, chain: str = "") -> int:
        """清掉一个节点的派生缓存（不传 chain = 所有参数版本）。

        清了以后下次运行会重新算——过滤器就是「重新评估」、摘要/翻译就是「重写一遍」。
        翻译的**段缓存**（`translate.Cache`）是全局按文本共享的，不在这里：清掉它会让
        所有翻译节点都重花一遍钱，不该跟「这个节点」绑在一起。
        """
        if chain:
            cur = self.conn.execute("DELETE FROM derive WHERE node=? AND chain=?",
                                    (node, chain))
        else:
            cur = self.conn.execute("DELETE FROM derive WHERE node=?", (node,))
        self.conn.commit()
        return cur.rowcount

    def invalid_for(self, node: str, chain: str) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM derive WHERE node=? AND chain<>?",
                                 (node, chain)).fetchone()[0]

    def close(self) -> None:
        self.conn.close()
