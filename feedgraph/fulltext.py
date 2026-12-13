"""网页 → 正文 HTML。两个引擎，一层共同的后处理。

**为什么要有这一层**：feed 只给摘要（`description` / `summary`），翻译/摘要节点拿到的就是那段
几十词的导语。真正的正文在文章页里。

**引擎**（`extract(engine=...)`）：

- `lite`（默认）：自带的 readability-lite，只用 stdlib。规则全在我们手里，可以一条一条
  自己迭代；卡片式长文（周报、产品列表）保得最全。怪页面上不如成熟库稳，那就按需切别的引擎。
- `trafilatura`：成熟的第三方抽取库，怪页面（首页、文档站、奇怪的 SaaS 模板）比我们稳得多。
- `magic-html`：中文新闻/论坛版式更准、速度最快，代价是链接密集块砍得最狠。

两个引擎都只负责「哪一块是正文」；**下面这层后处理是共同的**，这才是 `map.fulltext` 的产物：
链接/图片补绝对地址、`<img>` 补尺寸（logo 不许按原图铺满屏）、再交给 `blocks.py` 的块模型。
块模型必须共用：翻译节点吃的就是这一套块结构，不然两条链看到的东西不一样。

`lite` 的思路跟 readability 一样，三步，每步只用 stdlib：

1. 解析成一棵树（`html.parser`）。这里不能用正则：正文的边界由嵌套结构决定，
   `</div>` 一多，正则就再也认不出「哪块是文章」。
2. 给「像段落的东西」打分、把分累加到父/祖父节点，挑分最高的那个容器——那就是正文区。
   链接密度高的段落不算分（导航、目录、卡片列表就是靠这条被排掉的）。
3. 把容器序列化回 HTML，交给 `blocks.segment` / `blocks.render` 那套已经调好的噪音规则
   （跳过 nav/script、去重复标题、拆掉一字一链接）。

第 3 步复用 `blocks.py` 是刻意的：见上，块结构是共用的。

已知抓不到的：需要登录的、纯前端渲染的、正文在 iframe 里的。这类源不该硬闯——
抓不到就让它原样往下走（不写缓存，下轮重试），或者在别人那边已经抽好的 feed 里取。
"""
from __future__ import annotations

import gzip
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from html import escape, unescape
from html.parser import HTMLParser
from urllib.parse import urljoin

from . import blocks
from .fetch import ua as default_ua

# 产物形状的版本（尺寸规则 + 块模型 + 序列化）：它进参数链，改一次旧缓存就失效。
# 注意「用哪个引擎」不在这里——那是节点参数 `engine`，本来就在链里。
PIPELINE = "extract/v9"

# `engine` 参数认的名字，第一个是默认。
#   lite         自带实现（stdlib）。**默认**：规则都在我们手里，一条一条可以自己调，
#                卡片式长文保得最全（logo 都在）；缺点是怪页面（文档站、奇怪模板）不如成熟库稳
#   trafilatura  成熟库，多语种/语料最稳，但会把行内图挪到卡片之后
#   magic-html   中文新闻/论坛版式最准、最快，但砍链接密集块最狠（整段列表会没）
ENGINE_NAMES = ("lite", "trafilatura", "magic-html")

_TF = False                         # False = 还没试过导入；None = 没装；模块 = 装了
_MH = False
_MH_EX = None                       # GeneralExtractor 实例（构造一次，别每条都建）
MAX_BYTES = 4 * 1024 * 1024
MAX_DEPTH = 160                     # 递归序列化的护栏：坏 HTML 能嵌到几千层

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "param", "source", "track", "wbr"}

# 整棵子树都不要的标签：要么没有正文，要么天生是页面的外壳
NOISE_TAG = {"script", "style", "noscript", "template", "svg", "iframe", "object",
             "embed", "video", "audio", "canvas", "form", "button", "select", "option",
             "input", "textarea", "nav", "aside", "footer", "menu", "dialog"}

# class / id 里的噪音词。作用域限定在「词边界」上，`navbar` 命中、`canavs` 不该命中
NOISE_ATTR = re.compile(
    r"(?:^|[\s_-])(?:nav|navbar|menu|sidebar|share|social|comment|comments|related|"
    r"recommend|footer|banner|advert|ads?|promo|sponsor|subscribe|newsletter|cookie|"
    r"consent|popup|modal|breadcrumb|pagination|pager|toolbar|byline|paywall)(?:$|[\s_-])",
    re.I)

# 「正文块」的候选：readability 用的就是这三个 + 单元格
PARAGRAPH_TAG = {"p", "pre", "td", "blockquote"}
CONTAINER_TAG = {"div", "article", "section", "main", "td", "body", "blockquote"}

# 序列化时保留的标签（其余一律拆掉外壳留内容）
# `span` 不保留语义，只保留「这里有一个标签边界」。站点大量用 span 排版（
# `.sh-list-name` / `.sh-list-line` 各占一行），把外壳拆掉之后两段字就粘成一个词：
# `AFFiNE` + `Privacy-first knowledge base`。留一个裸 span，下游才知道该补空格；
# 它自己不会出现在最终 HTML 里（`blocks.render` 只认 p/h/li/quote/pre）。
BOUNDARY_TAG = {"span"}

KEEP_TAG = {"a", "b", "strong", "i", "em", "code", "br", "img", "sup", "sub", "mark",
            "s", "del", "ins", "u", "small", "kbd", "samp", "var", "cite", "q", "time",
            "p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
            "blockquote", "pre", "figure", "figcaption", "table", "thead", "tbody",
            "tfoot", "tr", "td", "th", "dl", "dd", "dt", "hr", "section", "article"}

PUNCT = re.compile(r"[，。、；：！？,.!?;:]")
# 站点自己把「这只是个图标」写在了 class 里
ICON_ATTR = re.compile(r"(?:^|[\s_-])(?:icon|logo|avatar|badge|emoji|sprite|favicon|flag)"
                       r"(?:$|[\s_-])", re.I)
_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_OG_TITLE = re.compile(r"""<meta[^>]+(?:property|name)=["']og:title["'][^>]*>""", re.I)
_CONTENT_ATTR = re.compile(r"""content=["']([^"']*)["']""", re.I)
_META_CHARSET = re.compile(rb"""<meta[^>]+charset=["']?\s*([\w-]+)""", re.I)


class FulltextError(RuntimeError):
    """抓不到（网络、状态码、不是网页）。调用方按「这次没结果」处理，不当成失败。"""


# ---------------------------------------------------------------- 取页面
def fetch(url: str, timeout: int = 20, user_agent: str = "",
          max_bytes: int = MAX_BYTES) -> tuple[str, str]:
    """返回 (跳转后的地址, HTML)。跳转后的地址要留着：它决定相对链接怎么补全。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": user_agent.strip() or default_ua(),
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(max_bytes + 1)
            kind = (r.headers.get_content_type() or "").lower()
            charset = r.headers.get_content_charset() or ""
            encoding = (r.headers.get("Content-Encoding") or "").lower()
            final = r.geturl() or url
    except urllib.error.HTTPError as e:
        raise FulltextError(f"HTTP {e.code}") from e
    except (urllib.error.URLError, OSError) as e:      # 超时/连不上/DNS 都是 OSError 这一支
        raise FulltextError(f"{type(e).__name__}: {getattr(e, 'reason', e)}") from e

    # 我们没要 gzip，但代理/站点可能硬塞；不拆就是一堆二进制进正则
    if encoding == "gzip":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    if kind and kind not in ("text/html", "application/xhtml+xml", "text/plain"):
        raise FulltextError(f"不是网页（{kind}）")
    text = _decode(raw[:max_bytes], charset)
    if not text.strip():
        raise FulltextError("空响应")
    return final, text


def _decode(raw: bytes, charset: str = "") -> str:
    """头里的 charset ≥ 页内 meta ≥ utf-8；按「乱码最少」的那个赢。

    声明成 utf-8 其实是 GB18030 的中文站不少，信声明就会得到一整页替换字符。
    """
    names = [charset.strip()] if charset else []
    m = _META_CHARSET.search(raw[:8192])
    if m:
        names.append(m.group(1).decode("ascii", "ignore"))
    names += ["utf-8", "gb18030"]
    best, worst = "", None
    for name in names:
        try:
            text = raw.decode(name, "replace")
        except LookupError:
            continue
        bad = text.count("\ufffd")
        if worst is None or bad < worst:
            best, worst = text, bad
        if bad == 0:
            break
    return best or raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- 树
@dataclass
class _El:
    tag: str
    attrs: dict
    parent: _El | None = None
    kids: list = field(default_factory=list)
    tlen: int = 0                   # 子树里的正文字符数
    llen: int = 0                   # 其中有多少进了链接（算链接密度）
    punct: int = 0
    score: float = 0.0


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _El("#root", {})
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        # 没闭合的 <p>/<li>/<td>：浏览器会替你收，这里也收一次，否则整页嵌进第一个 <p> 里
        if tag in PARAGRAPH_TAG | {"li", "tr", "dd", "dt"} and self.cur.tag == tag:
            self.cur = self.cur.parent or self.root
        el = _El(tag, dict(attrs), self.cur)
        self.cur.kids.append(el)
        if tag not in VOID:
            self.cur = el

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(_El(tag, dict(attrs), self.cur))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        node = self.cur
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.cur = node.parent

    def handle_data(self, data):
        if data.strip():
            self.cur.kids.append(data)


def _measure(root: _El) -> list[_El]:
    """算每个子树的文字量/链接量/标点数，返回先序列表（先序倒过来就是后序）。"""
    order, stack = [], [root]
    while stack:
        n = stack.pop()
        order.append(n)
        stack.extend(k for k in n.kids if isinstance(k, _El))
    for n in reversed(order):                     # 先序的逆序 = 子先于父
        own = 0
        for k in n.kids:
            if isinstance(k, str):
                own += len(k)
        kids = [k for k in n.kids if isinstance(k, _El)]
        n.tlen = own + sum(k.tlen for k in kids)
        n.llen = n.tlen if n.tag == "a" else sum(k.llen for k in kids)
        n.punct = sum(len(PUNCT.findall(k)) for k in n.kids if isinstance(k, str)) \
            + sum(k.punct for k in kids)
    return order


def _pick_body(order: list[_El]) -> _El | None:
    """给段落打分、累加到父/祖父，最后挑分最高的容器。"""
    for n in order:
        if n.tag not in PARAGRAPH_TAG or n.tlen < 25:
            continue
        if n.llen / n.tlen > 0.5:                 # 一半以上是链接 → 导航/目录
            continue
        pts = 1 + min(n.tlen // 100, 3) + min(n.punct // 5, 3)
        parent = n.parent
        if parent is not None and parent.tag in CONTAINER_TAG:
            parent.score += pts
            grand = parent.parent
            if grand is not None and grand.tag in CONTAINER_TAG:
                grand.score += pts / 2
    best = None
    for n in order:
        if n.tag in CONTAINER_TAG and n.score > 0 and (best is None or n.score > best.score):
            best = n
    # 分低说明这一页没有「正文区」：首页、索引页、纯卡片列表都是这样（正文被拆成一堆卡片，
    # 谁都凑不够分）。这时候挑出来的一定是某个页脚块——宁可退回整页 body，
    # 让下面的噪音规则去砍，也不要只交出一段页脚。
    if best is None or best.score < 10:
        for n in order:
            if n.tag == "body":
                return n
        return None
    return best


def _is_noise(n: _El) -> bool:
    if n.tag in NOISE_TAG:
        return True
    if NOISE_ATTR.search(f"{n.attrs.get('class') or ''} {n.attrs.get('id') or ''}"):
        return True
    # 短、而且大半是链接：菜单、分享条、"相关阅读"。
    # 带图的除外：链接列表里带图的多半是内容卡片（周报、产品列表），图丢了读者就看不到
    if n.tag in CONTAINER_TAG | {"li", "ul", "ol", "p", "span"}:
        if 0 < n.tlen < 300 and n.llen / n.tlen > 0.5 and not _has_image(n):
            return True
    return False


def _is_icon(n: _El) -> bool:
    """这张图是「行内小图标」还是「插图」。

    两条信号，都不算猜：
    1. class/id 里写着 icon / logo / avatar / badge…（站点自己承认了）
    2. 它在一个**还带着文字**的链接里——那就是「logo + 名字」的卡片（赞助商条、书签卡、
       应用列表），图标跟文字排在同一行。

    反面例子必须留给内容：`<a href="full.jpg"><img></a>`（点开看大图）里面只有图没有字，
    独立成段或在 figure 里的插图也一样——它们没有任何上述信号。

    **注意：这个判断现在只决定「多大」，不决定「要不要」。** 图标是内容的一部分，
    该留；坏就坏在源站用 CSS（`.sh-list-logo{height:2em}`）把它缩小，而我们拿不到那条 CSS
    ——不补尺寸，读者那边就按原图尺寸铺满一屏（一屏一个 logo）。
    """
    if ICON_ATTR.search(f"{n.attrs.get('class') or ''} {n.attrs.get('id') or ''}"):
        return True
    p = n.parent
    while p is not None:
        if p.tag == "a":
            return p.tlen > 0
        p = p.parent
    return False


def _strip(n: _El, light: bool = False) -> _El:
    """复制一份干净子树（不动原树，因为下面可能用更轻的手再筛一遍）。

    `light=True` 只砍标签级噪音（script/nav/aside…），不碰「像不像链接列表」那条规则：
    后者是宁可错杀的分析，用在本来就没有正文结构的页面上会把整页砍空。
    """
    out = _El(n.tag, n.attrs)
    out.tlen = n.tlen          # 量出来的数原样带过来：`_is_icon` 要问「这个链接里有字吗」
    for k in n.kids:
        if isinstance(k, str):
            out.kids.append(k)
            continue
        if not light and _is_noise(k):
            continue
        sub = _strip(k, light)
        # 图的判断看**筛完的副本**：只有图标的外壳筛完就空了，不该接着留
        if sub.tag in ("img", "br", "hr") or k.tlen or _has_image(sub):
            sub.parent = out      # 副本也要认亲：`_is_icon` 靠「在不在带文字的链接里」判断
            out.kids.append(sub)
    return out


def _plain_len(n: _El) -> int:
    total, stack = 0, [n]
    while stack:
        for k in stack.pop().kids:
            if isinstance(k, str):
                total += len(k)
            else:
                stack.append(k)
    return total


def _has_image(n: _El) -> bool:
    stack = [n]
    while stack:
        cur = stack.pop()
        for k in cur.kids:
            if isinstance(k, _El):
                if k.tag == "img":
                    return True
                stack.append(k)
    return False


ICON_WIDTH = 24         # 行内图标按这个宽度还原（源站一般 1.5–2em，读者看着就是个小 favicon）
_DIM = re.compile(r"\s*(\d{1,5})\s*(?:px)?\s*$", re.I)


def _size_attr(n: _El) -> str:
    """给 `<img>` 补上尺寸，让阅读器别自己决定它多大。

    两种来源，优先信站点自己写的：
    1. `<img width height>` 属性——那是作者明确的意图，照抄（连几千张图的长文也一样，
       有了宽高，阅读器还能先把位置留出来，不会读到一半往下跳）
    2. 没有属性但看着是行内小图标 → 给一个**宽度**（只给宽，高度按原图比例算，
       横的长条 logo 不会被压扁）。为什么不只给 height：阅读器普遍写着
       `img{max-width:100%;height:auto}`，CSS 的 `height:auto` 会盖掉 height 属性，
       而 `width` 属性 + `height:auto` 加起来正好是「按这个宽度等比缩小」

    不给尺寸时，`max-width:100%` 的阅读器会按**原图**渲染：源站上 20px 的 logo
    变成 512px，一屏一个。这就是「logo 在 RSS 里变得很大」的全部原因。
    """
    w, h = _DIM.match(str(n.attrs.get("width") or "")), _DIM.match(str(n.attrs.get("height") or ""))
    if w and h:
        return f' width="{w.group(1)}" height="{h.group(1)}"'
    if h:
        return f' height="{h.group(1)}"'
    if w:
        return f' width="{w.group(1)}"'
    if _is_icon(n):
        return f' width="{ICON_WIDTH}"'
    return ""


def _serialize(n: _El, base: str, depth: int = 0, hints: dict | None = None) -> str:
    if isinstance(n, str):
        return escape(n, quote=False)
    if depth > MAX_DEPTH or n.tag in NOISE_TAG:
        return ""
    inner = "".join(_serialize(k, base, depth + 1, hints) for k in n.kids)
    if n.tag == "a":
        href = urljoin(base, (n.attrs.get("href") or "").strip())
        if not href.startswith(("http://", "https://")) or not inner.strip():
            return inner
        return f'<a href="{escape(href)}">{inner}</a>'
    if n.tag == "img":
        src = urljoin(base, (n.attrs.get("src") or n.attrs.get("data-src")
                             or n.attrs.get("data-original") or "").strip())
        if not src.startswith(("http://", "https://")):
            return ""
        alt = escape(n.attrs.get("alt") or "")
        # 引擎给过来的 img 通常已经没有 class / 宽高（trafilatura 全剥掉了），
        # 所以尺寸优先取「源页面上的线索」，见 `_image_hints`
        size = (hints or {}).get(src) or _size_attr(n)
        return f'<img src="{escape(src)}" alt="{alt}"{size}>'
    if n.tag == "br":
        return "<br>"
    if n.tag in KEEP_TAG and inner.strip():
        return f"<{n.tag}>{inner}</{n.tag}>"
    if n.tag in BOUNDARY_TAG and inner.strip():
        return f"<span>{inner}</span>"
    return inner


# ---------------------------------------------------------------- 引擎
def _trafilatura():
    """装了就用；没装返回 None（`extract` 会回落到 lite，节点日志里会说明）。"""
    global _TF
    if _TF is False:
        try:
            import trafilatura as tf
        except ImportError:
            _TF = None
        else:
            _TF = tf
    return _TF


def _magic():
    """magic-html：中文新闻/论坛版式调得比较狠（见 README 的引擎表）。没装返回 None。"""
    global _MH
    if _MH is False:
        try:
            import magic_html as mh
        except Exception:              # noqa: BLE001 它 import 时会打一堆 SyntaxWarning
            _MH = None
        else:
            _MH = mh
    return _MH


def _version(pkg: str) -> str:
    """装的是哪个版本，写进 payload 的 engine 字段（排查时第一个要看的东西）。"""
    try:
        from importlib.metadata import version
        return version(pkg)
    except Exception:                  # noqa: BLE001
        return "?"


def _image_hints(html: str, base_url: str) -> dict[str, str]:
    """源页面上「这张图该多大」→ {绝对地址: ' width="24"' ...}

    为什么非要在**源页面**上算一遍：两个引擎的输出都会把 `class` 丢掉（trafilatura 连
    `width`/`height` 一起剥），而「这是个小图标」这件事只写在源页面的 class 里
    （`.sh-list-logo{height:2em}`）。丢了它，读者那边就按原图渲染——512×512 的 logo
    一屏一个。
    """
    parser = _Tree()
    parser.feed(html or "")
    parser.close()
    hints: dict[str, str] = {}
    for n in _measure(parser.root):
        if n.tag != "img":
            continue
        raw = (n.attrs.get("src") or n.attrs.get("data-src")
               or n.attrs.get("data-original") or "").strip()
        src = urljoin(base_url, raw)
        if not src.startswith(("http://", "https://")):
            continue
        size = _size_attr(n)
        if size:
            hints.setdefault(src, size)
    return hints


def _lite_tree(html: str) -> _El:
    """自带引擎：打分挑正文区（readability 那套），返回干净的子树。"""
    parser = _Tree()
    parser.feed(html or "")
    parser.close()
    order = _measure(parser.root)

    body_el = _pick_body(order) or parser.root
    clean = _strip(body_el)
    if body_el.tlen and _plain_len(clean) * 10 < body_el.tlen:
        # 严格那一遍把整页砍光了（首页、索引页、纯链接列表都是这命）：换成最轻的手再筛一次。
        # 宁可留点导航，也不要交出一张白纸——下一层的 min_chars / 长度比较会自己决定用不用。
        clean = _strip(parser.root, light=True)
    return clean


def _trafilatura_tree(html: str, base_url: str, images: bool) -> _El | None:
    """第三方引擎：正文区的判断交给它，我们只接手它的 HTML。

    抽不出来（返回空/None）就返回 None，让调用方回落 lite——那些页面至少还有原文可退。
    """
    tf = _trafilatura()
    if tf is None:
        return None
    raw = tf.extract(html, url=base_url or None, include_images=images,
                     include_links=True, include_formatting=True, include_tables=True,
                     output_format="html")
    if not raw or not raw.strip():
        return None
    parser = _Tree()
    parser.feed(raw)
    parser.close()
    _measure(parser.root)
    # 它已经清过一遍了，我们只砍标签级的（nav/aside/footer/script）；再上「链接密度」
    # 那套规则就是二次猜疑：它挑得比我们准的时候，我们只会越砍越少
    return _strip(parser.root, light=True)


def _icon_only(block) -> bool:
    """这一段是不是「只有图标」（我们补过 width=24 的那种小图）。"""
    nums = []
    for m in blocks.SENT.finditer(block.text):
        num = m.group(2) or m.group(3)      # 1 是闭合标记 `/`，2 是链接编号，3 是图片编号
        if num:
            nums.append(int(num))
    if not nums or blocks.SENT.sub("", block.text).strip():
        return False
    for n in nums:
        ref = block.refs.get(n) or ("", {})
        # 必须都是图片，而且是我们补过 width=24 的那种小图标。插图不算：一张大图该独占一行
        if ref[0] != "img" or str((ref[1] or {}).get("width")) != str(ICON_WIDTH):
            return False
    return True


def _merge_icon_blocks(pairs: list[tuple], prefer: str = "next") -> list[tuple]:
    """「只有图标」的一段并进相邻的正文段。

    两个引擎都会把 `<img>` 从文字里拆出来单独成段，而源页面上它是「logo + 名字」同一行。
    不并回去，一圈应用列表就变成「一个小图标 / 一行字 / 一个小图标 / 一行字」。

    `prefer` 是「图该贴哪边」，两个引擎的顺序正好相反，得照着它们的实际输出来：
      - `next`：lite 保留源顺序（图在文字前面）
      - `prev`：trafilatura 把行内图挪到**它那张卡片之后**（`…</p><img><p>`），
        所以图属于上一段。贴错边比不贴更糟：logo 会挂到下一个应用名下。

    先只改文字、最后统一重渲染：哨兵拼进去之后，之前渲染好的那段就过期了。
    """
    def forward(i: int) -> bool:
        if i + 1 >= len(pairs):
            return False
        pairs[i + 1][0].text = f"{pairs[i + 1][0].text} {pairs[i][0].text}"
        return True

    keep: list = []
    for i, (block, _piece) in enumerate(pairs):
        if _icon_only(block):
            if prefer == "prev":
                if keep:
                    keep[-1].text = f"{keep[-1].text} {block.text}"
                    keep[-1].refs.update(block.refs)   # 上一段的 refs 里还没有这几张图
                    continue
                if forward(i):
                    continue
            else:
                if forward(i):
                    continue
                if keep:
                    keep[-1].text = f"{keep[-1].text} {block.text}"
                    keep[-1].refs.update(block.refs)
                    continue
        keep.append(block)
    return [(b, blocks.render(b, b.text)[0]) for b in keep]


def _magic_tree(html: str, base_url: str) -> _El | None:
    """magic-html：返回它挑的正文区 HTML，我们照旧接手后面的清洗与序列化。

    它有一堆自己认为的噪音（链接密集块、短列表都砍得比 trafilatura 狠），所以拿到的
    HTML 通常更小；换来的是速度（这类页面 0.03–0.5 秒）和中文版式上的准确度。
    """
    global _MH_EX
    mh = _magic()
    if mh is None:
        return None
    try:
        if _MH_EX is None:
            _MH_EX = mh.GeneralExtractor()
        data = _MH_EX.extract(html, base_url=base_url or None)
    except Exception:                  # noqa: BLE001 它的版式识别会抛 ValueError
        return None
    raw = (data or {}).get("html") or ""
    if not raw.strip():
        return None
    parser = _Tree()
    parser.feed(raw)
    parser.close()
    _measure(parser.root)
    return _strip(parser.root, light=True)


def _by_engine(engine: str, html: str, base_url: str, images: bool) -> tuple[_El | None, str]:
    """(正文子树, 实际用的引擎名)。子树为 None 表示「这个引擎没给出东西」。"""
    if engine == "trafilatura":
        if _trafilatura() is None:
            return None, "lite（没装 trafilatura）"
        return _trafilatura_tree(html, base_url, images), f"trafilatura/{_version('trafilatura')}"
    if engine == "magic-html":
        if _magic() is None:
            return None, "lite（没装 magic-html）"
        return _magic_tree(html, base_url), f"magic-html/{_version('magic-html')}"
    return None, "lite"


# ---------------------------------------------------------------- 入口
def extract(html: str, base_url: str = "", *, images: bool = True,
            max_chars: int = 0, engine: str = "lite") -> dict:
    """网页 → {title, body_html, chars, images, truncated, engine}。

    `max_chars > 0` 时在**块边界**截断：截在句子中间会让下游翻译/摘要读到一个断句，
    而它不会知道自己被截了。
    """
    title = _page_title(html)
    hints = _image_hints(html, base_url)

    if engine not in ENGINE_NAMES:
        engine = "lite"                    # 认不出的名字：退回自带，别猜
    tree, used = _by_engine(engine, html, base_url, images)
    if tree is None or _plain_len(tree) == 0:
        uninstalled = used.startswith("lite（没装")
        tree = _lite_tree(html)
        if uninstalled:
            used = f"lite（没装 {engine}）"
        elif engine != "lite":
            used = f"lite（{engine} 没抽出正文）"

    raw_html = _serialize(tree, base_url or "", hints=hints)

    pairs = [(b, blocks.render(b, b.text)[0]) for b in blocks.segment(raw_html, title)]
    pairs = _merge_icon_blocks(pairs, "prev" if used.startswith("trafilatura") else "next")

    parts: list[tuple] = []                 # (block, html)：拼的时候要靠 block 补列表外壳
    chars, kept = 0, 0
    for b, piece in pairs:
        if not images and "<img" in piece:
            piece = re.sub(r"<img [^>]*>", "", piece)
        if max_chars and chars and chars + len(b.text) > max_chars:
            return _result(title, parts, chars, kept, True, used)
        parts.append((b, piece))
        chars += len(b.text)
        kept += piece.count("<img")
    return _result(title, parts, chars, kept, False, used)


def _result(title: str, parts: list[tuple], chars: int, imgs: int, cut: bool,
            engine: str) -> dict:
    return {"title": title, "body_html": blocks.join_rendered(parts), "chars": chars,
            "images": imgs, "truncated": cut, "engine": engine, "pipeline": PIPELINE}



def _page_title(html: str) -> str:
    m = _OG_TITLE.search(html or "")
    if m:
        c = _CONTENT_ATTR.search(m.group(0))
        if c and c.group(1).strip():
            return unescape(c.group(1)).strip()
    m = _TITLE.search(html or "")
    return unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
