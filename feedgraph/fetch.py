"""source.rss 的取数层：条件请求 + 从 feed 自身取元数据（标题、语种、站点）。

源 id 建的时候生成一次（`ids.new_source_id()`，随机、无前缀）、写在图里，
**不是每次从 URL 现算**：同一个 feed 常常有两个地址（自定义域名 / 平台子域），
现算等于换一个源。
"""
from __future__ import annotations

import datetime as dt
import email.utils
import json
import pathlib
import re
import urllib.request
import xml.etree.ElementTree as ET

from . import site
from .contract import Entry, canonical_url, entry_id, word_count


def ua() -> str:
    """把站点地址带在 UA 里（有什么问题对方能找过来）；没配就只说这是个抓取器。

    公开的：`fulltext` 抓文章页也用它，同一趟网络请求在对方日志里应该是同一个身份。
    """
    base = site.base_url()
    return f"feedgraph/0.1 (+{base}; translator pipeline)" if base else "feedgraph/0.1 (+translator pipeline)"


NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "media": "http://search.yahoo.com/mrss/",
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
}
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
YT = {"yt": "http://www.youtube.com/xml/schemas/2015"}
MAX_BYTES = 8 * 1024 * 1024
MAX_ITEMS = 2000

FEED_SUFFIX = re.compile(r"\s*[\u2010-\u2015»|·-]\s*(?:rss|atom|xml)?\s*(?:feed|site)\s*$", re.I)


# ---------------------------------------------------------------- 元数据工具
def clean_title(title: str) -> str:
    """WordPress 的 «站点名 » Feed» 这类尾巴要去掉，否则读者看到的是噪音。"""
    t = FEED_SUFFIX.sub("", (title or "").strip()).strip()
    return t or (title or "").strip()


def normalize_lang(raw: str) -> str:
    v = (raw or "").strip().lower().replace("_", "-")
    if not v:
        return ""
    head = v.split("-")[0]
    return {"cn": "zh", "chs": "zh", "cht": "zh", "zh": "zh"}.get(head, head)


def detect_lang(sample: str) -> str:
    """feed 没声明语种时，按标题/摘要里汉字占比判一次。够用，且可解释。"""
    text = sample or ""
    if not text.strip():
        return ""
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    latin = len(re.findall(r"[A-Za-z]", text))
    if cjk >= 6 and cjk * 2 >= latin:
        return "zh"
    if latin >= 6:
        return "en"
    return ""


def _parse_date(s: str) -> dt.datetime:
    s = (s or "").strip()
    if not s:
        return dt.datetime.now(dt.UTC)
    try:
        return email.utils.parsedate_to_datetime(s).astimezone(dt.UTC)
    except Exception:
        pass
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.UTC)
    except Exception:
        return dt.datetime.now(dt.UTC)


def _state_path(state_dir: pathlib.Path, source: str) -> pathlib.Path:
    return state_dir / f"{source}.json"


def read_state(state_dir: pathlib.Path, source_id: str) -> dict:
    p = _state_path(state_dir, source_id)
    return json.loads(p.read_text()) if p.exists() else {}


def write_state(state_dir: pathlib.Path, source_id: str, state: dict) -> None:
    """状态落盘。`fetch` 和 `source.rss` 共用：失败/暂停也要记住，否则「这个源怎么了」
    只能去翻当次运行的日志，而日志第二天就滚没了。
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    _state_path(state_dir, source_id).write_text(
        json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _stamp(now: dt.datetime) -> str:
    return now.astimezone(dt.UTC).isoformat()


def _health(state: dict, status: str, now: dt.datetime, *, error: str = "",
            items: int | None = None) -> dict:
    """更新一次抓取结果的状态字段（成功会清掉失败计数和暂停）。"""
    ok = status in ("fetched", "not_modified")
    state.update({
        "last_status": status,
        "last_fetch": _stamp(now),
        "last_error": "" if ok else error,
        "fail_streak": 0 if ok else int(state.get("fail_streak") or 0) + 1,
    })
    if ok:
        state["paused_until"] = ""
    if items is not None:
        state["last_items"] = int(items)
    return state


# ---------------------------------------------------------------- 拉取
def fetch(source: dict, state_dir: pathlib.Path, now: dt.datetime,
          timeout: int = 30) -> tuple[list[Entry], str, dict]:
    """返回 (entries, status, meta)。

    meta = {title, lang, site, url}，来自 feed 本身；status: fetched | not_modified | error:<msg>
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    sp = _state_path(state_dir, source["id"])
    state = json.loads(sp.read_text()) if sp.exists() else {}
    meta = {"title": state.get("title", ""), "lang": state.get("lang", ""),
            "site": state.get("site", ""), "icon": state.get("icon", ""),
            "url": source["url"]}

    headers = {"User-Agent": ua(), "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5"}
    if state.get("etag"):
        headers["If-None-Match"] = state["etag"]
    if state.get("last_modified"):
        headers["If-Modified-Since"] = state["last_modified"]

    def failed(status: str) -> tuple[list[Entry], str, dict]:
        write_state(state_dir, source["id"],
                    _health(dict(state), status, now, error=status))
        return [], status, meta

    req = urllib.request.Request(source["url"], headers=headers)
    new_state: dict = {}          # 304 时下面那段不会执行，别在这里未绑定
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(MAX_BYTES + 1)
            new_state = {k: v for k, v in
                         (("etag", r.headers.get("ETag")),
                          ("last_modified", r.headers.get("Last-Modified"))) if v}
    except urllib.error.HTTPError as e:
        if e.code == 304:
            state.update(new_state)
            write_state(state_dir, source["id"],
                        _health(state, "not_modified", now))
            return [], "not_modified", meta
        return failed(f"error:HTTP {e.code}")
    except Exception as e:  # 网络/超时
        return failed(f"error:{type(e).__name__}")

    if len(raw) > MAX_BYTES:
        return failed("error:too_large")

    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        return failed(f"error:bad_xml:{e}")

    feed_meta = _feed_meta(root)
    entries = _parse_rss(root, source, now) or _parse_atom(root, source, now)

    # 语种：源自己声明的 > 抽样判断 > 调用方指定 > en
    lang = (normalize_lang(feed_meta.get("lang", ""))
            or detect_lang(" ".join(e.title for e in entries[:10]))
            or normalize_lang(source.get("lang", "")) or "en")
    label = clean_title(feed_meta.get("title", "")) or source.get("label", "")

    icon = feed_meta.get("icon", "") or state.get("icon", "")
    for e in entries:
        e.lang = lang
        e.source_label = label
        e.source_icon = icon

    meta = {"title": label, "lang": lang, "site": feed_meta.get("site", ""),
            "icon": icon, "url": source["url"]}
    new_state.update({"url": source["url"], "title": label, "lang": lang,
                      "site": meta["site"], "icon": icon})
    _health(new_state, "fetched", now, items=min(len(entries), MAX_ITEMS))
    write_state(state_dir, source["id"], new_state)
    return entries[:MAX_ITEMS], "fetched", meta


def _feed_meta(root) -> dict:
    """feed 自己的元数据：标题、语种、站点、**图标**。

    图标是"下游可以沿用"的东西：Substack 这类 feed 会带 `<image><url>`（RSS 2.0 规范）、
    Atom 则用 `<icon>` / `<logo>`、播客用 `<itunes:image href>`。取到一个就够——
    出口 feed 会把它写进自己的 `<icon>`，读者的订阅列表里就还是那个号的头像。
    """
    ch = root.find("channel")
    if ch is not None:                       # RSS 2.0
        icon = ""
        img = ch.find("image")
        if img is not None:
            icon = (img.findtext("url") or "").strip()
        if not icon:
            it = ch.find("itunes:image", NS)
            icon = (it.get("href") or "").strip() if it is not None else ""
        return {"title": (ch.findtext("title") or "").strip(),
                "lang": (ch.findtext("language") or "").strip(),
                "site": (ch.findtext("link") or "").strip(), "icon": icon}
    if root.tag.endswith("feed"):            # Atom
        site = ""
        for link in root.findall("atom:link", NS):
            if link.get("rel") in (None, "alternate") and link.get("href"):
                site = link.get("href")
                break
        icon = ((root.findtext("atom:icon", namespaces=NS) or "")
                or (root.findtext("atom:logo", namespaces=NS) or "")).strip()
        return {"title": (root.findtext("atom:title", namespaces=NS) or "").strip(),
                "lang": (root.get(XML_LANG) or "").strip(), "site": site, "icon": icon}
    return {}


def _text(el) -> str:
    return (el.text or "").strip() if el is not None else ""


def _parse_rss(root, source, now) -> list[Entry]:
    ch = root.find("channel")
    if ch is None:
        return []
    out = []
    for it in ch.findall("item"):
        link = _text(it.find("link"))
        guid = _text(it.find("guid")) or link
        body = _text(it.find("content:encoded", NS)) or _text(it.find("description"))
        title = _text(it.find("title"))
        if not link:
            continue                      # 没有链接 = 不可点开，端口处直接拒
        # 播客 / 视频的 RSS 同样把描述放在 media:group 里（注意：Element 的布尔值是
        # 「有没有子节点」，所以这里必须用 is not None，不能用 or）
        media = it.find("media:group", NS)
        if media is None:
            media = it
        body = body or _text(media.find("media:description", NS))
        kind = _media_kind(it)
        out.append(Entry(
            id=entry_id(source["id"], guid),
            source=source["id"],
            url=canonical_url(link),
            title=title,
            body=body,
            lang="",
            published=_parse_date(_text(it.find("pubDate"))),
            fetched=now,
            author=_text(it.find("dc:creator", NS)) or _text(it.find("author")),
            guid=guid,
            kind=kind,
        ))
    return out


def _media_kind(item) -> str:
    """从 media:content / enclosure 的 medium 推出形态。音频播客和视频走同一条转录链。"""
    mc = item.find("media:content", NS)
    medium = (mc.get("medium") or "") if mc is not None else ""
    if not medium:
        enc = item.find("enclosure")
        mime = (enc.get("type") or "") if enc is not None else ""
        medium = "video" if mime.startswith("video/") else (
            "audio" if mime.startswith("audio/") else "")
    return {"video": "video", "audio": "podcast"}.get(medium, "")


def _cat(entry) -> str:
    """Atom 的形态标记：`<category term="excerpt"/>` 用来带出条目的 `kind`。"""
    for c in entry.findall("atom:category", NS):
        term = (c.get("term") or "").strip().lower()
        if term:
            return term
    return ""


def _parse_atom(root, source, now) -> list[Entry]:
    out = []
    for e in root.findall("atom:entry", NS):
        link = ""
        for cand in e.findall("atom:link", NS):
            if cand.get("rel", "alternate") == "alternate" and cand.get("href"):
                link = cand.get("href")
                break
        if not link:
            continue
        body = _text(e.find("atom:content", NS)) or _text(e.find("atom:summary", NS))
        # YouTube / 播客的 Atom 条目把正文放在 media:group 里，不带 atom:content。
        # 不读这一层，视频条目进来的是**空正文**，然后被 filter.topn 当 0 词默默砍掉。
        media = e.find("media:group", NS)
        kind = ""
        if media is not None:
            body = body or _text(media.find("media:description", NS))
            if media.find("media:content", NS) is not None or _text(
                    media.find("media:title", NS)):
                kind = "video"
        elif e.find("yt:videoId", YT) is not None:
            kind = "video"
        gid = _text(e.find("atom:id", NS)) or link
        out.append(Entry(
            id=entry_id(source["id"], gid),
            source=source["id"],
            url=canonical_url(link),
            title=_text(e.find("atom:title", NS)),
            body=body,
            lang="",
            published=_parse_date(_text(e.find("atom:published", NS)) or _text(e.find("atom:updated", NS))),
            fetched=now,
            author=_text(e.find("atom:author/atom:name", NS)),
            guid=gid,
            # 形态：条目自己带的 category > media/YouTube 推断
            kind=(_cat(e) or kind or "article"),
        ))
    return out


def words(entry: Entry) -> int:
    return word_count(entry.body or "")
