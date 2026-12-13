"""reduce.merge：把「一天 N 条」压成「一天一条。

要钉住的四件事：
1. 分桶按「本地时间」算（offset 决定几点换日），不是按 UTC、也不是按运行时间。
2. 四种模式：前两种不碰模型，后两种各有各的形状（逐条一句话 / 一篇综述）。
3. 身份是「节点 + 周期」，成员后来加进来是原地更新，不是多一条日报。
4. 缓存：成员没变就命中；多一条就重算，但 id 不变。
"""
from __future__ import annotations

import datetime as dt
import json
import re

import pytest

from feedgraph import paths
from feedgraph.contract import Entry, entry_id
from feedgraph.derive import Derive
from feedgraph.graph import _reduce_cached
from feedgraph.node import Ctx
from feedgraph.nodes.reduce_merge import ReduceMerge

NOW = dt.datetime(2026, 5, 10, 12, 0, tzinfo=dt.UTC)


def _merge(**over) -> ReduceMerge:
    params = {k: v["default"] for k, v in ReduceMerge.SCHEMA["properties"].items()
              if "default" in v}
    return ReduceMerge({**params, **over})


def _ctx(node: ReduceMerge, now: dt.datetime = NOW, gid: str = "g",
         derive=None, chain: str = "c") -> Ctx:
    said: list[str] = []
    ctx = Ctx(node_id="mg", chain=chain, params=node.params, now=now,
              log=said.append, graph_id=gid, derive=derive)
    ctx.said = said                     # type: ignore[attr-defined]
    return ctx


def _e(title: str, body: str = "正文", when: dt.datetime | None = None, *,
       n: str = "1", derived: dict | None = None, lang: str = "zh") -> Entry:
    return Entry(id=entry_id("s", f"{title}{n}"), source="s",
                 url=f"https://e.com/{n}", title=title, body=f"<p>{body}</p>",
                 lang=lang, published=when or NOW, fetched=NOW,
                 source_label="奇客Solidot", derived=derived or {})


class FakeLLM:
    """reply 可以是一条、一串；每一项是 str 或 (str, finish_reason)。"""

    def __init__(self, reply):
        self.replies = reply if isinstance(reply, list) else [reply]
        self.calls: list[str] = []
        self.systems: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0

    def complete(self, system, user, **kw):
        self.calls.append(user)
        self.systems.append(system)
        item = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        text, finish = item if isinstance(item, tuple) else (item, "stop")
        return text, {"finish_reason": finish}


# ---------------------------------------------------------------- 分桶
def test_day_bucket_uses_the_configured_offset():
    node = _merge(period="day", offset=8)
    # 15:30Z = 23:30 北京，还是 10 号；16:30Z = 次日 00:30，换成 11 号
    late = _e("晚", when=dt.datetime(2026, 5, 10, 15, 30, tzinfo=dt.UTC))
    early = _e("早", when=dt.datetime(2026, 5, 10, 16, 30, tzinfo=dt.UTC))
    assert node.bucket_key(_ctx(node), late) == "2026-05-10"
    assert node.bucket_key(_ctx(node), early) == "2026-05-11"


def test_week_and_month_buckets_are_calendar_periods():
    node = _merge(period="week")
    e = _e("x", when=dt.datetime(2026, 5, 10, 2, 0, tzinfo=dt.UTC))   # 周日
    assert node.bucket_key(_ctx(node), e) == "2026-W19"
    node = _merge(period="month")
    assert node.bucket_key(_ctx(node), e) == "2026-05"


def test_hour_bucket_label_is_readable():
    node = _merge(period="hour")
    assert node.bucket_key(_ctx(node), _e("x", when=NOW)) == "2026-05-10T20"   # +8
    assert node._label("2026-05-10T20") == "2026-05-10 20:00"


# ---------------------------------------------------------------- 不花模型钱的两种
def test_titles_mode_is_a_plain_link_list():
    node = _merge(mode="titles")
    out = node.reduce(_ctx(node), [_e("甲", n="1"), _e("乙", n="2")])
    assert "<a href=\"https://e.com/1\">甲</a>" in out["body_html"]
    assert "<a href=\"https://e.com/2\">乙</a>" in out["body_html"]
    assert node.llm is None                                     # 根本没去读端点配置
    assert out["title"] == "奇客Solidot 2026-05-10：2 条"


def test_excerpt_mode_clips_the_body_and_escapes_html():
    node = _merge(mode="excerpt", excerpt_chars=20, title="A & B <i>{count}</i>")
    out = node.reduce(_ctx(node), [_e("标题", body="字" * 200, n="1")])
    assert "字" * 21 not in out["body_html"]
    assert "…" in out["body_html"]
    assert out["title"] == "A & B <i>1</i>"      # 标题是纯文本，模板原样替换


def test_limit_keeps_newest_and_counts_what_was_left_out():
    node = _merge(mode="titles", limit=2)
    members = [_e(f"第{i}条", when=NOW - dt.timedelta(hours=i), n=str(i)) for i in range(4)]
    out = node.reduce(_ctx(node), members)
    assert "第0条" in out["body_html"] and "第1条" in out["body_html"]
    assert "第3条" not in out["body_html"]
    assert "另有 2 条未列入" in out["body_html"]
    assert out["dropped"] == 2


def test_buckets_limits_to_the_latest_closed_period():
    node = _merge(mode="titles", closed_only=True, buckets=1)
    now = dt.datetime(2026, 5, 10, 12, 0, tzinfo=dt.UTC)      # 北京 20:00，最近一个完结日是 9 号
    yesterday = [_e("昨天", when=dt.datetime(2026, 5, 9, 10, 0, tzinfo=dt.UTC))]
    older = [_e("前天", when=dt.datetime(2026, 5, 8, 10, 0, tzinfo=dt.UTC))]
    assert node.reduce(_ctx(node, now=now), yesterday) is not None
    ctx = _ctx(node, now=now)
    assert node.reduce(ctx, older) is None
    assert any("太旧" in s for s in ctx.said)


def test_buckets_zero_keeps_every_closed_period():
    node = _merge(mode="titles", closed_only=True)
    now = dt.datetime(2026, 5, 10, 12, 0, tzinfo=dt.UTC)
    older = [_e("前天", when=dt.datetime(2026, 5, 8, 10, 0, tzinfo=dt.UTC))]
    assert node.reduce(_ctx(node, now=now), older) is not None


def test_buckets_default_does_not_change_the_cache_chain():
    a = _merge(mode="titles")
    b = _merge(mode="titles", buckets=0)
    c = _merge(mode="titles", buckets=1)
    assert a.param_hash_input() == b.param_hash_input()
    assert a.param_hash_input() != c.param_hash_input()


def test_closed_only_skips_the_period_that_is_still_running():
    node = _merge(mode="titles", closed_only=True)
    running = [_e("今天", when=dt.datetime(2026, 5, 10, 2, 0, tzinfo=dt.UTC))]
    ctx = _ctx(node)
    assert node.reduce(ctx, running) is None
    assert any("还没结束" in s for s in ctx.said)

    yesterday = [_e("昨天", when=dt.datetime(2026, 5, 9, 2, 0, tzinfo=dt.UTC))]
    assert node.reduce(_ctx(node), yesterday) is not None


# ---------------------------------------------------------------- AI 的两种
def test_ai_summary_reuses_upstream_summary_and_only_pays_for_the_rest(root):
    node = _merge(mode="ai_summary", summary_chars=40)
    node.llm = FakeLLM(json.dumps({"summary": "模型写的一句话"}))
    members = [
        _e("已摘要", n="1", derived={"zh": {"summary": "上游写过的一句话"}}),
        _e("没摘要", body="长" * 80, n="2"),
    ]
    out = node.reduce(_ctx(node), members)
    assert "上游写过的一句话" in out["body_html"]
    assert "模型写的一句话" in out["body_html"]
    assert len(node.llm.calls) == 1                     # 只有没摘要的那条花了钱


def test_ai_summary_accepts_a_bare_sentence_instead_of_json(root):
    """推理模型有时不套 JSON。整段就是那句话，不该被当成失败退回原文开头。"""
    node = _merge(mode="ai_summary")
    node.llm = FakeLLM("研究称肺癌患者中有 13.3% 从未吸烟。")
    out = node.reduce(_ctx(node), [_e("标题", body="长" * 200)])
    assert "研究称肺癌患者中有 13.3% 从未吸烟。" in out["body_html"]


def test_ai_summary_falls_back_to_the_lead_when_the_model_returns_nothing(root):
    node = _merge(mode="ai_summary", excerpt_chars=30)
    node.llm = FakeLLM("")
    out = node.reduce(_ctx(node), [_e("标题", body="开头的这段话够长但没有摘要" * 4)])
    assert "开头的这段话" in out["body_html"]
    assert out["body_html"].count("…") >= 1


def test_ai_review_writes_one_article_for_the_whole_period(root):
    node = _merge(mode="ai_review")
    node.llm = FakeLLM(json.dumps({"title": "今日科技综述",
                                   "body_html": '<p>今天都在讲算力。<a href="https://e.com/1">[1]</a></p>'}))
    members = [_e("甲", n="1"), _e("乙", n="2")]
    out = node.reduce(_ctx(node), members)
    assert out["title"] == "今日科技综述"
    assert "[1]" in out["body_html"]
    assert out["members"] == [m.id for m in members]
    assert "共 2 条材料" in node.llm.calls[0]           # 一次调用看完全部成员


def test_ai_review_gives_up_quietly_when_the_model_returns_no_body(root):
    node = _merge(mode="ai_review")
    node.llm = FakeLLM("{}")
    ctx = _ctx(node)
    assert node.reduce(ctx, [_e("甲")]) is None
    assert any("不产条目" in s for s in ctx.said)


# ---------------------------------------------------------------- 多个源
def test_two_sources_land_in_one_entry_and_say_who_sent_what():
    node = _merge(mode="titles")
    a = _e("甲", n="1")
    b = _e("乙", n="2")
    b.source = "t2"
    b.source_label = "另一个源"
    out = node.reduce(_ctx(node), [a, b])
    assert out["count"] == 2
    assert sorted(out["sources"]) == sorted(["奇客Solidot", "另一个源"])
    assert '<span class="fg-src">· 奇客Solidot</span>' in out["body_html"]
    assert '<span class="fg-src">· 另一个源</span>' in out["body_html"]


def test_a_single_source_is_not_tagged_on_every_line():
    node = _merge(mode="titles")
    out = node.reduce(_ctx(node), [_e("甲", n="1"), _e("乙", n="2")])
    assert "fg-src" not in out["body_html"]


def test_source_placeholder_says_how_many_sources_instead_of_picking_one():
    node = _merge(mode="titles", title="{source} {date}：{count} 条")
    b = _e("乙", n="2")
    b.source_label = "另一个源"
    out = node.reduce(_ctx(node), [_e("甲", n="1"), b])
    assert out["title"] == "2 个源 2026-05-10：2 条"


def test_the_same_url_from_two_sources_is_merged_once():
    """转载/同步很常见：同一条 URL 不该在日报里出现两遍。"""
    node = _merge(mode="titles")
    a = _e("同一篇", n="1")
    b = _e("同一篇（转载）", n="2")
    b.url = "https://e.com/1?utm_source=weibo"      # 追踪参数不同，仍是同一篇
    b.source_label = "转载号"
    ctx = _ctx(node)
    out = node.reduce(ctx, [a, b])
    assert out["count"] == 1 and out["dropped"] == 0
    assert out["body_html"].count("<li>") == 1
    assert any("去重 1 条" in s for s in ctx.said)


def test_dedupe_happens_before_the_limit():
    """先去重再卡名额：重复条目不能把真正的新内容挤出去。"""
    node = _merge(mode="titles", limit=2)
    a = _e("甲", n="1", when=NOW + dt.timedelta(minutes=3))
    dup = _e("甲（转载）", n="1b", when=NOW + dt.timedelta(minutes=2))
    dup.url = a.url                                  # 同一个 URL
    b = _e("乙", n="2", when=NOW + dt.timedelta(minutes=1))
    c = _e("丙", n="3", when=NOW)
    out = node.reduce(_ctx(node), [a, dup, b, c])
    # 没去重的话 limit=2 会留下「甲 + 甲的转载」，乙直接被挤掉
    assert out["count"] == 2 and out["dropped"] == 1
    assert "甲" in out["body_html"] and "乙" in out["body_html"]
    assert "丙" not in out["body_html"]


def test_two_rss_sources_feed_one_merge_node_end_to_end(root):
    """图层面也要成立：两条源线接到同一个合并节点，最后仍然是一条日报。"""
    from helpers import FeedServer, atom

    from feedgraph.graph import Graph, run

    with FeedServer(atom(title="源甲", entries=[{"title": "甲文", "id": "a1"}])) as ua, \
            FeedServer(atom(title="源乙", entries=[{"title": "乙文", "id": "b1"}])) as ub:
        gdir = root / "graphs"
        gdir.mkdir(parents=True, exist_ok=True)
        path = gdir / "twosrc.toml"
        path.write_text(f'''
[graph]
id = "twosrc"
name = "两源合并"

[[node]]
id = "s1"
type = "source.rss"

[node.params]
url = "{ua}"
days = 30

[[node]]
id = "s2"
type = "source.rss"

[node.params]
url = "{ub}"
days = 30

[[node]]
id = "mg"
type = "reduce.merge"
inputs = ["s1", "s2"]

[node.params]
mode = "titles"
''', encoding="utf-8")

        res = run(Graph.load(path), Derive(root / "data" / "derive.sqlite"),
                  dt.datetime(2026, 11, 8, 12, 0, tzinfo=dt.UTC), log=lambda _m: None)

    entries = res["results"]["mg"]
    assert len(entries) == 1
    body = entries[0].body
    assert "甲文" in body and "乙文" in body
    assert "源甲" in body and "源乙" in body


def test_ai_review_asks_for_more_tokens_when_it_gets_truncated(root):
    """推理模型的思考也算 completion_tokens：撞上 max_tokens 时 JSON 是半截的。"""
    node = _merge(mode="ai_review")
    node.llm = FakeLLM([('{"title": "半截', "length"),
                        (json.dumps({"title": "完整综述", "body_html": "<p>正文</p>"}), "stop")])
    ctx = _ctx(node)
    out = node.reduce(ctx, [_e("甲", n="1")])
    assert out["title"] == "完整综述" and len(node.llm.calls) == 2
    assert any("放宽" in s for s in ctx.said)


def test_ai_review_gives_up_loudly_when_truncated_twice(root):
    node = _merge(mode="ai_review")
    node.llm = FakeLLM([('{"title": "半截', "length"), ('{"title": "还是半截', "length")])
    ctx = _ctx(node)
    assert node.reduce(ctx, [_e("甲", n="1")]) is None
    assert any("截断" in s for s in ctx.said)


# ---------------------------------------------------------------- 提示词
def test_the_builtin_prompts_are_visible_in_the_schema():
    """画布要能展示「现在的默认是什么」，所以默认全文跟着 schema 一起下发。"""
    from feedgraph.nodes.reduce_merge import LINE_SYSTEM, REVIEW_SYSTEM

    props = ReduceMerge.SCHEMA["properties"]
    assert props["summary_prompt"]["prompt_default"] == LINE_SYSTEM
    assert props["review_prompt"]["prompt_default"] == REVIEW_SYSTEM
    assert props["summary_prompt"]["default"] == ""
    assert props["summary_prompt"]["multiline"] is True


def test_a_custom_summary_prompt_reaches_the_model(root):
    node = _merge(mode="ai_summary", summary_prompt="只写一句话，别解释。")
    node.llm = FakeLLM(json.dumps({"summary": "一句话"}))
    node.reduce(_ctx(node), [_e("甲", body="长" * 80)])
    assert node.llm.systems == ["只写一句话，别解释。"]


def test_a_blank_summary_prompt_falls_back_to_the_builtin(root):
    from feedgraph.nodes.reduce_merge import LINE_SYSTEM

    node = _merge(mode="ai_summary", summary_prompt="   \n ")
    assert node.summary_system == LINE_SYSTEM.strip()
    node.llm = FakeLLM(json.dumps({"summary": "一句话"}))
    node.reduce(_ctx(node), [_e("甲", body="长" * 80)])
    assert node.llm.systems == [LINE_SYSTEM.strip()]


def test_a_custom_review_prompt_reaches_the_model(root):
    node = _merge(mode="ai_review", review_prompt="按时间线写，别分主题。")
    node.llm = FakeLLM(json.dumps({"title": "t", "body_html": "<p>b</p>"}))
    node.reduce(_ctx(node), [_e("甲")])
    assert node.llm.systems == ["按时间线写，别分主题。"]


def test_clearing_a_prompt_returns_to_the_same_cache_chain(monkeypatch):
    """恢复默认 = 存空。空和「粘回默认原文」必须算同一条链，否则恢复默认=白花钱重算。"""
    from feedgraph.nodes.reduce_merge import LINE_SYSTEM

    monkeypatch.setenv("FG_LLM_BASE", "https://example.com/v1")
    monkeypatch.setenv("FG_LLM_KEY", "sk-test")
    builtin = _merge(mode="ai_summary")
    pasted = _merge(mode="ai_summary", summary_prompt=LINE_SYSTEM)
    custom = _merge(mode="ai_summary", summary_prompt=LINE_SYSTEM + "\n再短一点")
    assert builtin.param_hash_input() == pasted.param_hash_input()
    assert builtin.param_hash_input() != custom.param_hash_input()


def test_structured_review_drops_unknown_and_duplicate_urls(root):
    node = _merge(mode="ai_review")
    a, b = _e("甲", n="1"), _e("乙", n="2")
    node.llm = FakeLLM(json.dumps({
        "title": "今日",
        "categories": [
            {"name": "主题一", "items": [
                {"title": "甲改", "url": a.url, "summary": "一"},
                {"title": "乙", "url": b.url + "?utm_source=x", "summary": "二"},
                {"title": "编的", "url": "https://evil.example/x", "summary": "坏"}]},
            {"name": "主题二", "items": [
                {"title": "甲重复", "url": a.url, "summary": "重复"}]},
        ],
    }))
    ctx = _ctx(node)
    out = node.reduce(ctx, [a, b])
    assert out["count"] == 2 and out["items"] == 2
    assert [c["name"] for c in out["categories"]] == ["主题一"]
    assert out["categories"][0]["items"][1]["url"] == b.url     # canonical 归一
    body = out["body_html"]
    assert "主题一" in body and "evil.example" not in body
    assert body.count(a.url) == 1
    assert any("丢弃 1 条不认识" in s for s in ctx.said)


def test_structured_review_with_no_valid_url_produces_nothing(root):
    node = _merge(mode="ai_review")
    node.llm = FakeLLM(json.dumps({"title": "x", "categories": [
        {"name": "n", "items": [{"url": "https://bad.example/x"}]}]}))
    ctx = _ctx(node)
    assert node.reduce(ctx, [_e("甲")]) is None
    assert any("不产条目" in s for s in ctx.said)


def test_legacy_body_html_still_works_for_custom_prompts(root):
    """自定义提示词还按老格式输出 body_html 的，不能被新格式挡住。"""
    node = _merge(mode="ai_review", review_prompt="老提示词")
    node.llm = FakeLLM(json.dumps({"title": "旧格式", "body_html": "<p>正文</p>"}))
    out = node.reduce(_ctx(node), [_e("甲")])
    assert out["body_html"] == "<p>正文</p>" and "categories" not in out


class PreSummaryLLM:
    """按 system 区分「预先摘要」和「综述」两次调用。"""

    def __init__(self, summary_reply_ok: bool = True):
        self.summary_reply_ok = summary_reply_ok
        self.summary_calls = 0
        self.review_calls = 0
        self.review_users: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0

    def complete(self, system, user, **kw):
        if "单篇文章摘要" in system:
            self.summary_calls += 1
            if not self.summary_reply_ok:
                return "not json", {}
            title = user.split("标题：")[1].split("\n")[0]
            return json.dumps({"summary": f"摘要-{title}", "points": ["要点一"]},
                              ensure_ascii=False), {}
        self.review_calls += 1
        self.review_users.append(user)
        urls = re.findall(r"URL: (\S+)", user)
        return json.dumps({"title": "日报", "categories": [
            {"name": "主题", "items": [
                {"url": u, "title": "条", "summary": "s"} for u in urls]}]},
            ensure_ascii=False), {}


def test_summary_workers_is_performance_only(monkeypatch):
    monkeypatch.setenv("FG_LLM_BASE", "https://example.com/v1")
    monkeypatch.setenv("FG_LLM_KEY", "sk-test")
    a = _merge(mode="ai_review", pre_summary=True)
    b = _merge(mode="ai_review", pre_summary=True, summary_workers=8)
    assert a.param_hash_input() == b.param_hash_input()


def test_pre_summary_feeds_summaries_into_the_review(root):
    node = _merge(mode="ai_review", pre_summary=True)
    node.llm = PreSummaryLLM()
    ctx = _ctx(node)
    out = node.reduce(ctx, [_e("甲", body="内容" * 60, n="1"),
                            _e("乙", body="内容" * 60, n="2")])
    assert out["count"] == 2
    assert node.llm.summary_calls == 2
    assert "摘要-甲" in node.llm.review_users[0]
    assert "要点一" in node.llm.review_users[0]
    assert node.llm.review_users[0].count("摘要：") == 2


def test_pre_summary_cache_is_independent_of_the_review_chain(root, tmp_path):
    """改综述提示词（chain 变了）不该让单篇摘要重算——钱要花在内容上。"""
    derive = Derive(root / "data" / "derive.sqlite")
    entries = [_e("甲", body="内容" * 60, n="1"),
               _e("乙", body="内容" * 60, n="2")]

    node = _merge(mode="ai_review", pre_summary=True)
    node.llm = PreSummaryLLM()
    _reduce_cached(node, _ctx(node, derive=derive), entries, derive, "ts")
    assert node.llm.summary_calls == 2 and node.llm.review_calls == 1

    # 同一个节点（缓存键含 node id）换了综述提示词：日报要重写，摘要不该重付
    node2 = _merge(mode="ai_review", pre_summary=True,
                   review_prompt="只输出 JSON：{\"title\": \"…\", \"body_html\": \"…\"}")
    node2.llm = PreSummaryLLM()
    _reduce_cached(node2, _ctx(node2, derive=derive, chain="c2"), entries, derive, "ts2")
    assert node2.llm.review_calls == 1
    assert node2.llm.summary_calls == 0


def test_pre_summary_failure_falls_back_to_body_and_is_retried(root):
    node = _merge(mode="ai_review", pre_summary=True)
    node.llm = PreSummaryLLM(summary_reply_ok=False)
    entries = [_e("甲", body="内容" * 60, n="1")]
    ctx = _ctx(node)
    out = node.reduce(ctx, entries)
    assert out["count"] == 1
    assert "正文：" in node.llm.review_users[0]
    assert "摘要：" not in node.llm.review_users[0]
    # 没摘要 → 不写缓存：第二次还得再试
    node.llm = PreSummaryLLM(summary_reply_ok=False)
    node.reduce(_ctx(node), entries)
    assert node.llm.summary_calls == 1


def test_pre_summary_off_does_not_call_the_model_twice(root):
    node = _merge(mode="ai_review")
    node.llm = FakeLLM(json.dumps({"title": "t", "body_html": "<p>b</p>"}))
    node.reduce(_ctx(node), [_e("甲")])
    assert len(node.llm.calls) == 1


# ---------------------------------------------------------------- 身份与缓存
def test_entry_identity_is_the_period_not_the_members():
    node = _merge(mode="titles")
    ctx = _ctx(node)
    first = node.make_entry(ctx, "2026-05-10", [_e("甲", n="1")], {"body_html": "a"})
    later = node.make_entry(ctx, "2026-05-10",
                            [_e("甲", n="1"), _e("乙", when=NOW + dt.timedelta(hours=1), n="2")],
                            {"body_html": "b"})
    assert first.id == later.id                          # 一天一条：加内容不换身份
    assert later.updated > first.updated                 # 但阅读器要知道内容变了
    assert first.id != node.make_entry(ctx, "2026-05-11", [_e("甲", n="1")],
                                       {"body_html": "a"}).id


def test_mixed_source_icons_are_not_inherited():
    node = _merge(mode="titles")

    def one(icon: str) -> Entry:
        return Entry(id=entry_id("s", icon), source="s", url="https://e.com/x",
                     title=icon, body="<p>b</p>", lang="zh", published=NOW,
                     fetched=NOW, source_icon=icon)

    ctx = _ctx(node)
    same = node.make_entry(ctx, "d", [one("a"), one("a")], {"body_html": ""})
    mixed = node.make_entry(ctx, "d", [one("a"), one("b")], {"body_html": ""})
    assert same.source_icon == "a" and mixed.source_icon == ""


def test_reduce_runs_through_the_cache(root):
    db = root / "data" / "derive.sqlite"
    db.parent.mkdir(parents=True, exist_ok=True)
    derive = Derive(db)
    node = _merge(mode="titles")
    ctx = _ctx(node)
    day1 = [_e(f"甲{i}", when=dt.datetime(2026, 5, 9, 10, 0, tzinfo=dt.UTC), n=f"a{i}")
            for i in range(2)]

    first, hits, misses = _reduce_cached(node, ctx, day1, derive, "ts")
    assert len(first) == 1 and hits == 0 and misses == 1

    again, hits, _ = _reduce_cached(node, ctx, day1, derive, "ts")
    assert again[0].id == first[0].id and hits == 1      # 没新成员就不再调用模型

    day1 += [_e("乙", when=dt.datetime(2026, 5, 9, 12, 0, tzinfo=dt.UTC), n="b")]
    more, hits, misses = _reduce_cached(node, ctx, day1, derive, "ts")
    assert hits == 0 and misses == 1                     # 多一条就得重算
    assert more[0].id == first[0].id                     # 但身份不变
    assert more[0].derived["mg"]["count"] == 3


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    # AI 模式在构造时会解析端点：给一条假的，别依赖开发机的配置
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "endpoints.json").write_text(json.dumps({"endpoints": [
        {"id": "fake", "label": "fake", "base_url": "http://127.0.0.1:1/v1",
         "api_key": "k", "models": ["m"], "default": True}]}))
    return tmp_path
