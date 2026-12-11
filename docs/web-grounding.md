# Web grounding: cheap structured search plus question-focused fetch

Status: research and working prototype (2026-12-01). The new tools are behind
`WEB_GROUNDING_ENABLED` and off by default. `console_web_search` is unchanged.

## Recommendation

1. **Search snippets first, then fetch selectively.** This is the pattern cheap hosted assistants
   use.
   - The agent sends one `console_web_query` with every query the task needs, run in parallel.
     It gets back dated results with the real source URLs.
   - It then sends one `console_web_fetch` for the few pages worth reading, with the question that
     decides what to keep from each page.
   - Two tool calls per task replace the 4–14 grounded-model completions measured before.
2. **Search through the model gateway's unified search API** (`POST /v1/search/{tool}`).
   - It ships in open-source LiteLLM and works on both v1.103 and v1.111; see
     [LiteLLM's search API](#litellms-search-api).
   - The backend and its API key live in the gateway config, next to the models. This follows the
     same provider-per-feature pattern as ADR-0018, and a search's cost reaches the usage records
     like a model call's.
3. **Default backend: a Perplexity Search API key, with Brave Search as the A/B alternative.**
   - Both run their own index and return a date per result.
   - Both take a country, a language and a freshness window, so CH, `de` and the last 30 days work.
   - Both list at $5 per 1,000 requests; Perplexity's "fast" tier is $1. LiteLLM's response format
     is Perplexity's.
   - If EU data residency is a hard requirement, use Linkup (Paris, DPA, zero retention).
   - Do not use these in production:
     - SearXNG: the measurement below shows its upstream engines suspend it.
     - Google-scraping APIs: legal risk.
     - Google Custom Search: closed to new customers.
     - Bing Search API: retired.
4. **Fetch and extract in-process**, with no third-party service:
   - trafilatura for main content, title, date and canonical URL;
   - pypdf for PDFs;
   - BM25 passage selection, with an optional re-rank by the gateway's embedding model;
   - all of it behind a strict SSRF guard.

   JavaScript-only pages are the gap. They come back as `empty`; a rendering sidecar is a
   follow-up.

**Estimated cost per news task, with the agent on the cheapest chat model:**

| Task | Today | New path | Main cost now |
|---|---|---|---|
| One company | $0.077 | $0.02–0.03 | model tokens |
| Five companies | $0.095 | $0.03–0.05 | model tokens |

- Search drops from 65–80% of the bill to 10–40%.
- Latency of the grounding calls drops from several serial model completions to about 0.3 s per
  search call and 0.5–2 s per fetch call (measured below).

What a human must buy or enable is listed [at the end](#what-a-human-must-do).

## The problem

`console_web_search` runs a separate, tool-free completion against a model that searches on the
server (Gemini with Google Search grounding, through LiteLLM). An internal benchmark of a sales
"client news" agent, against a commercial hosted assistant, measured the following:

- **Cost.** It costs about $0.0156 per search: $14 per 1,000 grounded requests on Gemini 3, plus
  tokens. Agents called it 4–14 times per task, so search was 65–80% of a news task's cost. The
  whole task cost about 10× the hosted assistant's run.
- **Output.**
  - It returns **undated prose**, so a news skill that discards undated items found nothing.
  - Its sources are opaque `vertexaisearch…/grounding-api-redirect/…` links titled only with the
    domain, so the agent cannot cite or open them.
- **Billing.** Search cost was missing from the conversation's usage rows.

Fetching a page went through a third-party fetch provider's MCP server behind the commercial tool
gateway.

## Research (checked 2026-12-01)

Prices are list prices from the vendors' pages. Verify them at purchase.

### Search APIs

| Provider | $ / 1k requests | Date per result | Freshness / news | CH + `de` | Data handling, terms |
|---|---|---|---|---|---|
| **Perplexity Search API** (own index) | $5; **fast $1**. Up to 5 queries per request, billed once | `date` and `last_updated` | `search_recency_filter` hour…year, date ranges, up to 200 domains | `country=CH`, `search_language_filter` | Zero retention is documented for the Sonar API; for the Search API it is unverified |
| **Brave Search API** (own index, 30B+ pages) | $5 ($5/month free credit) | `page_age` / `age` | `/news/search` endpoint; `freshness` pd/pw/pm/py or a range | `country=CH`, `search_lang=de` | **Results may not be stored or cached** without a paid storage plan. Zero retention only on Enterprise |
| **Linkup** (Paris) | $5 standard, $50 deep | `publishedAt` | `fromDate` / `toDate`, domain filters | no country or language parameter documented | GDPR processor, DPA, zero retention; EU processing on Enterprise |
| **Parallel** | $5; turbo/fast $1 | `publish_date`, often null | unverified | unverified | "Hybrid zero retention" on its Scale plan; EU residency claimed for basic mode |
| **Exa** (own neural index) | $7 ($4 lite); contents $1 per 1k pages per type | `publishedDate` (estimated) | `category: news`, published-date range | `userLocation`; language unverified | Zero retention and DPA on the annual Growth plan |
| **Tavily** | $8 PAYG (1 credit; advanced 2); $5 at volume | `published_date` (beta) | `topic=news`, `time_range`, dates | `country` boost does not combine with `topic=news` | Says zero retention is core; US company, transfers under SCCs |
| **You.com** | $5 | `page_age` | `freshness`, date range | `country`, `language` | Zero retention and DPA on Enterprise |
| **Serper / SerpAPI** (scrape Google) | $0.30–1 / $2–25 | SerpAPI's Google News engine | `tbs`, Google News | `gl=ch`, `hl=de` | Google sued SerpAPI in Dec 2025. Terms say nothing on AI use |
| **Kagi** | $12 | unverified | news vertical | unverified | unverified |
| **Google Custom Search JSON API** | $5 | – | – | – | **Closed to new customers**; existing customers must move by 2027-01-01 |
| **Bing Search API** | – | – | – | – | **Retired 2025-08-11.** "Grounding with Bing" costs $14 per 1k and returns summaries, not result pages |
| **SearXNG** (self-hosted) | infrastructure only | depends on the engine | depends on the engine | `language=de-CH` | Scrapes engines whose terms forbid it. **Measured below: engines suspend it within minutes** |
| *Gemini grounding (today)* | $14 per 1k grounded requests, plus tokens | none | – | – | – |
| *OpenAI web_search / Anthropic web_search* | $10 per 1k, plus tokens | Anthropic: `page_age` | – | `user_location` | – |

Latency, from a vendor benchmark (Parallel, July 2026, p50):

| Provider | p50 |
|---|---|
| Parallel turbo | 216 ms |
| Tavily ultra-fast | 357 ms |
| Exa instant | 361 ms |
| Brave | 430 ms |
| SerpAPI | 999 ms |

Treat these as vendor-reported.

Sources:
- [brave.com/search/api](https://brave.com/search/api/)
- [Brave API terms](https://api-dashboard.search.brave.com/terms-of-service)
- [Perplexity Search API reference](https://docs.perplexity.ai/api-reference/search-post)
- [Perplexity pricing](https://docs.perplexity.ai/docs/getting-started/pricing)
- [Linkup pricing](https://docs.linkup.so/pages/documentation/development/pricing)
- [parallel.ai/pricing](https://parallel.ai/pricing)
- [exa.ai/pricing](https://exa.ai/pricing)
- [Tavily API credits](https://docs.tavily.com/documentation/api-credits)
- [you.com/pricing](https://you.com/pricing)
- [serper.dev](https://serper.dev)
- [serpapi.com/pricing](https://serpapi.com/pricing)
- [kagi.com/api/pricing](https://kagi.com/api/pricing)
- [Custom Search JSON API overview](https://developers.google.com/custom-search/v1/overview)
- [Bing Search API retirement](https://learn.microsoft.com/en-us/lifecycle/announcements/bing-search-api-retirement)
- [Gemini pricing](https://aistudio.google.com/docs/pricing)
- [OpenAI pricing](https://developers.openai.com/api/docs/pricing)
- [Anthropic web search tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-search-tool)
- [Parallel latency comparison](https://parallel.ai/articles/best-fast-search-apis)

### How hosted assistants keep grounding cheap

- **OpenAI.** The `web_search` tool searches, then opens pages and finds text in them. Only the
  search carries a per-call fee. Page content is billed as tokens, sized by `search_context_size`.
  The open-weights reference browser in gpt-oss follows the same search → open → find steps.
- **Anthropic.** Search costs $10 per 1k; fetch costs tokens only.
  - Fetch is limited to URLs already in the conversation.
  - `max_content_tokens` caps each page.
  - "Dynamic filtering" trims content before it enters the context.
  - The fetcher honours robots.txt and refuses private addresses.
- **Perplexity.** Its index scores sub-document spans against the query and returns ranked
  snippets, so whole pages rarely need fetching.

Every one of them **searches first and cheaply, lets the model decide, then fetches a few pages
with a size cap.** None runs a model completion per search.

Sources:
- [OpenAI web search guide](https://developers.openai.com/api/docs/guides/tools-web-search)
- [github.com/openai/gpt-oss](https://github.com/openai/gpt-oss)
- [Anthropic web fetch tool](https://platform.claude.com/docs/en/agents-and-tools/tool-use/web-fetch-tool)
- [Perplexity's search API architecture](https://research.perplexity.ai/articles/architecting-and-evaluating-an-ai-first-search-api)

### Fetch and extraction

| Option | License | Notes |
|---|---|---|
| **trafilatura 2.x** | Apache-2.0 (GPL before v1.8) | Best F1 (0.926) in its 2026 benchmark of 990 pages. Returns title, date (via htmldate), site name and canonical URL. Pure Python. **Chosen.** |
| readability-lxml | Apache-2.0 | F1 0.853, no date |
| newspaper4k | MIT | F1 0.803, `publish_date`; single maintainer |
| Crawl4AI | Apache-2.0 with an attribution clause | Needs Playwright/Chromium; 2.2 GB image. Its `BM25ContentFilter` is the same idea as our passage step. Candidate for the JavaScript sidecar |
| Firecrawl (self-hosted) | **AGPL-3.0** | Five services (API, workers, Playwright, Redis, RabbitMQ, Postgres); the anti-bot engine is cloud only |
| Jina Reader | Apache-2.0 repo | Its ReaderLM-v2 model is CC-BY-NC |
| Hosted extract APIs | – | Parallel or Exa $1 per 1k pages; Tavily Extract about $1.60 per 1k with query-ranked chunks. A fallback for blocked sites |
| PDF | pypdf (BSD, already a dependency) | Chosen. pypdfium2 (Apache) is faster; PyMuPDF is AGPL; docling is a sidecar candidate for scanned PDFs |

Sources:
- [trafilatura evaluation](https://trafilatura.readthedocs.io/en/latest/evaluation.html)
- [Crawl4AI](https://github.com/unclecode/crawl4ai)
- [Firecrawl self-hosting](https://github.com/firecrawl/firecrawl/blob/main/SELF_HOST.md)
- [jina-ai/reader](https://github.com/jina-ai/reader)
- [Tavily Extract](https://docs.tavily.com/documentation/api-reference/endpoint/extract.md)
- [Exa pricing](https://exa.ai/docs/reference/pricing.md)

**Choosing the passages.** There are three options:

- **BM25 over paragraph chunks.** Free, and takes microseconds.
- **Embedding re-rank.** One gateway call per fetch, all pages batched.
- **A small-LLM "extract" step.** The best quality, but it costs a model call and seconds per page.

The prototype defaults to BM25 and makes the embedding re-rank a setting. No published
head-to-head comparison exists for web pages. Common practice is chunks of 200–500 tokens and the
top 3–8 per page.

**SSRF.** The OWASP SSRF cheat sheet says:

- resolve the host, validate every address, and connect to the validated address;
- re-validate on every redirect hop;
- normalise IPv4-mapped and NAT64 addresses;
- block the metadata service.

Python's `ipaddress.is_global` was fixed in 3.12.4 (CVE-2024-4032). Advocate, the old
`requests` guard, has been archived since 2023.

**robots.txt.** OpenAI's ChatGPT-User and Perplexity-User may ignore robots.txt for
user-initiated fetches. Anthropic's Claude-User honours it. The prototype honours it, for the
product token `Nannos-User`.

### LiteLLM's search API

Verified against the images, not only the docs:

- **Endpoint.** `POST /v1/search/{search_tool_name}` exists in **v1.103.0 and v1.111.1**.
  `GET /v1/search/tools` lists each tool with its `search_provider`.
- **Backends.** Perplexity, Tavily, Parallel, Exa, Brave, Google PSE, DataForSEO, Firecrawl,
  SearXNG, Linkup, DuckDuckGo, SearchAPI, Serper, You.com and others. v1.111 adds DeepSeek and xAI.
- **Response.** Perplexity's format: `results[{title, url, snippet, date, last_updated}]`.
- **Parameters.**
  - The unified ones are `max_results`, `search_domain_filter`, `country` and
    `max_tokens_per_page`.
  - Any other parameter is passed to the backend unchanged. This is how the prototype sends each
    backend its own freshness and language names.
  - The SearXNG adapter ignores `max_results`, so the prototype truncates.
- **Access.** A key may call any search tool unless its `object_permission.search_tools`
  restricts it, so console-backend's application key works.
- **Cost.** LiteLLM prices a call per query from the cost map:
  - Perplexity, Parallel and Exa: $0.005;
  - Tavily: $0.008;
  - Serper: $0.001;
  - SearXNG: $0.

  A search response has no token usage, so **Nannos's proxy cost logger dropped every search
  record.** This branch fixes that; see the design section.
- **Tested end to end** on both versions against a local SearXNG. The paid adapters were not
  exercised, because no accounts were created.

## Design (as prototyped)

```
agent ──console_web_query(queries[], freshness, country, language, sites, news)──▶ console-backend
        └─ per query, in parallel: POST gateway /v1/search/{tool} ─▶ LiteLLM ─▶ backend (key in gateway)
           merge, dedupe by canonical URL, interleave by rank, re-apply freshness, cap snippets
agent ──console_web_fetch(urls[], question, max_chars_per_url)──▶ console-backend
        └─ per URL, in parallel, under a deadline: robots.txt → guarded GET (redirects by hand)
           → trafilatura / pypdf → chunks → BM25 (+ embedding re-rank) → passages within budget
```

### Code

All of it is in `packages/console-backend/console_backend/services/web_grounding/`:

| File | Content |
|---|---|
| `search.py` | Providers, date normalisation, fan-out |
| `fetch.py` | The fetcher |
| `extract.py` | HTML and PDF extraction |
| `passages.py` | Passage selection |
| `ssrf.py` | The guard |

The tools themselves are in `routers/web_grounding_mcp_tools.py`.

### Provider per deployment

`WEB_SEARCH_PROVIDER` takes one of two values:

- **`litellm`** (default): the search tool is named by `WEB_SEARCH_TOOL`. Its backend is read from
  `/v1/search/tools`, or set with `WEB_SEARCH_BACKEND`.
- **`searxng`**: called directly, for development.

Adding a direct adapter means implementing one `search(query, options)` method.

### Dates

- Search dates are normalised to `YYYY-MM-DD`. A dated result outside the freshness window is
  dropped; an undated one is kept and counted.
- On fetch, the page's own structured publication date comes first: JSON-LD `datePublished`,
  article and Open Graph meta tags, or `<time itemprop=datePublished>`.
- Then trafilatura's date is used, and future dates are discarded.
- Structured dates come first because htmldate prefers a date in the URL. A week-ahead calendar
  published on 1 December under `…-01-12-2026-08-12-2026` was dated 12 August.

### SSRF guard

1. **URL policy.**
   - Only http and https, on ports 80 and 443 (configurable).
   - No credentials in the URL.
   - No internal names: `localhost`, `*.internal`, `*.svc`, `*.cluster.local`, `*.local`,
     single-label hosts and metadata names.
   - No IP literal that is not global, including `inet_aton` forms such as `2130706433` and
     `0177.0.0.1`.
2. **Redirects** are followed by hand, at most 5, and every hop is re-checked.
3. **Connect-time pinning.**
   - An httpcore network backend resolves the name once and refuses if **any** address is not
     global. It unwraps IPv4-mapped, NAT64, 6to4 and Teredo addresses first, because
     `64:ff9b::a9fe:a9fe` reports `is_global=True`.
   - It then connects to the validated address.
   - TLS still verifies the host name and sends it as SNI.
   - Environment proxies are ignored.
4. **Limits.**
   - A 5 MB cap, enforced while streaming decoded bytes.
   - Only HTML, text and PDF are accepted.
   - Each page has its own deadline (8 s by default).

Tests include a real loopback server that a public-looking name resolves to (DNS rebinding); the
fetch must be refused before any byte reaches it.

Defence in depth belongs in the network: a NetworkPolicy that denies console-backend egress to
cluster and VPC ranges and to the metadata address.

### Caching

| What | Kept for | Key |
|---|---|---|
| Extracted pages | 15 min | canonical URL |
| Search runs | 10 min | queries + filters |
| robots.txt | 1 h | origin |

Set `WEB_SEARCH_CACHE_TTL_SECONDS=0` when the backend's terms forbid storing results (Brave).

### Billing

- console-backend forwards the caller's attribution (user, conversation, sub-agent) on the
  gateway call.
- The proxy's cost logger now books a search call as `search_requests: 1`, on the search tool's
  name and backend.
- A rate card prices it; see the steps at the end.
- Fetches are local and carry no fee.

### Tool visibility

- With grounding off, both new tools are hidden from MCP `tools/list` and from the console's tool
  catalogue.
- `WEB_GROUNDING_HIDE_LEGACY_SEARCH=true` hides `console_web_search` while the new tools are on.
  Its endpoint keeps answering agents that already whitelist it.
- The orchestrator auto-includes both new tools; they appear only where they are listed.

### Tool-description overhead

The two schemas plus descriptions are about 3,300 characters (about 830 tokens). The old tool's
are about 750. That adds roughly 650 tokens per model call when both new tools replace the old
one.

## Measurements (local, 2026-12-01)

### Setup

- LiteLLM v1.111.1 in front of a self-hosted SearXNG, on one workstation IP.
- Live public pages, fetched with the guard on.
- `scripts/web_grounding_bench.py` replays three news-style tasks as the two tool calls a
  well-behaved agent makes:
  - one company (2 queries);
  - five companies (5 queries);
  - meeting prep (2 queries).
- It fetches at most 2 results per query and at most 8 pages per task.
- 18 task runs: the benchmark's own companies, then neutral example companies.

This measures the tools, not an agent's answer. See [What is still open](#what-is-still-open).

### Results

| Measure | Result |
|---|---|
| Tool calls per task | 2, versus 4–14 grounded completions before |
| Provider requests per task | the number of queries: 2, 5 or 2 |
| Search call latency (all queries in parallel) | median **277 ms**, max 1.8 s (cold) |
| Fetch call latency (4–8 pages in parallel) | median **604 ms**, p90 2.1 s, max 6.4 s (cold, first run) |
| Per page | median 281 ms, p90 694 ms |
| Page outcomes (96 fetches) | 78 ok, 11 error (HTTP 403/410: bot walls and removed pages), 6 empty (JavaScript shells), 1 refused by robots.txt |
| **Pages read that carry a publication date** | **78 of 78** (many pages repeat across runs) |
| Results dated at search level | 48–62% while SearXNG's news engines answered; **0%** once they were suspended (Bing News sends no dates) |
| Result relevance (names the company) | 60–95% with all engines; 100% on Bing News alone |
| Characters to the agent per task | search 3–12k, fetch 7–14k, total 10–26k (about 3–7.5k tokens) |
| Page text in, passages out | 252k in, 122k out over all runs; news pages are short, so selection saves most on long pages (47k in, 5k out on one task) |

**SearXNG is not a production backend.** After about ten queries from one address, its news
engines were suspended:

- Brave News: "too many requests";
- DuckDuckGo News: "access denied";
- Google News: a CAPTCHA.

A restart did not help. Only Bing News kept answering, without dates.

Two more SearXNG behaviours:

- It also drops every engine without time-range support when `time_range` is set. The prototype
  therefore omits it for news and filters on the engines' own dates.
- It is fine for development and tests. A paid backend is what makes search dates reliable.

**The previous path, for comparison** (from the internal benchmark):

| Task | Grounded searches | Search cost | Wall time |
|---|---|---|---|
| One company | 4–6 | $0.062–0.094 | 83 s (whole task) |
| Five companies | 5–14 | $0.078–0.213 | 103 s (whole task) |

- Each search is a full model completion with server-side search.
- The results were undated, with opaque links.
- That tool's latency was not measured separately here.

## Cost model per task

**Formula:** cost = provider requests × price + fetches × compute + tool-output tokens × input
price × reads + extra schema tokens.

Assumptions (the model prices are the benchmark's cheapest chat model, $0.11 per M input tokens):

- **Provider requests:** one company 2–3 queries; five companies 5–8 queries. The range allows for
  one refining round.
- **Fetch compute:** self-hosted, a few hundred milliseconds of light CPU per page. Below $0.0001
  per task.
- **Tool output:** 3–7.5k tokens, read by about 2 later model calls (no cache): $0.0007–0.0017.
- **Extra schema tokens:** about 650 × 5 calls: about $0.0004.
- **Other model tokens:** as measured in the benchmark without search: $0.015 for one company,
  $0.017 for five.

| Search backend | One company: search | One company: total | Five companies: search | Five companies: total |
|---|---|---|---|---|
| **Today** (Gemini grounding, 4–6 or 5–14 calls) | $0.062–0.094 | **$0.077** (measured) | $0.078–0.213 | **$0.095** (measured) |
| Brave, $5 per 1k | $0.010–0.015 | ≈ $0.027–0.032 | $0.025–0.040 | ≈ $0.044–0.059 |
| Perplexity Search, $5 per 1k | $0.010–0.015 | ≈ $0.027–0.032 | $0.025–0.040 | ≈ $0.044–0.059 |
| Perplexity fast, Parallel turbo, Serper: $1 per 1k | $0.002–0.003 | ≈ $0.018–0.020 | $0.005–0.008 | ≈ $0.024–0.027 |
| SearXNG (self-hosted, unreliable) | about $0 | ≈ $0.017 | about $0 | ≈ $0.019 |
| *Hosted extract instead of local fetch* | +$0.004–0.008 | | | |

**Notes:**

- Batching up to 5 queries into one Perplexity request, billed once, would make the five-company
  search cost a single request. That is a follow-up.
- The hosted assistant ran these tasks for roughly $0.006–0.024. After this change, the rest of the
  gap is the orchestration call and model tokens, not search.

## What a human must do

1. **Choose and buy a search backend.**
   - Default: a Perplexity API account with the Search API, which bills per request.
   - Alternative: a Brave Search API plan.
   - If EU processing is required: a Linkup plan.
   - Legal should review the terms on storing and caching results, the DPA and zero retention,
     and the processing location.
   - Brave's terms forbid storing results unless a storage plan is bought.
2. **Gateway config.** Put the key in the gateway's secret store and add a search tool:

   ```yaml
   search_tools:
     - search_tool_name: web-search
       litellm_params:
         search_provider: perplexity      # or brave, linkup, …
         api_key: os.environ/PERPLEXITY_API_KEY
   ```

   Deploy the proxy image with the cost-logger change before enabling the tools.
3. **Rate card.**
   - Provider: the backend (`perplexity`).
   - Model: `web-search`.
   - Unit: `search_requests`.
   - Price per million: the price per 1k × 1,000. At $5 per 1k, that is 5,000.
4. **console-backend config.** Set:
   - `WEB_GROUNDING_ENABLED=true`
   - `WEB_SEARCH_PROVIDER=litellm`
   - `WEB_SEARCH_TOOL=web-search`
   - `WEB_GROUNDING_HIDE_LEGACY_SEARCH=true`, once agents have moved
   - `WEB_SEARCH_CACHE_TTL_SECONDS=0`, if the backend's terms require it

   Optionally `WEB_FETCH_RERANK=embeddings`, which uses the default embedding model.
5. **Network.**
   - console-backend needs egress to the internet on 80/443 for fetches.
   - Add a NetworkPolicy that denies its egress to cluster and VPC ranges and to the metadata
     address.
6. **Skills and agents.**
   - Whitelist `console_web_query` and `console_web_fetch` on the agents that search.
   - Change the news skill's search step so that it:
     - searches every client in one call with a 30-day window;
     - opens only dated, relevant candidates;
     - cites url + date.
   - Under the benchmark's fairness rules, the same skill text goes to both runtimes.
7. **Re-run the benchmark** with nothing else changed, 5 runs per task, and compare cost, latency
   and the judge's sourcing score.

## What is still open

- **Answer quality has not been measured.** These are tool measurements; the agent's answer
  quality has not been judged. The benchmark re-run (step 7) is the test.
- **The paid adapters are untested live.** The prototype's request mapping for Brave, Perplexity,
  Tavily, Exa and You.com is unit-tested; LiteLLM's adapters were only read, not called. The first
  live call should be checked for the date field and the freshness parameter.
- **JavaScript pages.** 6 of 96 page fetches were JavaScript shells. A rendering sidecar (Crawl4AI
  or bare Playwright) needs its own egress policy, because a browser cannot use the pinned-address
  client. Alternatively, fall back to a hosted extract API for `empty` and `error` pages.
- **Fetch only URLs the agent was given.** Anthropic's fetcher only opens URLs already in the
  conversation, which blocks prompt-injection exfiltration through query strings. console-backend
  does not see the conversation; a per-user cache of recently returned search URLs could serve as
  the allow-list.
- **Batched requests.** Perplexity bills one request for up to 5 queries, and LiteLLM accepts a
  list query. Grouping a call's queries into one request needs per-query attribution of the
  results.
- **The console's admin views.** The System Status row and the admin "Search Provider" picker
  still describe only the grounded-model search.
