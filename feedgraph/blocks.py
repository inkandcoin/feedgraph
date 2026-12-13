"""HTML → 文本块 → 译文 HTML。

不把整段 HTML 丢给模型：只翻文本块，内联的 <a>/<img> 换成哨兵再还原。
这样结构、链接、图片位置都不会被模型改写，失败时也还有原文可退。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html import escape, unescape
from html.parser import HTMLParser

from .contract import cjk_count, word_count

BLOCK_TAGS = {"p", "div", "pre", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote",
              "section", "article", "ul", "ol", "figure", "figcaption", "header",
              "footer", "aside", "table", "tr", "td", "th", "dd", "dt"}
SKIP_TAGS = {"script", "style", "noscript", "svg", "form", "iframe"}
KIND_OF = {"h1": "h2", "h2": "h2", "h3": "h3", "h4": "h4", "h5": "h4", "h6": "h4",
           "li": "li", "blockquote": "quote", "pre": "pre", "td": "p", "th": "p"}

SENT = re.compile(r"⟦(/?)(\d+)⟧|⟦img(\d+)⟧")
# 标签收尾之后紧跟正文时要补的那个空格（见 `_flush`/`handle_data`）
WORDY = re.compile(r"[0-9A-Za-z\u4e00-\u9fff]")
# 这些是「排版用」的标签：站点靠 CSS 让它们各占一行（`.sh-list-name` / `.sh-list-line`），
# 我们拿不到 CSS，能做的只有别让两段字粘成一个词
INLINE_TAGS = {"span", "small", "b", "strong", "i", "em", "code", "mark", "abbr", "time", "q"}

# 这些标签只是「分段」：`<li><p>…</p></li>`、`<td><p>…</p></td>` 里套一层不该改变块的类型，
# 否则文档站/邮件模板里那 200 个列表项全变成普通段落，圆点和缩进就没了
GENERIC_TAG = {"p", "div", "section", "article", "figure", "figcaption", "main", "header"}


@dataclass
class Block:
    kind: str                       # h2 | h3 | h4 | li | quote | pre | p
    text: str                       # 含哨兵的纯文本
    refs: dict = field(default_factory=dict)   # n -> ("a", href) | ("img", attrs)
    ordered: bool = False            # kind == "li" 时：它在 <ol> 里（要带序号）还是 <ul> 里


class _Seg(HTMLParser):
    def __init__(self, title: str = ""):
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self.buf: list[str] = []
        self.stack: list[str] = []        # 当前套着的块标签：决定这一块是 li / pre / h2 / p
        self.skip = 0
        self.refs: dict[int, tuple] = {}
        self.open_a: list[int] = []
        self.n = 0
        self.in_pre = 0
        self.lists: list[str] = []        # 当前套着的 <ul>/<ol>：li 在哪个里面决定序号
        self.boundary = False             # 上一个动作是「某个标签收尾」
        self.title = title.strip()
        self._last_text = ""

    def _flush(self):
        raw = "".join(self.buf)
        self.buf = []
        tag = self._kind() or "p"
        kind = KIND_OF.get(tag, "p")
        # 代码块里的换行和缩进是内容本身：压成一行，这段代码就没法读了
        text = raw.strip("\n") if kind == "pre" else \
            re.sub(r"[ \t\r\n\u00a0]+", " ", raw).strip()
        if not text.strip():
            return
        text = _declutter(text)

        # 去噪音：重复的标题、纯符号块、单字导航
        norm = re.sub(r"\W+", "", text)
        if kind != "pre":
            if norm and norm.lower() == re.sub(r"\W+", "", self.title).lower():
                return
            # 只剩图片的块要留：一张图单独成段也是内容，删了读者就看不到图。
            # 列表项也留：文档站的列表常常是 `-h` 这种一个词的参数名，按字数砍会砍掉一半。
            if kind != "li" and word_count(text) < 2 and cjk_count(text) == 0 \
                    and "⟦img" not in text:
                return
            if norm == self._last_text:
                return
        self._last_text = norm
        self.blocks.append(Block(kind=kind, text=text, refs=dict(self.refs),
                                 ordered=self.lists[-1] == "ol" if self.lists else False))

    def _prev_char(self) -> str:
        """缓冲区里最后一个「真字」（跳过 `⟦img3⟧` 这类哨兵）。"""
        for chunk in reversed(self.buf):
            text = SENT.sub("", chunk) if "⟦" in chunk else chunk
            if text:
                return text[-1:]
        return ""

    def _kind(self) -> str | None:
        """这一块算什么：最里面那个「不只是分段」的块标签。"""
        for t in reversed(self.stack):
            if t not in GENERIC_TAG:
                return t
        return self.stack[-1] if self.stack else None

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in ("ul", "ol"):
            self.lists.append(tag)
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.n += 1
            self.refs[self.n] = ("a", a["href"])
            self.open_a.append(self.n)
            self.buf.append(f"⟦{self.n}⟧")
            return
        if tag == "img" and (a.get("src") or "").startswith("http"):
            self.boundary = True        # 图后面紧跟文字：不能粘在一起

            self.n += 1
            ref = {"src": a["src"], "alt": a.get("alt", "")}
            # 尺寸要跟着走：没有它，`max-width:100%` 的阅读器会按原图渲染，
            # 源站上 24px 的图标到了读者那儿就是 512px（一屏一个 logo）
            for dim in ("width", "height"):
                if a.get(dim):
                    ref[dim] = a[dim]
            self.refs[self.n] = ("img", ref)
            self.buf.append(f"⟦img{self.n}⟧")
            return
        if tag == "br":
            self.buf.append(" ")
            return
        # 注意：这里**不能**清 boundary。`</span><span>下一段` 就是最常见的写法，
        # 标签一开就清掉，等于这条规则从来不会触发。
        if tag == "pre":
            self.in_pre += 1
        if tag in BLOCK_TAGS:
            self._flush()
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in ("ul", "ol") and self.lists:
            self._flush()                    # 列表结束：最后一个 li 收尾
            self.lists.pop()
        if tag == "a" and self.open_a:
            n = self.open_a.pop()
            self.buf.append(f"⟦/{n}⟧")
            self.boundary = True
            return
        if tag in INLINE_TAGS:
            self.boundary = True
        if tag == "pre":
            self.in_pre = max(0, self.in_pre - 1)
        if tag in BLOCK_TAGS:
            self._flush()
            if tag in self.stack:
                del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag)]

    def handle_data(self, data):
        if self.skip:
            return
        if self.boundary:
            # `</span>` 之后直接接下一段字：`AFFiNE` + `Privacy-first knowledge base`
            # 会粘成一个词。两边都是字才补空格——`</a>.` 这种就别插了。
            self.boundary = False
            prev = self._prev_char()
            if WORDY.match(prev) and WORDY.match(data[:1]):
                self.buf.append(" ")
        self.buf.append(data)

    def close(self):
        super().close()
        self._flush()


def segment(html: str, title: str = "") -> list[Block]:
    p = _Seg(title)
    p.feed(html or "")
    p.close()
    return p.blocks


def sentinel_profile(text: str) -> list[str]:
    return [m.group(0) for m in SENT.finditer(text)]


def _declutter(text: str) -> str:
    """Substack 式「每两个词一个内链」在中文里会变成一字一链接，是纯噪音。

    规则：一个块里 ≥3 个只含 1–2 个词的锚点，就整体拆掉这些信封（保留文字）。
    """
    pairs = re.findall(r"⟦(\d+)⟧(.*?)⟦/\1⟧", text)
    short = [(n, inner) for n, inner in pairs if word_count(inner) <= 2]
    if len(short) >= 3:
        for n, inner in short:
            text = text.replace(f"⟦{n}⟧{inner}⟦/{n}⟧", inner)
    return text



def render(block: Block, translated: str) -> tuple[str, bool]:
    """把译文还原成 HTML。返回 (html, ok)。哨兵不一致 → 退化成纯文本。"""
    ok = sorted(sentinel_profile(block.text)) == sorted(sentinel_profile(translated))
    if not ok:
        translated = SENT.sub("", translated)

    out, pos, open_a = [], 0, []
    for m in SENT.finditer(translated):
        out.append(escape(translated[pos:m.start()]))
        pos = m.end()
        close, num, img = m.groups()
        if img:
            ref = block.refs.get(int(img))
            if ref and ok:
                a = ref[1]
                size = "".join(f' {k}="{escape(str(a[k]))}"' for k in ("width", "height") if a.get(k))
                out.append(f'<img src="{escape(a["src"])}" alt="{escape(a.get("alt", ""))}"'
                           f'{size} loading="lazy">')
        elif close:
            if open_a:
                open_a.pop()
                out.append("</a>")
        else:
            ref = block.refs.get(int(num))
            if ref and ok and ref[0] == "a":
                open_a.append(int(num))
                out.append(f'<a href="{escape(ref[1])}" rel="noreferrer">')

    out.append(escape(translated[pos:]))
    inner = "".join(out)
    # 中文里锚点两侧的空格是英文语序的产物，贴着汉字就删掉
    inner = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=<a )", "", inner)
    inner = re.sub(r"(?<=</a>)\s+(?=[\u4e00-\u9fff])", "", inner)
    inner = re.sub(r"(<a [^>]*>)\s+(?=[\u4e00-\u9fff])", r"\1", inner)
    inner = re.sub(r"(?<=[\u4e00-\u9fff])\s+(</a>)", r"\1", inner)
    # 未闭合的 <a>：在块尾补上
    inner += "</a>" * len(open_a)

    kind = block.kind
    if kind == "pre":
        return f"<pre>{escape(SENT.sub('', block.text))}</pre>", True
    if kind == "li":
        return f"<li>{inner}</li>", ok
    if kind in ("h2", "h3", "h4"):
        return f"<{kind}>{inner}</{kind}>", ok
    if kind == "quote":
        return f"<blockquote>{inner}</blockquote>", ok
    return f"<p>{inner}</p>", ok


def plain(html: str) -> str:
    return unescape(re.sub(r"<[^>]+>", " ", html or ""))


LIST_TAG = {True: "ol", False: "ul"}


def join_rendered(pairs: list[tuple[Block, str]]) -> str:
    """把逐块渲染的结果拼成 HTML，顺手把连续的 `<li>` 包进 `<ul>`/`<ol>`。

    不包是**非法结构**：浏览器里是一串没有缩进、没有号、贴在正文左边的孤儿圆点
    （一篇文章 10 个 li 就是 10 个点）。块模型是扁平的，列表的壳只能在拼的时候现补。
    """
    out: list[str] = []
    open_tag = ""                             # 当前开着的列表外壳："" / "ul" / "ol"
    for block, piece in pairs:
        want = LIST_TAG[block.ordered] if block.kind == "li" else ""
        if open_tag and want != open_tag:
            out.append(f"</{open_tag}>")
            open_tag = ""
        if want and not open_tag:
            out.append(f"<{want}>")
            open_tag = want
        out.append(piece)
    if open_tag:
        out.append(f"</{open_tag}>")
    return "\n".join(out) if out else ""


RUN_OF_LI = re.compile(r"(?:(?:<li(?:\s[^>]*)?>.*?</li>)\s*)+", re.S)


def wrap_stray_lists(html: str) -> str:
    """给没有外壳的 `<li>` 补上 `<ul>`（幂等）。

    两处需要它：① 块模型改成带外壳之前存的产物（派生表里放着的那份还是裸 `<li>`）；
    ② 推送进来的正文可能是别的工具拼的。没外壳的 `<ul>` 序号猜不出来，一律当成无序。
    只处理我们自己产出的扁平结构（不嵌套列表），别拿它修外部 HTML 的花活。
    """
    if "<li" not in (html or ""):
        return html or ""
    out: list[str] = []
    last = 0
    for m in RUN_OF_LI.finditer(html):
        if html[last:m.start()].rstrip().endswith(("<ul>", "<ol>")):
            continue                          # 已经在外壳里了
        out.append(html[last:m.start()])
        out.append("<ul>\n" + m.group(0).strip() + "\n</ul>")
        last = m.end()
    if not out:
        return html
    out.append(html[last:])
    return "".join(out)


def text_to_html(text: str) -> str:
    """纯文本 → 段落化 HTML。

    外部内容变成 HTML 只允许走这里：**必须转义**。空行分段，段内的换行变 <br>。
    推送入站和转录节点都靠它，所以别再在别处写第二份。
    """
    paras = [p.strip() for p in (text or "").replace("\r\n", "\n").split("\n\n")]
    return "".join(f"<p>{escape(p).replace(chr(10), '<br>')}</p>" for p in paras if p)
