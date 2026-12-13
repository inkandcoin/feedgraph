"""渲染那一层：组合规则（哪份产物当正文）、正文长度怎么显示、老产物里的裸 li 补壳。

规则只有一份（`emit.compose_entry`）：节点页面、节点 feed、`feedgraph publish` 落盘都用它。
`fg:words` 只说词数，页面要写人话：一篇中文长文写「原文 16 词」是在骗读者——
那个 16 是 feed 里那段摘要的长度，正文是后来抓的。
"""
from __future__ import annotations

import datetime as dt

from feedgraph.contract import Entry
from feedgraph.emit import compose_entry, html_page, length_label

NOW = dt.datetime(2026, 11, 21, 12, 0, tzinfo=dt.UTC)


def _entry(body_html: str) -> Entry:
    return Entry(id="rss:1", source="s", url="https://e.com/1", title="标题",
                 body="<p>feed 里的摘要</p>", lang="en", published=NOW, fetched=NOW,
                 derived={"n1": {"body_html": body_html}})


def test_length_shows_what_the_reader_actually_gets():
    """正文 1.3 万字的中文条目不能显示成「16 词」。"""
    e = compose_entry(_entry("<p>" + "这是一段中文正文，" * 1600 + "</p>"))
    assert e["cjk"] > 10000 and e["words"] == 0
    assert length_label(e) == "1.3 万字"


def test_english_length_is_words():
    assert length_label({"words": 2300, "cjk": 3}) == "2300 词"


def test_short_chinese_length_is_chars():
    assert length_label({"words": 2, "cjk": 640}) == "640 字"


def test_legacy_payload_gets_its_list_shell():
    """派生表里早存下的产物还是裸 <li>：出口补壳，不用为了排版重花模型钱。"""
    e = compose_entry(_entry("<p>上文</p><li>甲</li><li>乙</li>"))
    assert "<ul>" in e["body_html"] and e["body_html"].index("<ul>") < e["body_html"].index("<li>甲")
    assert e["body_html"].rstrip().endswith("</ul>")
    assert "<ul>" in html_page("t", "s", [e])
