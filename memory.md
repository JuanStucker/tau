# Status and handover — Targeted Automatic Updater (`tau`)

Last updated: 2026-08-24. Written so work can resume cold. No secrets in this
file; see [Configuration state](#configuration-state) for where they live.

## Where things stand

**The system is built and working end to end against the live Azure endpoint.**
156 tests pass across 11 test files; 18 modules under `tau/`.

| Piece | State |
|---|---|
| Fetch, dedup, pre-filter, classify, review, delivery, feedback, reporting | Built, tested |
| Azure OpenAI provider | **Verified against the live endpoint** |
| Anthropic provider | Built, verified against a mock transport only |
| Teams delivery | Built; webhook is in local `.env`; **never sent a real message** (dry-run on) |
| Live RSS feeds | Configured but **disabled** — URLs unverified |
| Cost reporting | Wired, but reads zero until prices are set |

Read [README.md](README.md) first, then [docs/traceability.md](docs/traceability.md)
which maps every requirement to its code and test. The original brief is in
[docs/requirements.md](docs/requirements.md).

## Resume in one minute

```bash
uv sync --extra dev --extra tokens
uv run pytest -q                 # expect 156 passed
uv run tau doctor                # config + credential health
uv run tau probe                 # one real model call
uv run tau demo --fresh          # whole pipeline offline, no cost
```

Current database state: 7 matches pending review, 7 suppressed, 0 notifications
sent, 3 real LLM calls made. `uv run tau review list` shows the queue.

## Configuration state

Live values are in `.env` (gitignored). `.env.example` is the committed template
and must never hold a real value. `tau` loads `.env` automatically on startup;
a variable already set in the real environment wins over the file.

| Setting | Value |
|---|---|
| `TAU_PROVIDER` | `azure_openai` |
| `AZURE_OPENAI_ENDPOINT` | `https://ponturoopenai.openai.azure.com` |
| `TAU_MODEL` | `gpt-4o-mini` — a **deployment** name, not a model id |
| `AZURE_OPENAI_API_KEY` | in `.env`. 84 chars, starts `6`. Shared Innovation Lab key |
| `TAU_DRY_RUN` | `1` — payloads go to `data/outbox/`, nothing is posted |

Source of truth for these: the Innovation Lab n8n Quick Start Guide (Alex Kraft,
v2.0, 15.12.2025), section "Anlegen von Azure OpenAI Credentials". It also lists
`text-embedding-3-large` for embeddings, which this system does not use, and API
version `2024-12-01-preview` — not needed, because the client uses the
`/openai/v1/` path which takes no api-version.

**The key is a shared organisational credential**, not a personal one. The guide
says explicitly not to pass it on. Do **not** regenerate it to "be safe" — that
would break n8n for everyone else at Ponturo. The project lives in a **private**
GitHub repo; `.env` is gitignored and must stay that way. The Teams webhook URL
is also only in `.env` — never commit it.

## Traps already hit — do not rediscover these

1. **The key's leading character is easy to lose.** It starts with `6`. A key
   pasted without it is 83 chars and gives a 401 that reads like a wrong region.
   Azure returns the *byte-identical* 401 for a bogus key, so the message tells
   you nothing. `tau probe` now prints a three-cause checklist on any 401.
2. **The deployment is `gpt-4o-mini`, not `gpt-5-mini`.** A wrong deployment name
   gives 404 `DeploymentNotFound`, which `tau probe` explains.
3. **Prompt caching is best-effort, not guaranteed.** Measured: one call served
   1,408 of 1,435 input tokens from cache; the run overall hit 54%. Some calls
   miss with an identical prefix. Treat it as a discount, never a guarantee.
4. **The structured-output schema counts toward Azure's 1,024-token cache
   minimum** — verified. The system prompt alone is ~877 tokens; with the schema
   the prefix is ~1,308, which is why caching engages. `tau doctor
   --count-tokens` reports this. If the project catalogue shrinks, caching stops.
5. **`prompt_cache_retention` is harmless on gpt-4o-mini** — tested; it caches
   marginally more, not less. Not the cause of any cache miss.
6. **Azure reports cached tokens *inside* `prompt_tokens`.** They are subtracted
   before costing. Anthropic reports them separately. Do not "simplify" this.
7. **Tests must stay hermetic.** `tests/conftest.py` has an autouse fixture that
   clears `TAU_*`/`AZURE_OPENAI_*`/`ANTHROPIC_*` and points `TAU_ENV_FILE` at a
   non-existent path. Without it the suite picks up the real `.env` and could
   make a live API call from a test run.

## Design decisions worth preserving

**The model never sees a client name.** It gets a pseudonym (`PRJ-102`) plus the
technical profile — SAP products, modules, technologies, regulatory topics.
Names, owners and commercial detail stay in SQLite and are re-attached after the
response. `tests/test_privacy.py` fails if this leaks. This also makes the
catalogue byte-identical per run, which is what lets it sit in the prompt cache.

**The pre-filter is a cost gate, not a relevance judgement.** Literal term
matching decides which items are worth paying an LLM for. One model call per
item covers all its candidate projects, so cost scales with the number of
*changes*, not projects × changes. In the last real run: 7 items → 14 candidate
pairs → 3 model calls.

**Four guarantees are enforced by constraints, not intentions:** the
authorisation gate (project visibility group vs channel grant list) writes a
`blocked` row and an audit record rather than sending; duplicate notification is
impossible across three UNIQUE constraints; nothing publishes without an
approved status; feed URLs are restricted to http(s).

**Providers sit behind a one-method protocol** (`Classifier.classify()` in
`tau/llm.py`), selected by `tau/providers.py::build_classifier`. Never call a
provider module from the pipeline directly. Keeping Anthropic alongside Azure
lets relevance quality be A/B compared with identical prompts and thresholds.

**Prompt version is recorded per match.** Currently `relevance-v2`. Bump it in
`tau/prompts.py` whenever the prompt changes, so old and new matches stay
distinguishable in the database.

## Quality observations from the live run

The model's judgement looked sound: on the ViDA item it selected exactly the two
projects carrying `ViDA` in their profile and named that as the reason; on the
security item it selected the projects listing `SAP Fiori`. It kept 7 of 14
candidate pairs. Each `reason` pointed at a specific profile element a reviewer
can check in seconds.

One bug was found and fixed: the model was returning the item's *publication*
date as `effective_date`, which would mislead a consultant reading the card. The
schema description now states explicitly that the header's `published` field is
never the effective date. Fixed and confirmed — it now returns "not stated" when
the body gives no date, and correctly extracted "1 July 2030" when it did.

## Next steps, in order

1. **Set prices** so cost reporting works: `TAU_PRICE_INPUT_PER_MTOK` and
   `TAU_PRICE_OUTPUT_PER_MTOK` from the gpt-4o-mini row of the Azure OpenAI
   pricing page. Everything else in `tau stats` is already live.
2. **Verify the three live feed URLs** in [config/sources.yaml](config/sources.yaml)
   and set `enabled: true`. They ship disabled because the URLs are unverified
   placeholders — a source pointed at a dead URL reports "no new items" forever,
   which is the one failure this system must not have quietly.
3. **Replace the sample client data** in [config/clients.yaml](config/clients.yaml)
   with the real Competence Center projects. Keep `ref` values opaque. Run
   `tau validate` — it separates hard errors from warnings, and warns about a
   project mapped to a channel that is not authorised for it.
4. **Send a real Teams card once dry-run looks right.** The webhook is already
   in local `.env` as `TAU_WEBHOOK_CC_FINANCE`. Keep `TAU_DRY_RUN=1` until the
   payloads in `data/outbox/` are acceptable, then turn dry-run off for one
   `tau publish`. Note `visibility_groups` in
   [config/channels.yaml](config/channels.yaml) is a local label, not an Entra
   group — nothing to look up in Azure for it.
5. **Consider Entra ID** instead of the shared key for production:
   `uv sync --extra entra`, `az login`, `TAU_AZURE_USE_ENTRA_ID=1`. Nothing to
   rotate, nothing to leak. The Azure CLI is not installed on this machine yet.
6. **Collect feedback** during the pilot (`tau feedback <id> --verdict ...`), then
   `tau tune` once there are 20+ labelled notifications. It declines to suggest a
   threshold below that, deliberately.

## Known gaps

- The Anthropic provider has never run against a live endpoint (mock only).
- No real Teams message has ever been sent.
- Prompt-injection resistance is structurally in place and tested, but cannot be
  demonstrated offline because the stub classifier does not follow instructions.
  One bundled fixture item is an injection attempt; worth checking what the live
  model does with it.
- Bulk reprocessing of rejected items is not implemented; single items can be
  re-decided.
- Deferred by choice, with reasons, in
  [docs/traceability.md](docs/traceability.md): Teams bot with per-user
  notifications, auto-publishing for high-confidence categories, feedback buttons
  inside the card, curated web search.
