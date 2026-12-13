FROM python:3.13-slim

# `map.fulltext` 默认使用自带的 lite（纯 stdlib）；以下两个可选抽取引擎按需预装：
#   trafilatura  多语种/语料最稳
#   magic-html   中文新闻与论坛版式更准
# 引擎其余部分零第三方依赖。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FG_ROOT=/app \
    TZ=UTC

WORKDIR /app

RUN pip install --no-cache-dir "trafilatura>=2.3.1" "magic-html>=0.1.8"

COPY feedgraph/ ./feedgraph/
COPY web/ ./web/
COPY glossary.toml ./

# 数据目录由 compose 挂卷；这里先建出来，裸跑 docker run 时也不会崩。
RUN mkdir -p /app/data /app/out

EXPOSE 8789

# 只探端口：鉴权开着时任何 HTTP 路径都可能 302/401，端口通就说明进程活着。
HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import socket,sys; s=socket.create_connection(('127.0.0.1',8789),3); s.close()"

# 绑 0.0.0.0 是给容器外/反代用的：cookie 与令牌会明文走出容器，
# 跨机器访问时前面一定要有 TLS 终结（或只在局域网用）。
CMD ["python", "-m", "feedgraph", "serve", "--host", "0.0.0.0", "--port", "8789"]
