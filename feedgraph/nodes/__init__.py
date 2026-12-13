"""注册表：import 一次，全部节点就位。新增节点只加文件 + 一行 import。"""
from . import (  # noqa: F401
    batch_recent,
    filter_ai,
    filter_keyword,
    filter_longform,
    filter_rank,
    filter_topn,
    map_fulltext,
    map_summarize,
    map_translate,
    reduce_merge,
    sink_rss,
    source_rss,
    source_rsslist,
)
