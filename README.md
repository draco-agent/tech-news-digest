# Tech News Digest

> Automated tech news digest — 214 built-in sources, 6-source pipeline, one chat message to install.

**English** | [中文](README_CN.md)

[![Tests](https://github.com/draco-agent/tech-news-digest/actions/workflows/test.yml/badge.svg)](https://github.com/draco-agent/tech-news-digest/actions/workflows/test.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![ClawHub](https://img.shields.io/badge/ClawHub-tech--news--digest-blueviolet)](https://clawhub.com/draco-agent/tech-news-digest)
[![MIT License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## 💬 Install in One Message

Tell your [OpenClaw](https://openclaw.ai) AI assistant:

> **"Install tech-news-digest and send a daily digest to #tech-news every morning at 9am"**

That's it. Your bot handles installation, configuration, scheduling, and delivery — all through conversation.

More examples:

> 🗣️ "Set up a weekly AI digest, only LLM and AI Agent topics, deliver to Discord #ai-weekly every Monday"

> 🗣️ "Install tech-news-digest, add my RSS feeds, and send crypto news to Telegram"

> 🗣️ "Give me a tech digest right now, skip Twitter sources"

Or install via CLI:
```bash
clawhub install tech-news-digest
```

## 📊 What You Get

A quality-scored, deduplicated tech digest built from **214 built-in sources** plus **4 web search topics**:

| Layer | Sources | What |
|-------|---------|------|
| 📡 RSS | 91 feeds | OpenAI, arXiv, Google Research, Techmeme, HN, Interconnects, CoinDesk… |
| 🐦 Twitter/X | 76 KOLs | @karpathy, @simonw, @VitalikButerin, @sama, @deepseek_ai… |
| 🔍 Web Search | 4 topics | Tavily or Brave Search API with freshness filters |
| 🐙 GitHub | 47 repos | Releases from key projects (llama.cpp, vLLM, SGLang, LangGraph, MCP…) |
| 🗣️ Reddit | 13 subs *(opt-in)* | r/MachineLearning, r/LocalLLaMA, r/CryptoCurrency — needs OAuth, see below |

### Weekly editorial policy

Weekly reports keep an overview and configured topic chapters in configured order, normally LLM / AI Agent / Crypto / Frontier Tech. Aim for 2–4 substantial syntheses per topic (advisory), each 2–4 concise sentences connecting weekly progress, evidence and implications—not a headline concatenation or three-theme global summary. Retain empty required headings with honest coverage notes.

Caps, not quotas: **35 unique items / 10000 body characters excluding URL targets**, including evidence events within syntheses. Key releases ≤5 repositories (Chinese explanation ≤80 characters), projects ≤3, viewpoints/deep reading ≤4, optional next-week watch ≤3 pending releases/fixes/uncertainties. No forced experiments; factual claims need citations. Optional security/risk coverage is nonduplicative; urgent alerts go immediately after the overview. Daily policy and validator behavior are unchanged.

Follow [the authoritative prompt](references/digest-prompt.md) and [canonical template](references/templates/markdown.md). Validate weekly with `--mode weekly` and repeated `--topic-heading 'EXACT LOCALIZED HEADING'` arguments in configured order; unique-event counts, evidence quality and coverage-note honesty still need editorial review. All formats share one selection. Legacy cron quota/trend parameters remain superseded by mode policy; no schedule changes are required.

### Pipeline

```
       run-pipeline.py (~30s)
              ↓
  RSS ────────┐
  Twitter ────┤
  Web ────────┤── parallel fetch ──→ merge-sources.py
  GitHub ─────┤                          ↓
  GitHub Tr. ─┤              enrich-articles.py (opt-in)
  Reddit ─────┘                          ↓
              Quality Scoring → Dedup → Topic Grouping
                             ↓
               Discord / Email / PDF output
```

**Quality scoring**: priority source (+3, +2 more for priority RSS), multi-source cross-ref (+5 per extra source type), recency <24h (+2), Twitter engagement (+1/+2/+3/+5 by tier), Reddit score bonus (+1/+3/+5), already reported (-5).

## ⚙️ Configuration

- `config/defaults/sources.json` — 214 built-in sources (91 RSS, 76 Twitter, 47 GitHub) plus 13 opt-in Reddit
- `config/defaults/topics.json` — 4 topics with search queries & Twitter queries
- User overrides in `workspace/config/` take priority

### 🗣️ Enabling Reddit

The 13 Reddit sources ship **disabled**. Reddit returns HTTP 403 for its public
JSON endpoints when called from servers and datacenter IPs, and rate-limits the
`.rss` fallback, so without credentials the layer contributes nothing but noise
in the logs. To turn it on:

1. Create a script-type app at <https://www.reddit.com/prefs/apps>
2. Export `REDDIT_CLIENT_ID` and `REDDIT_CLIENT_SECRET`
3. Re-enable the sources in your workspace overlay:

```json
{
  "sources": [
    {"id": "reddit-localllama", "enabled": true},
    {"id": "reddit-machinelearning", "enabled": true}
  ]
}
```

## 🎨 Customize Your Sources

Works out of the box with the sources above — but fully customizable. Copy the defaults to your workspace config and override:

```bash
# Copy and customize
cp config/defaults/sources.json workspace/config/tech-news-digest-sources.json
cp config/defaults/topics.json workspace/config/tech-news-digest-topics.json
```

Your overlay file **merges** with defaults:
- **Patch** a built-in source by matching its `id` without `type` (e.g. `{"id": "...", "enabled": true}`) — only the given fields change
- **Replace** a built-in source by matching its `id` with a full definition including `type`
- **Add** new sources with a unique `id` — appended to the list
- **Disable** a built-in source — set `"enabled": false` on the matching `id`

```json
{
  "sources": [
    {"id": "my-blog", "type": "rss", "name": "My Blog", "enabled": true, "priority": false, "url": "https://myblog.com/feed", "topics": ["llm"]},
    {"id": "openai-blog", "enabled": false}
  ]
}
```

No need to copy the entire file — just include what you want to change.

## 🔧 Environment Variables

All environment variables are optional. The pipeline runs with whatever sources are available.

```bash
# Twitter/X Backend (auto priority: getxapi > twitterapiio > official)
export GETX_API_KEY="..."        # GetXAPI
export TWITTERAPI_IO_KEY="..."   # twitterapi.io
export X_BEARER_TOKEN="..."      # Official X API v2
export TWITTER_API_BACKEND="auto"  # auto|getxapi|twitterapiio|xfeedapi|official
# Web Search
export TAVILY_API_KEY="tvly-xxx"   # Tavily Search API
export BRAVE_API_KEYS="k1,k2,k3"   # Brave Search API keys (comma-separated for rotation)
export BRAVE_API_KEY="..."         # Single Brave key
export WEB_SEARCH_BACKEND="auto"   # auto|brave|tavily
# GitHub
export GITHUB_TOKEN="..."          # Optional. Without it, releases are read from
                                   # github.com/<repo>/releases.atom (no quota,
                                   # slightly coarser release notes)
# Reddit — required to enable the Reddit layer at all (see below)
export REDDIT_CLIENT_ID="..."      # Reddit app client ID
export REDDIT_CLIENT_SECRET="..."  # Reddit app client secret
export REDDIT_USERNAME="..."       # Optional, used only in the User-Agent string
# Other
export BRAVE_PLAN="free"           # Override Brave rate limit: free|pro
export TECH_NEWS_DIGEST_STATE_DIR="$HOME/.local/state/tech-news-digest"  # Cache & health history location
```

To use [XFeedAPI public timelines](https://xfeedapi.com/docs/user-timeline), set `XFEEDAPI_API_KEY` and select `--twitter-backend xfeedapi` in `run-pipeline.py` or `--backend xfeedapi` in `fetch-twitter.py`. You can also set `TWITTER_API_BACKEND=xfeedapi`. This metered provider requires explicit selection. The collector requests up to two pages per handle at one request every two seconds. Start with a few handles. Two pages for each of 76 handles can exceed the 180-second step timeout. For that workload, try `--step-timeout 420` in `run-pipeline.py`.

## 📦 Dependencies

### Core (required)

The skill requires Python 3.9+ and two optional dependencies for enhanced functionality:

```bash
pip install -r requirements.txt
# or
pip install feedparser>=6.0.0 jsonschema>=4.0.0
```

- **feedparser** — RSS/Atom feed parsing (fallback to regex if not installed)
- **jsonschema** — JSON Schema validation for config files

### Optional

```bash
pip install weasyprint
```

- **weasyprint** — Enables PDF report generation

## 📂 Repository

**GitHub**: [github.com/draco-agent/tech-news-digest](https://github.com/draco-agent/tech-news-digest)

## 🌟 Featured In

- [Awesome OpenClaw Use Cases](https://github.com/hesamsheikh/awesome-openclaw-usecases) — Community-curated collection of OpenClaw agent use cases

## 📄 License

MIT License — see [LICENSE](LICENSE) for details.
