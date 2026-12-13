# 部署（Docker 单容器）

一条 `python -m feedgraph serve` 就是全部进程。画布、API、RSS 出口、定时器都在同一个容器里。

## 目录与卷

| 容器内 | 来源 | 是什么 |
|---|---|---|
| `/app/data` | 宿主 `./data`（gitignored） | 全部状态：`derive.sqlite`、条目日志、源状态、`auth.json`、`endpoints.json`、`mt_endpoints.json`、`layout/` |
| `/app/graphs` | 宿主 `./graphs`（gitignored） | 图定义文件（`*.toml`） |
| `/app/out` | 宿主 `./out`（gitignored） | `feedgraph publish` 导出的静态副本（atom + 页面）；不发布就一直是空的 |
| `/app/.config/feedgraph` | 宿主 `~/.config/feedgraph`，**只读** | 可选兜底凭据 `config.toml`（`[llm]` / `[mt]` / `[site]`），不进仓库 |

`data/` 是唯一必须持久化的东西：派生表丢了能重算，`auth.json` 丢了等于锁在门外，
`log/` 丢了等于所有源从头抓。

## 首次部署

```bash
# 1. 拉取代码
git clone https://github.com/inkandcoin/feedgraph.git ~/app/feedgraph
cd ~/app/feedgraph

# 2. 先建好持久化目录，避免权限异常
mkdir -p data graphs out ~/.config/feedgraph

# 3. 写入全局配置（也可启动后在设置页配置模型端点与翻译端点）
cat > ~/.config/feedgraph/config.toml <<'EOF'
[llm]
base_url = "https://api.example.com/v1"
api_key  = "sk-..."
model    = "deepseek-chat"

[mt]                                    # 可选：DeepL 官方免费版密钥（或直接在设置页添加）
deepl_key = ""

[site]
base_url = "https://feedgraph.example.com"
EOF
chmod 600 ~/.config/feedgraph/config.toml

# 4. 启动并设好登录用户
docker compose up -d --build
docker exec -it feedgraph python -m feedgraph user set alice
```

## 更新

```bash
cd ~/app/feedgraph
git pull --ff-only
docker compose up -d --build
```

## 反向代理（Traefik 示例）

容器本身只提供 HTTP（8789），跨机器访问时请在前面加反向代理终结 TLS。
**不要在反代前套一层全局 SSO（如 Authelia）**——应用自带页面登录与机器令牌（`Bearer` / `?token=`），
外层 SSO 会拦掉 RSS 阅读器。

```yaml
http:
  routers:
    feedgraph:
      rule: "Host(`feedgraph.example.com`)"
      entryPoints:
        - websecure
      service: feedgraph
      tls:
        certResolver: letsencrypt
  services:
    feedgraph:
      loadBalancer:
        servers:
          - url: "http://feedgraph:8789"
```

## 常用运维命令

```bash
docker ps --filter name=feedgraph --format "{{.Status}}"             # 期望 healthy
docker logs --tail 30 feedgraph                                      # 启动日志与定时计划
docker exec -w /app feedgraph python -m feedgraph token add mobile   # 生成阅读器令牌
```
