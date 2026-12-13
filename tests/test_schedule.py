"""定时：间隔解析、该不该跑、跑完记什么，以及「不排队」这条。

这一层最容易错的地方不是算时间，是**状态**：跑失败要不要推进 last、上一趟没跑完要不要
排队、重启后要不要把错过的补一遍。这里有名字的测试各钉一条。
"""
from __future__ import annotations

import datetime as dt
import tomllib

import pytest

from feedgraph import graphs, paths, schedule


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_root", tmp_path)
    return tmp_path


def _graph(name: str, every: str = "", nodes: str = "") -> str:
    """建一张图，返回它的 **id**（id 现在是生成的，不再是名字）。"""
    p = graphs.create(name)
    if every:
        text = p.read_text().replace("[graph]", f'[graph]\nevery = "{every}"', 1)
        p.write_text(text)
    if nodes:
        p.write_text(p.read_text() + nodes)
    return graphs.resolve(p.stem)["id"]


# ---------------------------------------------------------------- 间隔
@pytest.mark.parametrize("text,secs", [
    ("30s", 30), ("15m", 900), ("6h", 21600), ("2d", 172800),
    (" 15 m ", 900),            # 空格容忍
    ("", 0), (None, 0),         # 不声明 = 不定时
])
def test_parse_every(text, secs):
    assert schedule.parse_every(text) == secs


def test_parse_every_refuses_nonsense():
    for bad in ("abc", "15", "5s", "-1m", "1.5h"):
        with pytest.raises(schedule.ScheduleError):
            schedule.parse_every(bad)


# ---------------------------------------------------------------- 该不该跑
def test_due_logic():
    now = dt.datetime(2026, 11, 8, 12, tzinfo=dt.UTC)
    assert schedule.due(900, None, now) is True                      # 从没跑过 → 跑
    assert schedule.due(900, now - dt.timedelta(seconds=899), now) is False
    assert schedule.due(900, now - dt.timedelta(seconds=901), now) is True
    assert schedule.due(0, None, now) is False                       # 没声明节奏 → 不跑


def test_plan_reads_every_from_the_graph_file(root):
    daily = _graph("daily", "15m")
    weekly = _graph("weekly")
    rows = {r["id"]: r for r in schedule.plan()}
    assert rows[daily]["kind"] == "every"
    assert rows[daily]["every_text"] == "15m" and rows[daily]["rhythm_text"] == "每 15 分钟（距上次跑完）"
    assert rows[weekly]["kind"] == "" and rows[weekly]["overdue"] is False


def test_plan_survives_a_broken_graph(root):
    ok = _graph("ok", "15m")
    bad = paths.root() / "graphs" / "bad.toml"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("这不是 toml {{{")
    rows = {r["id"]: r for r in schedule.plan()}
    assert rows[ok]["kind"] == "every"
    assert rows["bad"]["error"]                          # 坏的那张单独报错，不拖垮别的


# ---------------------------------------------------------------- 跑一趟
def _runner(calls: list):
    def run(path):
        calls.append(path)
        class M:
            entries_out = 3
            entries_new = 2      # 源：新入库
            out_new = 1          # 出口：新增
            out_changed = 0
        return {"metrics": [M()]}
    return run


def test_tick_runs_overdue_and_records_state(root):
    gid = _graph("daily", "15m")
    calls: list = []
    s = schedule.Scheduler(runner=_runner(calls), log=lambda *_: None)
    assert s.tick_once() == [gid]
    assert len(calls) == 1
    st = schedule.load_state()[gid]
    # 三个数分开记：源新入库 / 出口新增 / 出口改动。
    # 以前的 `entries` 是所有节点 entries_out 的和（中间节点一多就虚高），已删
    assert st["ok"] is True and st["last"]
    assert (st["src_new"], st["out_new"], st["out_changed"]) == (2, 1, 0)


def test_tick_does_not_run_twice_in_a_row(root):
    _graph("daily", "15m")
    calls: list = []
    s = schedule.Scheduler(runner=_runner(calls), log=lambda *_: None)
    s.tick_once()
    assert s.tick_once() == []                 # 刚跑过，还没到点
    assert len(calls) == 1


def test_graph_without_every_is_never_run(root):
    _graph("weekly")
    calls: list = []
    assert schedule.Scheduler(runner=_runner(calls), log=lambda *_: None).tick_once() == []
    assert calls == []


def test_failure_is_recorded_and_does_not_advance_like_success(root):
    gid = _graph("daily", "15m")

    def boom(path):
        raise RuntimeError("网关 502")

    s = schedule.Scheduler(runner=boom, log=lambda *_: None)
    s.tick_once()
    st = schedule.load_state()[gid]
    assert st["ok"] is False and "网关 502" in st["error"]


def test_a_long_run_is_not_queued(root):
    """上一趟还没跑完：这一轮跳过。排队只会把「慢了」变成「越来越慢」。"""
    gid = _graph("daily", "15m")
    calls: list = []
    s = schedule.Scheduler(runner=_runner(calls), log=lambda *_: None)
    lock = schedule.lock_for(gid)
    lock.acquire()
    try:
        assert s.tick_once() == []
        assert calls == []
        assert schedule.busy(gid) is True
    finally:
        lock.release()
    assert s.tick_once() == [gid]          # 放开之后就跑了


def test_locks_are_per_graph(root):
    """一张图的长跑不能挡住别的图——这是多图之后最容易坏的假设。"""
    a = _graph("a", "15m")
    b = _graph("b", "15m")
    calls: list = []
    s = schedule.Scheduler(runner=_runner(calls), log=lambda *_: None)
    held = schedule.lock_for(a)
    held.acquire()
    try:
        assert s.tick_once() == [b]
        assert schedule.busy(a) is True and schedule.busy(b) is False
    finally:
        held.release()


def test_run_once_returns_none_when_locked(root):
    gid = _graph("daily", "15m")
    s = schedule.Scheduler(runner=_runner([]), log=lambda *_: None)
    lock = schedule.lock_for(gid)
    lock.acquire()
    try:
        assert s.run_once(gid) is None
    finally:
        lock.release()


def test_state_file_is_readable_json(root):
    gid = _graph("daily", "15m")
    schedule.Scheduler(runner=_runner([]), log=lambda *_: None).tick_once()
    import json
    d = json.loads(schedule.state_path().read_text())
    assert set(d[gid]) >= {"last", "ok", "seconds", "src_new", "out_new", "out_changed"}


def test_saving_every_keeps_the_rest_of_the_file(root):
    from feedgraph import tomledit
    gid = _graph("daily")
    p = graphs.path_of(gid)
    before = tomllib.loads(p.read_text())
    tomledit.set_graph_meta(p, {"every": "6h"})
    after = tomllib.loads(p.read_text())
    assert after["graph"]["every"] == "6h"
    assert after["graph"]["name"] == before["graph"]["name"]
    assert after.get("node", []) == before.get("node", [])
    tomledit.set_graph_meta(p, {"every": None})
    assert "every" not in tomllib.loads(p.read_text())["graph"]


# ---------------------------------------------------------------- cron
UTC = dt.UTC


def _cron(expr: str, tz=UTC) -> schedule.Cron:
    return schedule.Cron(expr, tz)


def test_cron_matches_minute_and_hour():
    c = _cron("30 20 * * *")
    assert c.match(dt.datetime(2026, 11, 8, 20, 30, tzinfo=UTC)) is True
    assert c.match(dt.datetime(2026, 11, 8, 20, 31, tzinfo=UTC)) is False
    assert c.match(dt.datetime(2026, 11, 8, 21, 30, tzinfo=UTC)) is False


def test_cron_friday_evening_is_what_weekly_reports_use():
    """周一=0 的 Python 和周日=0 的 cron 之间错一位，这是这个功能最容易写错的地方。"""
    c = _cron("0 20 * * 5")
    friday = dt.datetime(2026, 11, 13, 20, 0, tzinfo=UTC)      # 2026-11-13 是周五
    assert friday.weekday() == 4
    assert c.match(friday) is True
    assert c.match(friday + dt.timedelta(days=1)) is False      # 周六不算
    assert c.next_after(dt.datetime(2026, 11, 9, 0, 0, tzinfo=UTC)) == friday


def test_cron_sunday_accepts_both_zero_and_seven():
    d = dt.datetime(2026, 11, 15, 9, 0, tzinfo=UTC)             # 周日
    assert d.weekday() == 6
    assert _cron("0 9 * * 0").match(d) and _cron("0 9 * * 7").match(d)


def test_cron_steps_ranges_and_lists():
    c = _cron("*/15 9-11 * * 1,3")
    assert c.match(dt.datetime(2026, 11, 9, 9, 0, tzinfo=UTC)) is True     # 周一 9:00
    assert c.match(dt.datetime(2026, 11, 9, 10, 45, tzinfo=UTC)) is True
    assert c.match(dt.datetime(2026, 11, 9, 12, 0, tzinfo=UTC)) is False   # 小时超范围
    assert c.match(dt.datetime(2026, 11, 10, 10, 45, tzinfo=UTC)) is False  # 周二


def test_cron_day_of_month_or_day_of_week():
    """标准 cron 的怪规则：日和周都被限定时，任一命中即算。"""
    c = _cron("0 0 1 * 1")           # 每月 1 号 **或** 每周一
    assert c.match(dt.datetime(2026, 11, 1, 0, 0, tzinfo=UTC)) is True     # 1 号（周日）
    assert c.match(dt.datetime(2026, 12, 1, 0, 0, tzinfo=UTC)) is True     # 1 号（周二）
    assert c.match(dt.datetime(2026, 11, 2, 0, 0, tzinfo=UTC)) is True     # 周一
    assert c.match(dt.datetime(2026, 11, 4, 0, 0, tzinfo=UTC)) is False    # 周三、非 1 号


def test_cron_refuses_nonsense():
    for bad in ("0 20 * *", "0 20 * * 5 6", "60 * * * *", "0 24 * * *",
                "* * 0 * *", "0 0 * * 8", "a b c d e", "*/0 * * * *"):
        with pytest.raises(schedule.ScheduleError):
            schedule.Cron(bad)


def test_cron_tz_shifts_the_wall_clock():
    """周五 20:00 是图自己的时区里的 20:00；UTC 里就是 12:00。"""
    from zoneinfo import ZoneInfo
    sh = ZoneInfo("Asia/Shanghai")
    c = schedule.Cron("0 20 * * 5", sh)
    assert c.match(dt.datetime(2026, 11, 13, 12, 0, tzinfo=UTC)) is True
    assert c.match(dt.datetime(2026, 11, 13, 20, 0, tzinfo=UTC)) is False


def test_parse_rhythm_accepts_both_and_rejects_both():
    assert schedule.parse_rhythm("15m") == ("every", "15m")
    assert schedule.parse_rhythm("0 20 * * 5") == ("cron", "0 20 * * 5")
    assert schedule.parse_rhythm("") == ("", "")
    with pytest.raises(schedule.ScheduleError):
        schedule.parse_rhythm("每小时")


def test_cron_text_speaks_human():
    """卡片上那句「上次/下次」是给人看的：认得出来的 cron 该译成人话。"""
    assert schedule.cron_text("30 7 * * *") == "每天 07:30"
    assert schedule.cron_text("40 20 * * 5") == "每周五 20:40"
    assert schedule.cron_text("0 20 * * 7") == "每周日 20:00"      # 7 也是周日
    assert schedule.cron_text("0 9 1 * *") == "每月 1 号 09:00"
    assert schedule.cron_text("0 */4 * * *") == "每 4 小时"
    assert schedule.cron_text("15 */2 * * *") == "每 2 小时（第 15 分）"
    assert schedule.cron_text("*/15 * * * *") == "每 15 分钟"
    # 多个小时 / 区间这种写不成人话的，维持原样（也说明是手写的）
    assert schedule.cron_text("0 8,20 * * *") == "每天 08:00、20:00"
    assert schedule.cron_text("0 8 * * 1-5") == "cron 0 8 * * 1-5"


def test_both_every_and_cron_is_an_error(root):
    gid = _graph("daily")
    p = graphs.path_of(gid)
    p.write_text(p.read_text().replace("[graph]", '[graph]\nevery = "15m"\ncron = "0 20 * * *"', 1))
    row = schedule.plan()[0]
    assert row["kind"] == "" and "只能写一个" in row["error"]


def test_cron_graph_waits_for_the_next_slot_not_now(root):
    """新建一张 cron 图不该立刻跑一趟——否则周报会在周二冒出来。"""
    gid = _graph("weekly")
    p = graphs.path_of(gid)
    p.write_text(p.read_text().replace("[graph]", '[graph]\ncron = "0 20 * * 5"', 1))
    calls: list = []
    s = schedule.Scheduler(runner=_runner(calls), log=lambda *_: None)
    assert s.tick_once() == []                       # 只记基线
    assert calls == []
    assert schedule.load_state()[gid]["last"]        # 基线已落盘
    assert s.tick_once() == []                       # 下一轮也不会跑


def test_cron_graph_is_overdue_after_its_slot(root):
    gid = _graph("weekly")
    p = graphs.path_of(gid)
    p.write_text(p.read_text().replace("[graph]", '[graph]\ncron = "0 20 * * 5"', 1))
    old = (dt.datetime.now(dt.UTC) - dt.timedelta(days=8)).isoformat(timespec="seconds")
    schedule.save_state({gid: {"last": old, "ok": True}})
    calls: list = []
    assert schedule.Scheduler(runner=_runner(calls), log=lambda *_: None).tick_once() == [gid]
    assert len(calls) == 1


def test_paused_graph_is_not_due(root):
    """暂停：节奏留着，但调度跳过；overdue 恒为 False。"""
    gid = _graph("daily", "15m")
    assert schedule.plan()[0]["paused"] is False
    p = graphs.path_of(gid)
    p.write_text(p.read_text().replace("[graph]", "[graph]\npaused = true", 1))
    row = schedule.plan()[0]
    assert row["paused"] is True
    assert row["overdue"] is False
    assert row["next_text"] == "已暂停"
    calls: list = []
    assert schedule.Scheduler(runner=_runner(calls), log=lambda *_: None).tick_once() == []
    assert calls == []
