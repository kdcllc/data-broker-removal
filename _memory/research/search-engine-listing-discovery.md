---
title: "Finding listings through search APIs: vendors, matching and risk"
topic: search-engine-listing-discovery
date: 2026-12-22
status: shipped
recheck_by: 2027-03-31
shipped_in: []
goals: [listing-sightings]
supersedes: []
memory: [20261222T190948Z-ae039362]
---

# Finding listings through search APIs: vendors, matching and risk

Curated from an external research report of December 2026. Prices, vendor terms and
product status change quickly; re-check them before relying on a figure.

## Question

Broker sites block headless clients (8 of 9 returned HTTP 403 in December 2026), and the
project refuses to get around bot defences. Can a web-search API find a person's listings
instead, so that results are matched to catalog brokers by domain and to the person by
snippet, with direct letters still going to every enabled broker?

## Load-bearing conclusions

- It is feasible and cheap (cents a month per household), but only as hints. Nobody has
  measured what share of a person's listings search surfaces, so search must never decide
  who gets a letter.
- Usable APIs: the Perplexity Search API (raw results, up to 20 domains in a filter,
  $5 or $1 "fast" per 1,000; storing output reportedly allowed) and Tavily (1,000 free
  credits a month, opt-in zero query retention). Brave forbids storing results beyond
  short-term use.
- Not usable: Google Custom Search JSON API (closed to new customers, ends 2027-01-01),
  Bing Search APIs (retired 2025-08-11), Grounding with Bing (no raw results, storing
  forbidden, leaves the Azure compliance boundary), SERP resellers (bot evasion).
- Broker matching: base domain via an offline Public Suffix List, then a domain → catalog
  map that includes sister and white-label sites (the PeopleConnect and Intelius
  families). Unmatched domains are logged only.
- Person matching: full name plus at least one strong identifier in the snippet (age
  within ±1, a known city, a known relative, phone last 4); conflicts mean `not_me`. An
  LLM may only label borderline cases, with no tools. No published false-match rate
  exists.
- Send as little as possible: name and city/state only, no phone, email, street, birth
  date or relatives' names, no queries for minors, one vendor per person per cycle.
- California's DROP reaches 500–600+ registered brokers from their side, with deletions
  enforceable since 2026-08-01 (30-day cycle from 2027-01-01 under AB 883).

## Per-question findings

Confidence: **high** = documented by an official source · **medium** = several
independent sources agree · **low** = inferred or single community source.

### Q1: Which search APIs are usable?

Perplexity and Tavily fit; Brave only for checks whose results are not kept; Exa needs
written permission to store; Google CSE and Bing are gone; Grounding with Bing is unfit
[1][2][3][4][5] — confidence: high for Google, Bing and Brave terms; medium for
Perplexity and Tavily prices; low for Perplexity's ownership clause (second-hand).

### Q2: Are profile pages indexed?

Unknown site by site. robots.txt controls crawling, not indexing; a noindex tag works
only on a crawlable page [6]. People-search profiles appear to rank for name searches;
no coverage measurement exists — confidence: low.

### Q3: Query strategy, and how paid services find listings

3–6 queries per adult per cycle: `"First Last" City ST`, `"First Last" ST`, with a middle
initial, and one query filtered to the top people-search domains. Paid services mainly
scan broker sites directly (which this project excludes) and use search engines as a
supplement [7] — confidence: medium.

### Q4: Matching URLs to brokers

Domain normalisation plus a sister-site map seeded from the registry filings; no
authoritative public parent-company dataset exists — confidence: medium. In the
California registry, Intelius, LLC files as "Intelius, US Search, US Search Pro", with
domains that include ussearch.com, zabasearch.com, addresses.com, publicrecords.com and
peoplelookup.com; guides disagree on whether PeopleConnect's suppression tool covers
ZabaSearch and Addresses.com [11] — confidence: medium.

### Q5: Matching the person

Rule-first labels `confirmed` / `likely` / `possible` / `not_me`; cite only the first two;
LLM limited to labels — confidence: low (a design, not a measured standard).

### Q6: Legal and terms risk

No reviewed API bans name queries; storage is a contract question (Brave and Grounding
forbid it). Citing a URL in a request is not forbidden, but a wrong one can suppress
someone else's record. No queries for minors by default — confidence: medium (not legal
advice).

### Q7: Query privacy

Perplexity: no training, zero retention only by written agreement [8]. Brave keeps query
records up to 90 days [9]. Tavily: opt-in zero retention, terms unpublished —
confidence: medium.

### Q8: Cost

One household: about $0.02–0.12 a month (or within free tiers). 1,000 households: about
$16–120 a month depending on vendor and tier — confidence: medium.

### Q9: Alternatives

California DROP [10]; PeopleConnect's Suppression Center; open-source projects
(auto-identity-remove's `serp-watch`, remove-your-data) publish no accuracy figures —
confidence: high for DROP, medium otherwise.

## Decisions

- **Adopted:** none. Phase 3 chose a hand probe first (Tavily, hits as evidence only).
- **Probe of 2026-12-22 (one consenting test name, four Tavily queries, 80 results):**
  the domain-filtered query returned that person's address and property pages on a
  catalog broker, which the owner confirmed as right. The snippets did not contain the
  name, so snippet-only matching misses real listings; the URL path (street and town)
  and Tavily's page text are the usable signals. Unfiltered queries barely reached
  broker sites, and the filter also returns other people's pages, so matching must stay
  strict.
- **Rejected:** Grounding with Bing, Google CSE, Bing Search APIs and SERP resellers, for
  the reasons above.

## Open questions

- Partly answered by the 2026-12-22 probe: yes for address and property pages on one broker; coverage across brokers is still unmeasured.
- Cite found URLs in letters (needs the listing letter, ledger and fingerprint changes
  removed in PR #22), or store them as evidence only?
- Sending names to a search vendor is a new outward flow of personal data: it needs its
  own consent or switch, a named vendor and a recording transport in tests.
- The earlier brief's "25% to 77%" removal range has no source here; the Consumer Reports
  study gives 4–68% by service and 70% for manual opt-outs.

## Sources

1. [Custom Search JSON API](https://developers.google.com/custom-search/v1/overview) — Google, accessed 2026-12-22
2. [Terms of Use for Grounding with Bing Search](https://www.microsoft.com/en-us/bing/apis/grounding-legal) — Microsoft, accessed 2026-12-22
3. [How to use Grounding with Bing Search](https://learn.microsoft.com/en-us/azure/foundry-classic/agents/how-to/tools-classic/bing-grounding) — Microsoft Learn, accessed 2026-12-22
4. [Brave Search API](https://brave.com/search/api/) — Brave, accessed 2026-12-22
5. [Exa API Pricing](https://exa.ai/pricing) — Exa, accessed 2026-12-22
6. [Block Search Indexing with noindex](https://developers.google.com/search/docs/crawling-indexing/block-indexing) — Google, accessed 2026-12-22
7. [How Does Optery's Google and Bing Search Results Scan Work?](https://help.optery.com/en/article/how-does-opterys-google-and-bing-search-results-scan-work-wosk5o/) — Optery, accessed 2026-12-22
8. [Frequently Asked Questions](https://docs.perplexity.ai/docs/resources/faq) — Perplexity, accessed 2026-12-22
9. [Brave Search API privacy notice](https://api.search.brave.com/privacy-policy) — Brave, accessed 2026-12-22
10. [Processing DROP requests](https://privacy.ca.gov/drop-for-data-brokers/processing-drop-requests/) — California Privacy Protection Agency, accessed 2026-12-22
11. [PeopleConnect Data Broker Profile: Ownership, Brands, Opt-Out Info](https://redact.dev/data-brokers/peopleconnect-us) — redact.dev, accessed 2026-12-22
