# Tech Digest Email Template

Hard report-body limits: daily ≤6500 characters, weekly ≤10000, excluding URL targets only (not headings, source labels or prose). No filling to the limit. A single concise coverage caveat without raw counts is allowed when missing/failed sources materially limit coverage; detailed failures remain in the operational log. These exceptions/limits apply to the shared canonical content in every format.

Use `markdown.md` for daily/weekly structure and `../digest-prompt.md` for authoritative editorial policy. Email is a rendering of the validated canonical archive, not a second selection pass.

## Editorial Contract

- Daily ≤30 unique items: 2–4 sentence overview; configured topic sections (normally 3–5 items each); KOL viewpoints ≤3; releases ≤3 repositories; project discovery ≤3; blog picks ≤3. Retain all daily headings, using a brief non-bullet coverage note for empty sections. News/blog explanations normally 2–3 sentences; do not reduce the report to headline fragments.
- Weekly ≤35 unique items: overview; configured topics in order (advisory 2–4 substantial syntheses per topic, each 2–4 concise sentences connecting progress, evidence and implications); key releases ≤5 repositories (Chinese explanation ≤80 characters); projects ≤3; viewpoints/deep reading ≤4; optional next-week watch ≤3 pending releases/fixes/uncertainties, no forced experiments. Factual watch claims need sources; clearly proposed/not-performed experiments retain the narrow exemption. Optional security/risk: urgent alerts immediately after overview, nonurgent risks after topics; no duplication, omit when empty.
- These are caps, not quotas. Count supporting evidence events inside syntheses and standalone watch proposals too. Retain weekly topic/release/project/reading headings with honest non-bullet coverage notes; only security/risk and watch may be omitted when empty. No global three-theme constraint. Whole-report event/URL dedup; preserve daily topic sections; no extra weekly trend summary. Weekly production validation uses configured `--topic-heading` arguments per the authoritative prompt.
- Exactly the same selected items, claims and order as Discord, Markdown and PDF. Optional reading includes papers, docs, postmortems and essays.
- Daily retains KOL viewpoints without gossip; no quality scores, social/star metrics, source counts or operational/generator footer. Project discovery is not measured trending; no lifetime-derived growth.
- Apply the requested language, including Simplified Chinese explanations when configured. Do not dump untranslated titles/snippets.

## Safe Rendering and Delivery

1. Validate the archive: `python3 scripts/validate-digest.py --input FILE --mode daily` (or `weekly`). Fix all errors before delivery.
2. Convert via `sanitize-html.py` to an HTML **file**; do not interpolate fetched text/HTML into shell arguments or send raw Markdown.
3. Generate the PDF from the same archive with an available compatible tool/environment and attach it when successful; choose an already authorized email transport autonomously (connected tools, Gmail API/CLI, SMTP, or `send-email.py`). No particular client or script is mandatory; check authorized alternatives before concluding email is unavailable. Preserve configured recipients, subject and optional sender. Pass HTML via a file, tool argument or properly serialized API payload, never shell-interpolated fetched content.
4. Verify selections, links, language and attachment metadata; record the message ID or per-recipient acceptance, and read back the exact sent item when supported. SMTP acceptance is not inbox delivery. After an ambiguous timeout, check sent records before retrying or switching transports to avoid duplicate mail. Log PDF and delivery failures separately; never claim unverified success.

Use a mobile-friendly width (about 640px), system fonts and inline styles. HTML must be escaped/sanitized, links restricted to HTTP(S). Use heading + list markup, bold item titles and compact inline source anchors, not raw URL rows or tables. No images needed.

Illustrative sanitized item shape (placeholders only):

```html
<li><strong>{{标题}}</strong> — {{变化与影响}}。<a href="{{HTTP_OR_HTTPS_URL}}">来源</a></li>
```

Operational statistics and attribution belong in the final operational log, never the email body or attachment.
