# 获取全文：lite 引擎怎么调的

`map.fulltext` 默认引擎是自带的 `lite`（`feedgraph/fulltext.py`），规则全是我们自己的，
改一条不用等别人发版。这份是那张地图：出问题时该看哪一段，改完怎么验。

另外两个引擎（`trafilatura` / `magic-html`）是**退路**，不是竞争关系：遇到 lite 明显吃亏的
怪页面，画布上把 `engine` 切过去就行。

## 一遍数据要过四道手

```
源 HTML ──① 选正文区──> 子树 ──② 砍噪音──> 干净子树 ──③ 序列化──> 干净 HTML
                                                        └──④ 块模型(blocks.py)──> 产物 body_html
```

只有 ① 是「引擎」的活；②③④ 三个引擎共用。所以换引擎不会换掉读者看到的东西。

### ① 选正文区：`_pick_body()`

readability 那套打分：给「像段落的东西」算分，把分累加到父/祖父，挑分最高的容器。

- 算分的标签：`PARAGRAPH_TAG`（`p` / `pre` / `td` / `blockquote`）
- 能当容器：`CONTAINER_TAG`（`div` / `article` / `section` / `main` / `td` / `body` / `blockquote`）
- 分低（`score < 10`）说明这页没有正文区（首页、索引页、纯卡片列表）→ 退回整页 `body`

**已知薄弱点**：文档站（`docs.python.org` 这种）左右目录和正文一样"像段落"，会一起被选中。
真要治，得在打分里加一条「同一容器里重复结构（几百个 `<dt>`）扣分」，或者干脆切 `trafilatura`。

### ② 砍噪音：`_is_noise()` + `_strip()`

三层，从粗到细：

1. `NOISE_TAG`：整棵子树不要（`script/style/nav/aside/footer/form/...`）
2. `NOISE_ATTR`：class/id 里写着 `nav` / `sidebar` / `share` / `comment` / `related` / `cookie` …
3. 链接密度：短块（<300 字）里一半以上是链接 → 当菜单/目录砍掉（带图的不砍，那是内容卡片）

`_strip(n, light=True)` 只做第 1 层：给第三方引擎的输出用——它们已经筛过一遍，我们再上密度规则
就是二次猜疑，只会越砍越少。

**已知薄弱点**：卡片式长文（周报）里，「报名表、赞助商、招聘」这类块容易和真内容一起被密度规则砍掉。

### ③ 序列化：`_serialize()` + `_size_attr()`

- 链接、图片补成**绝对地址**（相对路径在读者那边是死链/破图）
- `KEEP_TAG` 里的标签保留，其余拆壳留内容
- `BOUNDARY_TAG`（`span`）只留一个空壳：让下游知道「这里原来有标签边界」，
  否则 `.name` + `.line` 两个 span 拆壳后会粘成一个词（`AFFiNE` + `Privacy-first`）
- **图片尺寸**（`_size_attr`）：作者写的 `width`/`height` 照抄；看着像行内图标的
  （`_is_icon`：class 里写着 icon/logo/avatar…，或待在**带文字的链接**里）补 `width="24"`；
  正经插图不给尺寸。这块是「logo 在 RSS 里变得很大」的唯一解药——源站靠 CSS 缩，我们拿不到 CSS。

改它要一起改 `PIPELINE`（见下）。

### ④ 块模型：`blocks.py`

一个块 = 一段能独立翻译的文本。`kind` 有 `p` / `h2` / `h3` / `h4` / `li` / `quote` / `pre`。

- 块的类型取「最里面那个不只是分段的标签」（`_kind()`）：`<li><p>…</p></li>` 还是 `li`
- `pre` 不翻译、原样输出（代码翻成中文是纯损失），换行也保留
- 只含图标的块会并回相邻正文段（`_merge_icon_blocks`）：不并的话应用列表会变成
  「小图标 / 一行字」交替
- `<li>` 的 `<ul>`/`<ol>` 外壳在拼的时候补（`join_rendered`）

## 改完怎么验

```bash
uv run pytest -q tests/test_fulltext.py tests/test_blocks.py     # 规则本身
uv run pytest -q                                                  # 整条链（含翻译、出口）
```

拿真实页面做 A/B（不写文件、只打印对比）：

```bash
uv run python - <<'EOF'
from feedgraph import fulltext
for u in ["https://selfh.st/weekly/2026-11-20/", "https://docs.python.org/3/library/argparse.html"]:
    final, html = fulltext.fetch(u, timeout=30)
    for eng in fulltext.ENGINE_NAMES:
        g = fulltext.extract(html, final, engine=eng)
        b = g["body_html"]
        print(f"{g['engine']:<20} {g['chars']:>6} 字 {b.count('<img'):>3} 图 "
              f"ul {b.count('<ul>'):>3} pre {b.count('<pre>'):>3} | {u}")
EOF
```

看三个数就够了：字数（会不会少一半）、图数（是不是把 logo 全丢了）、`ul`/`pre`
（列表和代码块还在不在）。眼睛再看一眼落地页：`/feed/<图>/<出口>/index.html`。

## 两个版本号，别记混

| 常量 | 管什么 | 什么时候 +1 |
|---|---|---|
| `fulltext.PIPELINE` | 我们自己这层（选正文区之后的清洗、尺寸、序列化） | 改了 ②③ 或块模型的**产物形状** |
| 节点的 `engine` 参数 | 用哪个库挑正文区 | 不是版本号，但它在参数链里，切引擎天然会失效 |

两个都在 `chain` 里，所以「改了没生效」这类问题先查它们。缓存是条目级的：改一次只会重算
这张图窗口内的条目，不会全站重算。

## 现在的取舍记录（别再走回头路）

- **默认 lite**：规则要能自己迭代，默认路径不能握在别人手里。
- **图标留着、给尺寸**：剥掉图标是错的方向——读者要的是「别放大」，不是「别出现」。
- **不拿更短的换**：feed 本来就给全文时，这个节点必须是空操作。
- **抓不到不算丢**：网络失败用 `PASS`（条目原样过、不写缓存、下轮重试），不能用 `None`（丢弃）。
