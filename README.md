# FeedGraph · 一条 feed 进，一份中文日报出

[English](README.en.md)

把一堆英文 RSS 抓下来、取全文、翻成中文、按天压成一条，产出一条能订阅的 Atom。

核心引擎零第三方依赖（stdlib + `tomllib`，Python ≥ 3.12；`map.fulltext` 可选 `trafilatura` / `magic-html`），
画布零构建（原生 JS），支持中/英双语界面。用 uv 管理。

```
source.rss ──> filter.topn ──> map.fulltext ──> map.translate ──> reduce.merge ──> sink.rss
  一个 feed      砍到 N 条       打开文章页        翻成中文          一天一条        落成 Atom
```

每个跑过的节点都有自己的订阅地址（`/feed/<图>/<节点>.atom`），所以调试和细分订阅不用
为了看一眼再跑一遍。图的末端**不是**"出口"节点：要不要发布是每张图自己的事。

## 快速开始

```bash
uv sync                           # 核心零三方依赖
uv sync --extra fulltext          # 可选：加装 trafilatura / magic-html 正文抽取引擎
uv run feedgraph serve            # http://127.0.0.1:8789/ ，画布在 /graph/<id>/
```

第一次用可在顶栏「设置」里配置**模型端点**与**翻译端点**（DeepL / DeepLX），
也可以写 `~/.config/feedgraph/config.toml`（或者用环境变量，见下）。

```toml
[llm]                                  # 模型凭据；环境变量 FG_LLM_BASE/KEY/MODEL 优先
base_url = "https://…/v1"
api_key = "…"
model = "gpt-4o-mini"

[mt]                                   # 可选：DeepL 官方免费版的密钥（环境变量 FG_DEEPL_KEY 优先）
deepl_key = "…"                        # 不用 DeepL、或者用自建 DeepLX 就别写

[site]                                 # 站点对外地址；环境变量 FG_BASE_URL 优先
base_url = "https://feedgraph.example.com"
icon = "https://…/icon.png"            # 可选：feed 的图标（不配就不写 <icon>）
```

`[site] base_url` 是**一处配、处处拼**：feed 的自链接、节点 feed、启动日志与设置页都从它算。
没配时不会编一个域名出来——feed 里只有相对路径，启动日志会喊一声。

然后是：`feedgraph graph new 每日摘要` → 在画布上「+ 节点 → RSS 源」填一个 feed 地址 →
点运行 → 在 `/feeds` 复制订阅地址。

## 节点一览

一条常见日报链路只需下面 7 个核心节点，全部 13 个节点的参数细节见 [`docs/nodes.md`](docs/nodes.md)。

| 节点 | 干什么 |
|---|---|
| `source.rss` | 一个 feed 地址。抓 → 写日志 → 按 `days` 从**日志**读窗口（所以 feed 说 304 时不会"这一轮突然空"） |
| `source.rsslist` | 一份清单（几十个源当一个节点用）。6 线程并发抓、可每源限量；源多时用它，别堆方块 |
| `filter.topn` | 纯规则选材：多久内、多少条、多长。不做价值判断 |
| `map.fulltext` | 打开文章页取回正文。feed 只给摘要时用；`entry.body` 一个字不改 |
| `map.translate` | 逐块翻译。`engine` 可选 `llm`（术语表/保链接）或免费/独立端点 `edge`/`google`/`deepl` |
| `reduce.merge` | 按周期（时/日/周/月）把 N 条压成一条日报 |
| `sink.rss` | 落成 Atom + JSON Feed + 可读页 |

其余 6 个进阶节点：`filter.keyword`（关键词黑白名单，0 token）、`filter.ai`（逐条问模型要不要，判定落缓存）、
`filter.longform`（按正文长度筛选长文）、`filter.rank`（AI 选篇与来源冷却）、`map.summarize`（单篇摘要，渲染时当导语）、
`batch.recent`（按近期窗口留档）。

两张**贯穿所有节点**的规矩：原文永不改写（产物只进 `derived`）；`body_from` 默认留空 =
沿连线取最近一份带正文的产物。

## 全文：feed 只给摘要时

很多 feed 的 `description` 只有一段导语，直接接翻译，读者拿到的就是"摘要的译文"。

`map.fulltext` 的 `engine` 参数选谁判断"哪一块是正文"：

| engine | 是什么 | 什么时候用 |
|---|---|---|
| `lite`（默认） | 自带实现，纯 stdlib | 规则全在自己手里，卡片式长文保得最全 |
| `trafilatura` | 第三方库，多语种最稳 | 文档站、奇怪模板。需要 `pip install` |
| `magic-html` | 第三方库，中文新闻/论坛更准 | 中文新闻站；砍链接密集块最狠 |

三个引擎的实测对比、图片尺寸规则、行内图标合并、列表壳——见 [`docs/fulltext.md`](docs/fulltext.md)。

## 日报：一天一条

```toml
[[node]]
id = "mg"
type = "reduce.merge"
inputs = ["zh"]
[node.params]
mode = "ai_review"     # titles / excerpt / ai_summary / ai_review
period = "day"
offset = 8             # 几点换日：8 = 北京时间 0 点
closed_only = true     # 只合并已经走完的周期
```

`mode` 决定花多少钱：`titles` / `excerpt` 不碰模型，`ai_summary` 每条一次短调用，
`ai_review` 一个周期一次综述。**综述别用推理模型**——思考也算 token，一段材料能烧掉半个小时的
等待和一次截断事故。

一条周期一条：今天后来又发了 5 条，是这条日报原地更新，不是读者那边多出 5 条。

## 定时跑

```toml
[graph]
cron  = "0 20 * * 5"   # 每周五 20:00（标准五段，没有秒）
tz    = "Asia/Shanghai"  # 可选，默认本机
```

界面上不用写 cron：首页每张图有一行「运行周期」，选频次模式（每 N 分钟 / 每 N 小时 / 每天 /
每周 / 每月）再填 1~2 个小控件就行，右边实时显示接下来三次的时间。

老的 `every = "6h"` 还认（意思是「距上次跑完 6 小时」，不是「每 6 小时整点」），但它和
`cron` **只能写一个**，同时写直接报错——不猜你要哪个。界面里保存一次就会写成 `cron`。

## 订阅与令牌

```bash
uv run feedgraph user set alice     # 设用户（口令 ≥ 8 位）→ 从此刻起所有入口要登录
uv run feedgraph token add 手机       # 建令牌，明文只打印一次
uv run feedgraph token list          # 有 last_used（就是"现在谁在拉"）
uv run feedgraph token revoke 手机    # 只废这一条，别的设备不受影响
```

| 入口 | 凭什么 |
|---|---|
| `/login`、画布 | 会话 cookie（HttpOnly，30 天） |
| `/api/*` | cookie 或 `Authorization: Bearer <token>` |
| `/feed/*` | `?token=<token>` 或 Bearer 或 cookie |

阅读器只能用 `?token=`（绝大多数不让你设请求头）。令牌只存 sha256，明文只在创建时出现一次。

**没建用户 = 只许本机直连。** 从反代/外网进来的一律 403——不然"以为开了鉴权，其实裸奔"。
`--host 0.0.0.0` 只该出现在反代后面，启动时会提醒你终结 TLS。

## 一些命令

```bash
uv run feedgraph run                        # 跑一次（只有一张图时可省略 --graph）
uv run feedgraph run --set zh.model=x       # 只改这一轮，不碰文件
uv run feedgraph cost                       # 每个节点跑了多少次、花了多少 token
uv run feedgraph sources                    # 每个源上次抓取成没成、连续失败几次
uv run feedgraph cache clear --node zh      # 清掉某节点的派生缓存，下次重算
uv run feedgraph opml import subs.opml      # 批量加源；export 反过来
uv run feedgraph feed find https://example.com   # 从网页里找 feed 地址
uv run feedgraph publish --node zh          # 把某节点的产物导出成静态文件
```

## 未做（故意的）

- **已读 / 收藏 / 阅读状态**：那是阅读器的职责。我们产出标准 feed，状态留在读者那边。
- **相似度 / 聚类 / 向量**：0.1 只有规则筛选。按向量排序要另配一个 embedding 端点，
  属于"有人真的需要"之后的事。
- **任意代码节点**：图里能跑任意代码等于把"可审计的 TOML"变成"可执行程序"。
- **跨条目全文搜索**：`data/log` 是原始日志，不是检索库。
- **邮件 → RSS**：邮件解析（MIME、附件、编码）是长期维护黑洞。
- **没有"部署"这一层**：图自己就有节奏、自己就能被订阅，改完保存就生效；
  回滚靠派生缓存（参数改回去 = 全部命中，0 重算），不需要冻结副本。

## 开发

```bash
uv run pytest -q               # 约 390+ 个测试，不联网不调模型
uv run ruff check .
node --check web/app.js        # 前端是裸 JS，没有构建步骤
tools/typecheck.sh             # @ts-check + JSDoc 的类型检查
```

几条改代码前值得知道的：布局是视图状态（绝不回写 TOML）、id 是身份（name 只是标签）、
运行是整趟重放（所以不需要任务队列）。细节见 [`docs/design.md`](docs/design.md)。

## 文档

| 文件 | 内容 |
|---|---|
| [`docs/nodes.md`](docs/nodes.md) | 每个节点的全部参数与语义 |
| [`docs/design.md`](docs/design.md) | 改了会出事的几条决定 |
| [`docs/fulltext.md`](docs/fulltext.md) | 全文抽取：三个引擎、图片尺寸、块模型 |
| [`docs/stack.md`](docs/stack.md) | 为什么 Python / TOML / 不引入框架 |
| [`docs/ecosystem.md`](docs/ecosystem.md) | 和同类产品的能力对照，抄了什么、不抄什么 |
| [`docs/deploy.md`](docs/deploy.md) | 部署 |

## 开源协议

[MIT](LICENSE) © Ink & Coin Studio
