# Tech News Digest

> 自动化科技资讯汇总 — 214 个内置数据源，6 层管道，一句话安装。

[English](README.md) | **中文**

[![Tests](https://github.com/draco-agent/tech-news-digest/actions/workflows/test.yml/badge.svg)](https://github.com/draco-agent/tech-news-digest/actions/workflows/test.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![ClawHub](https://img.shields.io/badge/ClawHub-tech--news--digest-blueviolet)](https://clawhub.com/draco-agent/tech-news-digest)
[![MIT License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

## 💬 一句话安装

跟你的 [OpenClaw](https://openclaw.ai) AI 助手说：

> **"安装 tech-news-digest，每天早上 9 点发科技日报到 #tech-news 频道"**

搞定。Bot 会自动安装、配置、定时、推送——全程对话完成。

更多示例：

> 🗣️ "配置一个每周 AI 周报，只要 LLM 和 AI Agent 板块，每周一发到 Discord #ai-weekly"

> 🗣️ "安装 tech-news-digest，加上我的 RSS 源，发送科技新闻到 Telegram"

> 🗣️ "现在就给我生成一份科技日报，跳过 Twitter 数据源"

或通过 CLI 安装：
```bash
clawhub install tech-news-digest
```

## 📊 你会得到什么

基于 **214 个内置数据源** + **4 个 Web 搜索主题** 的质量评分、去重科技日报：

| 层级 | 数量 | 内容 |
|------|------|------|
| 📡 RSS | 91 个订阅源 | OpenAI、arXiv、Google Research、Techmeme、HN、Interconnects、CoinDesk… |
| 🐦 Twitter/X | 76 个 KOL | @karpathy、@simonw、@VitalikButerin、@sama、@deepseek_ai… |
| 🔍 Web 搜索 | 4 个主题 | Tavily 或 Brave Search API + 时效过滤 |
| 🐙 GitHub | 47 个仓库 | 关键项目的 Release 跟踪（llama.cpp、vLLM、SGLang、LangGraph、MCP…） |
| 🗣️ Reddit | 13 个子版块 *(默认关闭)* | r/MachineLearning、r/LocalLLaMA、r/CryptoCurrency — 需配置 OAuth，见下文 |

### 周报编排规则

周报保留概览与按配置顺序排列的主题章节，通常为 LLM / AI Agent / Crypto / 前沿科技。每个主题建议 2–4 条实质综合，每条用 2–4 句串联一周进展、具体证据和影响/局限；不是标题拼接，也不再限制全文仅三个主题。必需章节即使没有合格内容也保留标题，并诚实说明无更新或采集受限。

**全文最多 35 个独立条目、10000 字符（不计 URL 目标）**，包括综合条目内引用的独立事件；这是上限，不是配额。关键发布最多 5 个仓库（中文解释仍限 80 字符），项目发现最多 3 项，观点与深度阅读合计最多 4 项；可选“下周关注”最多 3 项待发布、待修复或未决问题，不强制设计实验，事实性判断必须有来源。安全/风险可单列，紧急警报放在概览之后，全篇不得重复。日报规则及校验行为保持不变。

以[权威提示词](references/digest-prompt.md)和[统一模板](references/templates/markdown.md)为准。周报校验使用 `--mode weekly`，按配置顺序逐一附加 `--topic-heading '实际本地化标题'`；独立事件数、证据质量与覆盖说明真实性仍须人工审核。所有格式采用同一内容选择；旧 cron 配额和额外趋势参数继续由模式规则覆盖，无须改动调度。

### 数据管道

```
       run-pipeline.py (~30秒)
              ↓
  RSS ─┐
  Twitter ─┤
  Web ─────┤── 并行采集 ──→ merge-sources.py
  GitHub ──┤
  Reddit ──┘
              ↓
  质量评分 → 去重 → 主题分组
              ↓
    Discord / 邮件 / PDF 输出
```

**质量评分**：优先级源 (+3，优先级 RSS 再 +2)、多源交叉验证 (每多一种源类型 +5)、24 小时内 (+2)、Twitter 互动度 (分档 +1/+2/+3/+5)、Reddit 热度加分 (+1/+3/+5)、已报道过 (-5)。

## ⚙️ 配置

- `config/defaults/sources.json` — 214 个内置数据源（91 RSS、76 Twitter、47 GitHub），另有 13 个可选启用的 Reddit
- `config/defaults/topics.json` — 4 个主题，含搜索查询和 Twitter 查询
- 用户自定义配置放 `workspace/config/`，优先级更高

### 🗣️ 启用 Reddit

13 个 Reddit 数据源**默认关闭**。Reddit 对服务器和机房 IP 的公开 JSON 接口一律返回
HTTP 403，`.rss` 兜底路径也会被限流，未配置凭据时这一层只会在日志里刷错误。启用方式：

1. 在 <https://www.reddit.com/prefs/apps> 创建 script 类型应用
2. 设置 `REDDIT_CLIENT_ID` 和 `REDDIT_CLIENT_SECRET`
3. 在 workspace 覆盖配置里重新启用：

```json
{
  "sources": [
    {"id": "reddit-localllama", "enabled": true},
    {"id": "reddit-machinelearning", "enabled": true}
  ]
}
```

## 🎨 自定义数据源

上述数据源开箱即用，也可自定义。将默认配置复制到 workspace 并覆盖：

```bash
# 复制并自定义
cp config/defaults/sources.json workspace/config/tech-news-digest-sources.json
cp config/defaults/topics.json workspace/config/tech-news-digest-topics.json
```

你的配置文件会与默认配置**合并**：
- **修补**：`id` 匹配且不含 `type` 时（如 `{"id": "...", "enabled": true}`），只修改给出的字段
- **替换**：`id` 匹配且包含 `type` 的完整定义会替换默认源
- **新增**：使用新的 `id` 即可添加自定义源
- **禁用**：对匹配的 `id` 设置 `"enabled": false`

```json
{
  "sources": [
    {"id": "my-blog", "type": "rss", "name": "My Blog", "enabled": true, "priority": false, "url": "https://myblog.com/feed", "topics": ["llm"]},
    {"id": "openai-blog", "enabled": false}
  ]
}
```

不需要复制整个文件——只写你要改的部分。

## 🔧 环境变量

```bash
# Twitter/X 后端（自动优先级：getxapi > twitterapiio > official）
export GETX_API_KEY="..."        # GetXAPI
export TWITTERAPI_IO_KEY="..."   # twitterapi.io
export X_BEARER_TOKEN="..."      # Twitter/X 官方 API v2
export TWITTER_API_BACKEND="auto"  # auto|getxapi|twitterapiio|xfeedapi|official
# 网页搜索
export TAVILY_API_KEY="tvly-xxx"   # Tavily Search API
export BRAVE_API_KEYS="k1,k2,k3"   # Brave Search API 密钥（逗号分隔用于轮换）
export BRAVE_API_KEY="..."         # 单个密钥
export WEB_SEARCH_BACKEND="auto"   # auto|brave|tavily
# GitHub
export GITHUB_TOKEN="..."          # 可选。未设置时改用 github.com/<repo>/releases.atom
                                   # （不消耗 API 配额，Release 摘要略粗）
# Reddit — 不配置则 Reddit 这一层无法工作（见下文）
export REDDIT_CLIENT_ID="..."      # Reddit 应用 client ID
export REDDIT_CLIENT_SECRET="..."  # Reddit 应用 client secret
export REDDIT_USERNAME="..."       # 可选，仅用于 User-Agent 字符串
export TECH_NEWS_DIGEST_STATE_DIR="$HOME/.local/state/tech-news-digest"  # 缓存与健康度记录目录
# 其他
export BRAVE_PLAN="free"           # 覆盖速率限制检测：free|pro
```

使用 [XFeedAPI 公开时间线](https://xfeedapi.com/docs/user-timeline)时，设置 `XFEEDAPI_API_KEY`，并在 `run-pipeline.py` 中指定 `--twitter-backend xfeedapi`，或在 `fetch-twitter.py` 中指定 `--backend xfeedapi`。也可设置 `TWITTER_API_BACKEND=xfeedapi`。该服务按用量计费，需要显式选择。采集器每两秒请求一次，每个账号最多读取两页。建议先启用少量账号。若为 76 个账号各请求两页，采集时间可能超过 180 秒，可给 `run-pipeline.py` 加上 `--step-timeout 420`。

## 📦 依赖

### 核心依赖

本技能需要 Python 3.9+ 和两个可选依赖以增强功能：

```bash
pip install -r requirements.txt
# 或
pip install feedparser>=6.0.0 jsonschema>=4.0.0
```

- **feedparser** — RSS/Atom 订阅源解析（未安装时回退到正则匹配）
- **jsonschema** — 配置文件的 JSON Schema 验证

### 可选依赖

```bash
pip install weasyprint
```

- **weasyprint** — 启用 PDF 报告生成

## 🧪 测试

```bash
python -m unittest discover -s tests -v   # 纯标准库测试
```

## 📂 仓库地址

**GitHub**: [github.com/draco-agent/tech-news-digest](https://github.com/draco-agent/tech-news-digest)

## 🌟 相关引用

- [Awesome OpenClaw Use Cases](https://github.com/hesamsheikh/awesome-openclaw-usecases) — OpenClaw 社区精选用例合集

## 📄 开源协议

MIT License — 详见 [LICENSE](LICENSE)
