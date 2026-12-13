"""长文精选那张图的四个新节点：清单源、长文闸、选篇、留档（+ sink 的按日页）。

这些测试钉的是「静默错」那一类：
1. 清单源里一条 feed 挂掉，不能把其余 61 条一起带走；每个 feed 各自一份 state。
2. 长文闸的词数必须数纯文本；付费墙尾巴 / 视频 / 仓库地址要能各说清是哪一道闸挡的。
3. 选篇是「打分再取第一」，不是「第一个通过的」；同一天重跑必须沿用同一篇。
4. 留档必须连 derived 一起存——只存原文的话，出口拼出来的是英文原文。
"""
from __future__ import annotations

import datetime as dt
import json

import pytest
from helpers import FeedServer, atom

from feedgraph import paths
from feedgraph.contract import Entry, entry_id
from feedgraph.node import Ctx, coerce_params
from feedgraph.nodes.batch_recent import BatchRecent
from feedgraph.nodes.filter_longform import FilterLongform
from feedgraph.nodes.filter_rank import FilterRank
from feedgraph.nodes.sink_rss import SinkRSS
from feedgraph.nodes.source_rss import rss_source_id
from feedgraph.nodes.source_rsslist import SourceRSSList

NOW = dt.datetime(2026, 12, 4, 12, 0, tzinfo=dt.UTC)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "endpoints.json").write_text(json.dumps({"endpoints": [
        {"id": "fake", "label": "fake", "base_url": "http://127.0.0.1:1/v1",
         "api_key": "k", "models": ["m"], "default": True}]}), encoding="utf-8")
    return tmp_path


def _defaults(cls) -> dict:
    return {k: v["default"] for k, v in cls.SCHEMA["properties"].items() if "default" in v}


def _ctx(node, graph_id: str = "g", derive=None, now: dt.datetime = NOW) -> Ctx:
    return Ctx(node_id="n", chain="c", params=node.params, now=now,
               log=lambda _m: None, graph_id=graph_id, derive=derive)


def _e(title: str, words: int = 900, *, source: str = "s1", url: str = "",
       kind: str = "article", tail: str = "", n: str = "1", derived: dict | None = None) -> Entry:
    body = "<p>" + " ".join(["value"] * words) + (f" {tail}" if tail else "") + "</p>"
    return Entry(id=entry_id(source, title + n), source=source, url=url or f"https://e.com/{n}",
                 title=title, body=body,
                 lang="en", published=NOW - dt.timedelta(hours=3), fetched=NOW,
                 source_label=source, kind=kind, derived=derived or {})


# ---------------------------------------------------------------- source.rsslist
def test_list_source_keeps_going_when_one_feed_is_dead(root):
    with FeedServer(atom("甲源", [{"title": "甲一"}])) as a, \
            FeedServer(atom("乙源", [{"title": "乙一"}])) as b:
        node = SourceRSSList({**_defaults(SourceRSSList), "urls": [a, "http://127.0.0.1:1/x", b],
                              "days": 60, "per_feed": 4})
        got = node.produce(_ctx(node))
    assert sorted(e.title for e in got) == ["乙一", "甲一"]
    # 每个活着的 feed 各自一份 state（ETag/失败计数），死源也有自己那份
    state = root / "data" / "state"
    for url in (a, b):
        assert (state / f"{rss_source_id(url)}.json").is_file()
    # 死源不影响别的源的条目；条目 id 仍按 URL 派生的源身份算
    assert {e.source for e in got} == {rss_source_id(a), rss_source_id(b)}


def test_list_source_caps_entries_per_feed(root):
    with FeedServer(atom("甲源", [{"title": f"第{i}篇"} for i in range(5)])) as a:
        node = SourceRSSList({**_defaults(SourceRSSList), "urls": [a], "days": 60, "per_feed": 2})
        assert len(node.produce(_ctx(node))) == 2


def test_list_source_names_the_origin_site_when_an_item_links_out(root):
    """聚合站的 feed 里条目指向别的站：来源写原文站，别把 Longreads 当作者。"""
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>Longreads</title>'
            '<link href="https://longreads.com/"/>'
            '<entry><id>tag:l,1</id><title>某篇长文</title>'
            '<link href="https://www.nytimes.com/2026/12/03/x.html"/>'
            '<updated>2026-12-03T10:00:00Z</updated>'
            '<content type="html">&lt;p&gt;正文&lt;/p&gt;</content></entry></feed>')
    with FeedServer(body) as url:
        node = SourceRSSList({**_defaults(SourceRSSList), "urls": [url], "days": 60})
        got = node.produce(_ctx(node))
    assert got[0].source_label == "nytimes.com (via Longreads)"


def test_list_source_needs_a_list_and_rejects_unknown_params(root):
    node = SourceRSSList({**_defaults(SourceRSSList)})
    with pytest.raises(ValueError, match="file 或 urls"):
        node.produce(_ctx(node))
    with pytest.raises(ValueError, match="未知参数"):
        coerce_params("source.rsslist", {"file": "x.txt", "feeds": []}, SourceRSSList.SCHEMA)
    node = SourceRSSList({**_defaults(SourceRSSList), "file": "nope.txt"})
    with pytest.raises(ValueError, match="清单文件不存在"):
        node.produce(_ctx(node))


# ---------------------------------------------------------------- filter.longform
def test_longform_gate_names_the_reason_it_dropped(root):
    node = FilterLongform(_defaults(FilterLongform))
    kept = node.apply_batch(_ctx(node), [
        _e("够长", 900, n="1"),
        _e("太短", 120, n="2"),
        _e("付费墙", 900, tail="Read more", n="3"),
        _e("视频", 900, kind="video", n="4"),
        _e("主题标签不是形态", 900, kind="apple", n="7"),
        _e("仓库", 900, url="https://github.com/o/r", n="5"),
        _e("落地页", 900, url="https://e.com/", n="6"),
    ])
    # `apple` 是 Atom 的 `<category term>`（主题标签），不是形态，不该被挡
    assert sorted(e.title for e in kept) == ["主题标签不是形态", "够长"]


def test_longform_counts_plain_text_not_tags(root):
    node = FilterLongform(_defaults(FilterLongform))
    # 标签里的属性值一串拉丁词：在 HTML 上数词会数出 1000 多个，纯文本只有一个词
    e = _e("标签不算词", 0, n="9")
    e.body = '<div class="' + " ".join(["noise"] * 1200) + '">hi</div>'
    assert node.apply_batch(_ctx(node), [e]) == []


def test_longform_dedupes_the_same_piece_from_aggregator_and_origin(root):
    node = FilterLongform(_defaults(FilterLongform))
    a = _e("同一篇长文的两种来源", 900, source="s1",
           url="https://longreads.com/x?utm_source=rss", n="1")
    b = _e("同一篇长文的两种来源", 1400, source="s2", url="https://www.nytimes.com/x", n="2")
    got = node.apply_batch(_ctx(node), [a, b])
    assert [e.id for e in got] == [b.id]          # 留正文更长那份，不是先到那份
    short = _e("Weekly Roundup", 900, source="s1", url="https://a.com/1", n="3")
    other = _e("Weekly Roundup", 900, source="s2", url="https://b.com/2", n="4")
    # 短标题撞名不算同一篇：两个源的周刊各自都不该被吞掉
    assert len(node.apply_batch(_ctx(node), [short, other])) == 2


# ---------------------------------------------------------------- filter.rank
def _pick(**over) -> FilterRank:
    return FilterRank({**_defaults(FilterRank), **over})


def _scores(monkeypatch, table: dict[str, int]) -> list[str]:
    calls: list[str] = []

    def judge(self, entry):
        calls.append(entry.title)
        return {"score": table[entry.title], "why": "测试"}

    monkeypatch.setattr(FilterRank, "_judge", judge)
    return calls


def test_pick_takes_the_highest_score_not_the_first(root, monkeypatch):
    _scores(monkeypatch, {"甲": 70, "乙": 92})
    node = _pick()
    got = node.apply_batch(_ctx(node), [_e("甲", source="s1"), _e("乙", source="s2")])
    assert [e.title for e in got] == ["乙"]
    # 账本记下来了（下一次跑要能算冷却）
    rows = [json.loads(x) for x in (root / "data" / "pick" / "n.jsonl").read_text().splitlines()]
    assert rows[-1]["title"] == "乙" and rows[-1]["score"] == 92


def test_pick_penalises_a_source_used_in_the_last_two_issues(root, monkeypatch):
    hist = root / "data" / "pick" / "n.jsonl"
    hist.parent.mkdir(parents=True)
    hist.write_text(json.dumps({"day": "2026-12-03", "id": "rss:x", "source": "s1",
                                "source_label": "甲源", "title": "上一期"}) + "\n",
                    encoding="utf-8")
    _scores(monkeypatch, {"甲": 90, "乙": 70})
    node = _pick()                     # penalty 25 → 甲 90-25=65 < 乙 70
    got = node.apply_batch(_ctx(node), [_e("甲", source="s1"), _e("乙", source="s2")])
    assert [e.title for e in got] == ["乙"]


def test_pick_reuses_the_same_article_when_run_twice_on_one_day(root, monkeypatch):
    calls = _scores(monkeypatch, {"甲": 80, "乙": 90})
    node = _pick()
    first = node.apply_batch(_ctx(node), [_e("甲", source="s1"), _e("乙", source="s2")])
    calls.clear()
    monkeypatch.setattr(FilterRank, "_judge", lambda self, e: pytest.fail("不该再判一次"))
    again = node.apply_batch(_ctx(node), [_e("甲", source="s1"), _e("乙", source="s2")])
    assert [e.id for e in again] == [e.id for e in first]
    assert calls == []


def test_pick_says_so_when_nothing_clears_the_bar(root, monkeypatch):
    _scores(monkeypatch, {"甲": 10, "乙": 20})
    node = _pick(min_score=55)
    assert node.apply_batch(_ctx(node), [_e("甲"), _e("乙", n="2")]) == []


def test_pick_does_not_treat_a_gateway_error_as_zero_points(root, monkeypatch):
    def boom(self, entry):
        raise RuntimeError("timeout")

    monkeypatch.setattr(FilterRank, "_judge", boom)
    node = _pick()
    assert node.apply_batch(_ctx(node), [_e("甲")]) == []


# ---------------------------------------------------------------- batch.recent
def _zh(e: Entry, title: str) -> Entry:
    e.derived = {"zh": {"title": title, "body_html": f"<p>{title}正文</p>", "lang": "zh"}}
    return e


def test_archive_keeps_derived_and_merges_by_id(root):
    node = BatchRecent({**_defaults(BatchRecent), "limit": 2})
    a = _zh(_e("甲", source="s1", n="1"), "甲译")
    node.apply_batch(_ctx(node), [a])
    # 换一份译文重跑同一条：覆盖，不是新增
    a2 = _zh(_e("甲", source="s1", n="1"), "甲译·改")
    b = _zh(_e("乙", source="s2", n="2", **{}), "乙译")
    b.published = NOW - dt.timedelta(days=1)
    out = node.apply_batch(_ctx(node), [a2, b])
    assert [e.title for e in out] == ["甲", "乙"]
    assert out[0].derived["zh"]["title"] == "甲译·改"
    assert out[0].derived["zh"]["body_html"] == "<p>甲译·改正文</p>"


def test_archive_holds_the_feed_when_today_produced_nothing(root):
    node = BatchRecent(_defaults(BatchRecent))
    node.apply_batch(_ctx(node), [_zh(_e("甲", n="1"), "甲译")])
    assert len(node.apply_batch(_ctx(node), [])) == 1      # 当天选不出稿：昨天的还在


# ---------------------------------------------------------------- sink.rss 按日页
def test_sink_writes_a_per_day_page(root):
    (root / "graphs").mkdir()
    (root / "graphs" / "g.toml").write_text('[graph]\nid = "g"\nname = "长文精选"\n',
                                            encoding="utf-8")
    p = {**_defaults(SinkRSS), "title": "长文精选", "daily_page": True}
    rep = SinkRSS(p).emit(_ctx(SinkRSS(p), graph_id="g"), [_zh(_e("甲", n="1"), "甲译")])
    day = NOW.astimezone().date().isoformat()
    page = root / "out" / "g" / "n" / "d" / f"{day}.html"
    assert page.is_file() and "甲译" in page.read_text(encoding="utf-8")
    assert rep["daily"].endswith(f"d/{day}.html")


def test_sink_on_empty_keep_does_not_overwrite_the_last_good_run(root):
    """本轮 0 条不该把读者的订阅写成空的：`keep` 就是「什么都不动」。"""
    (root / "graphs").mkdir()
    (root / "graphs" / "g.toml").write_text('[graph]\nid = "g"\nname = "栏目"\n',
                                            encoding="utf-8")
    node = SinkRSS({**_defaults(SinkRSS), "title": "栏目", "on_empty": "keep"})
    ctx = _ctx(node, graph_id="g")
    node.emit(ctx, [_zh(_e("甲", n="1"), "甲译")])
    feed = root / "out" / "g" / "n" / "feed.atom"
    before = feed.read_text(encoding="utf-8")
    assert "甲译" in before

    rep = node.emit(ctx, [])
    assert rep == {"skipped": "empty", "entries": 0}
    assert feed.read_text(encoding="utf-8") == before      # 一个字节都没动


def test_sink_on_empty_write_keeps_the_old_behaviour(root):
    """默认的 `write` 就是老行为：空输入照常写一份空 feed（老图行为不能变）。"""
    (root / "graphs").mkdir()
    (root / "graphs" / "g.toml").write_text('[graph]\nid = "g"\nname = "栏目"\n',
                                            encoding="utf-8")
    node = SinkRSS({**_defaults(SinkRSS), "title": "栏目"})
    ctx = _ctx(node, graph_id="g")
    node.emit(ctx, [_zh(_e("甲", n="1"), "甲译")])
    feed = root / "out" / "g" / "n" / "feed.atom"
    node.emit(ctx, [])
    after = feed.read_text(encoding="utf-8")
    assert "甲译" not in after and "栏目" in after          # 被覆盖成空的了


def test_pick_parses_a_truncated_verdict_instead_of_dropping_the_candidate(root, monkeypatch):
    """线上实测：推理型模型会把分数吐在半截 JSON 里。半截也算分，别把它当成「判断失败」。"""
    monkeypatch.setattr(FilterRank, "_judge",
                        lambda self, e: FilterRank._parse('{"score": 32, "why": "节日文化评论随笔，'))
    node = _pick(min_score=30)
    assert [e.title for e in node.apply_batch(_ctx(node), [_e("甲")])] == ["甲"]
    with pytest.raises(ValueError):
        FilterRank._parse("")
