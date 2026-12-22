# Parked and possible features

**Current model.** Direct letters go to every enabled catalog broker for each consenting
family member (a minor's letters are signed by the owner); follow-ups run through the
ledger and the inbox, behind the two-key send gate.
**Alignment.** This matches the upstream project gary23w/f-ck_data_brokers: write to the
brokers, do not search their sites first.

## Why search was parked

Live captures on 2026-12-22: 8 of 9 seed people-search sites returned HTTP 403 to
headless Chromium, and the ninth (the infotracer template) returned 404. Getting past a
403 means bot-detection evasion, which CLAUDE.md forbids (no CAPTCHA solving, no
unverified broker flows). So everything that depended on finding a listing is parked.

Code locations: the git history before the `direct-letters-only` merge, and the archive
branch `feat/verified-search-flows` at commit `f729da0` (items 4 to 6 exist only there).

## Parked (removed now)

### 1. Scout and site search
- Did: visited each broker's search page (browser, saved-page and fixture searchers,
  per-broker search flows, Playwright) and recorded whether the person was listed.
- Parked: sites block automated visits (see above).
- To return: a broker flow captured and verified on its live site, with the owner's yes;
  no CAPTCHA solving; one page per person per broker per cycle.
- Code: `src/dbr/agents/scout.py`, the `browser` extra, the Dockerfile Playwright lines,
  and the old broker-site search under `src/dbr/search/`. That package now holds only the
  Tavily client and matching for the search-engine sightings (see below); no broker
  site is searched.

### 2. Match agent and listing letters
- Did: matched a found listing to a person (rules, then a model for the grey zone) and
  wrote a letter citing that listing, plus relisted letters and rematch.
- Parked: with no search there is no listing to match or cite.
- To return: item 1 first; then restore the agent, `LetterKind` listing and relisted, and
  the ledger's listing fields.
- Code: `src/dbr/agents/match.py`, `src/dbr/letters.py`, `src/dbr/ledger.py`,
  `src/dbr/llm.py` (match and extract agents).

### 3. Letter mode `matched` vs `direct`
- Did: let the owner choose letters only for found listings or direct letters to the
  tier of brokers.
- Parked: only direct letters remain, so there is nothing to choose.
- To return: with item 2; the mode is part of the letter fingerprint, so changing it
  holds sending until the owner re-approves.
- Code: `LetterMode` in `src/dbr/models.py`, `src/dbr/gate.py`, `src/dbr/preview.py`, the
  web Brokers and Letters settings pages.

### 4. Capture and verify tooling (archive branch only)
- Did: recorded a broker's real search page as a privacy skeleton and checked a flow
  against it.
- Parked: nothing to verify while search is parked.
- To return: cherry-pick from `f729da0`; skeletons must hold no personal data.

### 5. Block diagnostics (archive branch only)
- Did: told apart a block (403, bot wall) from "not listed" and showed it per broker.
- Parked: no site is visited.
- To return: with item 1, from `f729da0`.

### 6. Re-scan timer, recheck and keep-queued (archive branch only)
- Did: searched again every 30 to 45 days, rechecked letters that were sent, kept queued
  letters waiting, fixed stale-letter cases.
- Parked: depends on search.
- To return: with item 1, from `f729da0`.

### 7. Repair agent (planned, never built)
- Would have: noticed a broken flow or changed page and proposed a fix for owner review.
- Parked: no flows to repair.
- To return: after item 1 has real flows; owner reviews every change.

## Accepted limitation

An old listing thread that was sent, is uncertain or closed blocks a direct letter for that
person and broker (no double send), and a sent one keeps its follow-ups. An old queued or
failed one never sends and does not block. Such threads are not migrated. Sending was never
on, so none exist in practice.

## Delivered: search-engine sightings (evidence only)

- Does: asks Tavily where each consenting adult is listed on catalog brokers, matches by
  rules, and keeps the URL, label and dates (`dbr sightings`, the web **Sightings** page).
  No site is visited and no result URL is fetched.
- Evidence only: sightings never change a letter. Citing found URLs in letters stays a
  possible feature (it needs item 2 above and the owner's yes).

## Possible features (never built)

- **Evidence pack for complaints.** Bundle the evidence log, sent letters and replies for
  a regulator complaint when a broker ignores a request. Owner-triggered, read-only.
- **California DROP.** Submit through California's deletion platform for California
  residents only; never claim residency the person lacks (`dbr.legal.legal_basis`).
- **Broker privacy-portal or form submission.** For brokers whose opt-out is a plain form
  with no CAPTCHA, each flow captured and verified before use.
- **Monthly re-send of direct letters.** Upstream-style persistence: send again on a
  schedule, subject to the send gate and a fresh letter fingerprint.
- **Owner-entered listing URLs.** The owner pastes a listing address they found
  themselves; the letter cites it. No site visit by the agents.
- **Multi-household platform.** The later phases in `docs/PLAN.md`: customer sign-up and
  authority, agents at scale, operations. Only after the family use works and a lawyer
  reviews the terms.
