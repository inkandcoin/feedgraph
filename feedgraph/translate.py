"""translate 节点：块级翻译 + 句段缓存 + 术语表。

三条设计约束：
1. 缓存挂在「段」上，不是整条条目——同一源的免责声明/页脚会反复出现
2. 失败是结果不是异常：单块失败保留原文并记账，整跑继续
3. 批量循环里不开写事务：结果先收进内存，最后一次 executemany

引擎分两档（见 `Backend`）：
    LLM —— 默认。吃提示词和术语表，能把 ⟦哨兵⟧ 原样带回来（链接/图片位置不丢）
    免费 MT（Edge/必应、Google、DeepL）—— 按纯文本翻，不吃术语表；它们不保证原样
    返回标记，所以哨兵在送出去之前就剥掉了。缓存键里带引擎身份，切引擎不会拿旧译文冒充
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from . import mt
from .blocks import SENT, join_rendered, render, segment
from .contract import Entry, text_size
from .llm import LLM, sha


def _wordless(text: str) -> bool:
    """块里一个能翻的字都没有（只有 `⟦img3⟧` 这类哨兵）。"""
    return text_size(text) == 0


_SYSTEM_ZH = """你是资深翻译，面向中文读者。把用户给的 JSON 里每一段内容译成{target}。

硬规则：
1. 只输出 JSON 对象，键与输入完全一致，值为该段译文。不要输出任何解释、不要加代码围栏。
2. 保留全部哨兵标记：⟦数字⟧ ⟦/数字⟧ ⟦img数字⟧。原样照抄、位置不变、不要翻译、不要增删。
3. 数字、百分比、金额、单位、年份、人名、公司名、代码保持原样，不得四舍五入或换算。
4. 术语按术语表译；术语表没有的行业词，首次出现写「{target}（原文）」。
5. 不增写、不删句、不总结、不加小标题、不写「以下是译文」。
6. 原文里的破折号与分号按中文习惯处理，长句可断，但不得改变原意与因果方向。
"""

_SYSTEM_GENERIC = """You are a professional translation engine. Translate every segment in the
user's JSON into {target}.

Hard rules:
1. Output only a JSON object with exactly the same keys; values are the translations.
   No explanations, no code fences.
2. Preserve every sentinel token: ⟦number⟧ ⟦/number⟧ ⟦imgnumber⟧ — copy them verbatim,
   keep their positions, never translate or drop them.
3. Keep numbers, percentages, amounts, units, years, names, companies and code unchanged.
4. Follow the glossary when one is given.
5. Do not add, omit, summarize or add headings. Do not write "here is the translation".
"""

ZH_TARGETS = ("中文", "简体中文", "繁体中文", "繁體中文", "zh", "zh-cn", "zh-hans",
              "zh-hant", "chinese", "chinese simplified", "chinese traditional")

# 目标语言 → BCP 47。认不出来的留空，别硬猜一个假的。
LANG_CODES = {
    "简体中文": "zh", "中文": "zh", "zh": "zh", "zh-cn": "zh", "zh-hans": "zh",
    "繁体中文": "zh-Hant", "繁體中文": "zh-Hant", "zh-hant": "zh-Hant",
    "english": "en", "英语": "en", "英文": "en", "en": "en",
    "日本語": "ja", "japanese": "ja", "日语": "ja", "日文": "ja", "ja": "ja",
    "한국어": "ko", "korean": "ko", "韩语": "ko", "韩文": "ko", "ko": "ko",
    "français": "fr", "french": "fr", "法语": "fr", "法文": "fr", "fr": "fr",
    "deutsch": "de", "german": "de", "德语": "de", "德文": "de", "de": "de",
    "español": "es", "spanish": "es", "西班牙语": "es", "es": "es",
    "português": "pt", "portuguese": "pt", "葡萄牙语": "pt", "pt": "pt",
    "italiano": "it", "italian": "it", "意大利语": "it", "it": "it",
    "русский": "ru", "russian": "ru", "俄语": "ru", "ru": "ru",
    "العربية": "ar", "arabic": "ar", "阿拉伯语": "ar", "ar": "ar",
    "nederlands": "nl", "dutch": "nl", "荷兰语": "nl", "nl": "nl",
    "polski": "pl", "polish": "pl", "波兰语": "pl", "pl": "pl",
    "türkçe": "tr", "turkish": "tr", "土耳其语": "tr", "tr": "tr",
    "tiếng việt": "vi", "vietnamese": "vi", "越南语": "vi", "vi": "vi",
    "ไทย": "th", "thai": "th", "泰语": "th", "th": "th",
    "bahasa indonesia": "id", "indonesian": "id", "印尼语": "id", "id": "id",
}


def is_chinese_target(target: str) -> bool:
    return (target or "").strip().casefold() in {t.casefold() for t in ZH_TARGETS}


def lang_code(target: str) -> str:
    t = (target or "").strip()
    code = LANG_CODES.get(t.casefold(), LANG_CODES.get(t, ""))
    if code:
        return code
    return t if len(t) <= 5 and t.isascii() else ""


def target_variant(text: str, target: str, english: str) -> str:
    """内置提示词的「同一份规则、换一种语言」。

    默认简体中文**原样返回**（哈希不变，老缓存不失效）；其它中文只换称呼；
    非中文走调用方给的英文版模板（`{target}` 占位）。
    """
    target = (target or "简体中文").strip() or "简体中文"
    if target == "简体中文":
        return text
    if is_chinese_target(target):
        return text.replace("简体中文", target).replace("中文", target)
    return english.format(target=target)


def system_prompt(target: str) -> str:
    """按目标语言选提示词。中文继续用中文版（术语/标点规则更细），其它走通用英文版。"""
    target = (target or "简体中文").strip() or "简体中文"
    if target.casefold() in {t.casefold() for t in ZH_TARGETS}:
        return _SYSTEM_ZH.format(target=target)
    return _SYSTEM_GENERIC.format(target=target)


# 兼容旧名字：默认目标语言 = 简体中文
SYSTEM = system_prompt("简体中文")


@dataclass
class Stats:
    blocks: int = 0
    cache_hits: int = 0
    translated: int = 0
    failed: int = 0
    sentinel_fallbacks: int = 0
    tokens_in: int = 0
    tokens_out: int = 0


class Cache:
    def __init__(self, path):
        import pathlib
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.execute("CREATE TABLE IF NOT EXISTS seg (k TEXT PRIMARY KEY, dst TEXT NOT NULL)")
        self.conn.commit()
        self.lock = threading.Lock()

    def get(self, k: str) -> str | None:
        row = self.conn.execute("SELECT dst FROM seg WHERE k=?", (k,)).fetchone()
        return row[0] if row else None

    def put_many(self, rows: list[tuple[str, str]]) -> None:
        if not rows:
            return
        with self.lock:
            self.conn.executemany("INSERT OR REPLACE INTO seg(k,dst) VALUES(?,?)", rows)
            self.conn.commit()          # 短事务：一次提交，锁只持毫秒级


class Backend:
    """一次翻译请求背后的引擎。

    只有两个约定：`cache_parts()` 是段缓存键的一部分（换引擎/换地址必须换键，否则会
    拿旧引擎的译文冒充新引擎的产出）；`translate()` 按顺序返回译文，翻不出来的位置给
    `None`——调用方保留原文、记一笔失败，不抛异常。
    """
    name = "llm"
    sentinels = True        # 会不会把 ⟦1⟧ ⟦img2⟧ 原样带回来
    group_size = 12         # 一次交给它几段
    group_words = 700       # 一组最多多少词（0 = 不限；免费引擎按字符自己分批）

    def cache_parts(self) -> tuple[str, ...]:
        raise NotImplementedError

    def translate(self, texts: list[str]) -> list[str | None]:
        raise NotImplementedError

    def usage(self) -> tuple[int, int]:
        return 0, 0


class LLMBackend(Backend):
    """默认引擎：一个 OpenAI 兼容端点 + 内置提示词 + 术语表。"""

    def __init__(self, llm: LLM, glossary: dict[str, str] | None = None,
                 batch_words: int = 700, target: str = "简体中文"):
        self.llm = llm
        self.glossary = glossary or {}
        self.group_words = batch_words
        self.target = (target or "简体中文").strip() or "简体中文"
        self.system = system_prompt(self.target)
        self.gloss_sha = sha(json.dumps(self.glossary, ensure_ascii=False, sort_keys=True))
        # 提示词本身也是缓存键的一部分：改了提示词（含目标语言）却不失效，
        # 等于永远沿用旧译法——换语言不生效是最典型的一种。
        self.prompt_sha = sha(self.system)

    def cache_parts(self) -> tuple[str, ...]:
        # 顺序不能动：老缓存键就是 (模型, 术语表, 提示词)，改了等于全量重译
        return (self.llm.cfg["model"], self.gloss_sha, self.prompt_sha)

    def usage(self) -> tuple[int, int]:
        return self.llm.tokens_in, self.llm.tokens_out

    def _system(self) -> str:
        if not self.glossary:
            return self.system
        gl = "\n".join(f"- {k} → {v}" for k, v in self.glossary.items())
        return self.system + "\n术语表 / Glossary：\n" + gl

    def translate(self, texts: list[str]) -> list[str | None]:
        return self._run(texts)

    def _run(self, texts: list[str]) -> list[str | None]:
        """一个块失败了就二分，不要原样重试——原样重试只会把同一笔钱再花一次。"""
        payload = {str(i): text for i, text in enumerate(texts)}
        try:
            got = self._ask(payload)
        except Exception:
            got = {}
        if len(texts) > 1 and any(str(i) not in got for i in range(len(texts))):
            mid = len(texts) // 2
            left, right = self._run(texts[:mid]), self._run(texts[mid:])
            got.update({str(i): v for i, v in enumerate(left) if v is not None})
            got.update({str(mid + i): v for i, v in enumerate(right) if v is not None})
        return [got.get(str(i)) for i in range(len(texts))]

    def _ask(self, pairs: dict[str, str]) -> tuple[dict[str, str], int]:
        """pairs: {key: text} -> {key: 译文}"""
        out = {}
        user = json.dumps(pairs, ensure_ascii=False)
        # 预算按「输出字符 ≈ 输入字符 × 1.4」估，不是拍一个 8000。给少了会静默截断，
        # 表现为 JSON 解析失败 → 重试 → 再截断，钱花两遍还慢一倍。
        budget = min(16000, 600 + int(1.4 * sum(len(v) for v in pairs.values())))
        raw, _ = self.llm.complete(self._system(), user, max_tokens=budget)
        body = raw.strip()
        body = re.sub(r"^```(?:json)?|```$", "", body, flags=re.M).strip()
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", body, re.S)
            data = json.loads(m.group(0)) if m else {}
        for k, v in (data or {}).items():
            if isinstance(v, str) and v.strip():
                out[str(k)] = v
        return out


# 目标语言 → 免费引擎认的代码。三个口子各有一套写法：
#     Google  zh-CN / zh-TW       Edge  zh-Hans / zh-Hant       DeepL  ZH / ZH-HANT
# 认不出来的语言不硬猜一个假的：直接报错，让人写 BCP 47 代码。
_MT_CODES = {
    "google": {"zh": "zh-CN", "zh-Hant": "zh-TW"},
    "edge": {"zh": "zh-Hans", "zh-Hant": "zh-Hant"},
    "deepl": {"zh": "ZH", "zh-Hant": "ZH-HANT", "en": "EN-US"},
}


def mt_code(engine: str, target: str) -> str:
    code = lang_code(target)
    if not code:
        raise ValueError(f"免费引擎认不出目标语言 {target!r}：改写 BCP 47 代码（en / ja / zh-Hant）")
    special = _MT_CODES.get(engine, {}).get(code, code)
    return special.upper() if engine == "deepl" else special


class MTBackend(Backend):
    """免费机器翻译：Edge/必应、Google、DeepL（官方免费版 / DeepLX）。

    和 LLM 的差别不只是钱：它按纯文本翻，不吃术语表，也不保证把哨兵带回来。
    """

    sentinels = False
    group_words = 0

    def __init__(self, engine: str, target: str, deepl_key: str = "",
                 deepl_url: str = ""):
        self.name = engine
        self.code = mt_code(engine, target)
        if engine == "edge":
            self.impl = mt.Edge(self.code)
            self.group_size = 1              # 必应网页版一次只发一段
        elif engine == "google":
            self.impl = mt.Google(self.code)
            self.group_size = 1              # 这个口子没有批量参数：一段一个请求
        elif engine == "deepl":
            self.impl = mt.DeepL(self.code, key=deepl_key, url=deepl_url)
            self.group_size = 1 if self.impl.deeplx else mt.DEEPL_ITEMS
        else:
            raise ValueError(f"不认识的翻译引擎 {engine!r}（可用: llm/edge/google/deepl）")

    def cache_parts(self) -> tuple[str, ...]:
        # "mt" 打头：和 LLM 的键空间彻底分开，模型名撞车也不会串味
        return ("mt", self.name, self.code, self.impl.identity)

    def translate(self, texts: list[str]) -> list[str | None]:
        try:
            got = list(self.impl.translate(texts))
        except Exception:
            return [None] * len(texts)
        got += [None] * (len(texts) - len(got))
        return got[:len(texts)]


class Translator:
    def __init__(self, llm: LLM | None = None, cache: Cache | None = None,
                 glossary: dict[str, str] | None = None, workers: int = 6,
                 batch_words: int = 700, target: str = "简体中文",
                 backend: Backend | None = None):
        self.cache = cache
        self.workers = workers
        self.target = (target or "简体中文").strip() or "简体中文"
        # 不传 backend 就是老行为：一个 LLM + 内置提示词 + 术语表
        self.backend = backend or LLMBackend(llm, glossary, batch_words, self.target)
        self.stats = Stats()

    # ---- 基础 ----
    def _key(self, kind: str, text: str) -> str:
        return sha(*self.backend.cache_parts(), kind, text)

    def usage(self) -> tuple[int, int]:
        """这一轮花了多少 token。免费引擎没有 token，永远是 (0, 0)。"""
        return self.backend.usage()

    def _chunks(self, items: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
        size = max(1, self.backend.group_size)
        words = self.backend.group_words
        chunks, cur, w = [], [], 0
        for idx, text in items:
            n = text_size(text)
            if cur and (len(cur) >= size or (words and w + n > words)):
                chunks.append(cur)
                cur, w = [], 0
            cur.append((idx, text))
            w += n
        if cur:
            chunks.append(cur)
        return chunks

    def _run_chunk(self, chunk: list[tuple[int, str]]) -> dict[int, str]:
        try:
            got = self.backend.translate([text for _, text in chunk])
        except Exception:
            return {}
        return {i: g for (i, _), g in zip(chunk, got, strict=False)
                if isinstance(g, str) and g.strip()}

    # ---- 对外 ----
    def translate_fields(self, fields: dict[str, str]) -> dict[str, str]:
        """小字段（标题、摘要）批量翻，一次调用。"""
        todo, out = {}, {}
        for k, text in fields.items():
            if not text.strip():
                out[k] = ""
                continue
            ck = self._key(k, text)
            hit = self.cache.get(ck)
            if hit is not None:
                out[k] = hit
                self.stats.cache_hits += 1
            else:
                todo[k] = text
        if todo:
            keys = list(todo)
            try:
                got = self.backend.translate([todo[k] for k in keys])
            except Exception:
                got = []
            for k, g in zip(keys, got, strict=False):
                src = todo[k]
                if isinstance(g, str) and g.strip():
                    out[k] = g
                    self.stats.translated += 1
                    self.cache.put_many([(self._key(k, src), g)])
                else:
                    out[k] = src
                    self.stats.failed += 1
        return out

    def _feed(self, block_text: str) -> str:
        """送进引擎的那一份文本。

        免费引擎不保证把 ⟦1⟧ / ⟦img2⟧ 原样带回来（会被吃掉、改成全角），所以先把哨兵
        剥掉、按纯文本翻——代价是行内链接不跟着走。LLM 那份原样送，链接/图片位置一点
        都不丢。
        """
        return block_text if self.backend.sentinels else SENT.sub("", block_text)

    def translate_body(self, html: str, title: str = "") -> tuple[str, Stats]:
        blocks = segment(html, title)
        self.stats.blocks += len(blocks)
        texts = [self._feed(b.text) for b in blocks]
        results: dict[int, str] = {}
        todo: list[tuple[int, str]] = []
        pending: list[tuple[str, str]] = []

        cached_idx: set[int] = set()
        for i, b in enumerate(blocks):
            if b.kind == "pre" or _wordless(texts[i]):
                continue
            ck = self._key(b.kind, texts[i])
            hit = self.cache.get(ck)
            if hit is not None:
                results[i] = hit
                cached_idx.add(i)
                self.stats.cache_hits += 1
            else:
                todo.append((i, texts[i]))

        chunks = self._chunks(todo)
        if chunks:
            with ThreadPoolExecutor(max_workers=self.workers) as ex:
                for got in ex.map(self._run_chunk, chunks):
                    for i, text in got.items():
                        results[i] = text
                        pending.append((self._key(blocks[i].kind, texts[i]), text))
        self.cache.put_many(pending)          # 一次写，事务不跨调用

        parts: list[tuple] = []          # (block, html)：拼的时候要靠 block 补列表外壳
        for i, b in enumerate(blocks):
            if b.kind == "pre" or _wordless(texts[i]):
                # 没有字的块（只有图片/链接哨兵）不用翻：花的是钱，换不到东西
                parts.append((b, render(b, b.text)[0]))
                continue
            if i in results:
                if self.backend.sentinels:
                    html_out, ok = render(b, results[i])
                    if not ok:
                        self.stats.sentinel_fallbacks += 1
                else:
                    # 本来就不带标记：按纯文本还原，别把「没有标记」记成保位失败
                    html_out = render(b, SENT.sub("", results[i]))[0]
                if i not in cached_idx:
                    self.stats.translated += 1
            else:
                html_out, _ = render(b, SENT.sub("", b.text))
                self.stats.failed += 1
            parts.append((b, html_out))
        return join_rendered(parts), self.stats


PAYWALL_TAIL = re.compile(r"(read more|continue reading|阅读更多|继续阅读)\s*$", re.I)


def looks_paywalled(text: str) -> bool:
    """Substack 付费帖在 feed 里只给导语，末尾固定是 Read more。
    不判它，就会把半篇文章当成全文发出去。"""
    tail = " ".join(text.strip().split())[-160:]
    return bool(PAYWALL_TAIL.search(tail))


def translate_entry(tr: Translator, entry: Entry, body: str | None = None) -> dict:
    """body 给了就翻它（视频转录稿、推送的正文），没给就翻 entry.body。"""
    src = entry.body if body is None else body
    head = tr.translate_fields({"title": entry.title})
    body_zh, _ = tr.translate_body(src, entry.title)
    from .blocks import plain as _plain
    return {"title": head.get("title", entry.title), "body_html": body_zh,
            "paywalled": looks_paywalled(_plain(src))}
