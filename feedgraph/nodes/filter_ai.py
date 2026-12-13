"""filter.ai：逐条问模型「这条要不要」，要或不要，没有第三种答案。

规则说不清、但一眼能看出来的判断（「别给我营销稿」），交给它：
模型按你写的标准读完整条再裁决，要或不要。纯规则的筛选用 `filter.topn` / `filter.keyword`。

**判定必须缓存。** 一条被丢掉的条目不会出现在下游，没有缓存的话每一轮都要重新问一遍，
二十条源一天能白烧掉几十次调用。所以判定落在派生表里：
    (节点, 参数链, 条目 id, 内容哈希) → {keep, reason}
内容、标准、模型、提示词任何一个变了，链就变，自动重判。

失败语义：模型调不通 / 返回的不是 JSON → **保留**这条（`keep_on_error` 可改成丢），
并且**不写缓存**，下一轮自然重试。宁可多留一条，也不能因为网关抖一下把整批清空。
"""
from __future__ import annotations

from ..blocks import plain
from ..contract import Entry
from ..derive import entry_hash
from ..endpoints import resolve
from ..llm import LLM, parse_json_object, sha
from ..node import Batch, Ctx, body_of, register
from ..translate import is_chinese_target, target_variant

SYSTEM = """你是 RSS 内容筛选器。按用户给的标准判断这一条值不值得保留。

只输出 JSON 对象：{"keep": true 或 false, "reason": "≤20 字的中文理由"}
不要代码围栏，不要解释。

规则：
1. 只依据材料本身判断，不要猜作者意图、不要评价文笔。
2. 有具体事实、数据、结论或明确进展的，通常保留；纯营销、促销、标题党、
   无信息量的短讯、重复内容，通常丢掉。
3. 拿不准时保留（false 只能用在你说得出理由的时候）。
"""

DEFAULT_CRITERIA = ("保留有具体事实、数据、结论或明确进展的科技、商业、科学类内容；"
                    "丢掉纯营销、促销、广告、标题党、星座运势和无信息量的短讯。")

SYSTEM_EN = """You are an RSS content filter. Decide whether each item should be kept based on the user's criteria.

Output only a JSON object: {{"keep": true or false, "reason": "short reason in {target} (<= 15 words)"}}
No code fences, no explanations.

Rules:
1. Judge solely from the material itself; do not guess author intent or style.
2. Keep items with concrete facts, data, conclusions, or clear progress; drop pure marketing, ads, clickbait, or fluff.
3. When uncertain, keep (use false only when you can state a clear reason).
"""


def filter_system(target: str) -> str:
    return target_variant(SYSTEM, target, SYSTEM_EN)


@register
class FilterAI(Batch):
    type = "filter.ai"
    LABEL = "AI 过滤"
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            "model": {"type": "string", "default": "gpt-4o-mini"},
            "endpoint": {"type": "string", "default": ""},
            "criteria": {"type": "string", "default": DEFAULT_CRITERIA, "multiline": True,
                         "title": "保留标准"},
            "max_chars": {"type": "integer", "default": 1600},
            "body_from": {"type": "string", "default": ""},
            "keep_on_error": {"type": "boolean", "default": True},
            "target": {"type": "string", "default": "简体中文"},
        },
    }

    def __init__(self, params: dict):
        super().__init__(params)
        self.llm = LLM(resolve(params.get("endpoint", ""), params["model"]))
        self.target = (params.get("target") or "简体中文").strip() or "简体中文"
        self.system = filter_system(self.target)

    def param_hash_input(self) -> dict:
        # 提示词变了要重判；标准本身在 params 里，已经进哈希
        base = super().param_hash_input()
        if (base.get("target") or "简体中文").strip() == "简体中文":
            base.pop("target", None)
        return {**base, "_prompt": sha(self.system)}

    def usage(self) -> tuple[int, int]:
        return self.llm.tokens_in, self.llm.tokens_out

    def apply_batch(self, ctx: Ctx, entries: list[Entry]) -> list[Entry]:
        kept, blocked, hits, errors = [], [], 0, 0
        for e in entries:
            eh = entry_hash(e)
            verdict = (ctx.derive.get(ctx.node_id, ctx.chain, e.id, eh)
                       if ctx.derive is not None else None)
            if verdict is not None:
                hits += 1
                keep, reason = bool(verdict.get("keep")), verdict.get("reason") or "缓存"
            else:
                before = self.usage()
                try:
                    keep, reason = self._judge(e)
                except Exception as exc:       # 网关抖动 / 超时：不当成「丢掉」
                    errors += 1
                    keep, reason = self.params["keep_on_error"], f"判定失败：{exc}"
                    ctx.say(f"判定失败，{'保留' if keep else '丢弃'}：{e.title[:30]}")
                else:
                    if ctx.derive is not None:
                        after = self.usage()
                        ctx.derive.put_raw(
                            ctx.node_id, ctx.chain, e.id, eh,
                            {"keep": keep, "reason": reason},
                            (after[0] - before[0], after[1] - before[1]),
                            ctx.now.isoformat())
            if keep:
                kept.append(e)
            else:
                blocked.append((e.title, reason))

        for title, why in blocked[:6]:
            ctx.say(f"drop {why[:20]:<20} {title[:40]}")
        ctx.say(f"in={len(entries)} kept={len(kept)} blocked={len(blocked)} "
                f"cached={hits} errors={errors}")
        return kept

    def _judge(self, entry: Entry) -> tuple[bool, str]:
        text = " ".join(plain(body_of(entry, self.params["body_from"])).split())
        text = text[: int(self.params["max_chars"])]
        if is_chinese_target(self.target):
            user = (f"标准：{self.params['criteria']}\n\n"
                    f"标题：{entry.title}\n来源：{entry.source_label or entry.source}"
                    f"\n日期：{entry.published:%Y-%m-%d}\n\n{text}")
        else:
            user = (f"Criteria: {self.params['criteria']}\n\n"
                    f"Title: {entry.title}\nSource: {entry.source_label or entry.source}"
                    f"\nDate: {entry.published:%Y-%m-%d}\n\n{text}")
        raw, _ = self.llm.complete(self.system, user, max_tokens=500, temperature=0)
        data = parse_json_object(raw)
        if not isinstance(data.get("keep"), bool):
            # 解析不出来 = 这次没有判定，交给调用方决定保留/丢弃，且不写缓存
            raise ValueError(f"模型没有给出 keep：{(raw or '')[:60]!r}")
        return bool(data["keep"]), str(data.get("reason") or "").strip()
