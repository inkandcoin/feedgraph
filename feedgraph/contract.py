"""线上唯一的数据形状：FeedDoc / Entry。

三条硬约束：
1. id 不可变、不能是 URL（重译、重发都不能让读者丢已读状态）
2. url 必填，缺失在端口处拒收
3. published 与 fetched 分开，分桶按 published
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from dataclasses import asdict, dataclass, field, fields
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING = re.compile(r"^(utm_|fbclid|gclid|mc_cid|mc_eid|ref$|spm|from$|share_)", re.I)


def canonical_url(url: str) -> str:
    parts = urlsplit(url.strip())
    q = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
         if not TRACKING.match(k)]
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(),
                       parts.path, urlencode(q), ""))


def entry_id(source: str, guid_or_url: str, prefix: str = "rss") -> str:
    """稳定 id：源内唯一键的哈希。不是 URL——URL 会变、会带参数、会跳转。

    推送来的条目用 `push:` 前缀，只为在日志里一眼看出它是怎么进来的；
    前缀不参与去重，身份仍然只由 (source, guid) 决定。
    """
    h = hashlib.sha1(f"{source}|{guid_or_url.strip()}".encode()).hexdigest()[:16]
    return f"{prefix}:{h}"


_WORD_RE = re.compile(
    r"[^\W_0-9\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+"
    r"(?:['’-][^\W_0-9\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+)*"
)
_CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]")


def word_count(text: str) -> int:
    return len(_WORD_RE.findall(text))


def cjk_count(text: str) -> int:
    return len(_CJK_RE.findall(text))


def text_size(text: str) -> int:
    """长度：中文按字、英文按词，取大的那个。

    只数英文词会让一条 2000 字的中文显示成「0 词」——推送源（网页剪藏、划词）
    大多是中文，卡在 `filter.topn` 的 min_words 上就会被当成太短砍掉。
    """
    return max(word_count(text), cjk_count(text))


@dataclass
class Entry:
    id: str
    source: str
    url: str
    title: str
    body: str                     # 原样 HTML，永不被改写
    lang: str
    published: dt.datetime
    fetched: dt.datetime
    author: str = ""
    guid: str = ""
    source_label: str = ""          # 源自带的展示名（rss 的 channel title），只影响渲染
    source_icon: str = ""           # 源的图标（feed 的 <image>/<icon>），出口沿用它
    kind: str = ""                  # 推送源的形态：article / excerpt / note / thread
    updated: dt.datetime | None = None   # 内容最后一次变化。只有推送端知道它，rss 留空
    derived: dict = field(default_factory=dict)   # {node_id: payload}，不进日志

    @property
    def day(self) -> str:
        return self.published.astimezone(dt.UTC).date().isoformat()

    def copy_with_derived(self, node_id: str, payload: dict) -> Entry:
        e = Entry(**{**asdict(self), "derived": {**self.derived, node_id: payload}})
        return e

    def to_json(self) -> dict:
        d = asdict(self)
        d.pop("derived", None)
        d["published"] = self.published.isoformat()
        d["fetched"] = self.fetched.isoformat()
        d["updated"] = self.updated.isoformat() if self.updated else None
        return d

    @classmethod
    def from_json(cls, d: dict) -> Entry:
        """容错读：老日志没有新字段，多余字段（改过 schema 的）直接忽略。"""
        d = dict(d)
        for key in ("published", "fetched", "updated"):
            if not d.get(key):
                d.pop(key, None)
                continue
            t = dt.datetime.fromisoformat(d[key])
            d[key] = t if t.tzinfo else t.replace(tzinfo=dt.UTC)   # 老日志可能没带时区
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class FeedDoc:
    """边上流转的唯一类型。任何节点：list[FeedDoc] -> list[FeedDoc]。"""
    node_id: str
    title: str
    link: str
    updated: dt.datetime
    entries: list[Entry] = field(default_factory=list)
