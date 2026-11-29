# Configuration

<!-- Generated from backend/src/brzask/config/settings.py by `just env-example`. -->

brzask is configured with environment variables. With Docker Compose they go
in a `.env` file next to `compose.yaml`; [`.env.example`](https://github.com/tkabala/brzask/blob/main/.env.example)
lists all of them with their defaults, ready to copy.

Every secret can also be read from a file: set `<NAME>_FILE` to its path
instead of setting `<NAME>`. The compose file does this for the secrets
`brzask setup` writes to `./secrets`. Set a secret one way, not both.

Which models and endpoints to use is described in [Providers](providers.md).

## Database

Postgres 17 with the pgvector extension.

| Variable | Default | Description |
|---|---|---|
| `DB_HOST` | `localhost` | Postgres host. |
| `DB_PORT` | `5432` | Postgres port. |
| `DB_NAME` | `brzask` | Database name. |
| `DB_USER` | `brzask` | Database user. |
| `DB_PASSWORD` | required | Database password. |

## LLM

Any OpenAI-compatible chat completions API.

| Variable | Default | Description |
|---|---|---|
| `LLM_BASE_URL` | `https://openrouter.ai/api/v1` | Base URL of the OpenAI-compatible API (OpenRouter, Ollama, ...). |
| `LLM_MODEL` | `deepseek/deepseek-v4-flash` | Model used for ranking and selection. |
| `LLM_API_KEY` | secret | API key; leave empty for local servers. |
| `LLM_REASONING_EFFORT` | `medium` | How much the model thinks before answering (reasoning_effort). Left to them, OpenRouter's providers of one model differ: some answer the ranking at once, with a less steady order. Empty leaves it to the provider; set it empty for a model without reasoning, whose API may reject the field. |
| `LLM_TIMEOUT_SECONDS` | `300` | How long one request may take; ranking prompts are long. |

## Embeddings

Any OpenAI-compatible /embeddings API.

| Variable | Default | Description |
|---|---|---|
| `EMBEDDING_BASE_URL` | (none) | Base URL of the embeddings API; defaults to LLM_BASE_URL. |
| `EMBEDDING_MODEL` | `google/gemini-embedding-001` | Embedding model; `brzask reembed` moves stored vectors to another one. |
| `EMBEDDING_API_KEY` | secret | API key; defaults to LLM_API_KEY. |

## Judgements

Short typed questions (yes/no, one of a set, a level) about articles.

| Variable | Default | Description |
|---|---|---|
| `JUDGE_BACKEND` | `system-one` | system-one (a System One model such as Jev or d1) or llm (the chat model answers in JSON; works with local servers). |
| `JUDGE_MODEL` | (none) | Model with its author prefix; defaults to typesafe/jev-1.13 for system-one and to LLM_MODEL for llm. |
| `JUDGE_BASE_URL` | (none) | Base URL of the API; defaults to LLM_BASE_URL. |
| `JUDGE_API_KEY` | secret | API key; defaults to LLM_API_KEY. |

## Fetching feeds and the pages they link to

| Variable | Default | Description |
|---|---|---|
| `ALLOWED_PRIVATE_NETWORKS` | (none) | Comma-separated private networks (e.g. 192.168.1.0/24) that feeds and article pages may be fetched from. Every other non-public address (loopback, LAN, link-local, cloud metadata) is refused, so a feed on your own network, or one served by another container of the same compose project (usually inside 172.16.0.0/12), needs its network listed here. |
| `FETCH_PROXY` | secret | Proxy for every fetch of a third-party site (feeds, article pages, robots.txt), e.g. http://proxy.lan:3128 or socks5://user:password@proxy.lan:1080; only http:// and socks5:// proxies are supported (not https://). brzask still resolves each host and refuses non-public addresses itself, then asks the proxy for a tunnel to the checked IP address, so the proxy must allow CONNECT to ports 80 and 443. YouTube captions go through it too, asked for by host name. Services you configure (LLM, embeddings, search, extraction services, notifications) are always reached directly. Empty: no proxy. |

## Article text extraction

| Variable | Default | Description |
|---|---|---|
| `EXTRACTORS` | `feed,trafilatura,jina` | Extractors tried in order; the feed snippet is the final fallback. YouTube videos are read from their captions before any of them. |
| `JINA_API_KEY` | secret | Jina Reader API key; optional, raises rate limits. |
| `FIRECRAWL_BASE_URL` | `https://api.firecrawl.dev/` | Firecrawl API URL; change it for a self-hosted instance. |
| `FIRECRAWL_API_KEY` | secret | Firecrawl API key; required for the hosted service. |
| `CRAWL4AI_BASE_URL` | (none) | Crawl4AI server URL; required when crawl4ai is enabled. |
| `CRAWL4AI_API_TOKEN` | secret | Crawl4AI API token; its server accepts outside connections only with one. |

## Web search used by source discovery

| Variable | Default | Description |
|---|---|---|
| `WEB_SEARCH` | (none) | searxng, llm-online (recommended with OpenRouter) or brave; empty turns source discovery off. |
| `SEARXNG_URL` | (none) | SearXNG instance URL (JSON format must be enabled). |
| `BRAVE_API_KEY` | secret | Brave Search API key. |
| `WEB_SEARCH_MODEL` | `perplexity/sonar` | Online model used by llm-online, through the LLM API. |

## Authentication for the web UI and API

| Variable | Default | Description |
|---|---|---|
| `AUTH_MODE` | `password` | password, header (trust a reverse proxy) or none (no login, local use only). |
| `AUTH_PASSWORD_HASH` | secret | Argon2 hash of the first admin's password (mode=password); read at start only while no user has a password, so later changes are ignored. |
| `AUTH_SESSION_SECRET` | secret | Random string of at least 32 characters that signs CSRF tokens and article links. |
| `AUTH_COOKIE_SECURE` | `auto` | Mark the session cookie Secure (sent over HTTPS only): auto when the request came over HTTPS, directly or as X-Forwarded-Proto from TRUSTED_PROXIES; true always; false never. |
| `AUTH_HEADER` | `Remote-User` | Header with the user name (mode=header). |
| `TRUSTED_PROXIES` | (none) | Comma-separated proxy addresses or networks allowed to set the header. |

## HTTP server of `brzask api`

| Variable | Default | Description |
|---|---|---|
| `API_HOST` | `127.0.0.1` | Address to listen on; 0.0.0.0 for all. |
| `API_PORT` | `8000` | Port to listen on. |
| `API_WEB_DIR` | (none) | Directory of the built web app (frontend/dist) to serve at /; empty serves the API only. |
| `BASE_URL` | (none) | Public address brzask is served at, e.g. https://home.example/brzask/; sets the path prefix, open and feed links and the cookie path. Empty: served at the root, links follow the request. |

## Pipeline schedule for the worker

'HH:MM' runs daily, '<mon..sun> HH:MM' weekly, 'off' never.

| Variable | Default | Description |
|---|---|---|
| `DIGEST_AT` | `07:00` | When the daily digest is built. |
| `REVIEW_AT` | `mon 07:30` | When sources are reviewed. |
| `VISITED_AT` | `mon 07:45` | When opened links are checked for new sources. |
| `DISCOVERY_AT` | `mon 08:00` | When new sources are searched for. |
| `TZ` | `UTC` | Time zone of the schedule and digest dates. |

## Digest output

| Variable | Default | Description |
|---|---|---|
| `DIGEST_LANGUAGE` | `en` | Language of digest titles and summaries. |
| `DIGEST_RANKING` | `llm` | llm (the LLM orders the pool) or judge (each article scored on several dimensions by JUDGE_BACKEND, weighted in code). |
| `DIGEST_DEDUPLICATION` | `judge` | judge (JUDGE_BACKEND decides same-day pairs in the grey zone; the threshold if it fails) or threshold (an adaptive similarity threshold). |

## Spending limits

| Variable | Default | Description |
|---|---|---|
| `LLM_BUDGET_DAILY_USD` | (none) | Spending limit per day in USD for paid API calls (LLM, embeddings, judge, web search) as providers report them; checked when a run starts. When reached, the digest ranks without the LLM and skips the dedup judge, and discovery is skipped. Empty: no limit. |
| `LLM_BUDGET_MONTHLY_USD` | (none) | Spending limit per calendar month in USD, counted and applied like LLM_BUDGET_DAILY_USD. Empty: no limit. |
| `AGENT_RUNS_PER_DAY` | `10` | Runs (dry digests, replays, real runs) agents may start over MCP per day, all tokens together, whatever the spending limits; 0: none. |

## Notifications

Digest ready and pipeline failed, nothing else.

| Variable | Default | Description |
|---|---|---|
| `NOTIFY_URLS` | secret | Apprise URLs to send the two notifications to (digest ready, pipeline failed), separated by spaces or commas, e.g. ntfys://ntfy.sh/my-topic. Empty: no notifications. |

## Logging

| Variable | Default | Description |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Minimum level: DEBUG, INFO, WARNING or ERROR. |
| `LOG_FORMAT` | `auto` | json (one object per line), console (readable) or auto (console on a TTY). |

## Traces, metrics and error reports

All off unless configured.

| Variable | Default | Description |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | (none) | OTLP/HTTP collector URL; traces and metrics are sent only when set. |
| `OTEL_SERVICE_NAME` | `brzask` | Service name in traces. |
| `SENTRY_DSN` | secret | Sentry DSN; errors are reported only when set. |
| `SENTRY_ENVIRONMENT` | `production` | Environment name attached to Sentry reports. |
