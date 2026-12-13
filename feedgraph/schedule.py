"""定时跑：每张图在 `[graph] every = "15m"` 里说自己多久跑一趟。

为什么放在图的 TOML 里而不是另一个配置：**它就是这张图的属性**，和节点参数一起
diff、一起 review、复制图的时候一起走。放在别处，复制出来的图会莫名其妙共用一条日程。

几个刻意的决定：

两种节奏，说清楚各自是什么：

    every = "15m"        **隔多久一次**。不关心时区，好测试。适合「跟着源跑」的图。
    cron  = "0 20 * * 5" **墙上的钟点**。周五 20:00。适合日报/周报这种要跟人对齐的。

为什么两种都要：它们的失败方式不一样。`every` 在重启后是「补一趟就继续」，cron 在重启后
是「这周的周五错过了就是错过了」——后者必须能按钟点算，否则「周五晚上 8 点」会漂成
「上次跑完 168 小时之后」。

`paused = true` 是**暂停**：节奏配置留着，调度跳过它；「继续」就是把这一行删掉。
暂停不影响手动「立即运行」——那是人的决定，不是定时器。

cron 只认标准的五段（分 时 日 月 周），**不认秒**，也不认 `@daily` 之类的别名。
两次时间点撞车（同时写了 every 和 cron）直接报错，不猜你想要哪个。
2. **重启不补跑 N 次**。进程停了三小时，起来只补**一趟**（因为源节点吐的是整个窗口，
   中间那几趟本来就没有额外价值）。
3. **错过不阻塞**。这一趟还在跑就别再开下一趟，也不排队——排队只会把「慢了」变成「越来越慢」。
   这张图的 `last` 只在真的跑完之后才推进。
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import threading
import traceback

from .graphs import ids, path_of
from .paths import data

EVERY_RE = re.compile(r"^\s*(\d+)\s*([smhd])\s*$", re.I)
CRON_RE = re.compile(r"^\s*(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\S+)\s*$")

# 星期的中文名（cron 里 0 和 7 都是周日）。给「每周五 20:00」这种人话回显用。
WEEK_NAMES = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"]
_DAILY = re.compile(r"^(\d{1,2}) (\d{1,2}) \* \* \*$")
_WEEKLY = re.compile(r"^(\d{1,2}) (\d{1,2}) \* \* ([0-7])$")
_MONTHLY = re.compile(r"^(\d{1,2}) (\d{1,2}) (\d{1,2}) \* \*$")
_HOURLY = re.compile(r"^(\d{1,2}) \*/(\d{1,2}) \* \* \*$")
_MINUTELY = re.compile(r"^\*/(\d{1,2}) \* \* \* \*$")
_DAILY_MANY = re.compile(r"^(\d{1,2}) (\d{1,2}(?:,\d{1,2})+) \* \* \*$")


_UNIT_CN = {"s": "秒", "m": "分钟", "h": "小时", "d": "天"}


def every_text(raw: str) -> str:
    """`3h` → `每 3 小时`。卡片上那句是给人看的，不该让人自己解 `1d`。"""
    m = EVERY_RE.match((raw or "").strip())
    if not m:
        return "每 " + (raw or "").strip() if (raw or "").strip() else ""
    return f"每 {m.group(1)} {_UNIT_CN[m.group(2).lower()]}"


def cron_text(expr: str) -> str:
    """cron → 人话。认得的就翻（`30 7 * * *` → 每天 07:30），认不得就原样给出。

    卡片上那句「上次/下次」是给人看的，`cron 30 7 * * *` 得自己解码才算读懂了。
    """
    e = " ".join((expr or "").split())
    m = _DAILY.match(e)
    if m:
        return f"每天 {int(m.group(2)):02d}:{int(m.group(1)):02d}"
    m = _WEEKLY.match(e)
    if m:
        dow = int(m.group(3)) % 7                      # 7 也是周日
        return f"每{WEEK_NAMES[dow]} {int(m.group(2)):02d}:{int(m.group(1)):02d}"
    m = _DAILY_MANY.match(e)                 # 一天多个点：0 8,20 * * *
    if m:
        mm = int(m.group(1))
        return "每天 " + "、".join(f"{int(h):02d}:{mm:02d}" for h in m.group(2).split(","))
    m = _MONTHLY.match(e)
    if m:
        return f"每月 {int(m.group(3))} 号 {int(m.group(2)):02d}:{int(m.group(1)):02d}"
    m = _HOURLY.match(e)
    if m:
        minute, step = int(m.group(1)), int(m.group(2))
        return f"每 {step} 小时" + (f"（第 {minute} 分）" if minute else "")
    m = _MINUTELY.match(e)
    if m:
        return f"每 {int(m.group(1))} 分钟"
    return f"cron {e}"
UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}
MIN_EVERY = 30          # 比这更密没有意义：一趟 run 本身就常常要几十秒


class ScheduleError(ValueError):
    pass


def parse_every(text: str) -> int:
    """`15m` → 900。空串/None → 0（= 不定时）。"""
    if text is None or str(text).strip() == "":
        return 0
    m = EVERY_RE.match(str(text))
    if not m:
        raise ScheduleError(f"读不懂的时间间隔 {text!r}（写 30s / 15m / 6h / 2d）")
    secs = int(m.group(1)) * UNIT[m.group(2).lower()]
    if secs < MIN_EVERY:
        raise ScheduleError(f"间隔至少 {MIN_EVERY} 秒")
    return secs


# 每张图一把锁，进程内共享：定时器与画布的「运行」必须互斥，不同图之间不互斥
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def lock_for(gid: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(gid, threading.Lock())


def busy(gid: str) -> bool:
    return lock_for(gid).locked()


def running_now() -> list[str]:
    """哪些图此刻在跑（锁被占着）。画布和 /api/schedule 用它显示状态。"""
    with _LOCKS_GUARD:
        return sorted(g for g, lk in _LOCKS.items() if lk.locked())


class Cron:
    """五段 cron（分 时 日 月 周）。只在图自己的时区里算，输出一律是 UTC。

    日与周同时被限定时的规则跟标准 cron 一致：**任一满足即命中**（`0 0 1 * 1` = 每月 1 号
    或每周一）。这条最容易被忘，`tests/test_schedule.py` 里单独钉了一条。
    """

    def __init__(self, expr: str, tz=None):
        m = CRON_RE.match(expr or "")
        if not m:
            raise ScheduleError(f"cron 要五段（分 时 日 月 周），收到 {expr!r}")
        self.expr = " ".join(m.groups())
        self.minute = _field(m.group(1), 0, 59, "分")
        self.hour = _field(m.group(2), 0, 23, "时")
        self.dom = _field(m.group(3), 1, 31, "日")
        self.month = _field(m.group(4), 1, 12, "月")
        self.dow = _field(m.group(5), 0, 7, "周")
        if self.dow:                                  # 标准 cron 里 0 和 7 都是周日
            self.dow = {0 if d == 7 else d for d in self.dow}
        self.tz = tz or _local_tz()

    def _day_ok(self, d: dt.datetime) -> bool:
        dow = (d.weekday() + 1) % 7                    # Python 周一=0 → cron 周日=0
        if self.dom is not None and self.dow is not None:
            return d.day in self.dom or dow in self.dow
        if self.dom is not None:
            return d.day in self.dom
        if self.dow is not None:
            return dow in self.dow
        return True

    @staticmethod
    def _has(field: set[int] | None, value: int) -> bool:
        return field is None or value in field        # None = `*`，通配

    def match(self, d: dt.datetime) -> bool:
        # 一定要先换算到图自己的时区：「周五 20:00」说的是那个时区的 20:00
        d = d.astimezone(self.tz)
        return (self._has(self.minute, d.minute) and self._has(self.hour, d.hour)
                and self._has(self.month, d.month) and self._day_ok(d))

    def next_after(self, when: dt.datetime) -> dt.datetime | None:
        """`when` 之后（不含）第一个命中点。找不到就返回 None（例如 2 月 30 号）。"""
        t = when.astimezone(self.tz).replace(second=0, microsecond=0)
        t += dt.timedelta(minutes=1)
        # 上限一年：再久的表达式基本是写错了，别在这里死循环
        for _ in range(366 * 24 * 60):
            if self.match(t):
                return t
            t += dt.timedelta(minutes=1)
        return None


def _field(spec: str, lo: int, hi: int, label: str) -> set[int] | None:
    """`*` → None（通配）；其余 → 命中集合。支持 n、a-b、*/s、a-b/s、逗号列表。"""
    if spec == "*":
        return None
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        body = part
        if "/" in part:
            body, _, s = part.partition("/")
            if not s.isdigit() or int(s) == 0:
                raise ScheduleError(f"cron 的{label}步长不合法：{part!r}")
            step = int(s)
        if body == "*":
            a, b = lo, hi
        elif "-" in body:
            x, _, y = body.partition("-")
            if not (x.isdigit() and y.isdigit()):
                raise ScheduleError(f"cron 的{label}范围不合法：{part!r}")
            a, b = int(x), int(y)
        elif body.isdigit():
            a = b = int(body)
        else:
            raise ScheduleError(f"cron 的{label}读不懂：{part!r}")
        if a > b or a < lo or b > hi:
            raise ScheduleError(f"cron 的{label}超出范围 {lo}-{hi}：{part!r}")
        out.update(range(a, b + 1, step))
    return out


def _local_tz():
    return dt.datetime.now().astimezone().tzinfo


def tz_of(meta: dict):
    name = (meta.get("tz") or "").strip()
    if not name:
        return _local_tz()
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception as e:
        raise ScheduleError(f"时区 {name!r} 不认识（例如 Asia/Shanghai）") from e


def parse_rhythm(text: str) -> tuple[str, str]:
    """一个输入框收两种写法：`15m` / `0 20 * * 5`。返回 (类型, 归一化后的值)。"""
    raw = (text or "").strip()
    if not raw:
        return "", ""
    if CRON_RE.match(raw):
        Cron(raw)                       # 先验一遍，别把错的写进文件
        return "cron", " ".join(raw.split())
    parse_every(raw)                    # 不是 cron 就必须是间隔，否则报错
    return "every", raw


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _iso(t: dt.datetime | None) -> str:
    return t.astimezone(dt.UTC).isoformat(timespec="seconds") if t else ""


def _parse(s: str) -> dt.datetime | None:
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.UTC)


def state_path() -> pathlib.Path:
    return data("schedule.json")


def load_state() -> dict:
    p = state_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(st: dict) -> None:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def due(every: int, last: dt.datetime | None, now: dt.datetime) -> bool:
    if every <= 0:
        return False
    if last is None:
        return True
    return (now - last).total_seconds() >= every


def rhythm_of(meta: dict) -> tuple[int, Cron | None]:
    """`every` 和 `cron` 只能写一个：一个是间隔，一个是钟点，同时写就是在问「听谁的」。"""
    every_text = str(meta.get("every") or "").strip()
    cron_text = str(meta.get("cron") or "").strip()
    if every_text and cron_text:
        raise ScheduleError("every 和 cron 只能写一个（每 15 分钟 / 周五 20:00，别同时要）")
    if cron_text:
        return 0, Cron(cron_text, tz_of(meta))
    return parse_every(every_text), None


def preview(rhythm: str, tz=None, now: dt.datetime | None = None, count: int = 3) -> dict:
    """这个节奏接下来几次什么时候跑。

    卡片上那行「下次 12-05 08:00 · 12-05 20:00」就是它——比任何文字说明都管用：
    配置偏了，看时间一眼就知道。
    """
    try:
        kind, value = parse_rhythm(rhythm)
    except ScheduleError as e:
        return {"ok": False, "error": str(e), "next": [], "text": ""}
    if not kind:
        return {"ok": True, "kind": "", "next": [], "text": ""}
    if kind == "every":
        # 间隔没有绝对时刻：它从「上次跑完」开始算
        return {"ok": True, "kind": "every", "next": [],
                "text": f"{every_text(value)}（从上次跑完算起）"}
    cron = Cron(value, tz)
    cur = now or _now()
    hits: list[dt.datetime] = []
    for _ in range(max(1, count)):
        nxt = cron.next_after(cur)
        if nxt is None:
            break
        hits.append(nxt)
        cur = nxt
    if not hits:
        return {"ok": False, "error": "这个表达式永远不会触发", "next": [], "text": ""}
    shown = [x.astimezone(cron.tz).strftime("%m-%d %H:%M") for x in hits]
    return {"ok": True, "kind": "cron", "cron": cron.expr, "next": shown,
            "text": "下次 " + " · ".join(shown)}


def plan() -> list[dict]:
    """每张图的节奏、下次时间、上次结果——`/api/schedule`、图册首页和启动日志都用它。"""
    from .graph import Graph

    st = load_state()
    now = _now()
    out = []
    for gid in ids():
        try:
            g = Graph.load(path_of(gid))
            meta = g.meta or {}
            every, cron = rhythm_of(meta)
        except Exception as e:                   # 图坏了不该让整张日程表读不出来
            out.append({"id": gid, "kind": "", "rhythm_text": "", "every_text": "",
                        "cron": "", "tz": "",
                        "last": "", "last_text": "",
                        "next": "", "next_text": "",
                        "overdue": False, "ok": None, "error": str(e), "seconds": None,
                        "src_new": None, "out_new": None, "out_changed": None,
                        "paused": False})
            continue

        row = st.get(gid) or {}
        paused = bool(meta.get("paused"))
        last = _parse(row.get("last", ""))
        if cron:
            # 从没跑过：以「此刻」为基线，等下一次钟点，不是立刻跑一趟
            base = last or now
            nxt = cron.next_after(base)
            overdue = bool(last and nxt and nxt <= now)
            rhythm_text = cron_text(cron.expr)
        else:
            nxt = last + dt.timedelta(seconds=every) if last and every else None
            overdue = due(every, last, now)
            # `every` 是「距上次跑完 N」，不是「第 N 点」——卡片上得说清楚，
            # 否则和旁边那个按钟点预览的控件对不上
            rhythm_text = (f'{every_text(str(meta.get("every") or ""))}（距上次跑完）'
                           if every else "")

        tzname = str(meta.get("tz") or "").strip()
        # 「上次」也按图自己的时区显示，跟 next_text 同一套格式；跨年的补上年份
        local = (cron.tz if cron else _local_tz())
        last_text = ""
        if last:
            last_text = last.astimezone(local).strftime(
                "%Y-%m-%d %H:%M" if last.astimezone(local).year != now.astimezone(local).year
                else "%m-%d %H:%M")
        out.append({
            "id": gid, "kind": "cron" if cron else ("every" if every else ""),
            "rhythm_text": rhythm_text,
            "every_text": str(meta.get("every") or "").strip(),
            "cron": cron.expr if cron else "",
            "tz": tzname or f"本机 UTC{_now().astimezone().strftime('%z')[:3]}:00",
            "last": _iso(last), "last_text": last_text,
            "ok": row.get("ok"), "error": row.get("error", ""),
            "seconds": row.get("seconds"),
            "src_new": row.get("src_new"), "out_new": row.get("out_new"),
            "out_changed": row.get("out_changed"),
            "next": _iso(nxt),
            "overdue": False if paused else overdue,
            "paused": paused,
            "next_text": "已暂停" if paused else (
                (nxt.astimezone(cron.tz if cron else _local_tz())
                 .strftime("%Y-%m-%d %H:%M")) if nxt else ""),
        })
    return out


class Scheduler(threading.Thread):
    """一个后台线程，每隔 `tick` 秒看一遍谁该跑了。

    每张图一把锁：同一张图不重叠，不同图互不影响（长视频转录不该挡住别的图）。
    """

    def __init__(self, tick: int = 20, runner=None, log=print, start_delay: int = 10):
        super().__init__(daemon=True, name="feedgraph-schedule")
        self.tick = max(5, tick)
        self.runner = runner                 # 测试注入；默认走 runner.run_graph
        self.log = log
        self.start_delay = start_delay
        self.stop_flag = threading.Event()
        self.running: set[str] = set()
        self._first = True

    def run_once(self, gid: str, why: str = "") -> dict | None:
        """跑一趟。拿不到锁就返回 None（不排队：排队会把「慢」变成「越来越慢」）。"""
        lk = lock_for(gid)
        if not lk.acquire(blocking=False):
            return None
        self.running.add(gid)
        t0 = dt.datetime.now(dt.UTC)
        st = load_state()
        row = {"last": _iso(t0), "ok": False, "error": "", "seconds": None,
               "src_new": None, "out_new": None, "out_changed": None}
        try:
            path = path_of(gid)
            if self.runner is None:
                from .runner import run_graph
                res = run_graph(path, log=lambda m: None)
            else:
                res = self.runner(path)
            metrics = res.get("metrics") or []
            # 三个数各有各的出处：源新入库 / 出口新增 / 出口改动。
            # 以前那个 `entries` 是所有节点 entries_out 的和，中间节点一多就虚高。
            row.update(ok=True,
                       src_new=sum(int(getattr(m, "entries_new", 0)) for m in metrics),
                       out_new=sum(int(getattr(m, "out_new", 0)) for m in metrics),
                       out_changed=sum(int(getattr(m, "out_changed", 0)) for m in metrics),
                       seconds=round((dt.datetime.now(dt.UTC) - t0).total_seconds(), 1))
            self.log(f"[schedule] {gid} 跑完{why}：{row['seconds']}s，"
                     f"源 +{row['src_new']} 条，出口 +{row['out_new']}"
                     f"（改 {row['out_changed']}）")
            return row
        except Exception as e:
            row["error"] = f"{type(e).__name__}: {e}"
            row["seconds"] = round((dt.datetime.now(dt.UTC) - t0).total_seconds(), 1)
            self.log(f"[schedule] {gid} 失败：{row['error']}")
            self.log(traceback.format_exc(limit=3))
            return row
        finally:
            st[gid] = row
            save_state(st)
            self.running.discard(gid)
            lk.release()

    def tick_once(self) -> list[str]:
        """看一圈，跑掉该跑的。返回这一轮真跑了哪些图。"""
        did = []
        for row in plan():
            if row["error"] or not row["kind"] or not row["overdue"]:
                if row["kind"] == "cron" and not row["error"] and not row["last"]:
                    # 刚声明 cron 的图：以此刻为基线，等下一个钟点，不是马上跑
                    st = load_state()
                    st[row["id"]] = {**st.get(row["id"], {}),
                                     "last": _iso(_now()), "ok": None, "error": "",
                                     "seconds": None, "entries": None}
                    save_state(st)
                continue
            if busy(row["id"]):
                continue                    # 上一趟还没跑完：这一轮跳过，不排队
            why = "（重启后补一趟）" if self._first and not row["last"] else ""
            if self.run_once(row["id"], why):
                did.append(row["id"])
        self._first = False
        return did

    def run(self) -> None:                   # noqa: D401  threading 的入口
        if self.stop_flag.wait(self.start_delay):
            return
        while not self.stop_flag.is_set():
            try:
                self.tick_once()
            except Exception:
                self.log("[schedule] 调度出错：\n" + traceback.format_exc(limit=4))
            self.stop_flag.wait(self.tick)

    def stop(self) -> None:
        self.stop_flag.set()
