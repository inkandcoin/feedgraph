"""节点在界面上叫什么：一条规则，只写一处。

    name（人起的）> label（源自带的标题）> 类型标签（Node.LABEL）> id

画布、进度条、运行日志、订阅列表、片段页都调这里。各写一份的后果很具体：同一个节点
在四个地方会有四个名字，然后你会开始怀疑自己是不是在看两张图。

id 是生成的十六进制，人不该在界面上读它；但它必须**在**界面上出现一次——改 TOML、
看缓存、对着日志排错都要靠它。所以卡片上「显示名 + id · 类型」两行，id 出现且只出现一次。
"""
from __future__ import annotations

from .fetch import read_state
from .node import REGISTRY
from .paths import data


def source_meta(node_type: str, params: dict) -> dict:
    """源「实际生效」的样子：标签、语种、站点、真正的抓取地址。

    参数优先，否则用上次抓取时记下的 feed 元数据（这样不用为了看个标题再抓一次）。
    """
    params = params or {}
    if node_type != "source.rss":
        return {}
    sid = (params.get("source_id") or "").strip()
    if not sid and (params.get("url") or "").strip():
        # 现在图里不再写 source_id：它由 URL 确定性派生（见 source_rss.rss_source_id）
        from .nodes.source_rss import rss_source_id
        sid = rss_source_id(params["url"])
    st = read_state(data("state"), sid) if sid else {}
    return {
        "label": (params.get("label") or "").strip() or st.get("title", ""),
        "lang": (params.get("lang") or "").strip() or st.get("lang", ""),
        "site": st.get("site", ""),
        "fetched_url": st.get("url", ""),
        # 源健康：抓取结果落盘在 state 里，画布/CLI 直接读，不用为了看状态再抓一次
        "last_status": st.get("last_status", ""),
        "last_fetch": st.get("last_fetch", ""),
        "last_error": st.get("last_error", ""),
        "last_items": st.get("last_items", 0),
        "fail_streak": st.get("fail_streak", 0),
        "paused_until": st.get("paused_until", ""),
    }


def of(node_id: str, node_type: str, name: str = "", label: str = "") -> str:
    """一个节点的显示名。"""
    if (name or "").strip():
        return name.strip()
    if (label or "").strip():
        return label.strip()
    cls = REGISTRY.get(node_type)
    return (getattr(cls, "LABEL", "") if cls else "") or node_id


def source_of(node_id: str, node_type: str, name: str, params: dict) -> str:
    """源节点：多一档「feed 自己的标题」可用。"""
    return of(node_id, node_type, name, source_meta(node_type, params).get("label", ""))


def graph_labels(graph) -> dict[str, str]:
    """整张图的显示名，一次算好。进度、日志、订阅列表都用这份。"""
    return {nid: source_of(nid, n.type, n.name, n.params or {})
            for nid, n in graph.nodes.items()}
