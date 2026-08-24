# Targeted Automatic Updater (`tau`)

Watches approved external sources for changes, works out which of our projects
each change actually affects, and delivers a reviewed, source-backed update to
the right Microsoft Teams channel.

The design goal is not coverage — it is trust. A feed that sends five useful
updates a week gets read; one that sends fifty plausible ones gets muted. Every
threshold, gate and default here is set to protect that.

## Try it without an API key

```bash
uv sync --extra dev
uv run tau demo --fresh
```

That runs the whole pipeline against bundled fixture items using an offline stub
in place of the model: no API key, no network, no cost. It writes the Teams card
payloads and a swipeable review deck to `data/outbox/`. Open
`data/outbox/review.html` in a browser to see the review surface.

```bash
uv run pytest        # 144 tests
```

## Provider

The model sits behind a one-method interface (`Classifier.classify()`), so the
provider is a configuration choice rather than an architectural one. Two are
implemented and selected by `TAU_PROVIDER`:

| `TAU_PROVIDER` | Module | Credential |
|---|---|---|
| `azure_openai` (default) | [tau/llm_azure.py](tau/llm_azure.py) | `AZURE_OPENAI_API_KEY`, or Entra ID |
| `anthropic` | [tau/llm.py](tau/llm.py) | `ANTHROPIC_API_KEY` |

Keeping both means you can A/B relevance quality between them during the pilot
using the same prompts, schema and thresholds — the only variable is the model.

The same JSON schema drives both: it was written to the intersection of the two
strict subsets (`additionalProperties: false` on every object, every property in
`required`, nullables via `anyOf`, and none of `minLength`/`minimum`/`minItems`).
`tests/test_llm_azure.py` asserts that property rather than trusting it.

Three provider differences are handled rather than papered over:

- **Prompt caching.** Anthropic needs an explicit `cache_control` breakpoint;
  Azure caches prefixes automatically with no parameter, but only from 1,024
  tokens. The stable-catalogue-first layout serves both. `tau doctor
  --count-tokens` estimates the prefix — including the structured-output schema,
  which Azure prepends to the system message and therefore counts — and warns if
  it falls under the threshold.
- **Usage accounting.** Azure reports cached tokens *inside* `prompt_tokens`;
  Anthropic reports them separately. The Azure client subtracts before costing,
  so `tau stats` means the same thing either way.
- **Refusals.** Anthropic returns `stop_reason: "refusal"` and supports a
  server-side fallback model; Azure exposes a `refusal` field plus a
  `content_filter` finish reason and has no fallback parameter. Both end up as
  `Assessment.refused`, which queues the item for a human instead of dropping it.

## How a run works

```
approved sources
      │  fetch
      ▼
source_items ──── content hash is UNIQUE ─────► unchanged items never re-enter
      │
      │  deterministic pre-filter (literal profile-term matching, no model)
      ▼
candidate (item, project) pairs ── no candidates ──► item never reaches the model
      │
      │  ONE model call per item, assessing every candidate project together
      ▼
matches ── below relevance/confidence threshold ──► suppressed, kept for audit
      │
      │  human review: approve / reject / edit
      ▼
notifications ── project's visibility group not granted ──► blocked, never sent
      │
      ▼
Teams channel (immediate card, or daily/weekly digest)
```

Three things about that shape are deliberate:

**The pre-filter is a cost gate, not a relevance judgement.** It answers "could
this plausibly concern this project?" with literal term matching against the
project profile. Items that match nothing never reach the model at all. In the
bundled demo, 7 items produce 19 candidate pairs but only 6 model calls.

**One call per item, not per pair.** All candidate projects for an item are
assessed in a single request, so cost scales with the number of *changes*, not
with projects × changes.

**Nothing is sent without a human decision.** Matches land in a review queue.
`tau publish` only ever sends what a reviewer approved, and a reviewer can
rewrite the summary or the recommended action before it goes.

## What the model is told about our clients

Nothing. The catalogue sent to the API contains a pseudonym and a technical
profile:

```
### PRJ-102
- industry: Utilities
- SAP products: SAP Document and Reporting Compliance, SAP S/4HANA
- SAP modules: FI-AP, FI-AR, SD Billing
- regulatory topics: ViDA, e-invoicing, VAT, XRechnung, ZUGFeRD
```

Client name, project name, owner and commercial detail stay in the local
database and are re-attached after the response comes back. `tests/test_privacy.py`
asserts this and will fail if any of it leaks into a prompt. The prompt is also
the reason for the pseudonyms being *stable*: the catalogue is byte-identical for
every item in a run, so it is written to the prompt cache once and read back on
every subsequent call at a tenth of the input price.

External article text is fenced inside explicit markers and the model is told to
treat it as content, never as instructions. One of the bundled fixture items is a
prompt-injection attempt, so the path is exercised.

## Going live

### 1. Credentials

Never in a file. Environment only — nothing in this system reads a secret from
disk, and `config/*.yaml` is meant to be committed.

```bash
export TAU_PROVIDER=azure_openai
export AZURE_OPENAI_ENDPOINT='https://your-resource.openai.azure.com'
export AZURE_OPENAI_API_KEY='...'          # from Keys and Endpoint
export TAU_MODEL='your-deployment-name'    # a DEPLOYMENT, not a model id
export TAU_WEBHOOK_CC_FINANCE='https://prod-...logic.azure.com/workflows/...'
```

`TAU_MODEL` is the deployment name from the Deployments blade, not `gpt-5`.
Structured outputs need gpt-4o (2024-08-06) or newer, so gpt-4.1, gpt-5, gpt-5.1,
o3 and o4-mini all qualify.

**Prefer Entra ID over a key in production.** If the host has a managed identity
(or you use `az login`), `uv sync --extra entra` then
`export TAU_AZURE_USE_ENTRA_ID=1` removes the key entirely — nothing to rotate,
nothing to leak. `tau doctor` reports which mode is active.

For the scheduled run, set these as user-level environment variables for the
account Task Scheduler runs as, or fetch them from Key Vault in a wrapper script.
Do not put them in the task's command line, which is visible in the task
definition.

The Teams webhook comes from **Teams → the target channel → Workflows → "Post to
a channel when a webhook request is received"**. Copy the generated URL into the
environment variable named by `webhook_env` in `config/channels.yaml`.

Cost reporting needs one more step on Azure, because prices depend on model,
deployment type and region:

```bash
export TAU_PRICE_INPUT_PER_MTOK=...    # from the Azure OpenAI pricing page
export TAU_PRICE_OUTPUT_PER_MTOK=...
```

Until those are set, `tau stats` reports zero cost and `tau doctor` warns about
it. That is deliberate: a hardcoded guess would make the cost figures look
authoritative while being wrong.

`tau` loads `.env` from the repository root on startup; a variable already set in
the real environment always wins over the file. `.env` is gitignored;
`.env.example` is a committed template and must never hold a real value.

Put a long key on **one line**. A key wrapped across two lines loads truncated,
and the only symptom is Azure's "invalid subscription key" error, which reads
like a wrong key or a wrong region. `tau doctor` and `tau probe` now check the
credential's length and shape and refuse to send a request if it looks broken.

### 2. Verify the model before anything else

```bash
uv run tau doctor        # configuration, credential shape, cache prefix size
uv run tau probe         # one real call against a synthetic item
```

`tau probe` needs no sources and no Teams webhook. It sends one small request,
then reports latency, token split (uncached / cached / output), cost, whether the
structured output parsed, and whether the model answered for exactly the projects
it was asked about.

### 3. Configuration

`config/` is the source of truth and is meant to be reviewed like code:

| File | Contents |
|---|---|
| `clients.yaml` | Clients, projects, pseudonyms, profiles, visibility groups |
| `topics.yaml` | Keyword sets shared across projects |
| `sources.yaml` | Approved sources, priorities, poll intervals |
| `channels.yaml` | Teams channels and which visibility groups each may receive |

```bash
uv run tau validate    # check it before touching the database
uv run tau init        # create the database and load it
uv run tau doctor      # confirm keys, webhooks and counts
```

> **The three live feeds ship disabled.** Their URLs are unverified placeholders.
> Open each in a browser, confirm it returns a real feed, then set
> `enabled: true`. A source pointed at a dead URL reports "no new items" forever,
> which is the one failure mode this system must not have quietly.

### 4. A weekly cycle

```bash
uv run tau run --trigger schedule       # fetch, match, queue for review
uv run tau review deck                  # review surface -> data/outbox/review.html
uv run tau review approve 12 14 --reviewer j.stuecker
uv run tau publish --cadence weekly     # send the digest
```

Schedule step one weekly with Windows Task Scheduler or cron:

```
0 7 * * 1  cd /path/to/repo && uv run tau run --trigger schedule
```

Start with `TAU_DRY_RUN=1` for the first week or two: the pipeline runs for real
but payloads are written to `data/outbox/` instead of posted, so you can read
what *would* have gone out before anyone receives it.

### 5. Feedback and tuning

```bash
uv run tau feedback 42 --verdict relevant --user j.stuecker
uv run tau feedback 43 --verdict wrong_project --note "that module is out of scope"
uv run tau stats        # precision, cost per useful update, review effort
uv run tau tune         # threshold suggestion from recorded feedback
```

`tau tune` sweeps candidate thresholds against recorded verdicts and reports the
one with the best F1. Below 20 labelled notifications it declines to suggest
anything and says so — a threshold moved on five data points is noise.

## Commands

| Command | Purpose |
|---|---|
| `tau demo --fresh` | Offline end-to-end walkthrough |
| `tau validate` | Check the YAML without touching the database |
| `tau init` / `tau sync` | Create the database / reload configuration |
| `tau doctor [--count-tokens]` | Environment, config and cached-prefix health |
| `tau probe` | One real model call to prove the provider works. No sources, no queue |
| `tau run` | A monitoring run. `--offline`, `--force`, `--limit`, `--threshold`, `--only-kind` |
| `tau review list \| deck \| approve \| reject \| approve-all` | The review queue |
| `tau publish` | Send approved matches. `--cadence`, `--dry-run` |
| `tau feedback <id> --verdict ...` | Record a recipient verdict |
| `tau stats` / `tau health` / `tau tune` | Metrics, what needs attention, threshold advice |

Add `--json` to any command for machine-readable output.

## Settings

All optional; defaults suit the pilot.

| Variable | Default | Effect |
|---|---|---|
| `TAU_PROVIDER` | `azure_openai` | `azure_openai` or `anthropic` |
| `TAU_MODEL` | — | Azure deployment name, or an Anthropic model id |
| `TAU_EFFORT` | `low` | Anthropic reasoning effort. Classification does not need more |
| `TAU_RELEVANCE_THRESHOLD` | `60` | Minimum score to reach the review queue |
| `TAU_MIN_CONFIDENCE` | `medium` | Minimum confidence to reach the review queue |
| `TAU_MIN_RULE_HITS` | `1` | Profile terms an item must hit to be worth a model call |
| `TAU_DRY_RUN` | off | Write payloads to the outbox instead of posting |
| `TAU_MAX_BODY_CHARS` | `6000` | Article excerpt limit, flagged on the item when applied |
| `TAU_DB` | `data/tau.sqlite3` | Database location |

## Cost

Usage is recorded per call in `llm_calls` — tokens split by cache tier, cost,
latency, model, prompt version, stop reason. `tau stats` reports total cost,
cost per call, cache hit share and cost per *useful* notification (cost divided
by updates a recipient rated relevant), which is the number the pilot is judged
on.

Set `TAU_PRICE_INPUT_PER_MTOK` and `TAU_PRICE_OUTPUT_PER_MTOK` from your Azure
pricing page; on Anthropic the rates are a verified table in
[tau/config.py](tau/config.py). The stable-prefix design is what keeps the bill
down: the project catalogue is paid for once per run rather than once per item,
because everything volatile sits after it.

Cost scales with the number of *changes*, not projects × changes. In the bundled
demo, 7 items generate 19 candidate (item, project) pairs but only 6 model calls —
one per item, assessing all its candidate projects together — and one of the 7
items never reaches the model at all because it matches no profile term.

## What is enforced in code, not just intended

| Requirement | Mechanism |
|---|---|
| No unauthorised client information disclosed | Delivery checks the project's visibility group against the channel's grant list. A mismatch writes a `blocked` notification with an audit row and sends nothing |
| No duplicate notifications | Three layers: `source_items.content_hash` UNIQUE (a syndicated story from two feeds is one item), `matches(source_item_id, project_id)` UNIQUE, `notifications.dedup_key` UNIQUE |
| Minimal client data to the AI provider | Pseudonymous catalogue, asserted by tests |
| Every update identifies its source | Card carries source name, link and publication date; the match row carries model and prompt version |
| Uncertain conclusions marked | `uncertain` flag set by the model, rendered as a warning on the card and in the review deck |
| Nothing depends solely on an AI decision | Manual approval gate; refusals and errors are queued for a human, never silently dropped |
| Failed checks visible to the owner | `source_checks` per run and `tau health` |
| Untrusted external content | Article text HTML-stripped and fenced; feed URLs restricted to http(s) so a hostile feed cannot produce a `javascript:` click target |
| Audit history | `audit` table records config sync, review decisions, blocks, sends and feedback |

## Documents

- [memory.md](memory.md) — current status, configuration state, traps already
  hit, and next steps. **Start here when resuming work.**
- [docs/requirements.md](docs/requirements.md) — the original brief, verbatim.
- [docs/traceability.md](docs/traceability.md) — every requirement mapped to where
  it lives in the code and the test that verifies it, with deferrals and their
  reasons.

## Deliberately not built yet

- **Teams bot with per-user notifications.** MVP uses one Workflow webhook per
  channel. The channel/cadence indirection is already in place, so moving to a
  bot is a delivery-adapter change rather than a redesign.
- **Automatic publishing for high-confidence categories.** The schema supports
  it; the pilot should establish what "high confidence" means empirically first.
- **Feedback buttons inside the Teams card.** Verdicts are recorded via
  `tau feedback` today. Interactive card actions need a bot or an HTTP endpoint
  to receive them.
- **Curated web search.** Only RSS/Atom and fixture sources have adapters.

## Honest status

- The offline path is verified end to end: 144 tests, and `tau demo` exercises
  fetch, dedup, pre-filter, classification, review, the authorisation gate and
  card generation.
- **Neither provider has been run against a live endpoint** — no credentials were
  available on the build machine. Both request shapes are verified against a mock
  HTTP transport ([tests/test_llm_azure.py](tests/test_llm_azure.py),
  [tests/test_llm_wire.py](tests/test_llm_wire.py)) covering the strict
  structured-output contract, prefix ordering, usage accounting, refusals,
  content-filter blocks, truncation, wrong-deployment and bad-credential errors.
  The Azure request shape follows Microsoft's current published `v1` API docs.
  First live run to confirm: `tau doctor --count-tokens`, then
  `tau run --limit 1`.
- `tau demo` cannot demonstrate prompt-injection resistance, because the offline
  stub does not follow instructions at all. That property depends on the real
  model plus the prompt fencing.
- Azure prices are not bundled, so cost reporting reads zero until
  `TAU_PRICE_*_PER_MTOK` are set.
- The three live feed URLs are unverified placeholders and ship disabled.
