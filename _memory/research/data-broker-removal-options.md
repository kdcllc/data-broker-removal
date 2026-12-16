---
title: "Removing personal data from data brokers: open source tools, paid services and an Azure agent plan"
topic: data-broker-removal-options
date: 2026-12-14
status: adopted
recheck_by: 2027-06-14
shipped_in: []
goals: [agent-core, azure-infra, broker-search, email-inbox, web-ui]
supersedes: []
memory: [20261216T222209Z-508a4856]
---

# Removing personal data from data brokers: open source tools, paid services and an Azure agent plan

Curated from the owner's research document of 2026-12-14. Personal details (who the
owner is, where they live, family members) are left out because this repository is
public. Prices, star counts and laws were read on 2026-12-14 and change; re-check them
before relying on a figure.

## Question

What open source already exists for removing a person's data from data brokers, how well
do paid services and manual opt-outs actually work, which legal routes exist, and what
would it take to run an agent on Azure that does the removals for one household first and
possibly for customers later?

## Load-bearing conclusions

- Emailing deletion letters to registered brokers is a solved problem in open source
  (f-ck_data_brokers, delistd). Finding and removing people-search listings is not: every
  open source tool for it is early, and none passes CAPTCHAs or phone checks on its own.
- No tool, paid or free, removes everything. Independent tests put paid services between
  about 25% and 77% of listings, and careful manual opt-outs at about 70%.
- Matching the right person is a real problem: in one study 30.7% of records the services
  flagged belonged to someone else. Any agent needs a strict match step.
- The legal right to deletion depends on where the person lives. In states without a
  privacy law every removal is voluntary on the broker's side, so letters there must ask
  politely and cite no law.
- CAPTCHA-solving services are left out on purpose: they defeat the sites' bot checks.
  The agent routes around hard forms through email and privacy portals instead.
- Running cost for one household is about $5 to $20 a month on Azure; listings come back,
  so monthly re-scans are the core of the design.

## Per-question findings

Confidence: **high** = documented by an official source · **medium** = several
independent sources agree · **low** = inferred or single community source.

### Q1: What open source exists, and what is worth reusing?

| Project | Approach | Finds listings? | Coverage | Reuse for |
|---------|----------|-----------------|----------|-----------|
| f-ck_data_brokers [1] | Email letters from registries, IMAP reply tracking, MCP server; MIT, ~5.5k stars | No | 600 to 900 registry brokers | Letter engine, broker list |
| delistd [2] | Email plus headless Chrome form fill, clicks confirm links; MIT, Go | No | 700+ | Email pipeline, evidence export |
| auto-identity-remove [3] | Playwright forms monthly; optional paid CAPTCHA solver | Yes | 44 named sites, none verified | Scan-and-submit ideas (skip the solver) |
| privacyworm [4] | Registry email plus visible-browser forms the user finishes; YAML playbooks score matches | Yes | ~780 by email, 10 playbooks | Hybrid design |
| OpenOptOut [5] | Playwright plus declarative specs, inbox monitoring, relisting checks; AGPL-3.0 | Yes | 80 | Platform architecture |
| optout (PyPI) [6] | Playwright persistent profile, YAML brokers, cron rescans; AGPL-3.0 | Yes | 5 big people-search sites | Small, honest site flows |
| Privotron [7] | Playwright forms in YAML; MIT | Not described | Not stated | YAML flow format |
| unbrokerrdd [8] | Browser plus an LLM that checks a result screenshot | No | 2 sites | LLM judging success |
| Big-Ass Data Broker Opt-Out List [9] | Curated manual checklist; CC BY-NC-SA, ~7k stars | Manual | ~45 priority sites | Priority order, per-site hurdles |
| Optery broker directory [10] | Open dataset | n/a | 640+ brokers with opt-out links | Seed data |

Skeletons, forks or deprecated projects were also reviewed and not recommended
(86DataBrokers, data-broker-opt-out-bot, Exorcist, an eraser fork, openeraseme,
glamrock/data-brokers). f-ck_data_brokers promotes its author's paid service, and its
letters cite laws (CCPA and others) that not every recipient's state grants. — confidence: medium

### Q2: How well do paid services and manual opt-outs work?

| Service | Price a year, one person | Sites | Tested removal |
|---------|--------------------------|-------|----------------|
| Optery [11] | $39 / $149 / $249 | 375+ / 550+ / 625+ | 68% after 4 months (Consumer Reports) |
| Incogni [12] | $95.88 / $179.88 | 420+ | 76.6% after 30 days (academic study) |
| DeleteMe [13] | $129 | ~100 automated, more by request | 27% after 4 months (CR) |
| Kanary [14] | $250 / $500 | Not stated | 34% (CR), 23.4% (academic) |
| Manual opt-outs | Free, your time | What you work through | 70% after 4 months (CR) |

Consumer Reports' study (32 volunteers, 13 people-search sites, 2023) found 35% of
profiles removed overall and every participant still listed somewhere [15]. The academic
study of 71 users found only 41.1% of flagged records confirmed as the user and 30.7%
someone else's [16]. — confidence: high

### Q3: Which legal routes exist?

- **California DROP:** one request reaches 680+ registered brokers, who must process it
  every 45 days from 2026-08-01; California residents only [17].
- **Other states:** 23 to 24 states have comprehensive privacy laws with deletion rights
  [18]; broker registries exist in California, Vermont, Texas and Oregon, with Connecticut
  and New Jersey due in 2027 [19]. Hundreds of brokers skip some registries [20].
- **States with no privacy law:** removal is voluntary; brokers may ignore it.
- **GDPR Article 17:** a right to erasure, answered within one month [21]; relevant only
  for people outside the US.
- **Authorized agents:** California lets an agent file delete requests with the person's
  signed permission [22]; Texas and Oregon require brokers to honour an agent's opt-out
  [23]. Services such as Incogni and Optery use a signed limited power of attorney. — confidence: high

### Q4: What should the agent look like on Azure?

- Every part on Azure Container Apps: scheduled jobs for the workers, a scale-to-zero app
  for a page. Containers cost about the same as Functions here (both fit the free grants)
  and run Chromium and Python without workarounds [24].
- Agents in Python on Microsoft Agent Framework 1.0 (replaces Semantic Kernel for new
  work; pin the version) [25]: scout, match, request, inbox, and later a repair agent; one
  checkpointed workflow per cycle.
- A small Azure OpenAI model (GPT-4.1 mini class) for match decisions, unfamiliar pages
  and reply classification [26]; personal data in Key Vault; only what each step needs
  goes to the model.
- Hurdles: email confirmation links are opened only on the broker's own domain; phone
  checks and ID uploads are not attempted; CAPTCHA forms are skipped in favour of email or
  privacy portals; wrong-person hits are filed only at high confidence; re-scans every 30
  to 45 days. Broker pages and replies are untrusted text (prompt injection).
- Expect IP blocks from Azure data-centre addresses and mailbox sending limits; send in
  batches. — confidence: medium

### Q5: Cost and effort

- One household: about $5 to $20 a month (jobs inside the free grant, ~$2 of model
  tokens, ~$5 to $7 for registry, Key Vault and storage, $0 to ~$6 for a mailbox);
  3 to 5 weeks part-time to build, then a few hours a month keeping site flows working.
- A customer platform: four phases over about 5 to 7 months part-time (agent core,
  sign-up and authority, agents at scale, operate and expand); about $250 to $450 a month
  at 100 customers; roughly 50 to 65% removal with no human steps in privacy-law states,
  about 70% with an optional customer one-tap. A lawyer's review of the authority
  documents is the gate before any customer signs up. — confidence: low (estimates)

## Decisions

- **Adopted:** a fully agentic workflow with no manual steps; Python on Microsoft Agent
  Framework (not Semantic Kernel); every part on Azure Container Apps; one environment
  (prod); a public repository with no personal data, secrets or Azure ids; sending off
  until the owner says yes; voluntary letters that cite no law where none applies; no
  CAPTCHA solvers. Landed in docs/PLAN.md and PRs #1 to #13.
- **Adopted:** own Playwright browser worker with per-site flows, added only after each is
  checked on the live site (search_flows.yaml starts empty).
- **Rejected:** Azure Functions (no real saving, worse fit for Chromium); a per-letter
  approval page (the owner chose no manual steps; the send gate is the one control);
  paid CAPTCHA solving.
- **Deferred:** customers, sign-up, billing and authority documents (after personal use
  works and a lawyer has reviewed the terms).

## Open questions

- Which brokers' removal email addresses and privacy portals to add to the catalog (none
  of the bundled brokers has one yet); this blocks the first sends.
- Live search flows for each people-search site; blocked on the owner's yes to visiting
  real sites.
- How often listings come back: no independent study has measured relisting.
- For a later customer service: whether business agents must register in California, ID
  storage, liability for wrong-person opt-outs, and EU representative needs.

## Sources

1. [f-ck_data_brokers](https://github.com/gary23w/f-ck_data_brokers) — GitHub, accessed 2026-12-14
2. [delistd](https://pkg.go.dev/github.com/drumandbytes/delistd) — pkg.go.dev, accessed 2026-12-14
3. [auto-identity-remove](https://github.com/stephenlthorn/auto-identity-remove) — GitHub, accessed 2026-12-14
4. [privacyworm](https://github.com/simonlpaige/privacyworm) — GitHub, accessed 2026-12-14
5. [OpenOptOut](https://github.com/Network-Guy8/OpenOptOut) — GitHub, accessed 2026-12-14
6. [optout](https://pypi.org/project/optout/) — PyPI, accessed 2026-12-14
7. [Privotron](https://github.com/kevinl95/Privotron) — GitHub, accessed 2026-12-14
8. [unbrokerrdd](https://github.com/nunchimangchi-dev/unbrokerrdd) — GitHub, accessed 2026-12-14
9. [Big-Ass Data Broker Opt-Out List](https://github.com/yaelwrites/Big-Ass-Data-Broker-Opt-Out-List) — GitHub, accessed 2026-12-14
10. [Optery open broker directory](https://www.optery.com/opterys-open-source-data-broker-directory-is-now-live-on-github/) — Optery, accessed 2026-12-14
11. [Optery pricing](https://www.optery.com/pricing/) — Optery, accessed 2026-12-14
12. [Incogni pricing](https://incogni.com/pricing) — Incogni, accessed 2026-12-14
13. [DeleteMe review](https://www.security.org/data-removal/deleteme/) — Security.org, accessed 2026-12-14
14. [Kanary pricing](https://www.kanary.com/pricing) — Kanary, accessed 2026-12-14
15. [Consumer Reports Data Defense](https://innovation.consumerreports.org/Data-Defense_-Evaluating-People-Search-Site-Removal-Services-.pdf) — Consumer Reports, accessed 2026-12-14
16. [Removal services study](https://arxiv.org/html/2505.06989v3) — arXiv, accessed 2026-12-14
17. [How DROP works](https://privacy.ca.gov/drop/how-drop-works) — California Privacy Protection Agency, accessed 2026-12-14
18. [MultiState: 24 states](https://www.multistate.us/insider/2026/10/28/twenty-four-states-now-have-comprehensive-consumer-privacy-laws) — MultiState, 2026-10-28
19. [DataGrail on broker registries](https://www.datagrail.io/blog/data-privacy/data-broker-compliance/) — DataGrail, accessed 2026-12-14
20. [Why brokers are not registering](https://privacyrights.org/resources-tools/reports/why-are-hundreds-data-brokers-not-registering-states) — Privacy Rights Clearinghouse, accessed 2026-12-14
21. [GDPR Article 17](https://gdpr-info.eu/art-17-gdpr/) — accessed 2026-12-14
22. [11 CCR 7063](https://law.cornell.edu/regulations/california/11-CCR-7063) — Cornell LII, accessed 2026-12-14
23. [Texas and Oregon authorized agents](https://www.optery.com/privacy-laws-texas-oregon-authorized-agent-provisions) — Optery, accessed 2026-12-14
24. [Container Apps billing](https://learn.microsoft.com/en-us/azure/container-apps/billing) — Microsoft Learn, accessed 2026-12-14
25. [Microsoft Agent Framework 1.0](https://devblogs.microsoft.com/agent-framework/microsoft-agent-framework-version-1-0/) — Microsoft, accessed 2026-12-14
26. [GPT-4.1 mini price](https://www.azurespeed.com/AzureAiModelPricing/Models/openai-gpt-4-1-mini) — AzureSpeed, accessed 2026-12-14
