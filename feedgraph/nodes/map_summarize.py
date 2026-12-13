"""map.summarize：单篇摘要（逐条，一条一次调用）。

产出的是 payload：`{summary, points}`，**不改原文**——正文仍然属于上游。
出口（sink）会把摘要当导语放在正文前面，所以这条链可以接在翻译后面，
也可以直接接在源后面（那时正文还是原文，但摘要已经是中文）。

它和 `reduce.merge` 是两件事：这个只读一条，merge 一次读一批再合并。
"""
from __future__ import annotations

from ..blocks import plain
from ..contract import Entry, text_size, word_count
from ..endpoints import resolve
from ..llm import LLM, parse_json_object, sha
from ..node import Ctx, Map, body_of, register
from ..translate import is_chinese_target, target_variant

SYSTEM = """你在为中文读者写单篇文章摘要。

只输出 JSON 对象：{"summary": "一句话概括，≤120 字", "points": ["3–5 条要点，每条 ≤40 字"]}
不要代码围栏，不要解释。

规则：
1. 只写材料里有的事实；数字照抄，不推算、不换算。
2. summary 要说清「这篇讲了什么、结论是什么」，不要写「本文介绍了……」这类空转。
3. points 是可直接引用的判断或数据，不是目录，不要写「首先/其次」。
4. 不评价、不推荐、不写「值得一读」。
5. 材料的语言不限，输出一律中文。
"""

SYSTEM_EN = """You write single-article summaries for readers of {target}.

Output only a JSON object: {{"summary": "one sentence", "points": ["3-5 bullets"]}}
No code fences, no explanations.

Rules:
1. Only facts present in the material; copy numbers exactly, no rounding.
2. The summary says what the piece reports and what it concludes; never "this
   article introduces...".
3. Points are quotable judgments or data, not a table of contents.
4. No evaluation, no recommendation, no "worth reading".
5. Write in {target}, regardless of the source language.
"""


def summary_system(target: str) -> str:
    return target_variant(SYSTEM, target, SYSTEM_EN)


@register
class MapSummarize(Map):
    type = "map.summarize"
    LABEL = "摘要"          # 没起名字时画布/日志/进度用这一行
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            "model": {"type": "string", "default": "gpt-4o-mini"},
            "body_chars": {"type": "integer", "default": 6000},
            "points": {"type": "integer", "default": 4},        # 最多几条要点
            "max_chars": {"type": "integer", "default": 120},   # 摘要字数上限
            "prompt_version": {"type": "string", "default": "v1"},
            "endpoint": {"type": "string", "default": ""},      # 空 = 默认端点
            "body_from": {"type": "string", "default": ""},   # 摘要读哪个节点的正文
            "target": {"type": "string", "default": "简体中文"},  # 摘要用什么语言写
        },
    }

    def __init__(self, params: dict):
        super().__init__(params)
        cfg = resolve(params.get("endpoint", ""), params["model"])
        self.llm = LLM(cfg)
        self.target = (params.get("target") or "简体中文").strip() or "简体中文"
        self.system = summary_system(self.target)

    def param_hash_input(self) -> dict:
        base = super().param_hash_input()
        if (base.get("target") or "简体中文").strip() == "简体中文":
            base.pop("target", None)          # 默认值不算变化：老图不重算
        return {**base, "_prompt": sha(self.system)}

    def usage(self) -> tuple[int, int]:
        return self.llm.tokens_in, self.llm.tokens_out

    def apply_one(self, ctx: Ctx, entry: Entry) -> dict | None:
        text = " ".join(plain(body_of(entry, self.params["body_from"])).split())
        text = text[: self.params["body_chars"]]
        if len(text) < 120:
            ctx.say(f"正文太短，跳过摘要：{entry.title[:24]}")
            return None

        is_zh = is_chinese_target(self.target)
        if is_zh:
            user = (f"标题：{entry.title}\n来源：{entry.source_label or entry.source}"
                    f"\n日期：{entry.published:%Y-%m-%d}\n\n{text}")
        else:
            user = (f"Title: {entry.title}\nSource: {entry.source_label or entry.source}"
                    f"\nDate: {entry.published:%Y-%m-%d}\n\n{text}")
        raw, _ = self.llm.complete(self.system, user, max_tokens=1200, temperature=0.2)
        data = parse_json_object(raw)

        summary = str(data.get("summary") or "").strip()
        points = [str(x).strip() for x in (data.get("points") or []) if str(x).strip()]
        points = points[: self.params["points"]]
        if not summary and not points:
            ctx.say(f"模型没给出摘要：{entry.title[:24]}")
            return None
        max_chars = int(self.params["max_chars"])
        cap = max_chars * 2 if is_zh else max(max_chars * 4, 480)
        if len(summary) > cap:      # 明显跑偏就截一下
            summary = summary[:cap].rstrip() + "…"

        return {"summary": summary, "points": points,
                "summary_chars": text_size(summary), "source_words": word_count(text)}
