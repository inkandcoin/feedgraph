# 同类产品能力对照

> 注：本文记录产品初期的功能取舍与对照，部分早期“暂不做”项（如双语界面）后续已按需落地。

这份文档回答一个问题：**别人的 RSS 工具有的功能，哪些该抄、哪些不该抄、抄完的落在哪里。**

主要对照对象是 [RSSBox](https://github.com/versun/rssbox)（原 RSS Translator，Django + Admin，
Docker 单容器）。它在「源 → 翻译引擎 → 过滤器 → 标签 → AI 日报 → RSS/JSON」这条链上做得很完整，
而且很多细节是在真实使用里磨出来的。对照时间是 2026-12-04，以仓库 `main` 的代码与 `docs/` 为准。

判断标准只有三条，和 `docs/stack.md` 一致：

1. **能不能放进「图 + 节点」模型**：放得进去就做成节点/参数，放不进去就不硬塞。
2. **会不会让缓存语义变糊**：输入变没变必须能算出来，否则「改了没生效」比没有功能更糟。
3. **维护成本是否值得**：单用户、零依赖的引擎，多一套 SDK / 多一张表都要有明确回报。

---

## 一、已经补齐

| 能力 | RSSBox 的做法（出处） | 我们的实现 |
|---|---|---|
| **JSON Feed** | `/json/<slug>`、`/tag/json`、`/digest/json`，Atom 用 `feed2json` 转（`core/views.py`） | 节点级 `/feed/<图>/<节点>.json`；sink 同时落 `feed.atom`/`feed.json`。和 Atom 共用 `compose_entry`、同一批 id 与日期 |
| **关键词过滤** | Filter 对象：包含/排除、关键词、原文/译文 × 标题/正文（`core/models/filter.py`） | `filter.keyword`：`keywords`（逗号/顿号/换行，不按空格拆）、`mode`、`fields`、`case_sensitive`；空名单放行 |
| **AI 逐条过滤** | 每条问模型 `Passed/Blocked`，判定存 `FilterResult`，可「重新评估」「清理结果」（`core/models/filter.py`、`core/admin/filter_admin.py`） | `filter.ai`：`{"keep", "reason"}` 落派生表 `(节点, 参数链, 条目, 内容哈希)`；失败保留且不写缓存；「清缓存」= 重新评估 |
| **目标语言** | 每源 / 每日报可选 `target_language`（`core/models/feed.py`、`core/models/digest.py`） | `map.translate.target`；`map.summarize` / `reduce.merge` 也有 `target`。默认简体中文的提示词与哈希保持不变 |
| **双语对照** | `translation_display`：仅译文 / 译文｜原文 / 原文｜译文（`core/models/feed.py`） | `map.translate.bilingual` + `original_first`；原文包在 `fg-original` 里，一字不改 |
| **OPML 导入/导出** | 上传 OPML 批量建源；原始源、译文源分别导出（`core/views.py`、`core/actions.py`） | 导入是**清单节点自己的动作**（面板里选 `.opml`/`.txt`，拉平后追加进 `urls`，按 canonical URL 跳过已有的）；导出只在命令行（`feedgraph opml export`，含 `source.rss` 与 `source.rsslist` 的源）：批量整理源是偶发动作，不该在画布上常驻一颗按钮，所以工具栏那颗和 `/api/opml` 都拆了。令牌不写进文件 |
| **批量操作** | 批量改引擎/过滤器/标签/频率、批量强制更新、清理结果（`core/actions.py`） | Shift/⌘ 多选 → 批量设置参数（逐条回报「为什么没设置上」）/ 批量删除（同时摘掉下游引用）；`Delete` 同样生效 |
| **累计花费** | 源 / 过滤器 / 日报各自累计 token、字符（`core/models/feed.py`、`core/models/filter.py`） | 按节点聚合 `runs` 表：`feedgraph cost`、节点面板「累计 N 次 · X tokens · Ys」 |
| **按周期合并** | 日报按天数/周几生成（`core/models/digest.py`、`core/tasks/generate_digests.py`） | `reduce.merge`：hour/day/week/month 分桶，四种模式（标题 / 标题+开头 / AI 一句话 / AI 综述），一条周期一条、原地更新 |
| **提示词可编辑** | 引擎级 title/content/summary prompt、每源 `additional_prompt`、日报 `prompt`（`core/models/agent.py`、`core/models/feed.py`、`core/models/digest.py`） | 节点参数 `summary_prompt` / `review_prompt`，空 = 内置默认；画布展示默认全文，「恢复默认」= 清空，哈希按生效提示词算 |
| **条件请求** | 每个 feed/tag/digest 都有 ETag + `If-Modified-Since`（`core/views.py`） | 落盘文件本来就有；现在**现场 feed**（`.atom` / `.json`）也有弱 ETag，命中回 304。feed 级 `<updated>` 取条目最新时间，不再用 `now` |
| **缓存清理/重判** | `Reevaluate existing articles`、`Clean filter results`（`core/admin/filter_admin.py`） | `POST /api/node/<id>/cache`、画布「清缓存」、`feedgraph cache clear --node`。只清该节点的派生行；翻译段缓存是全局按文本共享的，不跟着清 |
| **网页找 feed** | `utils/find_rss_feed.py`（页面上的 `<link rel=alternate>`） | `feedgraph feed find <url>`、`POST /api/feed/find`、源节点「从网页找 feed」。每个候选都真拉一次验证，HTML 的 `.xml` 不要 |
| **源健康** | 每源处理状态、错误、上次成功（Admin 列表） | `fetch` 把 `last_status / last_fetch / last_error / last_items / fail_streak` 写进 `data/state`；节点面板显示，`feedgraph sources` 打表 |
| **结构化日报** | 日报提示词要求 3–5 个分类 + `[Title](LINK_X)` 链接占位符（`config/settings.py`、`core/tasks/generate_digests.py`） | `reduce.merge(ai_review)` 输出 `categories/items`，节点校验 URL（只认输入）、去重、限分类/条数，再渲染成 HTML；老的 `body_html` 仍兼容 |
| **摘要先行** | 日报前先 `_ensure_entries_have_summaries`（`core/tasks/generate_digests.py`） | `pre_summary = true`：缺摘要的条目先逐条摘要，喂「摘要 + 要点」给综述；摘要按内容缓存，键独立于日报参数链，失败回落正文且不写缓存 |
| **失败退避/暂停** | `EntryTaskState`：每篇每阶段的失败次数、退避、暂停（`core/models/entry.py`） | `source.rss.pause_after` / `pause_hours`：连续失败到阈值后暂停抓取，按 2 倍递增、上限 24h；暂停期间仍从日志出历史，成功自动清掉 |

---

## 二、第三批（结构化日报 + 摘要先行）

这两项是第三批，已经落地。它们改的是 AI 产物的**形状**，不是再加一个节点。

### 结构化日报

RSSBox 的日报要求模型输出 3–5 个主题分类、每条 `[Title](LINK_X)`，并用 `LINK_X` 占位符
保证链接不被模型改坏。我们的做法更靠近「数据交给节点、内容交给模型」：

```json
{"title": "…", "categories": [
  {"name": "太空", "items": [
    {"title": "…", "url": "输入里的原文 URL", "summary": "1–2 句"}
  ]}
]}
```

- **URL 是硬校验**：只接受能从输入条目里找到的地址（canonical 比较）；编号、改写过的链接、
  编的地址、跨分类重复的条目都会被丢掉，日志里报数。
- **上限在节点这边**：分类 ≤ 6、每类 ≤ 8 条；模型不听话也不会把页面撑爆。
- **payload 留结构**：`categories` 和 `items`（本期多少条）跟着条目走，页面/订阅页以后可以直接用。
- **兼容老提示词**：自定义 `review_prompt` 还输出 `{"title", "body_html"}` 的照旧渲染，
  不会因为升级把用户自己的提示词废掉。

### 摘要先行

RSSBox 在生成日报前先保证每篇有一句话摘要。我们把它做成 `pre_summary`（只对 `ai_review`）：

- 有上游 `map.summarize` 的产物就直接用，不重复调用；
- 没有就按单篇摘要的提示词生成「摘要 + 3–5 条要点」，一起喂给综述；
- **摘要缓存键独立于日报链**：改综述提示词、周期、标题模板都不会让摘要重算；
  只有摘要提示词、模型、端点、目标语言、截断长度变了才重算；
- 失败 → 退回正文节选，且不写缓存（下一轮重试）。

**和 RSSBox 的差别**：它输出 Markdown、靠 `LINK_X` 占位符；我们输出结构化 JSON、
由节点渲染 HTML。两种都能保证链接不被模型改坏，但我们的分类/条目数可以校验，
它更依赖提示词自觉。

## 三、不抄（及原因）

| 功能 | 为什么不做 |
|---|---|
| **DeepL / LibreTranslate 专用 SDK** | 仍然不接：为两个 SDK 维护请求/重试/限流/字符计费四套逻辑，回报不成比例。但那条「不花钱也能翻」的路后来单开了（`map.translate` 的 `engine`）：Edge/必应、Google、DeepL 官方免费版与 DeepLX 都只是普通 HTTP 口子，`feedgraph/mt.py` 里各一个类，失败即回退原文 |
| **每源独立 `update_frequency`** | 和「图级节奏」（`every` / `cron`）冲突：一个源一个频率，等于把图拆成互不相干的定时器。需要不同节奏就拆图，拓扑和缓存都更干净 |
| **界面 i18n（英文）** | 早期暂不做；现已通过 `web/i18n.js` 实现中/英双语支持，并预留了扩展注册接口 |
| **多用户 / 权限 / 团队空间** | 现在的模型是「一个人的站点 + 一串机器令牌」；多用户要动鉴权、数据隔离、计量三块，和单用户设计冲突 |
| **带令牌的 OPML 导出** | 把长期凭据写进可分享的文件，是明确的泄漏面。订阅地址在 `/feeds` 页当场复制，够用 |
| **代理原始 feed（`/proxy/<slug>`）** | 源节点自己的 `/feed/<图>/<源>.atom` 就是「这次抓到的原文」，区别只是快照而非实时代理。为了一个实时镜像再加一条抓取路径，会把「一次运行 = 一份产物」这条边界打破 |
| **已读/收藏/阅读状态** | 那是阅读器的职责。我们产出标准 feed，已读状态在读者本地；抄进来会把产品变成半个阅读器 |
| **跨条目全文搜索** | 读者自己会搜；我们的 `data/log` 是原始日志，不是检索库。真要做也是独立工具，不该塞进运行链路 |
| **通知 / Webhook（新条目、失败）** | 新条目交给阅读器；失败告警可以以后和「源健康」一起做（例如连续失败 N 次发一条），但现在没有明确需求 |
| **邮件 → RSS** | 邮件解析（MIME、附件、编码）是长期维护黑洞，而且 0.1 只认公开 feed |
| **任意代码节点** | 图里能跑任意代码等于把「可审计的 TOML」变成「可执行程序」；扩展应该在图外解决，不要在图里塞解释器 |
| **相似度 / 聚类 / 向量** | 0.1 只有规则筛选（`filter.topn` / `filter.keyword` / `filter.ai`）。按向量排序要另配一个 embedding 端点，属于「有人真的需要」之后的事 |

---

## 四、边界与复核

- 这份对照只覆盖「信息处理链路」；RSSBox 的 Django Admin、部署方式、赞助页这些不在比较范围。
- 对照结论有保质期：RSSBox 在持续开发（`dev-diaries/` 很活跃），每隔一段时间重看一次 `core/models` 与 `core/tasks` 就够。
- 每次抄一个能力，都要在 `tests/` 里留下「为什么这样设计」的断言：这是防止下次重构把它改回去的唯一办法。
