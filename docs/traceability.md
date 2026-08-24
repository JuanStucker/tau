# Requirements traceability

Every requirement from [requirements.md](requirements.md), where it lives in the
code, and how it is verified. Deferred items are listed at the end with the
reason, not silently omitted.

Status: **enforced** = a constraint the code cannot violate (database constraint,
gate, assertion). **implemented** = built and tested. **partial** = built for the
MVP scope only. **deferred** = not built, with a reason.

## 1. Data and configuration

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Clients and associated projects | `config/clients.yaml`, `clients`/`projects` tables | implemented | `test_config.py` |
| Project context: products, modules, technologies, regulatory topics, responsible employee | `profile_json`, `owner_email` | implemented | `test_config.py` |
| Approved sources with priorities and polling frequencies | `config/sources.yaml`, `sources.priority`/`poll_hours` | implemented | `test_pipeline.py` |
| Map projects to Teams channels/groups | `config/channels.yaml`, `project_channels` | implemented | `test_delivery.py` |
| Store access permissions | `visibility_group` on project, `visibility_groups` on channel | **enforced** | `test_delivery.py::test_unauthorised_channel_is_blocked` |

## 2. Source monitoring

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Runs on a configurable schedule | `tau run --trigger schedule` + OS scheduler; `poll_hours` per source | implemented | `test_cli.py` |
| Retrieve new or changed content | `tau/sources.py`, `tau/pipeline.py::_ingest` | implemented | `test_pipeline.py` |
| Detect duplicates and previously processed content | `source_items.content_hash` UNIQUE; hash excludes source so syndicated copies collapse | **enforced** | `test_delivery.py::test_same_story_from_two_sources_is_ingested_once` |
| Record publication date, source, URL, content version | `source_items` columns incl. `version` | implemented | `test_pipeline.py` |
| Curated web search | — | deferred | see below |

## 3. Relevance matching

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Extract topics, products, affected components | LLM `change_summary` / `change_type` / `effective_date` | implemented | `test_llm_azure.py` |
| Match against client and project profiles | `tau/matching.py` pre-filter, then LLM assessment | implemented | `test_matching.py` |
| Relevance and urgency score | `matches.relevance` (0–100, clamped), `matches.urgency` | implemented | `test_pipeline.py::test_relevance_is_clamped_to_range` |
| Explain why relevant to a specific project | `matches.reason`, required to name a profile element | implemented | `test_delivery.py::test_card_contains_every_required_field` |
| Suppress low-confidence or irrelevant results | `relevance_threshold` + `min_confidence`; suppressed rows retained for audit | implemented | `test_pipeline.py::test_low_confidence_is_suppressed` |

## 4. Review and approval

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Review queue | `tau review list`, `tau review deck` | implemented | `test_review_feedback.py` |
| Approve, reject or edit | `tau review approve/reject --summary --action` | implemented | `test_delivery.py::test_reviewer_edits_reach_the_card` |
| Manual approval required | Nothing publishes without an `approved` status | **enforced** | `test_delivery.py::test_nothing_is_sent_without_approval` |
| Automatic publishing for high-confidence categories | — | deferred | see below |

## 5. Microsoft Teams delivery

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Teams Workflow webhook | `tau/delivery.py`, URL from env only | implemented | `test_delivery.py` |
| Adaptive Cards | `build_single_card`, `build_digest_card` (v1.4) | implemented | `test_delivery.py` |
| Card contains summary, project, reason, action, source link, date, confidence | `build_card_body` | implemented | `test_delivery.py::test_card_contains_every_required_field` |
| Immediate, daily or weekly delivery | `channels.cadence`; digest batches into one message | implemented | `test_delivery.py::test_digest_cadence_batches_into_one_message` |
| Later migration to a Teams bot | Channel/cadence indirection isolates the transport | prepared | — |

## 6. Persistent storage

| Requirement | Where | Status |
|---|---|---|
| Clients, projects, topics, source config | `tau/db.py` schema | implemented |
| Processed items and content hashes | `source_items` | implemented |
| Relevance matches and scores | `matches` | implemented |
| Approval and delivery status | `matches.status`, `notifications.status` | implemented |
| User feedback | `feedback` | implemented |
| Prevent duplicate notifications | `notifications.dedup_key` UNIQUE, `matches(source_item_id, project_id)` UNIQUE | **enforced** |
| SQLite is sufficient | SQLite with WAL and `PRAGMA user_version` migrations | implemented |

## 7. Security

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Credentials outside the source code | Environment only; `.env` gitignored; no secret is read from disk | **enforced** | `test_llm_azure.py` credential tests |
| Enforce project-level permissions before delivery | Authorisation gate writes `blocked` + audit row, sends nothing | **enforced** | `test_delivery.py::test_unauthorised_channel_is_blocked` |
| Treat external web content as untrusted | HTML stripped; article fenced in the prompt with an explicit instruction; feed URLs restricted to http(s); review deck escapes `<` and renders via `textContent` | implemented | `test_sources.py`, `test_privacy.py::test_untrusted_content_is_fenced` |
| Minimize client information sent to AI providers | Pseudonymous catalogue: refs + technical profile only | **enforced** | `test_privacy.py` (5 tests) |
| Audit history | `audit` table: config sync, review decisions, blocks, sends, feedback, refusals | implemented | `test_delivery.py`, `test_pipeline.py` |

## 8. Feedback and evaluation

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Five verdicts | `tau feedback --verdict` | implemented | `test_review_feedback.py` |
| Track precision and engagement | `tau stats` → `precision`, `engagement_rate` | implemented | `test_review_feedback.py::test_stats_reports_the_pilot_metrics` |
| Use feedback to improve thresholds | `tau tune` sweeps thresholds by F1; declines below 20 labels | implemented | `test_review_feedback.py` (2 tests) |
| Thumbs up/down or swipe surface | `tau review deck` — swipe, arrow keys, or y/n | implemented | `test_review_feedback.py::test_review_deck_is_self_contained` |

## 9. Operations

| Requirement | Where | Status | Verified by |
|---|---|---|---|
| Log successful and failed source checks | `source_checks` per run | implemented | `test_pipeline.py::test_source_failure_does_not_abort_the_run` |
| Retry temporary API and Teams failures | SDK retries for the model; exponential backoff in `_post`, 4xx not retried | implemented | `test_llm_azure.py::test_rate_limit_is_retried_then_reported` |
| Monitor AI usage and cost | `llm_calls` per call, split by cache tier; `tau stats` | implemented | `test_llm_azure.py::test_cached_tokens_are_separated_from_prompt_tokens` |
| Record which model and matching version produced each result | `matches.model`, `matches.prompt_version` | implemented | `test_delivery.py` |
| Failed checks visible to the owner | `tau health`, non-zero exit on real failures | implemented | `test_review_feedback.py::test_health_surfaces_failed_sources` |
| Reprocess failed or rejected items | Failed notifications stay `failed` and are retried by the next publish; rejected matches can be re-decided | partial | `test_review_feedback.py` |

## MVP scope

| Item | Target | Shipped |
|---|---|---|
| Competence Centers | 1 | 1 (`cc-finance`) |
| Projects | 5–10 | 6, asserted by `test_config.py` |
| Topics | 1–3 | 4 |
| Approved sources | 3 | 3 configured (**disabled** pending URL verification) + 1 offline fixture |
| Scheduled runs | weekly | `poll_hours: 168`, channel cadence `weekly` |
| Storage | SQLite | SQLite |
| Rules + one LLM step | yes | pre-filter then one call per item |
| Manual approval | yes | enforced |
| Teams channels | 1 | 1 |
| Feedback | relevant / not relevant | five verdicts |

## Deferred, with reasons

| Item | Reason |
|---|---|
| Teams bot with per-user notifications | MVP specifies a Workflow webhook. The channel/cadence indirection means this is a delivery-adapter change, not a redesign. |
| Automatic publishing for high-confidence categories | The schema supports it, but "high confidence" should be defined from pilot data rather than guessed. Enabling it before there is feedback would remove the human gate on unproven scores. |
| Feedback buttons inside the Teams card | Interactive card actions need a bot or an HTTP endpoint to receive the callback. Verdicts are recorded via `tau feedback` until then. |
| Curated web search | Only RSS/Atom and fixture adapters are implemented. `tau/sources.py::fetch` dispatches on `kind`, so a new adapter is additive. |
| Reprocessing rejected items in bulk | Single items can be re-decided; there is no bulk requeue command yet. |

## Known gaps

- Neither provider has been exercised against a live endpoint (no credentials on
  the build machine). Request shapes are verified against a mock HTTP transport.
- The three live feed URLs are unverified placeholders and ship `enabled: false`.
- Azure prices are not bundled, so cost reporting reads zero until
  `TAU_PRICE_INPUT_PER_MTOK` / `TAU_PRICE_OUTPUT_PER_MTOK` are set.
- Prompt-injection resistance cannot be demonstrated offline, because the stub
  classifier does not follow instructions. The fencing is in place and tested
  structurally; the behaviour needs a live model to confirm.
