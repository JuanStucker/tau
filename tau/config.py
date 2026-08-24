"""Runtime settings and on-disk configuration loading.

Secrets are read from the environment only. Everything describing *what* to
monitor (clients, projects, sources, topics, channels) lives in version-
controlled YAML under ``config/`` so it can be reviewed like code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

PROVIDERS = ("azure_openai", "anthropic")

# Verified per-million-token prices (USD) for the Anthropic models. Cache reads
# bill at 0.1x input and 5-minute cache writes at 1.25x input.
#
# Azure OpenAI prices are NOT listed here on purpose: they vary by model,
# deployment type and region, so hardcoding a guess would produce confidently
# wrong cost reports. Set the TAU_PRICE_* variables from your own Azure pricing
# page instead; until you do, cost tracking reports zero and says so.
PRICING: dict[str, dict[str, float]] = {
    "claude-opus-5": {"input": 5.00, "output": 25.00},
    "claude-fable-5": {"input": 10.00, "output": 50.00},
    "claude-sonnet-5": {"input": 3.00, "output": 15.00},
    "claude-haiku-4-5": {"input": 1.00, "output": 5.00},
}
CACHE_READ_MULTIPLIER = 0.1
CACHE_WRITE_MULTIPLIER = 1.25

# Azure OpenAI caches prompt prefixes automatically, but only from this length.
# A shorter prefix never caches, however stable it is.
AZURE_CACHE_MIN_TOKENS = 1024


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return float(raw)


def load_env_file(path: Path | None = None) -> list[str]:
    """Load ``.env`` into the process environment. Returns any problems found.

    A variable already present in the real environment always wins, so a
    scheduler or CI can override the file without editing it.

    Malformed lines are *reported*, not skipped quietly. The mistake this is
    guarding against is a long secret pasted across two lines: the first line
    would silently load a truncated value and the second would look like noise,
    producing an authentication error with no obvious cause.
    """
    path = path or Path(os.environ.get("TAU_ENV_FILE", str(REPO_ROOT / ".env")))
    if not path.exists():
        return []

    problems: list[str] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        if "=" not in line:
            problems.append(
                f"{path.name} line {number} has no '=' and was ignored. If this is "
                "the tail of a value wrapped across two lines, join it onto the "
                "line above — the value above is currently truncated."
            )
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not key:
            problems.append(f"{path.name} line {number} has an empty name")
            continue
        os.environ.setdefault(key, value)
    return problems


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _env_path(name: str, *default_parts: str) -> Path:
    return Path(os.environ.get(name, str(REPO_ROOT.joinpath(*default_parts))))


@dataclass
class Settings:
    """Process-wide settings. Constructed once and passed down explicitly.

    Every environment-derived field uses ``default_factory`` so the environment
    is read when a ``Settings`` is constructed, not when this module is first
    imported. A plain ``= os.environ.get(...)`` default would freeze the value at
    import time, which silently ignores anything the caller sets afterwards.
    """

    db_path: Path = field(default_factory=lambda: _env_path("TAU_DB", "data", "tau.sqlite3"))
    config_dir: Path = field(default_factory=lambda: _env_path("TAU_CONFIG_DIR", "config"))
    fixtures_dir: Path = field(
        default_factory=lambda: _env_path("TAU_FIXTURES_DIR", "data", "fixtures")
    )
    outbox_dir: Path = field(
        default_factory=lambda: _env_path("TAU_OUTBOX_DIR", "data", "outbox")
    )

    # --- LLM ---------------------------------------------------------------
    provider: str = field(
        default_factory=lambda: os.environ.get("TAU_PROVIDER", "azure_openai")
    )
    # For Azure this is the *deployment* name, not a model id.
    model: str = field(default_factory=lambda: os.environ.get("TAU_MODEL", ""))
    effort: str = field(default_factory=lambda: os.environ.get("TAU_EFFORT", "low"))
    max_tokens: int = field(default_factory=lambda: _env_int("TAU_MAX_TOKENS", 8000))
    prompt_version: str = "relevance-v2"
    # Opt into Anthropic's server-side refusal fallbacks. Ignored by Azure.
    use_refusal_fallback: bool = field(
        default_factory=lambda: _env_bool("TAU_REFUSAL_FALLBACK", True)
    )

    # --- Azure OpenAI ------------------------------------------------------
    # Resource endpoint, e.g. https://my-resource.openai.azure.com — the client
    # appends the /openai/v1/ path itself.
    azure_endpoint: str = field(
        default_factory=lambda: os.environ.get("AZURE_OPENAI_ENDPOINT", "").rstrip("/")
    )
    # Cache retention: "in_memory" (cleared after minutes) or "24h". A weekly
    # run gets no cache reuse either way; within one run "in_memory" is enough.
    azure_cache_retention: str = field(
        default_factory=lambda: os.environ.get("TAU_AZURE_CACHE_RETENTION", "in_memory")
    )
    # Use Entra ID (managed identity / az login) instead of an API key.
    azure_use_entra_id: bool = field(
        default_factory=lambda: _env_bool("TAU_AZURE_USE_ENTRA_ID", False)
    )

    # --- Pricing overrides (USD per million tokens) ------------------------
    # Required for cost reporting on Azure, where prices are deployment-specific.
    price_input: float | None = field(
        default_factory=lambda: _env_float("TAU_PRICE_INPUT_PER_MTOK")
    )
    price_output: float | None = field(
        default_factory=lambda: _env_float("TAU_PRICE_OUTPUT_PER_MTOK")
    )
    price_cached_input: float | None = field(
        default_factory=lambda: _env_float("TAU_PRICE_CACHED_INPUT_PER_MTOK")
    )

    # --- Matching thresholds ----------------------------------------------
    relevance_threshold: int = field(
        default_factory=lambda: _env_int("TAU_RELEVANCE_THRESHOLD", 60)
    )
    min_confidence: str = field(
        default_factory=lambda: os.environ.get("TAU_MIN_CONFIDENCE", "medium")
    )
    # Deterministic pre-filter: how many distinct profile terms an item must
    # hit before it is worth paying for an LLM assessment.
    min_rule_hits: int = field(
        default_factory=lambda: _env_int("TAU_MIN_RULE_HITS", 1)
    )

    # --- Fetching ----------------------------------------------------------
    max_body_chars: int = field(
        default_factory=lambda: _env_int("TAU_MAX_BODY_CHARS", 6000)
    )
    max_items_per_run: int = field(
        default_factory=lambda: _env_int("TAU_MAX_ITEMS_PER_RUN", 200)
    )
    http_timeout: float = 20.0

    # --- Delivery ----------------------------------------------------------
    # When true, Teams payloads are written to the outbox instead of posted.
    dry_run: bool = field(default_factory=lambda: _env_bool("TAU_DRY_RUN", False))
    delivery_max_attempts: int = field(
        default_factory=lambda: _env_int("TAU_DELIVERY_MAX_ATTEMPTS", 4)
    )

    def __post_init__(self) -> None:
        if self.provider not in PROVIDERS:
            raise ValueError(
                f"TAU_PROVIDER must be one of {list(PROVIDERS)}, got {self.provider!r}"
            )
        if not self.model:
            # Anthropic has a sensible default model id; Azure needs the name of
            # a deployment that only the operator knows.
            self.model = "claude-opus-5" if self.provider == "anthropic" else ""

    def pricing_configured(self) -> bool:
        """False when cost figures would be meaningless rather than merely zero."""
        if self.price_input is not None and self.price_output is not None:
            return True
        return self.model in PRICING

    def price(self) -> dict[str, float]:
        """Per-million-token rates. Explicit overrides win over the table."""
        table = PRICING.get(self.model, {})
        rate_in = self.price_input if self.price_input is not None else table.get("input", 0.0)
        rate_out = (
            self.price_output if self.price_output is not None else table.get("output", 0.0)
        )
        if self.price_cached_input is not None:
            rate_cached = self.price_cached_input
        else:
            rate_cached = rate_in * CACHE_READ_MULTIPLIER
        return {"input": rate_in, "output": rate_out, "cached_input": rate_cached}

    def cost_usd(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> float:
        """Cost of one call.

        ``input_tokens`` is the *uncached* input count in both providers' terms:
        Anthropic reports it that way natively, and the Azure client subtracts
        ``cached_tokens`` from ``prompt_tokens`` before calling this.
        """
        p = self.price()
        return (
            input_tokens * p["input"] / 1_000_000
            + output_tokens * p["output"] / 1_000_000
            + cache_read_tokens * p["cached_input"] / 1_000_000
            + cache_write_tokens * p["input"] * CACHE_WRITE_MULTIPLIER / 1_000_000
        )


CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}


def confidence_at_least(value: str, floor: str) -> bool:
    return CONFIDENCE_ORDER.get(value, 0) >= CONFIDENCE_ORDER.get(floor, 0)


def load_yaml(path: Path) -> Any:
    if not path.exists():
        raise FileNotFoundError(f"configuration file not found: {path}")
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_config(config_dir: Path) -> dict[str, Any]:
    """Load and lightly validate the YAML configuration set."""
    cfg = {
        "clients": load_yaml(config_dir / "clients.yaml"),
        "sources": load_yaml(config_dir / "sources.yaml"),
        "topics": load_yaml(config_dir / "topics.yaml"),
        "channels": load_yaml(config_dir / "channels.yaml"),
    }
    errors = validate_config(cfg)
    if errors:
        raise ValueError("invalid configuration:\n  - " + "\n  - ".join(errors))
    return cfg


def validate_config(cfg: dict[str, Any]) -> list[str]:
    """Structural errors that make the configuration unusable.

    Deliberately excludes authorisation mismatches: a project mapped to a channel
    that may not receive it is a real problem, but delivery is where it is
    enforced (and audited). Blocking the load would also stop you configuring a
    project before its channel exists. Those cases are reported by
    :func:`lint_config` instead.
    """
    errors: list[str] = []

    channel_ids = {c.get("id") for c in cfg["channels"].get("channels", [])}
    topic_ids = {t.get("id") for t in cfg["topics"].get("topics", [])}

    seen_projects: set[str] = set()
    seen_refs: set[str] = set()
    for client in cfg["clients"].get("clients", []):
        if not client.get("id") or not client.get("name"):
            errors.append(f"client missing id/name: {client!r}")
        for project in client.get("projects", []):
            pid = project.get("id")
            if not pid:
                errors.append(f"project missing id in client {client.get('id')}")
                continue
            if pid in seen_projects:
                errors.append(f"duplicate project id: {pid}")
            seen_projects.add(pid)

            ref = project.get("ref")
            if not ref:
                errors.append(f"project {pid} missing pseudonymous 'ref'")
            elif ref in seen_refs:
                errors.append(f"duplicate project ref: {ref}")
            else:
                seen_refs.add(ref)

            for ch in project.get("channels") or []:
                if ch not in channel_ids:
                    errors.append(f"project {pid} references unknown channel {ch}")
            for tp in project.get("topics") or []:
                if tp not in topic_ids:
                    errors.append(f"project {pid} references unknown topic {tp}")
            if not (project.get("visibility_group") or client.get("visibility_group")):
                errors.append(f"project {pid} has no visibility_group")

    for src in cfg["sources"].get("sources", []):
        if not src.get("id") or not src.get("kind"):
            errors.append(f"source missing id/kind: {src!r}")
        if src.get("kind") in {"rss", "atom"} and not src.get("url"):
            errors.append(f"source {src.get('id')} of kind rss requires a url")

    return errors


def lint_config(cfg: dict[str, Any]) -> list[str]:
    """Configuration that loads but will not behave as the author probably wants.

    The first check mirrors the runtime authorisation gate, so a mapping that
    would be blocked on every publish is visible before the first run rather
    than as a stream of blocked notifications afterwards.
    """
    warnings: list[str] = []
    channels = {c["id"]: c for c in cfg["channels"].get("channels", []) if c.get("id")}
    granted = {
        g for c in channels.values() for g in (c.get("visibility_groups") or [])
    }

    for client in cfg["clients"].get("clients", []):
        for project in client.get("projects", []):
            pid = project.get("id")
            group = project.get("visibility_group") or client.get("visibility_group")
            if not pid or not group:
                continue

            for channel_id in project.get("channels") or []:
                channel = channels.get(channel_id)
                if channel and group not in (channel.get("visibility_groups") or []):
                    warnings.append(
                        f"project {pid} is mapped to channel {channel_id}, which is "
                        f"not authorised for visibility group {group!r} — every "
                        "update for this project will be blocked at delivery"
                    )
            if group not in granted:
                warnings.append(
                    f"project {pid} has visibility group {group!r}, which no channel "
                    "is authorised to receive — it will never be notified"
                )
            if not project.get("channels"):
                warnings.append(f"project {pid} has no channel mapped")

    if not any(s.get("enabled", True) for s in cfg["sources"].get("sources", [])):
        warnings.append("no source is enabled, so runs will find nothing")

    return warnings
