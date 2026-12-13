"""map.translate：逐条翻译。翻译只是「一条模板」，不是一种节点。

两个外部依赖必须进参数哈希：术语表文件（改了词表不失效 = 「明明改了术语，重跑还是
旧译法」）、引擎（换引擎不失效 = 拿 llm 的译文冒充免费引擎的产出）。
"""
from __future__ import annotations

import html
import os
import pathlib
import tomllib

from .. import conf
from ..contract import Entry
from ..endpoints import resolve
from ..llm import LLM, sha
from ..mt_endpoints import resolve as resolve_mt
from ..node import Ctx, Map, body_of, canonical, register
from ..paths import data, root
from ..translate import (
    Cache,
    MTBackend,
    Translator,
    lang_code,
    mt_code,
    system_prompt,
    translate_entry,
)


@register
class MapTranslate(Map):
    type = "map.translate"
    LABEL = "翻译"          # 没起名字时画布/日志/进度用这一行
    REF_PARAMS = ("body_from",)
    SCHEMA = {
        "type": "object",
        "properties": {
            # 引擎：llm = 按 token 付费，能守术语表/保链接；其余三个是免费端点，按纯文本翻。
            "engine": {"type": "string", "default": "llm",
                       "enum": ["llm", "edge", "google", "deepl"],
                       "title": "翻译引擎"},
            "model": {"type": "string", "default": "deepseek-chat"},
            "glossary": {"type": "string", "default": ""},
            "workers": {"type": "integer", "default": 6},
            "batch_words": {"type": "integer", "default": 700},
            "prompt_version": {"type": "string", "default": "v1"},
            "endpoint": {"type": "string", "default": ""},      # 空 = 默认端点
            "mt_endpoint": {"type": "string", "default": "", "title": "翻译端点"},
            "body_from": {"type": "string", "default": ""},   # 翻哪个节点的正文
            "target": {"type": "string", "default": "简体中文"},  # 目标语言
            # 双语对照：译文后面（或前面）保留原文。默认关，替换正文。
            "bilingual": {"type": "boolean", "default": False},
            "original_first": {"type": "boolean", "default": False},
        },
    }
    # 与「简体中文 + 纯译文」等价的值不进哈希：老图没有这些参数，
    # 升级后不该因为「多了几个默认值」就全量重译一遍。
    _ZH = ("中文", "简体中文", "zh", "zh-cn", "zh-hans")
    # 免费引擎不吃的参数：留着它们进哈希，就是「换模型导致免费引擎白重跑一遍」
    _LLM_ONLY = ("model", "endpoint", "glossary", "prompt_version")

    def __init__(self, params: dict):
        super().__init__(params)
        self.engine = (params.get("engine") or "llm").strip().lower() or "llm"
        self.target = (params.get("target") or "简体中文").strip() or "简体中文"
        self.glossary = self._load_glossary(params.get("glossary") or "")
        self.llm: LLM | None = None
        self._mt_url = ""
        backend = None
        if self.engine == "llm":
            cfg = resolve(params.get("endpoint", ""), params["model"])
            self.llm = LLM(cfg)
        else:
            mt_ep = resolve_mt(params.get("mt_endpoint") or "", "deepl") if self.engine == "deepl" else None
            mt_key = (mt_ep.get("api_key") if mt_ep else "") or _deepl_key()
            mt_url = (mt_ep.get("base_url") if mt_ep else "") or (params.get("deepl_url") or "")
            self._mt_url = mt_url.strip()
            backend = MTBackend(self.engine, self.target,
                                deepl_key=mt_key,
                                deepl_url=self._mt_url)
        self.tr = Translator(self.llm, Cache(data("derive.sqlite")),
                             self.glossary, workers=params["workers"],
                             batch_words=params["batch_words"], target=self.target,
                             backend=backend)

    @staticmethod
    def _load_glossary(path: str) -> dict[str, str]:
        if not path:
            return {}
        p = pathlib.Path(path)
        if not p.is_absolute():
            p = root() / p
        if not p.exists():
            return {}
        return tomllib.loads(p.read_text()).get("term", {})

    PAYLOAD_VERSION = "v2"   # 产物结构变一次就 +1，逼旧缓存重算（v2 起带 lang）

    def param_hash_input(self) -> dict:
        # 外部依赖都要进哈希：术语表、提示词（含目标语言）、模型、引擎、产物结构。
        # 少一样就是「改了没生效」——换目标语言却不失效是最典型的一种。
        base = super().param_hash_input()
        engine = (base.pop("engine", None) or "llm")
        engine = str(engine).strip().lower() or "llm"
        deepl_url = (base.pop("deepl_url", None) or "").strip() or self._mt_url
        mt_ep = (base.pop("mt_endpoint", None) or "").strip()
        target = (base.get("target") or "简体中文").strip()
        if target in self._ZH or target.casefold() in self._ZH:
            base.pop("target", None)
        if not base.get("bilingual"):
            base.pop("bilingual", None)
            base.pop("original_first", None)
        elif not base.get("original_first"):
            base.pop("original_first", None)
        if engine == "llm":
            # 默认引擎不进哈希：老图升级后哈希不变，不会全量重译一遍
            return {**base,
                    "_glossary": sha(canonical(self.glossary)),
                    "_prompt": sha(system_prompt(self.target)),
                    "_payload": self.PAYLOAD_VERSION}
        for k in self._LLM_ONLY:
            base.pop(k, None)
        # 引擎名和语言代码都要：google/edge 翻同一门语言时代码一模一样，
        # 只拿代码做身份 = 两个引擎共一份缓存。
        base["_engine"] = f"{engine}:{mt_code(engine, self.target)}"
        if mt_ep:
            base["mt_endpoint"] = mt_ep
        if deepl_url:
            base["deepl_url"] = deepl_url
        return {**base, "_payload": self.PAYLOAD_VERSION}

    def apply_one(self, ctx: Ctx, entry: Entry) -> dict:
        src = body_of(entry, self.params["body_from"])
        got = translate_entry(self.tr, entry, src)
        body = got["body_html"]
        if self.params["bilingual"] and body.strip() and body.strip() != src.strip():
            body = self._bilingual(body, src, entry.title)
        return {"title": got["title"], "body_html": body,
                "paywalled": got.get("paywalled", False), "lang": self._lang()}

    def _lang(self) -> str:
        return lang_code(self.target)

    def _bilingual(self, translated: str, original: str, original_title: str) -> str:
        """译文 + 原文对照。原文按原样保留——它是证据，不该被加工。"""
        if "<" not in original:
            original = f"<p>{html.escape(original)}</p>"
        label = "原文" if self._lang().startswith("zh") else "Original"
        head = f"<strong>{label}</strong>"
        if original_title:
            head += f" · {html.escape(original_title)}"
        trans_html = f'<div class="fg-translation">{translated}</div>'
        orig_html = f'<div class="fg-original"><p>{head}</p>{original}</div>'
        if self.params["original_first"]:
            return f"{orig_html}<hr>{trans_html}"
        return f"{trans_html}<hr>{orig_html}"

    def usage(self) -> tuple[int, int]:
        return self.tr.usage()


def _deepl_key() -> str:
    """DeepL 的密钥不进图里。

    节点参数会原样进 `graphs/*.toml`、也会发给画布——把密钥塞进参数等于把它写进
    一个会被人复制、导出、贴到聊天里的地方。所以和 `[llm]` 一样：配置在仓库外。
    """
    return (os.environ.get("FG_DEEPL_KEY")
            or str(conf.section("mt").get("deepl_key") or "")).strip()
