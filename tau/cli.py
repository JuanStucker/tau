"""Command line interface."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import feedback as feedback_mod
from . import registry, reporting, review
from .config import (
    AZURE_CACHE_MIN_TOKENS,
    Settings,
    load_config,
    load_env_file,
    validate_config,
)
from .db import connect, init_db, schema_version
from .delivery import publish
from .llm import LLMUnavailable
from .pipeline import run_pipeline
from .prompts import build_system_prompt, build_user_message
from .providers import build_classifier, check_credential_shape, credential_env_vars
from .stub import StubClassifier


def _emit(data: object, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    else:
        print(_pretty(data))


def _pretty(data: object, indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(data, dict):
        if not data:
            return f"{pad}(none)"
        lines = []
        for key, value in data.items():
            label = str(key).replace("_", " ")
            if isinstance(value, (dict, list)) and value:
                lines.append(f"{pad}{label}:")
                lines.append(_pretty(value, indent + 1))
            else:
                shown = "(none)" if value in (None, [], {}) else value
                lines.append(f"{pad}{label}: {shown}")
        return "\n".join(lines)
    if isinstance(data, list):
        if not data:
            return f"{pad}(none)"
        return "\n".join(
            _pretty(entry, indent) if isinstance(entry, (dict, list)) else f"{pad}- {entry}"
            for entry in data
        )
    return f"{pad}{data}"


def _open(settings: Settings, *, require_schema: bool = True):
    conn = connect(settings.db_path)
    if require_schema and schema_version(conn) == 0:
        conn.close()
        raise SystemExit(
            f"no database at {settings.db_path}. Run 'tau init' first."
        )
    return conn


# -- commands ---------------------------------------------------------------


def cmd_init(args: argparse.Namespace, settings: Settings) -> int:
    conn = connect(settings.db_path)
    init_db(conn)
    cfg = load_config(settings.config_dir)
    counts = registry.sync_config(conn, cfg)
    print(f"database ready at {settings.db_path}")
    _emit(counts, args.json)
    conn.close()
    return 0


def cmd_sync(args: argparse.Namespace, settings: Settings) -> int:
    cfg = load_config(settings.config_dir)
    conn = _open(settings)
    counts = registry.sync_config(conn, cfg)
    _emit(counts, args.json)
    conn.close()
    return 0


def cmd_validate(args: argparse.Namespace, settings: Settings) -> int:
    from .config import lint_config, load_yaml

    cfg = {
        name: load_yaml(settings.config_dir / f"{name}.yaml")
        for name in ("clients", "sources", "topics", "channels")
    }
    errors = validate_config(cfg)
    warnings = lint_config(cfg)

    if args.json:
        _emit({"errors": errors, "warnings": warnings}, True)
        return 1 if errors else 0

    for error in errors:
        print(f"  error: {error}")
    for warning in warnings:
        print(f"  warning: {warning}")
    if errors:
        print(f"\n{len(errors)} error(s) — the configuration will not load.")
        return 1
    if warnings:
        print(f"\nNo errors. {len(warnings)} warning(s) worth reviewing.")
        return 0
    print("configuration is valid")
    return 0


def cmd_doctor(args: argparse.Namespace, settings: Settings) -> int:
    warnings: list[str] = []
    credential_vars = credential_env_vars(settings)
    report: dict[str, object] = {
        "database": str(settings.db_path),
        "database_exists": settings.db_path.exists(),
        "config_dir": str(settings.config_dir),
        "provider": settings.provider,
        "model_or_deployment": settings.model or "(not set)",
        "relevance_threshold": settings.relevance_threshold,
        "min_confidence": settings.min_confidence,
        "dry_run": settings.dry_run,
    }

    if settings.provider == "azure_openai":
        report["azure_endpoint"] = settings.azure_endpoint or "(not set)"
        report["azure_auth"] = (
            "entra_id" if settings.azure_use_entra_id else "api_key"
        )
        report["azure_cache_retention"] = settings.azure_cache_retention
        if not settings.azure_endpoint:
            warnings.append("AZURE_OPENAI_ENDPOINT is not set")
        if not settings.model:
            warnings.append(
                "TAU_MODEL is not set — on Azure this is the deployment name"
            )
        try:
            import openai

            report["openai_sdk"] = getattr(openai, "__version__", "unknown")
        except ImportError:
            report["openai_sdk"] = "NOT INSTALLED"
    else:
        report["effort"] = settings.effort
        try:
            import anthropic

            report["anthropic_sdk"] = getattr(anthropic, "__version__", "unknown")
        except ImportError:
            report["anthropic_sdk"] = "NOT INSTALLED"

    report["credential_env_vars"] = credential_vars or ["(Entra ID)"]
    report["credential_set"] = (
        True
        if not credential_vars
        else any(os.environ.get(name) for name in credential_vars)
    )
    if credential_vars and not report["credential_set"]:
        warnings.append(f"none of {credential_vars} is set")
    if credential_vars:
        report["credential_length"] = len(
            os.environ.get(credential_vars[0], "")
        ) or None
    cred_errors, cred_warnings = check_credential_shape(settings)
    warnings.extend(cred_errors)
    warnings.extend(cred_warnings)

    report["pricing_configured"] = settings.pricing_configured()
    if not settings.pricing_configured():
        warnings.append(
            "no pricing configured, so cost reporting will read zero. Set "
            "TAU_PRICE_INPUT_PER_MTOK and TAU_PRICE_OUTPUT_PER_MTOK from your "
            "Azure pricing page."
        )

    if settings.db_path.exists():
        conn = _open(settings)
        projects = registry.active_projects(conn)
        report["active_projects"] = len(projects)
        report["sources_enabled"] = len(registry.due_sources(conn, force=True))
        channels = [
            dict(row) for row in conn.execute("SELECT id, name, webhook_env FROM channels")
        ]
        report["channels"] = [
            {
                "id": c["id"],
                "webhook_env": c["webhook_env"],
                "webhook_set": bool(os.environ.get(c["webhook_env"])),
            }
            for c in channels
        ]

        if projects:
            system_prompt = build_system_prompt(projects)
            report["cached_prefix_chars"] = len(system_prompt)
            if args.count_tokens:
                try:
                    sample = build_user_message(
                        {"title": "probe", "body": "probe", "source_id": "probe"},
                        [projects[0]["ref"]],
                        max_body_chars=settings.max_body_chars,
                    )
                    if settings.provider == "azure_openai":
                        # Local estimates — need no endpoint or key.
                        from .llm_azure import (
                            estimate_cache_prefix_tokens,
                            estimate_tokens,
                        )

                        report["estimated_request_tokens"] = estimate_tokens(
                            system_prompt, sample
                        )
                        prefix = estimate_cache_prefix_tokens(system_prompt)
                        report["estimated_cache_prefix_tokens"] = prefix
                        report["cache_min_tokens"] = AZURE_CACHE_MIN_TOKENS
                        report["prefix_will_cache"] = prefix >= AZURE_CACHE_MIN_TOKENS
                        if prefix < AZURE_CACHE_MIN_TOKENS:
                            warnings.append(
                                f"the cacheable prefix is about {prefix} tokens, below "
                                f"Azure's {AZURE_CACHE_MIN_TOKENS}-token minimum, so "
                                "nothing will be cached and every item pays full input "
                                "price. Adding projects or topics to the catalogue "
                                "raises it."
                            )
                    else:
                        report["prefix_plus_probe_tokens"] = build_classifier(
                            settings, conn
                        ).count_tokens(system_prompt, sample)
                except Exception as exc:  # noqa: BLE001
                    report["token_count_error"] = str(exc)
        conn.close()

    report["warnings"] = warnings
    _emit(report, args.json)
    return 0


PROBE_ITEM = {
    "title": "ViDA confirms the e-invoicing mandate timeline and updates VAT reporting",
    "source_id": "probe",
    "source_name": "connectivity probe",
    "url": "https://example.invalid/probe",
    "published_at": "2026-07-31",
    "body": (
        "The VAT in the Digital Age package confirms digital reporting "
        "requirements for intra-EU B2B transactions and allows member states to "
        "mandate domestic e-invoicing. Organisations running VAT determination "
        "and billing on SAP S/4HANA should review output management and "
        "reporting extraction, particularly where Peppol is already in use."
    ),
}


def cmd_probe(args: argparse.Namespace, settings: Settings) -> int:
    """One real model call, to prove the endpoint works before anything else.

    Uses a synthetic item rather than a real feed, so it costs one small call and
    touches neither the source list nor the review queue.
    """
    # Report what looks wrong, but let the service be the judge of validity.
    cred_errors, cred_warnings = check_credential_shape(settings)
    for warning in cred_warnings:
        print(f"note: {warning}\n", file=sys.stderr)
    for error in cred_errors:
        print(f"error: {error}", file=sys.stderr)
    if cred_errors:
        print("\nNot sending a request — the credential is malformed.", file=sys.stderr)
        return 2

    conn = _open(settings)
    projects = registry.active_projects(conn)
    if not projects:
        print("no active projects configured; run 'tau sync' first", file=sys.stderr)
        conn.close()
        return 1

    try:
        classifier = build_classifier(settings, conn)
    except LLMUnavailable as exc:
        print(f"cannot reach the model: {exc}", file=sys.stderr)
        conn.close()
        return 2

    refs = [p["ref"] for p in projects][: args.projects]
    system_prompt = build_system_prompt(projects)
    user_message = build_user_message(
        PROBE_ITEM, refs, max_body_chars=settings.max_body_chars
    )

    print(f"provider:   {settings.provider}")
    print(f"deployment: {settings.model}")
    if settings.provider == "azure_openai":
        print(f"endpoint:   {settings.azure_endpoint}")
    print(f"asking about {len(refs)} project(s): {', '.join(refs)}")
    print("sending one request...\n")

    try:
        result = classifier.classify(system_prompt, user_message)
    except LLMUnavailable as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        conn.close()
        return 2

    row = conn.execute(
        "SELECT input_tokens, output_tokens, cache_read_tokens, latency_ms,"
        " served_by_model, stop_reason FROM llm_calls ORDER BY id DESC LIMIT 1"
    ).fetchone()
    conn.close()

    if row:
        print(f"served by:  {row['served_by_model'] or '(not reported)'}")
        print(f"latency:    {row['latency_ms']} ms")
        print(
            f"tokens:     {row['input_tokens']} input (uncached), "
            f"{row['cache_read_tokens']} cached, {row['output_tokens']} output"
        )
        if settings.pricing_configured():
            print(f"cost:       ${result.cost_usd:.5f}")
        else:
            print("cost:       not calculated (TAU_PRICE_* not set)")

    if result.refused:
        print(f"\nREFUSED: {result.error}")
        print("The endpoint works, but this request was declined.")
        return 1
    if not result.ok:
        print(f"\nFAILED: {result.error}", file=sys.stderr)
        return 1

    data = result.data or {}
    print("\nStructured output parsed successfully.")
    print(f"  change type:    {data.get('change_type')}")
    print(f"  effective date: {data.get('effective_date') or 'not stated'}")
    print(f"  summary:        {data.get('change_summary')}")
    assessments = data.get("assessments") or []
    print(f"\n  {len(assessments)} assessment(s) returned:")
    for entry in assessments:
        verdict = "RELEVANT" if entry.get("relevant") else "not relevant"
        flag = " [uncertain]" if entry.get("uncertain") else ""
        print(
            f"    {entry.get('project_ref')}: {verdict}, score "
            f"{entry.get('relevance')}, {entry.get('urgency')} urgency, "
            f"confidence {entry.get('confidence')}{flag}"
        )
        print(f"      reason: {entry.get('reason')}")
        if entry.get("recommended_action"):
            print(f"      action: {entry.get('recommended_action')}")

    returned = {e.get("project_ref") for e in assessments}
    missing = set(refs) - returned
    unexpected = returned - set(refs)
    print()
    if missing:
        print(f"note: no assessment returned for {sorted(missing)}")
    if unexpected:
        print(f"warning: unrequested project refs returned: {sorted(unexpected)}")
    if not missing and not unexpected:
        print("The model answered for exactly the projects it was asked about.")
    print("\nThe LLM endpoint is working. Next: tau run --limit 1")
    return 0


def cmd_run(args: argparse.Namespace, settings: Settings) -> int:
    conn = _open(settings)
    if args.threshold is not None:
        settings.relevance_threshold = args.threshold
    try:
        classifier = build_classifier(settings, conn, offline=args.offline)
    except LLMUnavailable as exc:
        print(f"cannot run: {exc}", file=sys.stderr)
        print(
            "Run 'tau doctor' to check the provider configuration, or "
            "'tau run --offline' to exercise the pipeline without a model.",
            file=sys.stderr,
        )
        conn.close()
        return 2

    report = run_pipeline(
        conn,
        settings,
        classifier,
        trigger=args.trigger,
        limit=args.limit,
        force=args.force,
        only_kinds=set(args.only_kind) if args.only_kind else None,
    )
    _emit(report.as_dict(), args.json)
    conn.close()
    if report.status == "failed":
        # Repeat the reason on stderr so it is visible in a scheduler's log even
        # when stdout is being captured as JSON.
        for problem in report.problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1
    return 0


def cmd_review(args: argparse.Namespace, settings: Settings) -> int:
    conn = _open(settings)
    try:
        if args.review_cmd == "list":
            items = review.pending(conn, limit=args.limit)
            if args.json:
                _emit(items, True)
            elif not items:
                print("review queue is empty")
            else:
                for match in items:
                    flag = " [uncertain]" if match["uncertain"] else ""
                    print(
                        f"#{match['id']}  {match['relevance']:>3}  "
                        f"{match['urgency']:<6} {match['confidence']:<6} "
                        f"{match['project_name']} ({match['client_name']}){flag}"
                    )
                    print(f"      {match['change_summary']}")
                    print(f"      why: {match['reason']}")
                    if match["recommended_action"]:
                        print(f"      next: {match['recommended_action']}")
                    print(f"      source: {match['source_name']} {match['item_url'] or ''}")
                    print()
                print(f"{len(items)} pending")
            return 0

        if args.review_cmd == "deck":
            items = review.pending(conn, limit=args.limit)
            out = Path(args.out) if args.out else settings.outbox_dir / "review.html"
            path = review.build_review_deck(items, out)
            print(f"wrote {len(items)} cards to {path}")
            return 0

        if args.review_cmd in {"approve", "reject"}:
            decision = "approved" if args.review_cmd == "approve" else "rejected"
            for match_id in args.ids:
                review.decide(
                    conn,
                    match_id,
                    decision,
                    reviewer=args.reviewer,
                    summary=args.summary,
                    action=args.action,
                    note=args.note,
                )
                print(f"match {match_id}: {decision}")
            return 0

        if args.review_cmd == "approve-all":
            count = review.approve_all(conn, reviewer=args.reviewer)
            print(f"approved {count} pending matches")
            return 0
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    return 0


def cmd_publish(args: argparse.Namespace, settings: Settings) -> int:
    if args.dry_run:
        settings.dry_run = True
    conn = _open(settings)
    report = publish(conn, settings, actor=args.actor, cadence=args.cadence)
    _emit(report.as_dict(), args.json)
    conn.close()
    return 1 if report.failed or report.blocked else 0


def cmd_feedback(args: argparse.Namespace, settings: Settings) -> int:
    conn = _open(settings)
    try:
        feedback_mod.record(
            conn,
            args.notification_id,
            args.verdict,
            user_ref=args.user,
            note=args.note,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(f"recorded '{args.verdict}' for notification {args.notification_id}")
    return 0


def cmd_stats(args: argparse.Namespace, settings: Settings) -> int:
    conn = _open(settings)
    _emit(reporting.stats(conn), args.json)
    conn.close()
    return 0


def cmd_health(args: argparse.Namespace, settings: Settings) -> int:
    conn = _open(settings)
    data = reporting.health(conn)
    _emit(data, args.json)
    conn.close()
    # Non-zero only for real failures, so a scheduler can alert on it.
    return 1 if any(data[key] for key in reporting.FAILURE_KEYS) else 0


def cmd_tune(args: argparse.Namespace, settings: Settings) -> int:
    conn = _open(settings)
    result = feedback_mod.suggest_threshold(conn, settings.relevance_threshold)
    if not args.json:
        result.pop("sweep", None)
    _emit(result, args.json)
    conn.close()
    return 0


def cmd_demo(args: argparse.Namespace, settings: Settings) -> int:
    """Full offline walkthrough: fixtures in, review deck and payloads out."""
    settings.dry_run = True
    if args.fresh and settings.db_path.exists():
        settings.db_path.unlink()
        for suffix in ("-wal", "-shm"):
            extra = settings.db_path.with_name(settings.db_path.name + suffix)
            if extra.exists():
                extra.unlink()

    conn = connect(settings.db_path)
    init_db(conn)
    registry.sync_config(conn, load_config(settings.config_dir))

    print("1. running the pipeline against the local fixtures (no API calls)")
    classifier = StubClassifier(
        registry.active_projects(conn), registry.topics_by_id(conn)
    )
    report = run_pipeline(
        conn,
        settings,
        classifier,
        trigger="manual",
        force=True,
        only_kinds={"fixture"},
    )
    print(_pretty(report.as_dict(), 1))

    print("\n2. review queue")
    items = review.pending(conn)
    for match in items:
        print(
            f"   #{match['id']} {match['relevance']:>3} {match['project_name']}"
            f" - {match['change_summary'][:70]}"
        )
    deck = review.build_review_deck(items, settings.outbox_dir / "review.html")
    print(f"   swipeable review deck: {deck}")

    print("\n3. approving everything for the walkthrough")
    approved = review.approve_all(conn, reviewer="demo")
    print(f"   approved {approved}")

    print("\n4. publishing (dry run - payloads written to the outbox)")
    publish_report = publish(conn, settings, actor="demo")
    print(_pretty(publish_report.as_dict(), 1))

    print("\n5. stats")
    print(_pretty(reporting.stats(conn), 1))
    conn.close()
    print(f"\nTeams payloads and the review deck are in {settings.outbox_dir}")
    return 0


# -- parser -----------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    # `--json` is accepted on both sides of the subcommand, so both
    # `tau --json stats` and the more natural `tau stats --json` work.
    common = argparse.ArgumentParser(add_help=False)
    # SUPPRESS matters: without it the subparser's own default overwrites a value
    # already set by the main parser, so `tau --json stats` would silently lose
    # the flag.
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="emit machine-readable JSON",
    )

    parser = argparse.ArgumentParser(
        prog="tau",
        parents=[common],
        description="Targeted Automatic Updater — relevance-matched external "
        "change monitoring for consulting projects.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, **kwargs) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], **kwargs)

    add("init", help="create the database and load the configuration")
    add("sync", help="reload the YAML configuration into the database")
    add("validate", help="check the configuration without touching the database")

    doctor = add("doctor", help="report environment and configuration health")
    doctor.add_argument(
        "--count-tokens",
        action="store_true",
        help="call the token-counting endpoint to size the cached prefix",
    )

    probe = add(
        "probe",
        help="make one real model call to verify the provider is working",
    )
    probe.add_argument(
        "--projects",
        type=int,
        default=3,
        help="how many projects to ask about (default 3)",
    )

    run = add("run", help="fetch, match and queue updates for review")
    run.add_argument("--offline", action="store_true", help="use the stub classifier")
    run.add_argument("--force", action="store_true", help="ignore source poll intervals")
    run.add_argument("--limit", type=int, help="assess at most N new items")
    run.add_argument("--threshold", type=int, help="override the relevance threshold")
    run.add_argument("--trigger", default="manual", choices=["manual", "schedule"])
    run.add_argument(
        "--only-kind",
        action="append",
        choices=["rss", "atom", "fixture"],
        help="restrict to sources of this kind (repeatable)",
    )

    rev = add("review", help="inspect and decide the review queue")
    rev_sub = rev.add_subparsers(dest="review_cmd", required=True)
    rev_list = rev_sub.add_parser("list", parents=[common], help="show pending matches")
    rev_list.add_argument("--limit", type=int)
    rev_deck = rev_sub.add_parser(
        "deck", parents=[common], help="write the swipeable HTML review deck"
    )
    rev_deck.add_argument("-o", "--out")
    rev_deck.add_argument("--limit", type=int)
    for name in ("approve", "reject"):
        node = rev_sub.add_parser(
            name, parents=[common], help=f"{name} one or more matches"
        )
        node.add_argument("ids", nargs="+", type=int)
        node.add_argument("--reviewer", required=True)
        node.add_argument("--summary", help="replace the change summary")
        node.add_argument("--action", help="replace the recommended action")
        node.add_argument("--note")
    rev_all = rev_sub.add_parser(
        "approve-all", parents=[common], help="approve the whole queue"
    )
    rev_all.add_argument("--reviewer", required=True)

    pub = add("publish", help="send approved matches to Teams")
    pub.add_argument("--cadence", choices=["immediate", "daily", "weekly"])
    pub.add_argument("--actor", default="cli")
    pub.add_argument(
        "--dry-run", action="store_true", help="write payloads to the outbox instead"
    )

    fb = add("feedback", help="record a recipient's verdict")
    fb.add_argument("notification_id", type=int)
    fb.add_argument("--verdict", required=True, choices=list(feedback_mod.VERDICTS))
    fb.add_argument("--user")
    fb.add_argument("--note")

    add("stats", help="pilot success metrics")
    add("health", help="what needs attention")
    add("tune", help="suggest a relevance threshold from feedback")

    demo = add(
        "demo", help="offline end-to-end walkthrough using the bundled fixtures"
    )
    demo.add_argument("--fresh", action="store_true", help="recreate the database first")

    return parser


HANDLERS = {
    "init": cmd_init,
    "sync": cmd_sync,
    "validate": cmd_validate,
    "doctor": cmd_doctor,
    "probe": cmd_probe,
    "run": cmd_run,
    "review": cmd_review,
    "publish": cmd_publish,
    "feedback": cmd_feedback,
    "stats": cmd_stats,
    "health": cmd_health,
    "tune": cmd_tune,
    "demo": cmd_demo,
}


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; without this, any
    # non-ASCII character in a source title prints as a replacement mark.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):  # pragma: no cover - unusual consoles
                pass

    env_problems = load_env_file()
    for problem in env_problems:
        print(f"warning: {problem}", file=sys.stderr)

    parser = build_parser()
    args = parser.parse_args(argv)
    # `--json` uses SUPPRESS, so the attribute is absent unless it was passed.
    args.json = getattr(args, "json", False)
    try:
        settings = Settings()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        return HANDLERS[args.command](args, settings)
    except (FileNotFoundError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
