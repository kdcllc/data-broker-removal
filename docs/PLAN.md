# Plan

Ground truth for scope and decisions. The research behind it (16 open source projects,
paid services, legal routes, costs) is the curated brief
[_memory/research/data-broker-removal-options.md](../_memory/research/data-broker-removal-options.md)
(2026-12-14), listed in [_memory/research/README.md](../_memory/research/README.md).

## Who it is for, and in what order

**First: the owner and their family.** The system runs for one household, one profile
per family member, before it serves anyone else. Customers, sign-up, billing and
multi-tenant features wait until the personal use works and a lawyer has reviewed the
customer terms.

The design is ready for that later step: every record carries `household_id` (the tenant
key), each person carries a consent value, and nothing is hard-wired to one family.

## Decisions (owner, 2026-12-14)

| Decision | Choice |
|----------|--------|
| Manual steps | None. The workflow is fully agentic; unsure matches are rechecked next cycle instead of asking anyone |
| Agent framework | Microsoft Agent Framework, Python (`agent-framework-core`, pinned). Not Semantic Kernel |
| Hosting | Azure Container Apps for every part (jobs for the workers, a scale-to-zero app if a page is ever needed). Not Functions |
| Repository | Public. No personal data, secrets or Azure IDs, ever |
| Sending | Off until the owner says yes |

## Agents

| Agent | Job | State |
|-------|-----|-------|
| Scout | Find each person's listings on each broker | Built: fixture, saved-page and browser searchers; real broker flows not yet captured |
| Match | Decide if a listing is that person: rules, then an MAF agent on Azure OpenAI for the grey zone | Built |
| Request | Write the request from templates, with the right legal basis | Built: a people-search site gets one per filed listing; a registered data broker gets one per family member with no listing needed (registry letters, as f-ck_data_brokers does), honouring turned-off brokers, the broker's state coverage, minors through the guardian letter, and the send gate's letter fingerprint |
| Outbox | Send only through the gate and a configured transport | Built (gate off); SMTP transport for the alias mailbox; with the gate on: no repeat to the same broker for the same person within 45 days, at most `DBR_DAILY_SEND_LIMIT` (default 100) emails per household per UTC day, a provider's sending-limit answer (ported from f-ck_data_brokers) stops the batch for the day; held-back letters are `deferred` and the next UTC day's check runs a cycle for them |
| Inbox | Read broker replies in the household's alias mailbox, open confirmation links on the broker's own domain | Built: IMAP read-only; sender authenticated only from the topmost, raw, plain Authentication-Results of our own server (`DBR_IMAP_AUTHSERV_ID`, provider must strip incoming ones), unproven senders recorded unverified; rules plus optional model; a link opened only when the mail answers one of our requests, holds exactly one link on the broker's site, asks to confirm, and says nothing about undoing, restoring, keeping or accounts (anything unusual and the link is left alone), plain GET (no browser, 30 s in all), redirects followed by hand on the broker's domain only, behind the send gate; a mail that never fetches is skipped after three runs |
| Repair | When a site flow breaks, propose and test a fixed flow against saved pages | Planned |

## Broker catalog

| Piece | Source | State |
|-------|--------|-------|
| Seed sites (`src/dbr/catalog/brokers.yaml`) | Hand-written: the people-search sites smaller sites copy from, and two big registered brokers | Built; each seed takes the privacy address of the registry entry on its own domain |
| Registry brokers (`src/dbr/catalog/registry.yaml`) | Generated offline by `dbr catalog import` from f-ck_data_brokers' `brokers.json` and `more_brokers.json` (MIT, pinned commit; `THIRD_PARTY_NOTICES.md`): the California, Oregon and Texas registries and the reviewed extra brokers covering US residents; one broker per company and per domain, https pages, checked addresses, per-state coverage | Built: about 700 brokers, nearly all with a privacy email |
| Search flows (`src/dbr/catalog/search_flows.yaml`) | Captured and verified on each live site, with the owner's yes | Empty |

## Web UI

| Piece | Choice | State |
|-------|--------|-------|
| Owner's web UI (`dbr web`) | FastAPI and Jinja2, server-rendered, plain forms, no JavaScript; a scale-to-zero container app in the job's environment, from its own `web` stack with its own identity (AcrPull and its three Key Vault secrets only), created internal and switched to external only after Container Apps built-in sign-in (Entra ID) is in place, plus the app's own allow-list of owner object IDs; cross-site form posts refused; locally loopback-only with no sign-in, answering only loopback Host names | Built: overview (send gate shown read-only, counts per member), family (add, edit, remove members, never the last one; atomic write, re-checked before writing, with private backups kept up to 30 days), brokers (person by broker status), inbox (counts only), history (evidence log, ids only), settings (household, mailbox, brokers turned off, letter intro and closing around the fixed legal core), Run (schedule; request a cycle or an inbox read, written to the settings file at most once in ten minutes each and honoured by the main job's 15-minute check) and Sending (a preview of every letter the next cycle would send, the registry letters summarised per person with one sample and the broker names; the household's key of the two-key send gate, on only after the owner ticks that they read the previews and only for those letters (a later change to the letters holds sending until it is turned on again), off at any time). It never starts a job, sends, searches, opens links or changes the Azure switch (`DBR_SENDING_ENABLED`), and its identity holds no role on the jobs |

Per-letter approval (a queue where the owner approves each request before it goes) was
considered and left out: the owner decided on no manual steps, and the send gate is the
one control. It can be offered later as an option if the owner asks for it.

## Hurdles, with no manual steps

| Hurdle | Approach |
|--------|----------|
| CAPTCHA or bot checks on forms | Use email or the broker's privacy portal instead; form-only sites are skipped. No CAPTCHA solvers |
| Email confirmation links | Inbox agent opens a link only for an authenticated broker mail that answers one of our requests, holds exactly one link on the broker's site, asks to confirm and says nothing about undoing, restoring, keeping or accounts (anything unusual and the link is left alone); only on the broker's own domain, without following redirects elsewhere or to such pages, once, behind the send gate |
| Phone checks, ID uploads | Not attempted; skipped |
| Wrong-person matches | Match agent files only high-confidence hits; the rest are rechecked |
| Listings coming back | Re-scan every 30 to 45 days |

States without a deletion law (North Carolina among them) get a voluntary request that
cites no law. Expect roughly 50 to 65% of people-search listings removed over a few months,
never zero.

## Phases

Each phase goes through the agent-kit `/feature` workflow.

1. **Agent core (this PR).** Models with `household_id`, per-member profiles with consent,
   scout/match/request/outbox agents, MAF workflow with checkpoints, evidence log, CLI,
   tests and CI with secret scanning.
2. **Workers on Azure.** Built: nine Terraform domain stacks (identity, observability,
   key vaults, container registry, storage, OpenAI, container apps, monitoring and the
   web UI's), the `dbr` image, hand-started per-stack workflows that wait for the
   owner's approval, and two setup scripts (`scripts/setup-azure.sh`,
   `scripts/setup-web-auth.sh`; see `DEPLOY.md`). The job runs `dbr scheduled` every
   15 minutes and follows the schedule the owner picks on the web UI's Run page (off,
   the default, weekly or monthly); the page can also request a cycle or an inbox
   read, which the next check honours even when the schedule is off.
   With no verified search flows a cycle visits no broker site. The mailbox is set up
   on the web UI's Mailbox page, saved to a mail Key Vault the jobs read at run time;
   until then the jobs send and read nothing. The broker catalog import is built (the
   registry brokers from f-ck_data_brokers, above). Still to do: verified search flows
   (each with the owner's yes). Sending stays off.
3. **Inbox and repair agents**, re-scans, and the evidence pack for complaints. The
   inbox agent is built (its Azure job reads nothing until the mailbox is saved); the
   repair agent is not.
4. **Turn sending on**, once the owner says yes, starting with a small first batch: the
   owner turns the household's switch on after reading the letter previews, and raises
   the Azure switch with a reviewed apply.

Later, only after the above works for the family and a lawyer reviews the terms: the
platform phases from the plan document (customer sign-up and authority, agents at scale,
operations).

## Running cost (personal use)

About $5 to $20 a month: Container Apps jobs inside the free grant, a small Azure OpenAI
model billed per token, Key Vault, storage, a registry and a failed-job alert rule
(roughly $0.50 to $1.50, an estimate). A monthly budget of $25 mails the owner at 80% and
100%; it does not stop anything.
