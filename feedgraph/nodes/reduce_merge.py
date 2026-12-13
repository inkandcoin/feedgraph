"""reduce.merge：把「一天 N 条」压成「一天一条」。

有些源天生高频：Solidot 一天二三十条，读者订阅它其实只想「每天看一次今天发生了什么」。
这个节点按周期分桶，把同一个桶里的条目合并成**一条**新条目——出口 feed 一天只多一条。

四种合并方式（`mode`），贵的程度差一个数量级：

    titles      只有标题列表，不碰模型（一分钱不花）
    excerpt     标题 + 原文开头一小段，不碰模型
    ai_summary  每条一次模型调用，写一句话摘要（图上先接 `map.summarize` 就白拿缓存）
    ai_review   一次调用读完整个周期，写成一篇综述（带 [n] 来源链接）

身份的规矩是**一条周期一条**：成员后来加进来时应该原地更新，而不是冒出第二条。
所以这里覆盖了 `make_entry`：id 只由「节点 + 桶」算，`updated` 用桶内最新的发布时间，
阅读器会就地刷新。

`closed_only = true` 可以只合并**已经走完**的周期：当天还没过完就先不出现，
免得读者看一条一天之内被改十几遍的日报。

多个源直接接到同一个节点上就行（节点的 `inputs` 本来就是列表）：分桶之后成员是按
**时间**混在一起的，不是按源分开。多源时做了两件小事：同一条 URL 只留最新的那份
（转载/同步很常见），每条前面标出它来自哪个源；只有一个源时什么都不加。
"""
from __future__ import annotations

import datetime as dt
import html
import re
from concurrent.futures import ThreadPoolExecutor

from .. import site
from ..blocks import plain
from ..contract import Entry, canonical_url, entry_id
from ..derive import entry_hash
from ..endpoints import resolve
from ..llm import LLM, parse_json_object, sha
from ..node import Ctx, Reduce, body_of, register
from ..translate import is_chinese_target, lang_code, target_variant
from .map_summarize import summary_system as single_summary_system

AI_MODES = ("ai_summary", "ai_review")

LINE_SYSTEM = """你在为一份「周期合并」的日报写每一条的一句话摘要。

只输出 JSON 对象：{"summary": "一句话，字数按用户给的上限"}。不要代码围栏、不要解释。

规则：
1. 只写材料里有的事实；数字照抄，不推算、不换算。
2. 说清「这条讲了什么、结论是什么」，不写「本文介绍了……」这类空转。
3. 语言不限，输出一律中文。不评价、不推荐、不写「值得一读」。
4. 哪怕只有一句话，也要放在 summary 字段里——不要只回一句话本身。
"""

REVIEW_SYSTEM = """你在写一份周期的主题日报：把一段时间里的多条材料整理成 3–6 个主题分类。

只输出 JSON 对象，不要代码围栏、不要解释：
{"title": "≤24 字的标题", "categories": [
  {"name": "≤8 字的分类名", "items": [
    {"title": "≤40 字的标题", "url": "输入里的原文 URL", "summary": "1–2 句"}
  ]}
]}

硬规则：
1. url 必须从输入里**逐字复制**：不要改、不要加参数、不要写成 [n] 或 Markdown 链接。
2. 每条材料最多出现一次；讲同一件事的只留信息最全的一条，其余丢掉或并进同一条的 summary。
3. summary 只写输入里有的事实；数字照抄，不推算。几条材料互相矛盾时，在 summary 里写清分歧。
4. 分类 3–6 个，每类 1–8 条；没有内容的分类不要出现。
5. 标题用目标语言重写，不照抄原文标题，不写感叹号、不写标题党。
6. 不写「综上所述」「值得注意的是」这类空话，也不要写开头总述——直接给分类。
"""

LINE_SYSTEM_EN = """You write one-line summaries for a periodically merged digest.

Output only a JSON object: {{"summary": "one sentence, within the user's limit"}}.
No code fences, no explanations.

Rules:
1. Only facts present in the material; copy numbers exactly.
2. Say what it reports and what it concludes; no filler.
3. Write in {target}. No evaluation, no recommendations.
4. Even a single sentence must live in the "summary" field; do not reply with
   plain text only.
"""

REVIEW_SYSTEM_EN = """You produce a periodic thematic digest in {target}: organize several
articles into 3-6 themes.

Output only a JSON object, no code fences, no explanations:
{{"title": "...", "categories": [
  {{"name": "...", "items": [
    {{"title": "...", "url": "the original URL from the input", "summary": "1-2 sentences"}}
  ]}}
]}}

Hard rules:
1. Copy every url verbatim from the input: do not rewrite it, add parameters, or
   use [n] / Markdown links.
2. Each article appears at most once. For the same story, keep the most complete
   one and drop the rest (or fold them into that item's summary).
3. Summaries contain only facts from the input; copy numbers exactly. If sources
   disagree, state the disagreement in the summary.
4. Use 3-6 categories with 1-8 items each. Omit empty categories.
5. Rewrite titles in {target}; do not copy source wording; no exclamation marks
   or clickbait.
6. No filler ("in summary", "worth noting") and no opening overview; start with
   the categories.
"""


def summary_system(target: str) -> str:
    return target_variant(LINE_SYSTEM, target, LINE_SYSTEM_EN)


def review_system(target: str) -> str:
    return target_variant(REVIEW_SYSTEM, target, REVIEW_SYSTEM_EN)


def _esc(text: str) -> str:
    return html.escape(text or "")


def _link(url: str, title: str) -> str:
    return f'<a href="{html.escape(url or "", quote=True)}">{_esc(title)}</a>'


@register
class ReduceMerge(Reduce):
    type = "reduce.merge"
    LABEL = "周期合并"
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            # 合并方式。titles / excerpt 不调用模型
            "mode": {"type": "string", "default": "excerpt",
                     "enum": ["titles", "excerpt", *AI_MODES]},
            "period": {"type": "string", "default": "day",
                       "enum": ["hour", "day", "week", "month"]},
            # 桶边界按这个时区算：8 = 北京时间 0 点换日。用 UTC 会把晚上 8 点后的
            # 条目算到「明天」，日报就永远是错位的。
            "offset": {"type": "number", "default": 8},
            "title": {"type": "string", "default": ""},   # 模板，可用 {source} {date} {count}
            "min_items": {"type": "integer", "default": 1},
            # 每轮最多处理最近几个周期：日报图用 1，避免滚动窗口把最旧那天的条目
            # 一点点挤掉、导致它每轮都被判成「成员变了」而重算。
            "buckets": {"type": "integer", "default": 0,
                        "title": "每轮最多几个周期（0=全部）"},
            "limit": {"type": "integer", "default": 30},  # 一个桶最多并入多少条（新的优先）
            "excerpt_chars": {"type": "integer", "default": 120},
            "summary_chars": {"type": "integer", "default": 60},
            "body_chars": {"type": "integer", "default": 800},   # 每条喂给模型的正文
            # true = 只合并已经走完的周期（当天不出现，等过了 0 点再出）
            "closed_only": {"type": "boolean", "default": False},
            "body_from": {"type": "string", "default": ""},      # 用哪个节点的正文
            "target": {"type": "string", "default": "简体中文", "title": "AI 产物的语言"},
            # 综述前先保证每篇有一句话摘要（命中缓存就不花钱）；只对 ai_review 生效
            "pre_summary": {"type": "boolean", "default": False,
                            "title": "综述前先逐条摘要"},
            "summary_workers": {"type": "integer", "default": 4,
                                "title": "预先摘要并发数"},
            "model": {"type": "string", "default": "gpt-4o-mini"},
            "endpoint": {"type": "string", "default": ""},       # 空 = 默认端点
            # 提示词：留空 = 用下面的内置默认。`prompt_default` 只给画布看
            # （展示默认全文 + 「恢复默认」按钮），不参与参数校验。
            # 自定义时必须保留「只输出 JSON」这个约定，否则解析不到产物。
            "summary_prompt": {"type": "string", "default": "", "multiline": True,
                               "title": "AI 一句话的提示词",
                               "prompt_default": LINE_SYSTEM},
            "review_prompt": {"type": "string", "default": "", "multiline": True,
                              "title": "AI 综述的提示词",
                              "prompt_default": REVIEW_SYSTEM},
        },
    }

    def __init__(self, params: dict):
        super().__init__(params)
        self.min_items = int(params["min_items"])
        self.mode = params["mode"]
        self.target = (params.get("target") or "简体中文").strip() or "简体中文"
        self.pre_summary = bool(params.get("pre_summary"))
        self.summary_workers = max(1, int(params.get("summary_workers") or 4))
        self.pre_summary_system = single_summary_system(self.target).strip()
        # 两边都 strip：把默认原文粘回输入框再保存，要跟「留空」算同一份提示词
        self.summary_system = ((params.get("summary_prompt") or "").strip()
                               or summary_system(self.target).strip())
        self.review_system = ((params.get("review_prompt") or "").strip()
                              or review_system(self.target).strip())
        # 只有 AI 模式才去读端点配置：只用 titles/excerpt 的图不该因为没配模型就跑不起来
        self.llm = (LLM(resolve(params.get("endpoint", ""), params["model"]))
                    if self.mode in AI_MODES else None)

    def param_hash_input(self) -> dict:
        prompt = {"ai_summary": self.summary_system,
                  "ai_review": self.review_system}.get(self.mode, "")
        base = super().param_hash_input()
        # 提示词进 chain 的是**生效后的那份**（空 = 内置默认），所以「清空」和「粘回默认原文」
        # 算同一条，不会白花一次重算；原文本身也不进 canonical params（太长，哈希里没必要两份）。
        base.pop("summary_prompt", None)
        base.pop("review_prompt", None)
        if (base.get("target") or "简体中文").strip() == "简体中文":
            base.pop("target", None)
        if not base.get("pre_summary") or self.mode != "ai_review":
            base.pop("pre_summary", None)
        base.pop("summary_workers", None)      # 只影响并发，不影响产物
        if not base.get("buckets"):
            base.pop("buckets", None)
        hashed = {**base, "_prompt": sha(prompt) if prompt else "",
                  # 站点地址决定合并条目的落地页链接，换了就得重算
                  "_link": site.base_url()}
        if self.pre_summary and self.mode == "ai_review":
            # 预先摘要的提示词变了，缓存也要失效（它是另一份提示词）
            hashed["_pre_prompt"] = sha(self.pre_summary_system)
        return hashed

    def usage(self) -> tuple[int, int]:
        return (self.llm.tokens_in, self.llm.tokens_out) if self.llm else (0, 0)

    # ------------------------------------------------------------ 分桶
    def _shifted(self, when: dt.datetime) -> dt.datetime:
        return when.astimezone(dt.UTC) + dt.timedelta(hours=float(self.params["offset"]))

    def _bucket_of(self, when: dt.datetime) -> str:
        t = self._shifted(when)
        period = self.params["period"]
        if period == "hour":
            return t.strftime("%Y-%m-%dT%H")
        if period == "week":
            y, w, _ = t.isocalendar()
            return f"{y}-W{w:02d}"
        if period == "month":
            return t.strftime("%Y-%m")
        return t.strftime("%Y-%m-%d")

    def bucket_key(self, ctx: Ctx, entry: Entry) -> str:
        return self._bucket_of(entry.published)

    def _rank(self, when: dt.datetime) -> int:
        """周期序号：只用来比较「谁更旧」，不参与桶名。"""
        t = self._shifted(when)
        period = self.params["period"]
        if period == "hour":
            return int(t.timestamp() // 3600)
        if period == "week":
            y, w, _ = t.isocalendar()
            return y * 100 + w
        if period == "month":
            return t.year * 12 + t.month
        return t.date().toordinal()

    def _label(self, bucket: str) -> str:
        if self.params["period"] == "hour":
            return bucket.replace("T", " ") + ":00"
        return bucket

    # ------------------------------------------------------------ 合并
    def reduce(self, ctx: Ctx, members: list[Entry]) -> dict | None:
        bucket = self.bucket_key(ctx, members[0])
        limit_buckets = int(self.params.get("buckets") or 0)
        if limit_buckets > 0:
            latest = self._rank(ctx.now) - (1 if self.params["closed_only"] else 0)
            if self._rank(members[0].published) <= latest - limit_buckets:
                ctx.say(f"{self._label(bucket)} 太旧（每轮只合并最近 "
                        f"{limit_buckets} 个周期）")
                return None
        if self.params["closed_only"] and bucket == self._bucket_of(ctx.now):
            ctx.say(f"{self._label(bucket)} 还没结束，本轮不合并（closed_only）")
            return None

        members = sorted(members, key=lambda e: e.published, reverse=True)
        members = self._dedupe(ctx, members)
        limit = max(1, int(self.params["limit"]))
        dropped = max(0, len(members) - limit)
        members = members[:limit]

        sources = self._sources(members)
        multi = len(sources) > 1
        review_title = ""
        extra: dict = {}
        if self.mode == "titles":
            body = self._titles(members, multi)
        elif self.mode == "excerpt":
            body = self._excerpts(members, multi)
        elif self.mode == "ai_summary":
            body = self._ai_lines(ctx, members, multi)
        else:
            review = self._review(ctx, members)
            if review is None:
                return None
            body, review_title = review["body_html"], review["title"]
            if review.get("categories"):
                extra = {"categories": review["categories"],
                         "items": review.get("count", 0)}
        if dropped:
            is_zh = lang_code(self.target).startswith("zh")
            body += (f'<p>另有 {dropped} 条未列入（本节点每个周期最多合并 {limit} 条）。</p>'
                     if is_zh else
                     f'<p>{dropped} more items omitted (limit {limit} per period).</p>')

        title = self._title(bucket, members, sources, review_title)
        slug = re.sub(r"\W+", "-", f"{ctx.node_id}-{bucket}").strip("-")
        page = f"d/{slug}.html"
        # slug 只跟桶走：同一周期重跑，地址不变，旧链接不会 404
        ctx.say(f"{self._label(bucket)}：{len(members)} 条 → 1 条（{self.mode}）")
        return {"title": title, "body_html": body,
                "url": site.url(site.node_file_path(ctx.graph_id, ctx.node_id, page)),
                "page": page, "mode": self.mode, "bucket": bucket,
                "count": len(members), "dropped": dropped,
                "sources": sorted(sources),
                "members": [e.id for e in members], **extra}

    def _dedupe(self, ctx: Ctx, members: list[Entry]) -> list[Entry]:
        """同一条 URL 只留最新的那份。

        多源合并最常碰到的一件事就是转载：两个号发了同一篇，读者不该在日报里看到两遍。
        按 canonical URL 认（去追踪参数、大小写归一），没有 URL 的条目退到标题。
        """
        seen: set[str] = set()
        out: list[Entry] = []
        for e in members:
            key = canonical_url(e.url) if e.url else "t:" + e.title.strip()
            if key in seen:
                continue
            seen.add(key)
            out.append(e)
        if len(out) != len(members):
            ctx.say(f"去重 {len(members) - len(out)} 条（同一 URL）")
        return out

    @staticmethod
    def _sources(members: list[Entry]) -> dict[str, int]:
        """桶里有哪几个源，各自几条。一个源时不标来源（读者本来就知道）。"""
        counts: dict[str, int] = {}
        for e in members:
            label = (e.source_label or e.source or "").strip()
            if label:
                counts[label] = counts.get(label, 0) + 1
        return counts

    @staticmethod
    def _item(entry: Entry, lead: str, multi: bool) -> str:
        source = (entry.source_label or entry.source or "").strip()
        tag = f' <span class="fg-src">· {_esc(source)}</span>' if multi and source else ""
        return (f"<li>{_link(entry.url, entry.title)}{tag}"
                + (f"<br>{_esc(lead)}" if lead else "") + "</li>")

    def _text(self, entry: Entry) -> str:
        raw = plain(body_of(entry, self.params["body_from"]))
        return " ".join(raw.split())

    @staticmethod
    def _clip(text: str, limit: int) -> str:
        text = (text or "").strip()
        return text if len(text) <= limit else text[:max(1, limit)].rstrip() + "…"

    def _title(self, bucket: str, members: list[Entry], sources: dict[str, int],
               review_title: str = "") -> str:
        is_zh = is_chinese_target(self.target)
        tpl = (self.params.get("title") or "").strip()
        # 多源时「{source}」不能只写其中一个：那是在替读者选边
        if len(sources) == 1:
            source = next(iter(sources))
        elif sources:
            source = f"{len(sources)} 个源" if is_zh else f"{len(sources)} sources"
        else:
            source = "合并" if is_zh else "Digest"
        if not tpl:
            tpl = review_title or ("{source} {date}：{count} 条" if is_zh else "{source} {date}: {count} items")
        values = {"source": source, "date": self._label(bucket), "count": str(len(members))}
        # 手写模板里可能有别的花括号（字体、代码），只替换认得的三个
        return re.sub(r"\{(\w+)\}", lambda m: values.get(m.group(1), m.group(0)), tpl).strip()

    # ------------------------------------------------------------ 四种模式
    def _titles(self, members: list[Entry], multi: bool = False) -> str:
        items = "\n".join(self._item(e, "", multi) for e in members)
        return f"<ul>\n{items}\n</ul>"

    def _excerpts(self, members: list[Entry], multi: bool = False) -> str:
        rows = [self._item(e, self._clip(self._text(e), int(self.params["excerpt_chars"])), multi)
                for e in members]
        return "<ul>\n" + "\n".join(rows) + "\n</ul>"

    def _known_summary_payload(self, entry: Entry) -> dict | None:
        """链上已有的摘要产物（map.summarize 或本节点的预先摘要）。"""
        for payload in reversed(list(entry.derived.values())):
            summary = str(payload.get("summary") or "").strip()
            if summary:
                return {"summary": summary,
                        "points": [str(p).strip() for p in (payload.get("points") or [])
                                   if str(p).strip()]}
        return None

    def _known_summary(self, entry: Entry) -> str:
        """上游 `map.summarize` 已经写过摘要就直接用——同一句话不该付两次钱。"""
        payload = self._known_summary_payload(entry)
        return payload["summary"] if payload else ""

    def _ai_lines(self, ctx: Ctx, members: list[Entry], multi: bool = False) -> str:
        rows, fallback = [], 0
        for e in members:
            line = self._known_summary(e) or self._summarize(ctx, e)
            if not line:
                fallback += 1
                line = self._clip(self._text(e), int(self.params["excerpt_chars"]))
            rows.append(self._item(e, line, multi))
        if fallback:
            ctx.say(f"{fallback} 条没拿到模型摘要，用原文开头代替")
        return "<ul>\n" + "\n".join(rows) + "\n</ul>"

    def _summarize(self, ctx: Ctx, entry: Entry) -> str:
        text = self._clip(self._text(entry), int(self.params["body_chars"]))
        if len(text) < 40:
            return ""
        is_zh = is_chinese_target(self.target)
        limit = int(self.params["summary_chars"])
        if is_zh:
            user = (f"标题：{entry.title}\n来源：{entry.source_label or entry.source}"
                    f"\n日期：{entry.published:%Y-%m-%d}"
                    f"\n摘要上限：{limit} 字\n\n{text}")
        else:
            user = (f"Title: {entry.title}\nSource: {entry.source_label or entry.source}"
                    f"\nDate: {entry.published:%Y-%m-%d}"
                    f"\nSummary limit: <= {limit * 3} characters (~{max(15, limit // 2)} words)\n\n{text}")
        raw, usage = self.llm.complete(self.summary_system, user, max_tokens=800, temperature=0.2)
        summary = str(parse_json_object(raw).get("summary") or "").strip()
        clip_cap = limit * 2 if is_zh else max(limit * 4, 240)
        if not summary:
            # 推理模型有时直接甩回一句话，不套 JSON。那句话就是我们要的东西，
            # 别把它当失败去退回原文开头（线上实测 20 条里有 5 条这样）。
            bare = (raw or "").strip().strip("\"'“”")
            if bare and not bare.startswith("{") and len(bare) <= clip_cap * 2:
                summary = bare
        elif usage.get("finish_reason") == "length":
            ctx.say(f"摘要被 max_tokens 截断：{entry.title[:20]}")
        return self._clip(summary, clip_cap)

    def _review(self, ctx: Ctx, members: list[Entry]) -> dict | None:
        is_zh = is_chinese_target(self.target)
        prepared = (self._prepare_summaries(ctx, members)
                    if self.pre_summary else {})
        lines, fallback = [], 0
        for i, e in enumerate(members, 1):
            if self.pre_summary:
                got = prepared.get(e.id)
                if got:
                    if is_zh:
                        material = f"摘要：{got['summary']}"
                        if got.get("points"):
                            material += "\n要点：" + "；".join(got["points"])
                    else:
                        material = f"Summary: {got['summary']}"
                        if got.get("points"):
                            material += "\nPoints: " + "; ".join(got["points"])
                else:
                    fallback += 1
                    prefix = "正文：" if is_zh else "Body: "
                    material = prefix + self._clip(
                        self._text(e), min(int(self.params["body_chars"]), 600))
            else:
                material = self._clip(self._text(e), int(self.params["body_chars"]))
            src_label = "来源" if is_zh else "Source"
            lines.append(f"[{i}] {e.title}\n{src_label}: {e.source_label or e.source}"
                         f" · {e.published:%Y-%m-%d}\nURL: {e.url}\n{material}")
        user = (f"这一批共 {len(members)} 条材料。\n\n" if is_zh
                else f"Items in this batch: {len(members)}.\n\n") + "\n\n".join(lines)
        # 推理模型的「思考」也算 completion_tokens：3000 在长材料上会被截成半截 JSON，
        # 然后整天的综述就没了。撞上 length 就翻倍再要一次——一次多花的钱比缺一天少。
        max_tokens = 6000
        raw, usage = "", {}
        for _ in range(2):
            raw, usage = self.llm.complete(self.review_system, user, max_tokens=max_tokens,
                                           temperature=0.3)
            data = parse_json_object(raw)
            if data.get("body_html") or data.get("categories"):
                break
            if usage.get("finish_reason") != "length":
                break
            max_tokens *= 2
            ctx.say(f"综述被 max_tokens 截断，放宽到 {max_tokens} 重试")

        data = parse_json_object(raw)
        categories = (self._normalize_categories(ctx, members, data)
                      if isinstance(data.get("categories"), list) else [])
        if categories:
            return {"title": (data.get("title") or "").strip(),
                    "body_html": self._render_categories(categories),
                    "categories": categories,
                    "count": sum(len(c["items"]) for c in categories),
                    "mode": "ai_review"}
        # 兼容自定义提示词：还按老格式输出 {"title", "body_html"} 的，照旧能用
        body = data.get("body_html") or ""
        if body:
            return {"title": (data.get("title") or "").strip(), "body_html": body}
        if usage.get("finish_reason") == "length":
            ctx.say("综述两次都被 max_tokens 截断，本周期不产条目")
        else:
            ctx.say("模型没给出可用的分类或 body_html，本周期不产条目")
        return None

    def _normalize_categories(self, ctx: Ctx, members: list[Entry],
                              data: dict) -> list[dict]:
        """模型给的分类 → 可渲染的结构。

        URL 是第一道校验：只认输入里真实存在的地址（canonical 比较），编号、改写过的链接、
        凭空编的地址一律丢掉。同一条材料只出现一次——模型很喜欢在两个分类里重复同一件事。
        """
        is_zh = is_chinese_target(self.target)
        allowed = {canonical_url(m.url): m for m in members if m.url}
        seen: set[str] = set()
        cats: list[dict] = []
        unknown = dup = 0
        for raw_cat in data.get("categories") or []:
            if not isinstance(raw_cat, dict):
                continue
            items = []
            for raw_item in raw_cat.get("items") or []:
                if not isinstance(raw_item, dict):
                    continue
                url = str(raw_item.get("url") or "").strip()
                member = allowed.get(canonical_url(url)) if url else None
                if member is None:
                    unknown += 1
                    continue
                key = canonical_url(member.url)
                if key in seen:
                    dup += 1
                    continue
                seen.add(key)
                title = str(raw_item.get("title") or "").strip() or member.title
                items.append({
                    "title": title[:120],
                    "url": member.url,
                    "summary": str(raw_item.get("summary") or "").strip()[:400],
                    "source": member.source_label or member.source,
                })
                if len(items) >= 8:
                    break
            if items:
                cats.append({"name": str(raw_cat.get("name") or "").strip()[:40] or ("其他" if is_zh else "Other"),
                             "items": items})
            if len(cats) >= 6:
                break
        if unknown or dup:
            ctx.say(f"结构化综述：丢弃 {unknown} 条不认识的链接、{dup} 条重复条目")
        return cats

    def _render_categories(self, categories: list[dict]) -> str:
        parts = []
        for cat in categories:
            parts.append(f"<h3>{_esc(cat['name'])}</h3>")
            rows = []
            for item in cat["items"]:
                line = f"<li>{_link(item['url'], item['title'])}"
                if item.get("summary"):
                    line += f"<br>{_esc(item['summary'])}"
                rows.append(line + "</li>")
            parts.append("<ul>\n" + "\n".join(rows) + "\n</ul>")
        return "\n".join(parts)

    def _summary_key(self) -> str:
        """预先摘要的缓存键：只跟「摘要怎么算」有关，不跟日报参数链走。

        改综述提示词、周期、标题模板都不该让单篇摘要重算；改摘要提示词、模型、
        目标语言、截断长度才该重算。并发数不影响内容，也不进键。
        """
        return sha("pre-summary", self.pre_summary_system, self.params["model"],
                   str(self.params.get("endpoint") or ""),
                   str(self.params["body_chars"]), str(self.params["summary_chars"]))

    def _prepare_summaries(self, ctx: Ctx, members: list[Entry]) -> dict[str, dict | None]:
        """并发准备每条的摘要。

        串行跑 60 条、每条 20 多秒，日报会跑成半小时；这个节点的价值是「一次生成、
        之后复用」，所以先把缓存全部查一遍，缺的并发补，最后在**主线程**统一写库
        （sqlite 连接不跨线程）。
        """
        key = self._summary_key()
        out: dict[str, dict | None] = {}
        todo: list[tuple[Entry, str]] = []
        cached = 0
        for e in members:
            known = self._known_summary_payload(e)
            if known:
                out[e.id] = known
                cached += 1
                continue
            if ctx.derive is not None:
                row = ctx.derive.get(ctx.node_id, key, e.id, entry_hash(e))
                if row and row.get("summary"):
                    out[e.id] = row
                    cached += 1
                    continue
            text = self._clip(self._text(e), int(self.params["body_chars"]))
            if len(text) < 40:
                out[e.id] = None
                continue
            todo.append((e, text))

        generated, errors, error_note = 0, 0, ""
        if todo:
            with ThreadPoolExecutor(max_workers=self.summary_workers) as ex:
                for entry, payload, usage, err in ex.map(self._summarize_one, todo):
                    if payload:
                        out[entry.id] = payload
                        generated += 1
                        if ctx.derive is not None:
                            ctx.derive.put_raw(ctx.node_id, key, entry.id,
                                               entry_hash(entry), payload, usage,
                                               ctx.now.isoformat())
                    else:
                        out[entry.id] = None
                        errors += 1
                        if err and not error_note:
                            error_note = f"{entry.title[:20]}：{err}"

        fallback = sum(1 for e in members if out.get(e.id) is None)
        ctx.say(f"预先摘要：{len(members)} 条（缓存 {cached}，新算 {generated}，"
                f"回落正文 {fallback}）"
                + (f"；首个失败 {error_note}" if error_note else ""))
        return out

    def _summarize_one(self, item: tuple[Entry, str]):
        entry, text = item
        is_zh = is_chinese_target(self.target)
        limit = int(self.params["summary_chars"]) * 2
        if is_zh:
            user = (f"标题：{entry.title}\n来源：{entry.source_label or entry.source}"
                    f"\n日期：{entry.published:%Y-%m-%d}"
                    f"\n摘要上限：{limit} 字\n\n{text}")
        else:
            user = (f"Title: {entry.title}\nSource: {entry.source_label or entry.source}"
                    f"\nDate: {entry.published:%Y-%m-%d}"
                    f"\nSummary limit: <= {limit * 3} characters (~{max(15, limit // 2)} words)\n\n{text}")
        try:
            raw, usage = self.llm.complete(self.pre_summary_system, user,
                                           max_tokens=1200, temperature=0.2)
        except Exception as exc:
            return entry, None, (0, 0), str(exc)
        data = parse_json_object(raw)
        summary = str(data.get("summary") or "").strip()
        if not summary:
            return entry, None, (0, 0), "模型没有给出 summary"
        clip_cap = int(self.params["summary_chars"]) * 3 if is_zh else max(int(self.params["summary_chars"]) * 5, 480)
        payload = {
            "summary": self._clip(summary, clip_cap),
            "points": [str(p).strip() for p in (data.get("points") or [])
                       if str(p).strip()][:5],
        }
        tokens = (int(usage.get("prompt_tokens") or 0),
                  int(usage.get("completion_tokens") or 0))
        return entry, payload, tokens, ""

    # ------------------------------------------------------------ 身份
    def make_entry(self, ctx: Ctx, bucket: str, members: list[Entry],
                   payload: dict) -> Entry:
        """一条周期一条：id 只由节点 + 桶算，成员后来加进来是**原地更新**。

        语义是「这一天的日报」，所以一天里冒出第二条日报才是错的：
        id 里只有节点和桶，没有成员。
        """
        icons = {m.source_icon for m in members if m.source_icon}
        langs = {m.lang for m in members if m.lang}
        published = max(m.published for m in members)
        is_zh = lang_code(self.target).startswith("zh")
        return Entry(
            id=entry_id("merge", f"{ctx.node_id}|{bucket}"),
            source="merge",
            url=payload.get("url") or "",
            title=payload.get("title") or (f"合并 {self._label(bucket)}" if is_zh else f"Digest {self._label(bucket)}"),
            body=payload.get("body_html") or "",
            lang=(lang_code(self.target) if payload.get("mode") in AI_MODES
                  else (langs.pop() if len(langs) == 1 else "")),
            published=published,
            fetched=ctx.now,
            # 新成员进来时「内容变了」；只是重跑一遍不该让阅读器重下拉全文
            updated=published,
            author="FeedGraph",
            source_label="FeedGraph · 合并" if is_zh else "FeedGraph · Digest",
            source_icon=next(iter(icons)) if len(icons) == 1 else "",
            derived={ctx.node_id: payload},
        )
