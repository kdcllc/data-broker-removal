# data-broker-removal

Agents that send deletion requests to data brokers and follow their replies, again and
again, with no manual steps.

> **Used first for personal and family use.** This runs for the owner and their family
> before it serves anyone else. Customer sign-up, billing and multi-tenant features come
> later (see [docs/PLAN.md](docs/PLAN.md)); the code already keys every record by
> household so it can grow into that platform without a rewrite.

## How it works

One removal cycle is a [Microsoft Agent Framework](https://github.com/microsoft/agent-framework)
graph workflow, checkpointed after every step:

```
start ──▶ outbox
```

- **Start** records which brokers are turned off and which family members are skipped
  for lack of consent, and the cycle's size. It visits no site: no broker is searched.
- **Direct letters** are written from fixed templates, one per consenting family member
  and enabled broker that takes email, in every tier. A letter names no listing. It
  cites a privacy law only where the person actually lives under one (California's CCPA,
  or another state's law); everywhere else, including North Carolina, it is a polite
  voluntary request. A minor's (`guardian`) letter is signed by the owner as parent or
  guardian, is always voluntary and cites no law, and gets a reminder but no final
  notice.
- **Request ledger** (`<data dir>/requests/<household id>.json`) records each request
  as a thread: ids, dates and counts, never a name, email or phone. It lets a request
  go out once, and lets the letters pass send the follow-ups that fall due. A request
  waits there until it is sent.
- **Outbox** is the only way anything leaves. Its send gate is **off by default** and
  has two keys: the Azure switch (`DBR_SENDING_ENABLED`, in Terraform) and your
  household's own switch (on the web UI's Sending page, after you read the letter
  previews). Every request is held until both are on.
- **Inbox** (`dbr inbox`, run separately) reads broker replies in the household's alias
  mailbox and, for an authenticated broker mail, opens its confirmation link on the
  broker's own domain (plain GET, no browser), behind the same gate.

Every step writes an append-only evidence log with ids, never names or contact details.

## Your family's data

Each family member is a separate profile with a recorded consent value (`self`, `agreed`,
`guardian`, or `none`, which skips them). Real details never go in this repo:

1. Copy `examples/household.example.yaml` (fictional) to `~/.local/share/dbr/household.yaml`.
2. Fill in real details there. In Azure the same YAML is a file on the private `dbr-data` file share (see [docs/DEPLOY.md](docs/DEPLOY.md)).

## Run it

```bash
uv sync          # Python 3.12, the locked dependencies and the dev tools
uv run dbr check --household ~/.local/share/dbr/household.yaml
uv run dbr run --household ~/.local/share/dbr/household.yaml
uv run pytest
```

`dbr run` takes `--household`, `--catalog` and `--data-dir`. No broker site is visited:
the cycle writes its direct letters and holds them until both keys of the send gate are
on.

```bash
# the fictional example household and test catalog
uv run dbr run --household examples/household.example.yaml \
  --catalog tests/fixtures/search_catalog.yaml
```

`dbr scheduled` is the check the Azure main job runs every 15 minutes. It reads the
household's settings file (`<data dir>/settings/<household id>.yaml`, set on the web
UI's **Run** page) and, in this order: reads the inbox (when a mailbox is configured)
if the Run page asked for it, or once a UTC day while the schedule is weekly or
monthly; then runs the same cycle as `dbr run` if the Run page asked for one or the
schedule is due. A request is honoured whatever the schedule, even `off` (the
default), because the owner asked for it; with `off` and no request it does nothing. It
records the start times and clears the honoured requests before running anything (if
that write fails, nothing runs), and drops a request older than two hours with a
one-line note. Whenever the schedule is not `off`, it also runs the letters pass
(below) once a UTC day; with the schedule `off` the pass is not started. When a cycle
ran in the same check, the pass is that cycle's own letters step. At the end of
every check it also runs the search step (see [Sightings](#sightings)), which prints one `search:` line
and does nothing while its gate is off. It takes `dbr run`'s
options (`--household`, `--catalog`, `--data-dir`), and `--mailbox-dir` like `dbr inbox`:

```bash
uv run dbr scheduled --household examples/household.example.yaml \
  --catalog tests/fixtures/search_catalog.yaml --mailbox-dir tests/fixtures/mail
```

`dbr letters` is one letters pass: with sending on (both keys) it sends the letters
that are due, follow-ups first (a reminder, an answer to a broker's ask, a final notice),
then queued direct letters, at most 10 a day. With sending off it prints the Sending line and does nothing.
It takes `--household`, `--catalog` and `--data-dir`:

```bash
uv run dbr letters --household ~/.local/share/dbr/household.yaml
```

Optional Azure OpenAI for reading broker replies in the inbox (signs in with your Azure identity, no key):

```bash
uv sync --extra azure
export AZURE_OPENAI_ENDPOINT=https://<your-resource>.openai.azure.com
export AZURE_OPENAI_DEPLOYMENT=<deployment-name>
```

## Sightings

Once a month the job can ask a search engine (Tavily) where each consenting adult shows
up on the catalog's broker sites. The query is the person's name, city and state
from their first address. A hit is matched by rules and kept as a sighting: the URL, a
label (confirmed, likely or possible) and dates; never the page. No result URL is
visited, and sightings never change a letter. The web UI's **Sightings** page shows
them with their URLs; `dbr sightings` prints ids, labels and dates. Minors and members with consent `none` are never searched.

A confirmed or likely sighting missing from two search passes in a row after its broker's letter is shown as
"gone from search". That is not confirmed deletion: the page may be hidden, not
removed, and search coverage is unmeasured.

It has two keys like sending: the Azure switch `DBR_SEARCH_ENABLED` (`"true"` in
Terraform since the owner raised it; off unless set, locally) and the household's
switch on the Sightings page, which starts off. The key goes in `DBR_TAVILY_API_KEY` locally, or in the main Key Vault
in Azure (see [docs/DEPLOY.md](docs/DEPLOY.md)). Cost: 3 queries per adult every 30
days, within Tavily's free tier for a household. Tavily keeps queries unless its
zero-data-retention setting is on.

## Email

Each household has a dedicated alias mailbox (`contact_email` in the household file):
requests ask brokers to reply there, and nothing else is read.
An alias of a personal Outlook.com account, with broker replies moved into a folder of
their own by an Outlook rule, works with Microsoft sign-in (OAuth2; Outlook.com takes no
passwords from mail apps); the steps are in
[docs/DEPLOY.md](docs/DEPLOY.md#using-an-outlookcom-mailbox). A mailbox that still takes
an app password works too. On Azure the mailbox is set up
on the web UI's **Settings, Mailbox** page and kept in a Key Vault of its own; on your
own computer, with the variables below.

- **Out.** With `DBR_SMTP_HOST`, `DBR_SMTP_USERNAME` and `DBR_SMTP_PASSWORD` set,
  `dbr run` gives the Outbox an SMTP transport that sends as the alias, over STARTTLS
  (or implicit TLS on port 465) with certificate checks, never in plaintext. The send
  gate still decides: with sending off nothing is sent. Each subject ends with a
  `[ref ...]` token so replies tie back to their request without a name. An
  Outlook.com mailbox, saved on the Mailbox page, logs in with XOAUTH2 as the signed-in
  account and sends from its alias; a job exchanges the stored refresh token for an
  access token at run time and writes a rotated one back to the vault.
- **In.** `dbr inbox` reads new mail over IMAP (`DBR_IMAP_HOST`; the login defaults to
  the SMTP one) from one folder (`DBR_IMAP_FOLDER`, `INBOX` by default), read-only:
  nothing is marked, moved or deleted. Mail from a catalog
  broker's domain is sorted into confirmed, needs confirmation, needs info, rejected,
  auto reply or unknown, by rules and, when configured, the Azure OpenAI model (the
  subject and up to 4,000 characters of the mail text then go to the owner's Azure
  OpenAI deployment). A reply from an authenticated broker is also recorded on its
  request's thread in the ledger by the `[ref ...]` token: "removed" closes it as
  confirmed, "no record" closes it as no record, and a request for ID, a form or details,
  or a refusal, is kept so the letters pass can answer it. A broker is also matched by
  its `mail_domain` when the catalog sets one. A verified reply that asks for something,
  refuses or needs a confirmation, but whose detail the rules cannot read, holds the
  reminder and final notice. An unverified "removed" reply only holds letters back; any
  other unclear reply is recorded and not answered.
- **Who sent it.** Only the `Authentication-Results` header written by your own
  receiving server counts: set `DBR_IMAP_AUTHSERV_ID` to its authserv-id. **Without
  `DBR_IMAP_AUTHSERV_ID` no mail is ever authenticated.** A pass is read only from the
  topmost `Authentication-Results` header of the whole mail, only when it carries that
  authserv-id; it is `dmarc=pass` for the
  From domain, or `dkim=pass` with `header.d` equal to the From domain or to the
  catalog broker's domain (no other parent), or, where the result gives no `header.d`
  (Gmail's form), with `header.i=@domain` (or `user@domain`) whose domain is the From
  domain itself (not below it), or the catalog broker's domain. Headers are read raw, never decoded: a
  header holding an encoded word (`=?`), a quote, a backslash, unbalanced parentheses,
  a stray token, non-ASCII or control characters, or two DMARC results proves nothing,
  and a result naming one property twice is ignored; so does a mail whose header block
  mixes line endings or holds a bare CR, and a From address holding an encoded word. A plain SPF or DMARC fail from
  that server, two From headers or a malformed From make a mail suspicious. Anything
  else is unverified: it is still classified, but a "removed" reply is counted as
  `unverified_confirmed`, never `confirmed`, and no link in it is opened. **Your mail
  provider must add its own `Authentication-Results` header and strip incoming ones
  that carry its authserv-id (RFC 8601 section 5)**; check that before setting the id.
- **Confirmation links.** A link is opened only when the mail answers one of our
  requests (its `[ref ...]` matches a request this household sent to that broker; a
  mail with no ref at all, as brokers' automatic confirmation mails often are, only
  when this household sent that broker exactly one request, still open, in the last 45
  days, the mail is dated (the server's arrival date where the reader has it, else its
  one Date header) on or after that request was sent and within 45 days of it, and no
  other no-ref link was opened for that request; the evidence log records that request
  as the match, and the reply counts toward it),
  holds exactly one link on the broker's site (https, port 443), asks to confirm (the
  link, its anchor text or its line says confirm, verify, validate or activate), and
  says nothing about undoing, restoring, keeping or accounts (nor cancel, stop, revert,
  "opt back in", "not you", sign in and the like, nor that the removal is already
  done), anywhere in the mail. The whole mail is read the way a person would see it:
  plain and HTML parts together, hidden HTML, comments and scripts removed, words
  checked even when split by tags, dashes, zero-width characters or soft hyphens.
  Anything unusual (letters outside ASCII, a hidden link, a `<base>` tag, a second
  link on the broker's site) and the link is left alone (`no_link`, with a short
  reason). The sender must be authenticated and the rules, never the model, must have
  seen the confirmation request. It is opened only once and only when sending is on,
  as a plain GET with no browser, no JavaScript and no form, within 30 seconds in all;
  up to three redirects are followed by hand, each checked against the broker's domain
  (https, port 443) and for the same bad words before it is requested. ID uploads and
  phone checks are never attempted. A request that was sent is not sent again: the ledger
  refuses a second first letter for the same person and broker (`already_sent`), a follow-up
  that is not open (`not_open`) and any letter past 10 in a UTC day (`daily_limit`).
  A letter that was not sent is tried again later, at most 3 tries; it is then
  marked failed.
- **Rechecks.** An unknown mail or a link held because sending is off is read again on
  each run, at most 10 times; after that it is recorded `expired` and the mail is not
  read again, so a link held that long is never opened. At most 1,000 mails wait for a
  recheck; past that the oldest is dropped with an `inbox_dropped` evidence line. A mail
  the server fails to return stops the run's reading at that mail, which is read again
  next run; after three such runs it is skipped (`inbox_skipped`), reading moves on
  past it, and it waits as a recheck. A recheck the server fails to return counts
  toward the 10 tries. If the mailbox's UIDVALIDITY changes, the saved position is reset
  (`inbox_reset` in the evidence log) and links already attempted are not opened again.

```bash
uv run dbr inbox --household ~/.local/share/dbr/household.yaml
# saved mail, no server (the fictional fixtures)
uv run dbr inbox --household examples/household.example.yaml \
  --catalog tests/fixtures/search_catalog.yaml --mailbox-dir tests/fixtures/mail
```

It prints counts by kind and link status, unverified "removed" replies on their own
line, whether sender checks are on, and the send gate's two keys
(`Sending: off (Azure switch off)`, `off (your switch off)` or `on`), never addresses
or names. `dbr check`, `dbr run` and `dbr letters` print the same line.

In Azure the mail settings live in the mail Key Vault (`DBR_MAIL_VAULT_URI`): the web UI
saves them there as two JSON secrets, `dbr-mail-smtp` and `dbr-mail-imap`, each
written whole in one call, and each run reads them with the job's managed identity:
`dbr run`, `dbr letters` and the letters pass in `dbr scheduled` only `dbr-mail-smtp` and
only while sending is on (both keys), `dbr inbox` only
`dbr-mail-imap`. Both jobs share one identity, so that split is kept in code, not by
Azure (see [docs/DEPLOY.md](docs/DEPLOY.md#mail-settings)). Variables win: a side
whose host is set (`DBR_SMTP_HOST`, `DBR_IMAP_HOST`) comes wholly from the
environment. A missing, unparsable or partial secret means that side is not set up:
nothing is sent, and the inbox reads nothing.

## Web UI

A small web page to see and steer the agent for your family. It reads the same data
directory and household file as the job:

- **Overview**: whether sending is on, with both keys (shown, not changed here), the last cycle and
  inbox run, and per family member the requests written, sent, confirmed removed and
  waiting.
- **Family**: each member with their consent; add, edit or remove a member. The
  household file is checked with the same rules as `dbr check`, written atomically, and
  the previous version is kept in `<data dir>/backups/` for up to 30 days. The last
  member cannot be removed.
- **Brokers**: each member's latest status at each broker. Once a letter is queued, the request's own state from the request ledger
  is shown: queued, waiting for reply, reminder sent, final notice sent, confirmed, no
  record, no answer, refused, unresolved, or not certain it was sent.
- **Inbox**: per broker, counts of reply kinds and link statuses. Nothing from mail text.
- **History**: the evidence log, newest first, ids and statuses only.
- **Settings, Household**: the state of residence and the reply address
  (`contact_email`); the household id is shown, not edited. Written like a family edit.
- **Settings, Mailbox**: the broker mailbox. **Connect Outlook** connects an
  Outlook.com account with Microsoft's device code sign-in (no JavaScript): the page
  shows a code and Microsoft's sign-in address, **Finish sign-in** checks that the
  signed-in account is the one entered, and saves the sign-in (a refresh token) to the
  mail Key Vault, never shown. **Disconnect Outlook** (or saving a password mailbox)
  overwrites that sign-in with one that holds no refresh token; also remove the app's
  access in your Microsoft account. The second form takes another provider's address, app
  password and, for Other, the SMTP and IMAP servers and the authserv-id. Both set the
  one folder the inbox reads. Before saving, the page logs in to both servers and
  leaves (SMTP: TLS, login, QUIT; IMAP: login, the folder read-only, logout), sending
  and reading nothing; only if both work does it save, to the mail Key Vault on Azure,
  never to disk. It shows whether each secret is set and when it was saved, and fills
  in the form from what is saved, never a password or token. A blank password keeps
  the stored one only while the servers and address stay as saved. With no mail vault
  (on your own computer) it lists the variables to set instead.
- **Run**: the schedule and two buttons. The main job runs `dbr scheduled` every 15
  minutes. **Off** (the default): nothing runs by itself. **Weekly**: read the inbox
  once a UTC day, and run a cycle at the first check at least 7 days (UTC dates) after
  the last cycle started. **Monthly**: the same with 30 days. **Start a cycle** and
  **Read the inbox** only write a request time into the settings file
  (`run_requested_at`, `inbox_requested_at`), at most once in 10 minutes each; the
  page says "Starts within 15 minutes" and shows a waiting request as "requested at
  ..., waiting for the next check". The next check honours it whatever the schedule,
  `off` included, and drops it if it has waited more than two hours. The page starts
  no job and holds no Azure role on the jobs, and nothing typed on it is stored or
  reaches a job. Locally the buttons work the same, and `uv run dbr scheduled`
  honours the request. The page shows the last runs of the cycle, the inbox read and the
  letters pass (started, and finished with an exit code, still running, or did not
  finish), the next scheduled cycle and the send gate (shown, not changed here). With
  weekly or monthly and no cycle run yet, the first one starts at the next check. The
  settings file is written atomically with a backup.
- **Sending**: the send gate's two keys, and a preview of every letter the next cycle
  would send: for each family member with consent and each broker that is on and has a
  removal email in the catalog, the subject and the whole letter with the household's
  real details, plus who and which brokers are skipped and why. The previews are in
  groups: direct letters and samples of the follow-ups. At most 10 letters go a day,
  all kinds together. A preview is built from files only. Making the preview
  visits no site and sends nothing. **Turn my switch on** needs the box "I have read the
  letter previews above" ticked, is refused if the letters changed since the page was
  loaded (checked again under the settings lock), and records when, who (`owner`
  locally, otherwise a hash of the sign-in id) and a fingerprint of the letters read.
  After a family edit, a change of state or a new catalog the letters differ from that
  fingerprint and sending is held ("letters changed since you turned sending on") until
  you read the previews and turn it on again. **Turn my switch off** always works, and
  holds a cycle that is already running before its next request. With the Azure switch off the page says
  turning yours on has no effect until the Azure switch is turned on in Terraform.
- **Settings, Brokers**: a box per catalog broker (name, how a request reaches it,
  known hurdles). The settings file keeps the brokers turned **off**
  (`disabled_brokers`), so a broker added to the catalog later starts on, and is listed
  on the Sending page before any letter can go to it. A broker that is off gets
  no letter; a cycle writes one evidence line with the ids it skipped.
  Brokers the catalog marks off by default stay off until you opt in (`enabled_brokers`
  in the settings file). The brokers are in groups. Every enabled broker that takes
  email gets one direct letter per family member with consent, once per person and
  broker; the largest tier in the catalog includes the three credit bureaus (Equifax,
  Experian, TransUnion). A direct letter reveals only the name, city and state and the
  reply address. An old `letter_mode` key in a settings file is retired: it is ignored
  and not written back.
- **Settings, Letters**: your own intro (after "Hello,") and closing (after "Please
  confirm by reply once it is done.", before the signature), each at most 600
  characters and 8 lines. Only letters (accented Latin letters too), digits, spaces and
  `. , ; : ' " ! ? ( ) -` are allowed (after NFKC normalisation; curly quotes become
  plain ones), with no dot or `@` between two letters or digits (web addresses, domains,
  email addresses, numbers like 1.5), no `Label:` lines or lines imitating the listing,
  and no legal claims (law words such as act, code, section, rights; US state names, and
  their two-letter codes in capitals); an error names the rule, never your text. Your
  words go only in the letters you sign: your own (the household's first `self`
  member) and those for a minor; another adult's letter keeps the default wording. The
  opener with the legal basis (or the guardian opener for a minor), the name and
  places, the confirm sentence and the signer stay fixed. **Preview** shows an
  example letter without saving.

Changing the brokers or the letter wording turns your sending switch
off again, so you
read the new previews before any of them can go. The settings file holds no personal
data except your own letter words, if you write any; a choice in it that is not valid
is read as its default with a note, and while a note stands your switch counts as off.

A cycle, scheduled or started from the page, visits no broker site: it only writes
direct letters. Letters are built from the household file and the catalog, so a new
catalog or a family change alters the previews and holds sending until you read them
again. Letters from old listing-based cycles still load: a sent, uncertain or closed
one blocks a new direct letter to that person and broker and keeps its follow-ups; a
queued or failed one never sends and blocks nothing.

The UI never starts a job, sends, searches a broker, opens a link or changes the Azure
switch. Of the send gate it sets only your household's key, on the Sending page; nothing
goes out until the Azure switch is on as well, and then only from the jobs, through the
outbox. Its only way to ask for work is the Run page's two buttons, which write a request
for the main job's next check. URLs use opaque ids, never names; every form is
CSRF-protected; pages carry a strict Content-Security-Policy and
`Cache-Control: no-store`; nothing personal is logged. A failed mail check shows the
side and the error's type only, never the server's text.

On your own computer, with no sign-in, bound to loopback only:

```bash
uv sync --extra web
uv run dbr web --local          # http://127.0.0.1:8000
```

`dbr web` always binds 127.0.0.1 unless `--host` says otherwise. Locally it answers
only requests addressed to 127.0.0.1, localhost or [::1] (so a look-alike host name
cannot reach it from another web page) and refuses form posts from other sites. Removing
the last family member is refused: a household needs at least one. Previous versions of
the household file are kept in `<data dir>/backups/` for up to 30 days, at most the
newest 20. On your own computer the backups directory is owner-only (mode 0700); on the
Azure Files share file modes protect nothing (see `resources/storage/stack-decision.md`).

On Azure it runs as a scale-to-zero container app behind Entra ID sign-in, for the
signed-in owner only (`DBR_WEB_ALLOWED_PRINCIPAL_IDS`), from its own Terraform stack
(`resources/web`) with its own identity. It is created internal and opened to the
internet only after sign-in is in place, and in that mode `dbr web` refuses to start
outside Azure Container Apps. All the app's resources live in one resource group,
`rg-dbr-prod`, and the web UI is served at `https://dbr.moedim.dev`. Setup: see the
"Web UI" section of [docs/DEPLOY.md](docs/DEPLOY.md).

## Status

| Piece | State |
|-------|-------|
| Agent core: models, start step, direct letters, outbox, workflow, CLI | Built; direct letters only, no site search |
| Broker catalog | Built; contact channels imported |
| Request ledger, letters pass and follow-ups (`dbr letters`) | Built; sending off |
| Site search, matching and listing letters | Removed; parked ideas are in [docs/FEATURES.md](docs/FEATURES.md) |
| Sightings: search-engine search (Tavily), rule matching, evidence only | Built; off behind two keys |
| Email: SMTP transport and the inbox agent (IMAP, read-only) | Built; sending off |
| Repair agent | Parked with site search; see [docs/FEATURES.md](docs/FEATURES.md) |
| Azure infrastructure (nine Terraform stacks, image, pipelines, setup scripts, alerts) | Built; see [docs/DEPLOY.md](docs/DEPLOY.md) |
| Web UI (`dbr web`) | Built; owner-only behind Entra sign-in; household, mailbox, broker and letter settings; schedule and run requests; the household's sending switch with letter previews |
| Sending requests | Off: the Azure switch stays off until the owner says yes |

## Safety

- The repo is public: CI runs [gitleaks](https://github.com/gitleaks/gitleaks), and
  `.gitignore` blocks household files, `.env`, evidence and checkpoints.
- Broker pages and replies are treated as untrusted data; nothing in them is obeyed.
- Checkpoints hold the household's details while a cycle runs, so they stay in the data
  directory (an encrypted volume on Azure) and are deleted when the cycle ends, finished
  or failed, and before the next cycle starts. Nothing resumes a cycle from them.
- A child's request is written by their parent or guardian and cites no law.
- No CAPTCHA solvers, and no broker site is visited by a cycle.

## License

MIT
