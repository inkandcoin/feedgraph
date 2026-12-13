"""filter.rank：让模型给每一条打分（0–100）再排序取前 K（默认 1），并压住重复来源。

名字里那个 **rank** 是真的重点：和 `filter.ai` 的区别不是「用什么判」而是「**要不要跨条目比**」
——那边逐条给是/否，这边逐条打分再排序。「每天只发一篇」靠的是「打完分再取第一」，
不是「第一个通过的」。

三件事必须自己管，否则要么白花钱、要么栏目变成同一个博客的连载：

1. **判定缓存**：一条被否掉的条目不会出现在下游，没缓存就每轮重问一遍。
   判定落在派生表：`(节点, 参数链, 条目 id, 内容哈希) → {score, why}`。
   内容/标准/模型/提示词任何一个变了，链就变，自动重判。
2. **同一天只选一次**：历史账本（JSONL，一行一期）里今天已经有那一篇、而它还在候选里，
   就沿用，不再花一次判断，也不再换稿——重跑不该产出第二篇。
3. **来源冷却**：同一个源最近 N 期用过就降权（或直接跳过）：
   一家机构连着两天霸榜，读者会觉得栏目在连载一个博客。
   账本用的是**本图自己的**历史（`data/pick/<节点>.jsonl`）：独立于任何外部目录。
   那边的 picks 目录，跨机读会是静默默认为空。
"""
from __future__ import annotations

import json
import pathlib
import re

from ..blocks import plain
from ..contract import Entry, text_size
from ..derive import entry_hash
from ..endpoints import resolve
from ..llm import LLM, parse_json_object, sha
from ..node import Batch, Ctx, body_of, register
from ..paths import data, root
from ..translate import is_chinese_target, target_variant

SYSTEM = """你是内容选稿编辑，按用户给的标准读完这一条，打一个 0–100 的分：

  85–100  三年后仍值得读：有明确论点或可核对的数据，有具体的人与处境
  60–84   有一个真问题、有方法或一手材料，但选题偏窄或偏常识
  40–59   信息是真的，但只是札记/清单/周报/人物速写，撑不起整篇精读
  0–39    新闻复述、当期观点（「我认为下半年会…」）、营销稿、AI 口水文、
          只有知识没有人的体系综述、跑分榜单

只输出 JSON 对象：{"score": <0-100 的整数>, "why": "<≤20 字的理由>"}
不要代码围栏，不要解释。只依据材料本身判断，不要猜作者意图，不要评价文笔。
"""

SYSTEM_EN = """You are an editorial curator. Read the item against the user's criteria and score it 0-100:

  85-100  Still worth reading in 3 years: clear thesis or verifiable data, concrete people and stakes
  60-84   Real question, method, or primary material, though narrower in scope
  40-59   Genuine info, but only brief notes, links, roundups, or profiles
  0-39    News rehash, short-term hot takes, marketing fluff, AI filler, or benchmark hype

Output only a JSON object: {{"score": <integer 0-100>, "why": "<reason in {target}, <= 15 words>"}}
No code fences, no explanations. Judge solely from the material itself.
"""

DEFAULT_CRITERIA = (
    "每天精选长文：倾向①深入分析、一手材料与长期结构性问题；②技术取舍、系统复盘与深度报道；"
    "③有人物、有具体处境的叙事长文。硬门槛是「三年后还有人愿意读」。"
    "避开：当期快讯与行情速评、发布会通稿、跑分榜单、纯营销稿。"
)


def rank_system(target: str) -> str:
    return target_variant(SYSTEM, target, SYSTEM_EN)


@register
class FilterRank(Batch):
    type = "filter.rank"
    LABEL = "选篇"
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            "model": {"type": "string", "default": "deepseek-chat"},
            "endpoint": {"type": "string", "default": ""},
            "criteria": {"type": "string", "default": DEFAULT_CRITERIA, "multiline": True,
                         "title": "选稿口径"},
            "max_chars": {"type": "integer", "default": 2500},   # 判多长的正文（纯文本前 N 字）
            "min_score": {"type": "integer", "default": 55},     # 低于它宁可不发
            "limit": {"type": "integer", "default": 1},
            # 来源冷却：同一 source 最近几期用过 → 降权/跳过。0 = 关闭
            "cooldown_days": {"type": "integer", "default": 2},
            "cooldown_mode": {"type": "string", "default": "penalize", "enum": ["penalize", "skip"]},
            "penalty": {"type": "integer", "default": 25},
            "history": {"type": "string", "default": ""},        # 空 = data/pick/<节点>.jsonl
            "body_from": {"type": "string", "default": ""},
            "target": {"type": "string", "default": "简体中文"},
        },
    }

    def __init__(self, params: dict):
        super().__init__(params)
        self.llm = LLM(resolve(params.get("endpoint", ""), params["model"]))
        self.target = (params.get("target") or "简体中文").strip() or "简体中文"
        self.system = rank_system(self.target)

    def param_hash_input(self) -> dict:
        # 提示词变了要重判；标准在 params 里，本来就在链上
        base = super().param_hash_input()
        if (base.get("target") or "简体中文").strip() == "简体中文":
            base.pop("target", None)
        return {**base, "_prompt": sha(self.system)}

    def usage(self) -> tuple[int, int]:
        return self.llm.tokens_in, self.llm.tokens_out

    # ---------------------------------------------------------------- 账本
    def _path(self, ctx: Ctx) -> pathlib.Path:
        raw = (self.params.get("history") or "").strip()
        if not raw:
            # 目录名沿用 `pick/`：改类型名不该把「今天已经选过哪一篇」的账本弄丢，
            # 丢了就得重新选一次（还可能换稿、白花一笔翻译钱）。
            return data("pick", f"{ctx.node_id}.jsonl")
        p = pathlib.Path(raw).expanduser()
        return p if p.is_absolute() else root() / p

    @staticmethod
    def _read(path: pathlib.Path) -> list[dict]:
        if not path.exists():
            return []
        rows, bad = [], 0
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                bad += 1
        if bad:
            print(f"[pick] 账本里有 {bad} 行读不了（跳过）：{path}")
        return rows

    @staticmethod
    def _write(path: pathlib.Path, rows: list[dict]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = rows[-400:]                      # 账本只用来算冷却，不需要留全部
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                        encoding="utf-8")

    # ---------------------------------------------------------------- 判断
    def apply_batch(self, ctx: Ctx, entries: list[Entry]) -> list[Entry]:
        if not entries:
            ctx.say("上游 0 条：没有可选的候选（先看长文闸那一步挡了什么）")
            return []

        path = self._path(ctx)
        rows = self._read(path)
        today = ctx.now.astimezone().date().isoformat()
        by_id = {e.id: e for e in entries}

        # 同一天重跑：沿用今天已经选过的那篇（不换稿、不再判断）
        for r in rows:
            if r.get("day") == today and r.get("id") in by_id:
                e = by_id[r["id"]]
                ctx.say(f"{today} 已经选过这一篇，沿用（不再花一次判断）：{e.title[:36]}")
                return [e]

        scored, cached, failed = [], 0, []
        for e in entries:
            eh = entry_hash(e)
            got = (ctx.derive.get(ctx.node_id, ctx.chain, e.id, eh)
                   if ctx.derive is not None else None)
            if got is not None:
                cached += 1
            else:
                before = self.usage()
                try:
                    got = self._judge(e)
                except Exception as exc:      # 网关抖动 / 超时：不当成「0 分」
                    failed.append((e.title, f"{type(exc).__name__}: {exc}"))
                    continue
                if ctx.derive is not None:
                    after = self.usage()
                    ctx.derive.put_raw(ctx.node_id, ctx.chain, e.id, eh, got,
                                       (after[0] - before[0], after[1] - before[1]),
                                       ctx.now.isoformat())
            scored.append((int(got.get("score") or 0), e, str(got.get("why") or "")))

        for title, why in failed[:6]:
            ctx.say(f"打分失败（不计分，不当 0 分）：{title[:32]} · {why[:60]}")
        if not scored:
            ctx.say(f"in={len(entries)} 全部 {len(failed)} 条判断失败，这一轮不出稿；"
                    f"没有缓存条目被否，下一轮重试")
            return []

        # 来源冷却：最近 N 期用过的源，降权或跳过
        cd = int(self.params["cooldown_days"])
        recent = [r for r in rows if r.get("day") != today][-cd:] if cd > 0 else []
        cool = {r.get("source") for r in recent if r.get("source")}
        if recent:
            names = "、".join(r.get("source_label") or r.get("source") or "-" for r in recent)
            ctx.say(f"冷却中（最近 {len(recent)} 期用过）：{names}")

        ranked, cooldown_hits = [], 0
        for score, e, why in scored:
            adj = score
            if e.source in cool:
                cooldown_hits += 1
                if self.params["cooldown_mode"] == "skip":
                    ctx.say(f"跳过（来源冷却）{e.source_label or e.source}：{e.title[:32]}")
                    continue
                adj -= int(self.params["penalty"])
            ranked.append((adj, score, e, why))
        ranked.sort(key=lambda x: (x[0], x[2].published), reverse=True)

        for adj, score, e, why in ranked[:3]:
            ctx.say(f"候选 {adj:>3}（模型 {score}）{e.source_label or e.source}：{e.title[:34]}"
                    f"{' · ' + why if why else ''}")

        limit = max(1, int(self.params["limit"]))
        chosen = [r for r in ranked if r[0] >= self.params["min_score"]][:limit]
        if not chosen:
            best = ranked[0]
            ctx.say(f"in={len(entries)} 打分 {len(scored)}（缓存 {cached}，失败 {len(failed)}，"
                    f"冷却降权 {cooldown_hits}）：最高 {best[0]} 分 < 阈值 "
                    f"{self.params['min_score']}，这一轮不出稿")
            return []

        picked = [e for _adj, _score, e, _why in chosen]
        for adj, score, e, why in chosen:
            rows.append({"day": today, "id": e.id, "source": e.source,
                         "source_label": e.source_label or e.source,
                         "title": e.title, "url": e.url, "score": score,
                         "ranked": adj, "why": why, "at": ctx.now.isoformat()})
        self._write(path, rows)
        top = chosen[0]
        ctx.say(f"in={len(entries)} 打分 {len(scored)}（缓存 {cached}，失败 {len(failed)}，"
                f"冷却降权 {cooldown_hits}）→ 选中 {top[0]} 分 · "
                f"{top[2].source_label or top[2].source} · {top[2].title[:40]}")
        return picked

    def _judge(self, entry: Entry) -> dict:
        text = " ".join(plain(body_of(entry, self.params["body_from"])).split())
        size = text_size(text)
        is_zh = is_chinese_target(self.target)
        if is_zh:
            user = (f"标准：{self.params['criteria']}\n\n"
                    f"标题：{entry.title}\n来源：{entry.source_label or entry.source}"
                    f"\n日期：{entry.published:%Y-%m-%d}\n大约 {size} 字/词\n\n"
                    f"{text[: int(self.params['max_chars'])]}")
        else:
            user = (f"Criteria: {self.params['criteria']}\n\n"
                    f"Title: {entry.title}\nSource: {entry.source_label or entry.source}"
                    f"\nDate: {entry.published:%Y-%m-%d}\nLength: ~{size}\n\n"
                    f"{text[: int(self.params['max_chars'])]}")
        # 800 而不是 300：推理型模型会把「思考」也算进 max_tokens，给 300 时
        # 实测 43 条里有 24 条回来是空串或半截 JSON（断在 `{"score": 32, "why": "`）。
        raw, _ = self.llm.complete(self.system, user, max_tokens=800, temperature=0)
        return self._parse(raw)

    @staticmethod
    def _parse(raw: str) -> dict:
        """宽松解析：完整 JSON 优先；被截断的（`{"score": 32, "why": "…`）用正则捞分数。

        半截 JSON 在线上是常态（不是异常），当成失败会静默把一半候选排除在选篇之外——
        那比「少一条理由」严重得多。
        """
        text = raw or ""
        try:
            got = parse_json_object(text)
        except Exception:
            got = {}
        if not isinstance(got, dict):
            got = {}
        score = got.get("score")
        if not isinstance(score, int):
            m = re.search(r'"score"\s*:\s*(\d{1,3})', text)
            score = int(m.group(1)) if m else None
        if not isinstance(score, int) or not 0 <= score <= 100:
            raise ValueError(f"模型没给出 0–100 的分数：{text[:60]!r}")
        return {"score": score, "why": str(got.get("why") or "").strip()[:40]}
