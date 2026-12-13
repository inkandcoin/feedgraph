"""身份：系统生成、不可改的那一半。

图中的每一种东西都有两半：**id 是系统生成的、不进人的视野；name 是人改的、到处都显示**。

    id      `secrets.token_hex` 出来的一串，建的时候生成一次，之后永不改
    name    人能读的那行字，随便改，改完什么都不会断

为什么 id 不带可读前缀（`push-`、`translate2`、`stephango-ee246f` 这些）：

- 前缀会被人当成语义。`filter-` 看着像「过滤器」，可换类型、手改 TOML 之后它就是谎话；
  一个人为的名词也会在复制时变成 `translate2`、`translate3`，越堆越难看。
- id 到处都在被引用：节点 id 进 `inputs` / `map.*.body_from` /
  layout / `data/preview/<图>/<节点>.json` / 派生缓存的 `node` 列；源 id 进
  `data/state/<id>.json`、条目 id 的哈希。人改一次 id，
  这些东西全成孤儿——真的踩过：改节点 id 让下游的 `inputs` 断掉。

可读性全部交给 name：画布上的标题、图册里的标题、日志里的 `[名字]`。

**不要在 id 里放信息**：`push-`、`translate2` 这类可读前缀会被人当成语义，然后在复制图、
换类型、改需求之后变成谎话；系统也不靠它做任何判断（`source.rss` 的 `source_id`
曾经是「主机名 + URL 哈希」，现在也是随机的）。

**图 / 节点 / 源 / App / 实例都用同一套算法**（8 位或 12 位十六进制、无前缀）。
类型不进 id：从它在哪个目录、是哪张表里，本来就知道。唯一例外是源（12 位）——
它要进推送地址、给人手抄，长一点免得撞。
"""
from __future__ import annotations

import secrets

GRAPH_ID_LEN = 8         # 图：/graph/<id>/ 里要短
NODE_ID_LEN = 8          # 节点：TOML 里要出现很多次
SOURCE_ID_LEN = 12       # 源：要进推送地址，给人手抄，长一点免得撞


def new_graph_id() -> str:
    return secrets.token_hex(GRAPH_ID_LEN // 2)


def new_node_id() -> str:
    return secrets.token_hex(NODE_ID_LEN // 2)


def new_source_id() -> str:
    return secrets.token_hex(SOURCE_ID_LEN // 2)
