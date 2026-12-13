# 节点参考

一张图由节点和边组成，边只走一种类型 `FeedDoc`（`contract.py`）。节点分五种基数：

| 基数 | 意思 | 现有节点 |
|---|---|---|
| `() → [Entry]` | 源：从外面拿东西进来 | `source.rss` / `source.rsslist` |
| `[Entry] → [Entry]` | 批量：一条条看、一条条改 | `filter.topn` / `filter.keyword` / `filter.ai` / `filter.longform` / `filter.rank` |
| `Entry → payload` | 逐条加工，产物挂在条目上 | `map.fulltext` / `map.translate` / `map.summarize` |
| `[Entry] → 一条` | 汇总 | `reduce.merge` |
| `[Entry] → [Entry]` | 出口：落成 feed 文件（`batch.recent` 是留档，透传） | `sink.rss` / `batch.recent` |

两条贯穿所有节点的规矩：

- **原文永不改写。** 加工节点只往 `entry.derived` 里放产物，`entry.body` 一个字不动。
  所以旧缓存、旧 feed、"这份产物是怎么来的"都还在。
- **`body_from` 默认留空。** 留空 = 沿连线取最近一份带正文的产物（翻译吃译文、
  摘要吃摘要）。只有「两条分支汇进来」或者「就要上游更早那份」时才需要填，
  填了只能选自己的祖先。

---

## source.rss · 一个 feed 地址

| 参数 | 默认 | 说明 |
|---|---|---|
| `url` | — | 必填。一个能直接打开的 feed 地址 |
| `days` | 7 | 从日志里读多少天窗口。**不是"抓多少天"** |
| `kinds` | 空 | 按 `<category>` 过滤，逗号分隔（`article,video`） |
| `lang` | 空 | 留空用 feed 自己声明的 |
| `timeout` | 30 | 抓取超时（秒） |
| `pause_after` | 5 | 连续失败到这个次数就暂停抓取，0 = 永不 |
| `pause_hours` | 6 | 暂停从几小时起，每次翻倍，上限 24h |

**抓 → 写日志 → 从日志读窗口**，这三步是分开的。所以 feed 返回 304 时这一轮不会
"突然空掉"：窗口里的东西来自日志，不来自这次响应。抓取结果落在 `data/state/<源 id>.json`
（`last_status` / `fail_streak` / `paused_until` …），节点面板和 `feedgraph sources` 都读它。

暂停的是**抓取**，不是内容——日志里的历史照常出，读者不会看到空 feed；抓到一次成功就清掉。

## source.rsslist · 一份清单，几十个源一个节点

| 参数 | 默认 | 说明 |
|---|---|---|
| `urls` | `[]` | 一行一个地址（画布上是一个多行文本框） |
| `file` | 空 | 引用一份清单文件，一行一个，`#` 之后是注释。相对路径按项目根算 |
| `days` | 2 | 窗口 |
| `per_feed` | 4 | **每源**最多取最新几条（0 = 不限） |
| `kinds` | 空 | 逗号分隔 |
| `timeout` | 30 | |
| `workers` | 6 | 并发抓几条 feed |
| `pause_after` / `pause_hours` | 5 / 6 | 同 `source.rss` |

面板里还有「批量导入」：选一个 `.opml`（拉平）或 `.txt`（一行一个），追加进 `urls`，
已经在图里的地址自动跳过。导入只改输入框，点「保存参数」才落 TOML。

**什么时候用它，而不是几十个 `source.rss`：** 节点之间没有并发，N 个源节点就是 N 次串行抓；
而且下游 `filter.topn` 的 `limit` 是**合并后**的总名额，喊得响的源会吃光。清单节点把抓取摊在
6 个线程上，并且能按源限量。

代价是整份清单共用一套参数（`days` / `kinds` / `per_feed`），而且只有一条合并后的订阅地址。
要每源单独调参、单独订阅、单独调试，还是用一个源一个节点。

**身份仍按 URL 派生**（`rss_source_id`）：每个 feed 有自己的 `data/state/<id>.json`，
日志也按源分区。所以把一条 feed 从清单搬进独立节点（或反过来）不会重抓、不会换条目 id。

## filter.longform · 长文闸

| 参数 | 默认 | 说明 |
|---|---|---|
| `min_words` / `max_words` | 800 / 30000 | 按 `body_from` 的正文算长度 |
| `max_age_days` | 3 | |
| `drop_kinds` | `video,podcast,excerpt,image,youtube,tweet` | 这些形态直接丢 |
| `skip_hosts` | `github.com,gist.github.com,gitlab.com` | 这些站不进长文流程 |
| `paywall_tail` | 一串 | 正文以这些结尾 = 付费墙截断，丢掉 |
| `dedupe` | true | 同 URL 只留一份 |
| `body_from` | 空 | |

## filter.rank · 打分排序取前 K

和 `filter.ai` 的分工是**基数**，不是判据：`filter.ai` 逐条给是/否，这个逐条打分再跨条目排序。
「每天只发一篇」靠的是「打完分再取第一」，不是「第一个通过的」。

| 参数 | 默认 | 说明 |
|---|---|---|
| `criteria` | 见内置 | 你要什么，写清楚；内置那份是「每天一篇长文翻译」的口径 |
| `model` / `endpoint` | | |
| `min_score` | 55 | 低于这个分不选 |
| `limit` | 1 | 本批最多选几篇（>1 时「best」只是排序后的前几个） |
| `max_chars` | 2500 | 喂进去多少字 |
| `cooldown_days` | 2 | 选过的源冷却几天 |
| `cooldown_mode` | `penalize` | `penalize` 扣分 / `skip` 直接跳过 |
| `penalty` | 25 | 冷却期扣多少分 |
| `history` / `body_from` | | 历史记在哪、按哪份正文打分 |

**同一天重跑不换稿**：账本里今天已经选过那一篇、而它还在候选里，就沿用，不再花一次判断。

## batch.recent · 滚动留档

把这一批条目并进一份 JSONL（不改条目，透传下去），出口拿到的永远是**最近 N 篇**，
不只是本轮那一条。日报型图必备：不然第二天订阅里昨天的译文就没了。

参数：`limit`（默认 20）、`store`（落盘路径，空 = `data/archive/<图 id>.<节点 id>.jsonl`）。

它和 `sink.rss` 的 `on_empty` 是两件事：这里管「往期还在」，那里管「本轮空了别覆盖」。

## filter.topn · 纯规则选材

| 参数 | 默认 | 说明 |
|---|---|---|
| `max_age_days` | 30 | 超过这个天数的条目丢掉 |
| `limit` | 3 | 最多留几条（新的优先） |
| `min_words` | 350 | 短于这个丢掉 |
| `max_words` | 20000 | 长于这个也丢掉（防异常页） |
| `skip_title` | 空 | 标题命中这些词就丢掉，逗号分隔 |
| `body_from` | 空 | 按**哪份正文**算长度 |

不做价值判断，只回答"多少条、多久内、多长"。**按转录稿/推送正文算长度时要填
`body_from`**，否则 40 分钟的访谈会因为描述只有 9 个词而被砍掉。

## filter.keyword · 关键词黑白名单

| 参数 | 默认 | 说明 |
|---|---|---|
| `keywords` | 空 | 逗号 / 顿号 / 换行分隔。**不按空格拆**（"AI 芯片"是一个词） |
| `mode` | `exclude` | `include` = 只留命中的 |
| `fields` | `both` | `title` / `body` / `both` |
| `case_sensitive` | false | 区分大小写 |
| `body_from` | 空 | 按哪份正文匹配 |

空名单 = 全部放行。纯规则，0 token。

## filter.ai · 逐条问模型要不要

| 参数 | 默认 | 说明 |
|---|---|---|
| `criteria` | 见内置 | 你对"要什么"的描述，一段话 |
| `model` | `gpt-4o-mini` | |
| `endpoint` | 空 | 空 = 默认端点 |
| `max_chars` | 1600 | 喂进去多少字 |
| `body_from` | 空 | 按哪份正文判断 |
| `keep_on_error` | true | 出错时保留还是丢掉 |

四条语义：

1. **判定落派生表**：`(节点, 参数链, 条目 id, 内容哈希) → {keep, reason}`。内容、标准、
   模型、提示词任何一个变了才重判；被丢掉的条目不会每轮重新花钱。
2. **失败保留，且不写缓存**——网关抖一下不能把整批清空，也不能把"没判断"当成"不要"。
3. 模型返回不是 JSON → 按失败处理，不猜。
4. 日志里给前几条被丢的标题和理由，方便对着标准调。

## map.fulltext · 打开文章页取回全文

| 参数 | 默认 | 说明 |
|---|---|---|
| `engine` | `lite` | `lite` / `trafilatura` / `magic-html` |
| `min_chars` | 400 | 正文短于这个就不换 |
| `max_chars` | 40000 | 截断保险丝，记在 payload 的 `truncated` 里 |
| `timeout` | 20 | |
| `images` | true | 保留图片 |
| `user_agent` | 空 | |

`entry.body` 一个字都不改，产物是 payload（`body_html` / `chars` / `images`）。
三条边界：

- **不拿更短的换**：提到的东西要比原文长 10%（且过 `min_chars`）才换。feed 本来就给全文时，
  这个节点是正确的空操作。
- **抓不到不算丢**：网络失败 → 条目原样往下走、**不写缓存**，下轮自然重试。
- **截断在块边界**，不切坏标签。

细节（三个引擎的差别、图片尺寸规则、行内图标合并、列表壳）见 `docs/fulltext.md`。

## map.translate · 逐块翻译

| 参数 | 默认 | 说明 |
|---|---|---|
| `engine` | `llm` | `llm` / `edge`（必应）/ `google` / `deepl` |
| `target` | `简体中文` | 目标语言。也可写 `English` / `日本語` / `zh-Hant` |
| `model` | `deepseek-chat` | 只对 `llm` 有效 |
| `endpoint` | 空 | 只对 `llm` 有效 |
| `mt_endpoint` | 空 | 只对 `deepl` 有效：从「设置 → 翻译端点」中选择一个 DeepL / DeepLX 配置（留空用默认） |
| `glossary` | 空 | 术语表文件（仓库根的 `glossary.toml`），只对 `llm` 有效 |
| `bilingual` | false | 译文 + 原文对照 |
| `original_first` | false | 对照时原文放前面 |
| `workers` | 6 | 并发块数 |
| `batch_words` | 700 | 一次调用翻多少词（只对 `llm`） |
| `prompt_version` | `v1` | 改提示词时手动加一版 |
| `body_from` | 空 | 翻哪份正文 |

链接/图片走哨兵，**原文永不改写**；双语只影响渲染（`fg-translation` / `fg-original`）。

### 四个引擎：花钱的与不花钱的

| engine | 花什么 | 能做到 | 做不到 |
|---|---|---|---|
| `llm`（默认） | token | 术语表、提示词口吻、哨兵原样返回（行内链接/图片位置不丢） | — |
| `edge`（必应） | 不花钱 | 一批 20 段一个请求，量最大 | 不吃术语表；行内链接会丢 |
| `google` | 不花钱 | 一段一个请求，最常见的免费口子 | 同上 |
| `deepl` | 官方免费版 50 万字/月；DeepLX 不花钱 | 译文风格比前两个顺 | 同上 |

不花钱的那三个只做一件事：把一段文字换成另一种语言。它们不保证把 `⟦1⟧` 这类哨兵
原样带回来，所以**送出去之前就剥掉了**——行内链接不跟着走（条目本身的链接、图片块不受
影响）。术语表也只对 `llm` 有意义。想「精修」就用 `llm`，整批资讯「够看」就用免费引擎。

DeepL 的密钥与自定义 DeepLX 地址统一在「设置 → 翻译端点」里全局配置（保存在 `data/mt_endpoints.json`，
也可写在 `config.toml` 的 `[mt]` 或环境变量 `FG_DEEPL_KEY`），不进 `graphs/*.toml`。
翻译节点只需选择引擎与翻译端点。

目标语言的写法各端不同（Google `zh-CN`、必应 `zh-Hans`、DeepL `ZH`），节点按同一份
`lang_code()` 映射过去；认不出来的语言直接报错，不硬猜一个假代码。

**段缓存是全站共享的**：键是 `sha(引擎身份, 术语表, 提示词, 段文本)`，不含节点、不含图。
所以两个翻译节点、两张图、两次运行，同一段原文只付一次/只请求一次。引擎身份进键：
`llm` 是模型名，免费引擎是「`mt` + 引擎名 + 语言代码 + 地址」——换引擎、换地址、换目标
语言都必须重译，不会拿旧译文冒充。

## map.summarize · 单篇摘要

| 参数 | 默认 | 说明 |
|---|---|---|
| `model` | `gpt-4o-mini` | |
| `endpoint` | 空 | |
| `target` | `简体中文` | |
| `points` | 4 | 要点条数 |
| `max_chars` | 120 | 摘要长度上限 |
| `body_chars` | 6000 | 喂进去多少字 |
| `prompt_version` | `v1` | |
| `body_from` | 空 | |

产出 `{summary, points}`，**不改正文**；渲染时摘要当导语拼在正文前。

## reduce.merge · 按周期把 N 条压成一条

| 参数 | 默认 | 说明 |
|---|---|---|
| `mode` | `excerpt` | `titles` / `excerpt` / `ai_summary` / `ai_review` |
| `period` | `day` | `hour` / `day` / `week` / `month` |
| `offset` | 8 | 几点换日。8 = 北京时间 0 点 |
| `closed_only` | false | 只合并已经走完的周期 |
| `buckets` | 0 | 只处理最近 N 个完结周期（0 = 全部） |
| `limit` | 30 | 一个周期最多并入多少条 |
| `min_items` | 1 | 少于这个条数的桶跳过 |
| `title` | 空 | 模板，可用 `{source}` `{date}` `{count}` |
| `excerpt_chars` | 120 | `excerpt` 模式取多少字 |
| `summary_chars` | 60 | `ai_summary` 一句话多长 |
| `body_chars` | 800 | 喂给综述的材料量 |
| `pre_summary` | false | 摘要先行：缺摘要的条目先逐条摘要 |
| `summary_workers` | 4 | 摘要并发的路数 |
| `model` / `endpoint` | | |
| `summary_prompt` / `review_prompt` | 空 | 空 = 内置默认；画布上能看默认全文 |

四种 `mode` 的花钱方式不一样：`titles` / `excerpt` 不碰模型；`ai_summary` 每条一次短调用；
`ai_review` 一个周期一次综述。

三条规矩：

1. **一条周期一条。** id 只由「节点 + 桶」算，所以今天后来又发了 5 条，是这条日报**原地更新**，
   不是读者那边多出 5 条。`updated` 取桶内最新的发布时间。
2. **桶按本地时间算。** `offset = 8` 时 15:30Z 算 10 号、16:30Z 算 11 号；按 UTC 分桶会把
   晚上 8 点以后的内容算到"明天"。`week` 用 ISO 周（周一起）。
3. **缓存按桶。** 成员没变就命中；多一条就重算整个桶——这是"日报"和"单篇摘要"在成本上的区别。

**综述别用推理模型。** 思考也算 `completion_tokens`：同一批材料，`gpt-4o-mini` 花过 530 秒 /
17.5k output（大半是思考，还撞过一次 `max_tokens`，截成半截 JSON 后那一整天的日报就没了），
`gpt-4o-mini` 19 秒 / 1.2k，JSON 也更稳。撞到 `finish_reason = length` 时会翻倍重试一次。

## sink.rss · 落成 feed 文件

| 参数 | 默认 | 说明 |
|---|---|---|
| `title` | 空 | 空 = 用图名 |
| `subtitle` | 空 | 空 = 内置副标题 |
| `icon` | 空 | 空 = 所有条目同一上游图标时沿用 |
| `daily_page` | `false` | 顺手再写一份按日的页（`d/<日期>.html`），每篇一个固定地址 |
| `on_empty` | `write` | 本轮 0 条时：`write` 照常写一份空 feed / `keep` 不覆盖上一版产物 |

写 Atom + JSON Feed + 可读页到 `out/<图 id>/<节点 id>/`，`FeedDoc` 原样传给下游。
**发布节点是可选的**：不加它也能跑、也能在画布上点节点看产出，只是 `/feeds` 页会空着。

图标的三条优先级：出口节点的 `icon` 参数 > 所有条目同一个上游图标时沿用 > `[site] icon`。
混着多个源时故意不挑——把 10 个号合进一条 feed，硬拿其中一个的头像是在撒谎。

**`on_empty`**：日报型栏目设成 `keep`。源全挂、模型全失败、选不出稿那一轮，
`write` 会把读者的订阅写成空的；`keep` 什么都不动，上一版继续在线。
它**不回落到旧条目**——「往期还在」是 `batch.recent` 的职责，这里只负责不覆盖。
默认 `write`，老图行为一个字节不变。
