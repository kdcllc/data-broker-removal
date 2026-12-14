# data-broker-removal

Agents that find your listings on data-broker and people-search sites and ask for them to
be removed, again and again, with no manual steps.

> **Used first for personal and family use.** This runs for the owner and their family
> before it serves anyone else. Customer sign-up, billing and multi-tenant features come
> later (see [docs/PLAN.md](docs/PLAN.md)); the code already keys every record by
> household so it can grow into that platform without a rewrite.

## How it works

One removal cycle is a [Microsoft Agent Framework](https://github.com/microsoft/agent-framework)
graph workflow, checkpointed after every step:

```
scout ──▶ match ──▶ request ──▶ outbox
```

- **Scout** searches each broker for each family member: one results page per person per
  broker per cycle, from saved results, saved pages or a headless browser. A bot check
  is recorded as blocked and left alone. Real broker search flows are not captured yet,
  so on live brokers it records "no flow" for now.
- **Match** decides whether a listing is really that person. Clear cases are settled by
  rules; the grey zone goes to an MAF agent on a small Azure OpenAI model. With no model,
  unsure listings are checked again next cycle, never filed on a guess.
- **Request** writes the removal request from fixed templates. It cites a privacy law only
  where the person actually lives under one (California's CCPA, or another state's law);
  everywhere else, including North Carolina, it is a polite voluntary request.
- **Outbox** is the only way anything leaves. Its send gate is **off by default**: every
  request is held until you turn sending on.

Every step writes an append-only evidence log with ids, never names or contact details.

## Your family's data

Each family member is a separate profile with a recorded consent value (`self`, `agreed`,
`guardian`, or `none`, which skips them). Real details never go in this repo:

1. Copy `examples/household.example.yaml` (fictional) to `~/.local/share/dbr/household.yaml`.
2. Fill in real details there. In Azure the same YAML is a Key Vault secret.

## Run it

```bash
uv sync          # Python 3.12, the locked dependencies and the dev tools
uv run dbr check --household ~/.local/share/dbr/household.yaml
uv run dbr run --household ~/.local/share/dbr/household.yaml --fixtures tests/fixtures/search
uv run pytest
```

The Scout has three searchers. `fixtures` (the default) reads saved JSON results.
`saved` loads saved results pages (`<host>.html`) through the search flows, with no
network. `browser` loads each results page in headless Chromium:

```bash
# saved pages (the fictional test brokers)
uv run dbr run --household examples/household.example.yaml \
  --catalog tests/fixtures/search_catalog.yaml --flows tests/fixtures/search_flows.yaml \
  --searcher saved --pages tests/fixtures/pages

# headless Chromium
uv sync --extra browser
uv run playwright install chromium
uv run dbr run --household ~/.local/share/dbr/household.yaml --searcher browser
```

The bundled `src/dbr/catalog/search_flows.yaml` is empty on purpose: each broker's flow
is added only after it is captured and verified against that broker's live site. Until
then the browser searcher records `no_flow` for that broker. The run summary prints how
many searches were found, none, blocked, no_flow and error, never names.

Optional Azure OpenAI for the match agent (signs in with your Azure identity, no key):

```bash
uv sync --extra azure
export AZURE_OPENAI_ENDPOINT=https://<your-resource>.openai.azure.com
export AZURE_OPENAI_DEPLOYMENT=<deployment-name>
```

## Status

| Piece | State |
|-------|-------|
| Agent core: models, scout, match, request, outbox, workflow, CLI | Built |
| Broker catalog | Seed list; contact channels imported next |
| Browser searcher (saved pages and headless Chromium) | Built; real broker flows not yet captured |
| Inbox and repair agents | Planned |
| Azure Container Apps infrastructure (Terraform, image, pipelines) | Built; see [docs/DEPLOY.md](docs/DEPLOY.md) |
| Sending requests | Off until the owner says yes |

## Safety

- The repo is public: CI runs [gitleaks](https://github.com/gitleaks/gitleaks), and
  `.gitignore` blocks household files, `.env`, evidence and checkpoints.
- Broker pages and replies are treated as untrusted data; nothing in them is obeyed.
- Checkpoints hold the household's details while a cycle runs, so they stay in the data
  directory (an encrypted volume on Azure) and are deleted when the cycle finishes.
- A child's request is written by their parent or guardian and cites no law.
- No CAPTCHA solvers, and one results page per person per broker per cycle.

## License

MIT
