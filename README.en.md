# FeedGraph · Feeds in, curated digests out

[简体中文](README.md)

FeedGraph is a self-hosted RSS/Atom processing pipeline editor. Fetch feeds, extract full text, translate block-by-block, and bundle entries into periodic digests served as Atom, JSON Feed, and clean reader pages.

The core engine has **zero third-party dependencies** (Python ≥ 3.12 stdlib + `tomllib`; optional `trafilatura` / `magic-html` for `map.fulltext`) and a build-free vanilla JS canvas with a bilingual (Chinese / English) UI.

```
source.rss ──> filter.topn ──> map.fulltext ──> map.translate ──> reduce.merge ──> sink.rss
```

Every node in a graph is also a live feed endpoint (`/feed/<graph>/<node>.atom`), so you can inspect or subscribe at any stage without re-running the pipeline.

## Quick Start

```bash
uv sync                           # zero third-party deps for core
uv sync --extra fulltext          # optional: trafilatura + magic-html extractors
uv run feedgraph serve            # http://127.0.0.1:8789/
```

Configure LLM and translation endpoints in **Settings** (`Model Endpoints` / `Translation Endpoints`), or via `~/.config/feedgraph/config.toml` / environment variables (`FG_LLM_BASE`, `FG_LLM_KEY`, `FG_LLM_MODEL`, `FG_DEEPL_KEY`, `FG_BASE_URL`).

## CLI

```bash
uv run feedgraph user set alice           # enable auth (password >= 8 chars)
uv run feedgraph token add mobile         # mint a reader token (shown once)
uv run feedgraph run                      # run a graph once
uv run feedgraph cost                     # token & run stats per node
uv run feedgraph sources                  # source fetch health
uv run feedgraph opml import subs.opml    # import / export OPML
uv run feedgraph feed find https://...    # discover feeds from a webpage
```

## Development

```bash
uv run pytest -q
uv run ruff check .
node --check web/i18n.js && node --check web/ui.js && node --check web/app.js
tools/typecheck.sh
```

## License

[MIT](LICENSE) © Ink & Coin Studio
