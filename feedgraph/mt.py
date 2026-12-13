"""免费机器翻译端点：Edge/必应、Google、DeepL（官方免费版 + DeepLX）。

和 LLM 引擎的分工很清楚：LLM 能守术语表、能保住链接哨兵、能按提示词换口吻；
这些免费端点只做一件事——把一段文字换成另一种语言，不花钱也不排队。
所以 `map.translate` 的 `engine` 默认仍是 `llm`，想省钱再切过来。

三条共同约定：

1. **失败是结果不是异常**：一段没翻出来就返回 `None`，调用方保留原文、记一笔失败，
   整跑继续。只有「配置根本不对」（比如 DeepL 没密钥）才立刻抛错——那种错 quietly
   输出原文比报错难查一个数量级。
2. **端点不保证原样返回标记**。必应/谷歌会把 `⟦1⟧` 这类哨兵吃掉或改成全角，
   所以调用方在送进来之前已经把哨兵剥掉了（见 `translate.py`）。代价是行内链接
   不跟着走：免费那一档换的是「不用付钱」，不是「无损」。
3. **免费端点会限流**。单请求退避重试三次；连 400/401/403/404 都不重试——
   那不是抖动，重试只会再挨一次。

浏览器 UA 不是伪装：www.bing.com/translator 与 translate_a/single 本来就是给浏览器页面用的
口子，用 `feedgraph/0.1` 会被直接 403。
"""
from __future__ import annotations

import http.cookiejar
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

BING_PAGE = "https://www.bing.com/translator"
BING_API = "https://www.bing.com/ttranslatev3?isVertical=1&"
GOOGLE_API = "https://translate.googleapis.com/translate_a/single"
DEEPL_FREE = "https://api-free.deepl.com/v2/translate"

# 这些口子按浏览器发的请求判身份，换 UA 会 403
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

GOOGLE_LIMIT = 1500        # 一个 GET 的 q 参数；再长就分句发
BING_LIMIT = 900           # 网页版翻译是一次一段发的，整篇长文会被拦
DEEPL_ITEMS = 20
DEEPL_CHARS = 4000


class Fail(RuntimeError):
    """一次请求的失败，带 HTTP 状态码（0 = 网络层）。`code` 用来判「值不值得重试」。"""

    def __init__(self, msg: str, code: int = 0):
        super().__init__(msg)
        self.code = code


# ---------------------------------------------------------------- 小工具
def _detail(e: urllib.error.HTTPError) -> str:
    try:
        return e.read().decode("utf-8", "replace").strip()[:200]
    except Exception:
        return str(e)


def _json(req: urllib.request.Request, timeout: int = 30, tries: int = 3, opener=None):
    last = "未知错误"
    send = opener.open if opener is not None else urllib.request.urlopen
    for attempt in range(tries):
        try:
            with send(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}：{_detail(e)}"
            if e.code in (400, 401, 403, 404, 413):
                raise Fail(last, e.code) from e
            time.sleep(1.2 * (attempt + 1))          # 429/5xx：等一会儿再来
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            time.sleep(1.2 * (attempt + 1))
    raise Fail(last)


_SENT_END = re.compile(r"(?<=[.!?。！？…])")


def split_text(text: str, limit: int) -> list[str]:
    """按句末切开再装箱。免费端点的长度上限是按字符算的，整块发过去会被 400 掉；
    而在句子中间硬切会把一句话劈成两半，译文会各翻一半。"""
    text = text or ""
    if len(text) <= limit:
        return [text]
    pieces, buf = [], ""
    for part in _SENT_END.split(text):
        if len(buf) + len(part) <= limit:
            buf += part
            continue
        if buf:
            pieces.append(buf)
        while len(part) > limit:            # 一句就超了：优先按空格切，没空格就按字符
            cut = part.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            pieces.append(part[:cut])
            part = part[cut:]
        buf = part
    if buf:
        pieces.append(buf)
    return [p for p in pieces if p.strip()] or [text]


def _groups(texts: list[str], max_items: int, max_chars: int):
    """把一段一段的文本装成一次请求能发的组：(原始下标, 文本)。"""
    cur: list[tuple[int, str]] = []
    chars = 0
    for i, text in enumerate(texts):
        text = text or ""
        if cur and (len(cur) >= max_items or chars + len(text) > max_chars):
            yield cur
            cur, chars = [], 0
        cur.append((i, text))
        chars += len(text)
    if cur:
        yield cur


# ---------------------------------------------------------------- Edge / 必应
# 以前是去 `edge.microsoft.com/translate/auth` 换一张 JWT 再打 Azure 翻译接口，
# 那个口子现在已经 404 了。现在走网页版自己走的那条路：打开 /translator 拿 IG、IID
# 和防滥用 token，再 POST /ttranslatev3。三个值少一个就是 401（{"ShowCaptcha":false}），
# 所以票据过期/被拒时换一份重试一次——这正是「过一会儿又好了」的那种现象。
_BING = {"ig": "", "iid": "translator.5023", "token": "", "key": "",
         "exp": 0.0, "sfx": 0}
_BING_LOCK = threading.Lock()
# 必应的票据和页面发的 cookie 是绑在一起的：开页拿到的 MUID/_EDGE_S 要带着走，
# 否则「票对了也 401」。urllib 默认不存 cookie，所以给这一路配一个会话。
_BING_OPENER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

IG_RE = re.compile(r'IG:"([^"]+)"')
TOKEN_RE = re.compile(r'params_AbusePreventionHelper = \[(\d+),"([^"]+)"')
IID_RE = re.compile(r'data-iid="(translator\.\d+)"')


def _bing_session(force: bool = False) -> dict:
    """页面会话票据。加锁是因为多个块同时 401 时只需要换一份，别把页面刷成限流。"""
    with _BING_LOCK:
        if force or not _BING["token"] or time.time() >= _BING["exp"]:
            req = urllib.request.Request(
                BING_PAGE, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
            try:
                with _BING_OPENER.open(req, timeout=20) as r:
                    page = r.read().decode("utf-8", "replace")
            except Exception as e:
                raise Fail(f"必应翻译页打不开：{type(e).__name__}: {e}") from e
            ig, tok, iid = IG_RE.search(page), TOKEN_RE.search(page), IID_RE.search(page)
            if not (ig and tok):
                raise Fail("必应翻译页里没找到会话票据（页面结构变了）")
            _BING.update({"ig": ig.group(1), "token": tok.group(2), "key": tok.group(1),
                          "exp": time.time() + 8 * 60})
            if iid:
                _BING["iid"] = iid.group(1)
        _BING["sfx"] = (_BING["sfx"] % 1000) + 1     # 网页版给每个请求编号，防重放
        return dict(_BING)


class Edge:
    """必应网页版翻译（引擎名仍叫 `edge`：就是 Edge 里那个翻译）。

    没有批量参数，一段一个请求；长段先分句。
    """

    def __init__(self, to: str):
        self.to = to
        self.identity = ""             # 进缓存键的额外身份；这个引擎没有可配地址

    def translate(self, texts: list[str]) -> list[str | None]:
        out: list[str | None] = []
        for text in texts:
            if not (text or "").strip():
                out.append("")
                continue
            out.append(self._one(text))
        return out

    def _one(self, text: str) -> str | None:
        got = []
        for part in split_text(text, BING_LIMIT):
            try:
                piece = self._ask(part)
            except Exception:
                return None
            got.append(piece or "")
        body = "".join(got).strip()
        return body or None

    def _ask(self, text: str) -> str | None:
        data = None
        for attempt in range(2):
            s = _bing_session(force=attempt > 0)
            url = f"{BING_API}IG={s['ig']}&IID={s['iid']}&SFX={s['sfx']}"
            body = urllib.parse.urlencode({
                "fromLang": "auto-detect", "text": text, "to": self.to,
                "token": s["token"], "key": s["key"],
            }).encode()
            req = urllib.request.Request(url, data=body, headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": BROWSER_UA,
                "Referer": BING_PAGE,
                "Origin": "https://www.bing.com",
            })
            try:
                data = _json(req, opener=_BING_OPENER)
                break
            except Fail as e:
                if attempt or e.code != 401:      # 401 = 票据不被认，换一份再试
                    raise
        row = data[0] if isinstance(data, list) and data else data
        tr = (row or {}).get("translations") if isinstance(row, dict) else None
        return tr[0].get("text") if tr and isinstance(tr[0], dict) else None


# ---------------------------------------------------------------- Google
class Google:
    """`translate_a/single`：网页版谷歌翻译用的那个免费口子。

    没有批量参数，一段一个请求；长段先分句再拼回去。
    """

    def __init__(self, to: str):
        self.to = to
        self.identity = ""

    def translate(self, texts: list[str]) -> list[str | None]:
        out: list[str | None] = []
        for text in texts:
            if not (text or "").strip():
                out.append("")
                continue
            out.append(self._one(text))
        return out

    def _one(self, text: str) -> str | None:
        try:
            got = [self._ask(p) for p in split_text(text, GOOGLE_LIMIT)]
        except Exception:
            return None
        body = "".join(got).strip()
        return body or None

    def _ask(self, text: str) -> str:
        q = urllib.parse.urlencode({"client": "gtx", "sl": "auto", "tl": self.to,
                                    "dt": "t", "q": text})
        req = urllib.request.Request(f"{GOOGLE_API}?{q}",
                                     headers={"User-Agent": BROWSER_UA})
        data = _json(req)
        # 回的是 [[["译文","原文",…], …], …]：一句一条，拼起来才是整段
        segs = data[0] if isinstance(data, list) and data else []
        return "".join(str(s[0]) for s in (segs or [])
                       if isinstance(s, list) and s and s[0])


# ---------------------------------------------------------------- DeepL
def _deeplx_text(data) -> str:
    """各家 DeepLX 的回法不统一：`{"data": "…"}`、`{"translations": […]}`、裸字符串。
    都认一遍，比按某一份实现写死稳。"""
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        for key in ("data", "translation", "translated_text"):
            if isinstance(data.get(key), str):
                return data[key]
        rows = data.get("translations")
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0].get("text") or ""
    return ""


class DeepL:
    """官方免费版（`api-free.deepl.com`，要密钥）与 DeepLX（自建/公共，不用密钥）。

    怎么判：`url` 留空 = 官方免费版；填了地址且不像 deepl.com = 当 DeepLX 用
    （它只需要 `{url}/translate` 收 `{"text": …, "target_lang": …}`）。
    """

    def __init__(self, to: str, key: str = "", url: str = ""):
        self.to = to
        self.raw_url = (url or "").strip().rstrip("/")
        self.deeplx = bool(self.raw_url) and "deepl.com" not in self.raw_url.lower()
        self.url = self.raw_url or DEEPL_FREE
        self.key = (key or "").strip()
        self.identity = urllib.parse.urlsplit(self.url).netloc if self.raw_url else ""
        if not self.deeplx and not self.key:
            raise ValueError(
                "DeepL 官方接口要密钥：写 config.toml 的 [mt] deepl_key（或环境变量 "
                "FG_DEEPL_KEY）；用自建/公共 DeepLX 就把 deepl_url 填上它的地址，不需要密钥")

    def translate(self, texts: list[str]) -> list[str | None]:
        if self.deeplx:
            return [self._deeplx(t) if (t or "").strip() else "" for t in texts]
        out: list[str | None] = [None] * len(texts)
        for group in _groups(texts, DEEPL_ITEMS, DEEPL_CHARS):
            try:
                rows = self._official([t for _, t in group])
            except Exception:
                continue
            for (i, _), row in zip(group, rows, strict=False):
                out[i] = row
        return out

    def _official(self, texts: list[str]) -> list[str | None]:
        body = urllib.parse.urlencode(
            [("target_lang", self.to), *[("text", t) for t in texts]]).encode()
        req = urllib.request.Request(self.url, data=body, headers={
            "Authorization": f"DeepL-Auth-Key {self.key}",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "feedgraph/0.1 (+translator pipeline)",
        })
        data = _json(req)
        rows = data.get("translations") if isinstance(data, dict) else None
        out = [r.get("text") if isinstance(r, dict) else None for r in (rows or [])]
        return out + [None] * (len(texts) - len(out))

    def _deeplx(self, text: str) -> str | None:
        target = self.url if self.url.endswith("/translate") else self.url + "/translate"
        body = json.dumps({"text": text, "source_lang": "auto",
                           "target_lang": self.to}, ensure_ascii=False).encode()
        req = urllib.request.Request(target, data=body, headers={
            "Content-Type": "application/json",
            "User-Agent": "feedgraph/0.1 (+translator pipeline)",
        })
        try:
            got = _deeplx_text(_json(req)).strip()
        except Exception:
            return None
        return got or None


ENGINES = {"edge": Edge, "google": Google, "deepl": DeepL}
