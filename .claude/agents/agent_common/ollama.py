"""Local-LLM (Ollama) integration: config resolution, VRAM/context management, the
standalone critic-script CLI driver, and per-gate dispatch (local LLM, falling back
to Claude) for the *-auto.py orchestrators."""

import argparse
import asyncio
import contextlib
import json
import math
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

from agent_common import (
    console,
    critic_reconcile,
    files,
    git,
    openai_compatible,
    resume_state,
    usage,
)

_FULL_GPU_OFFLOAD = 999  # sentinel > any real model's layer count; llama.cpp clamps to actual max
_ALLOWED_URL_SCHEMES = ("http://", "https://")
_DEFAULT_PREDICT_RESERVE = 1024  # ctx headroom for generated tokens when num_predict is unset
_tokenize_unavailable: set[str] = set()  # ollama_urls where /api/tokenize 404'd this process
_CRITIC_IDLE_TIMEOUT_S = 900
# A critic whose endpoint never answered (gemma-31b on NVIDIA's API timed out on
# ~80% of calls across 18 live-run features, each costing up to 10 minutes) is
# skipped for the rest of the feature after this many consecutive misses.
_UNREACHABLE_EXIT_CODE = 5
_UNREACHABLE_TRIP_COUNT = 2
_CRITIC_HEALTH_FILE = ".critic-health.json"
_CONFIG_PATH = Path(".specify/pipeline.json")


def _load_raw_config() -> dict:
    """Read .specify/pipeline.json, returning {} if missing or unparseable —
    every loader below treats a missing/malformed file identically to an
    empty one (nothing configured, fall back to Claude session defaults)."""
    if not _CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


class CriticSubprocessError(Exception):
    """A critic subprocess failed (non-zero exit, missing output, or timed out).
    unreachable: the model endpoint never answered (transport failure or an
    idle timeout), as opposed to answering badly.

    Raised instead of calling sys.exit() so this stays a normal Exception: it must
    survive being raised inside a worker thread under asyncio.to_thread/gather — a
    SystemExit (BaseException) crossing that boundary crashes or hangs the event
    loop nondeterministically instead of propagating cleanly. See FOLLOWUP_HARNESS.md.
    """

    def __init__(self, message: str, unreachable: bool = False):
        super().__init__(message)
        self.unreachable = unreachable


def _resolve_provider_fields(provider: str, resolved: dict, raw: dict) -> dict:
    """Resolve the transport-specific fields for one provider: 'ollama_url' for
    provider "ollama" (the default), or 'base_url'/'api_key_env' for provider
    "openai-compatible". Raises ValueError for a missing/invalid field or an
    unrecognized provider."""
    if provider == "ollama":
        ollama_url = raw.get("ollama_url", "http://host.docker.internal:11434").rstrip("/")
        if not ollama_url.startswith(_ALLOWED_URL_SCHEMES):
            raise ValueError(
                f"pipeline.json: ollama_url must be http:// or https://, got: {ollama_url}"
            )
        return {"ollama_url": ollama_url}

    if provider == "openai-compatible":
        base_url = resolved.get("base_url") if "base_url" in resolved else raw.get("base_url")
        api_key_env = (
            resolved.get("api_key_env") if "api_key_env" in resolved else raw.get("api_key_env")
        )
        if not base_url or not base_url.rstrip("/").startswith(_ALLOWED_URL_SCHEMES):
            raise ValueError(
                f"pipeline.json: base_url must be http:// or https://, got: {base_url!r}"
            )
        if not api_key_env:
            raise ValueError(
                "pipeline.json: api_key_env is required when provider is 'openai-compatible'"
            )
        return {"base_url": base_url.rstrip("/"), "api_key_env": api_key_env}

    raise ValueError(f"pipeline.json: unknown provider {provider!r}")


def _resolve_entry(raw: dict, override: str | dict | None) -> dict:
    """
    Resolve one phase's model-selection entry to {"provider", "model", ...}.
    Never returns None — every phase always resolves to a concrete choice.

    override is one of:
      - the literal string "default", or None/absent: inherit raw["default"]
        wholesale (no field-by-field merge — each entry is self-contained).
      - a full object {"provider": ..., "model": ..., ...}: used as-is.

    provider defaults to "claude" when unset on the resolved entry — so a
    missing config file, or an unconfigured phase, both resolve to "whatever
    Claude model the invoking session already runs under" (model=None),
    which is a zero-behavior-change default for every existing project with
    no pipeline.json at all.

    provider == "claude": returns immediately with just {"provider", "model"}
    — model may be None (inherit session default). No transport/tuning
    fields are resolved; they're meaningless for the Claude path.

    provider == "ollama"/"openai-compatible": resolves the full local-LLM
    surface (transport fields via _resolve_provider_fields, plus
    num_ctx/max_ctx/keep_alive/num_gpu/num_predict/temperature), each field
    read from the entry itself, else the flat top-level sibling key on raw —
    this fallback chain is unrelated to the default/override reshape above;
    it's the existing "tune once at the top" ergonomic for Ollama knobs.

    Shared by load_local_llm_config (override = the single dict/string at
    critics[critic_type]) and load_local_llm_configs (override = one element
    of a list at critics[critic_type]) via the single/plural wrappers below.
    """
    entry: dict = raw.get("default", {}) if override is None or override == "default" else override

    provider = entry.get("provider", "claude")
    model = entry.get("model")

    if provider == "claude":
        return {"provider": "claude", "model": model}

    result: dict = {"provider": provider, "model": model or ""}
    result.update(_resolve_provider_fields(provider, entry, raw))

    # Without num_ctx, Ollama defaults to the model's native window (often 32k-128k),
    # which can overflow VRAM and spill to system RAM.
    num_ctx = entry["num_ctx"] if "num_ctx" in entry else raw.get("num_ctx")
    if num_ctx is not None:
        result["num_ctx"] = int(num_ctx)
    # VRAM ceiling for auto-sizing num_ctx from the actual prompt at call time (see
    # estimate_num_ctx). Only consulted when num_ctx above is absent — an explicit
    # num_ctx always wins.
    max_ctx = entry["max_ctx"] if "max_ctx" in entry else raw.get("max_ctx")
    if max_ctx is not None:
        result["max_ctx"] = int(max_ctx)
    # -1 pins the model in VRAM indefinitely, avoiding cold-load latency between calls.
    keep_alive = entry.get("keep_alive") if "keep_alive" in entry else raw.get("keep_alive")
    if keep_alive is not None:
        result["keep_alive"] = keep_alive
    # Forces this many GPU layers instead of Ollama's own auto-split, which testing
    # showed can leave usable VRAM headroom unused. Defaults to a sentinel above any
    # real model's layer count ("all layers"); _ensure_model_context() falls back to
    # auto-split if the forced value doesn't fit.
    num_gpu = entry["num_gpu"] if "num_gpu" in entry else raw.get("num_gpu")
    result["num_gpu"] = int(num_gpu) if num_gpu is not None else _FULL_GPU_OFFLOAD
    # Caps total generated tokens; reasoning models can otherwise think unboundedly.
    num_predict = entry.get("num_predict") if "num_predict" in entry else raw.get("num_predict")
    if num_predict is not None:
        result["num_predict"] = int(num_predict)
    # Critic prompt budget (see _build_within_budget); applies to any provider.
    max_prompt_tokens = entry.get("max_prompt_tokens", raw.get("max_prompt_tokens"))
    if max_prompt_tokens is not None:
        result["max_prompt_tokens"] = int(max_prompt_tokens)
    # false omits the provider's forced JSON mode — some models answer a bare
    # "{}" under it (poolside/laguna-xs-2.1 on NVIDIA) but emit valid JSON
    # from the prompt's instructions alone.
    json_mode = entry.get("json_mode", raw.get("json_mode"))
    if json_mode is not None:
        result["json_mode"] = bool(json_mode)
    # 0.0 = fully deterministic (greedy) — used for reproducible eval runs.
    temperature = entry.get("temperature") if "temperature" in entry else raw.get("temperature")
    if temperature is not None:
        result["temperature"] = float(temperature)
    return result


def _is_local_backend(resolved: dict) -> bool:
    """True if resolved (from _resolve_entry) names a usable local-LLM
    backend — i.e. a non-Claude provider with a non-blank model. Shared by
    every loader that needs today's "is this phase actually configured for
    local inference" filter."""
    return resolved["provider"] in ("ollama", "openai-compatible") and bool(
        resolved["model"].strip()
    )


def load_local_llm_config(critic_type: str) -> dict | None:
    """
    Read .specify/pipeline.json and resolve the local-LLM backend config for
    the given critic_type, if any. Returns a dict with 'provider', 'model',
    and either 'ollama_url' (provider "ollama") or 'base_url'/'api_key_env'
    (provider "openai-compatible") if this phase resolves to a local
    backend, or None if it resolves to "claude" (see load_claude_model for
    that case), or critics[critic_type] is list-shaped (multi-critic — use
    load_local_llm_configs for that case).
    """
    raw = _load_raw_config()
    override = raw.get("critics", {}).get(critic_type)
    if isinstance(override, list):
        return None
    resolved = _resolve_entry(raw, override)
    return resolved if _is_local_backend(resolved) else None


def load_local_llm_configs(critic_type: str) -> list[dict]:
    """
    Resolve ALL critic configs configured for critic_type — the plural
    counterpart to load_local_llm_config, powering multi-critic fan-out.

    critics[critic_type] absent, "default", or a dict (single-critic shape):
    delegates to load_local_llm_config for byte-identical resolution, so
    every config shape that exists in production today produces exactly the
    same output as before, just wrapped in a list. Returns [] if this phase
    doesn't resolve to a local backend, else [{**single, "id": "default"}].

    critics[critic_type] a list (multi-critic shape): resolves each element
    through the same _resolve_entry the single-critic case uses, keeping
    only entries that resolve to a local backend — an element whose
    provider resolves to "claude" is silently filtered (not meaningful for
    a local-critic subprocess fan-out element), not an error. Each element
    requires a unique non-empty string "id" — raises ValueError (checked
    before backend-filtering, so a typo is caught immediately, not
    mid-fanout) on a missing or duplicate id.
    """
    raw = _load_raw_config()
    critic_entry = raw.get("critics", {}).get(critic_type)
    if not isinstance(critic_entry, list):
        single = load_local_llm_config(critic_type)
        return [{**single, "id": "default"}] if single else []

    resolved: list[dict] = []
    seen_ids: set[str] = set()
    for i, entry in enumerate(critic_entry):
        critic_id = entry.get("id")
        if not critic_id or not isinstance(critic_id, str):
            raise ValueError(
                f"pipeline.json: critics.{critic_type}[{i}] is missing a required 'id' string"
            )
        if critic_id in seen_ids:
            raise ValueError(f"pipeline.json: critics.{critic_type} has duplicate id {critic_id!r}")
        seen_ids.add(critic_id)
        one = _resolve_entry(raw, entry)
        if _is_local_backend(one):
            resolved.append({**one, "id": critic_id})
    return resolved


def load_critic_execution_mode(critic_type: str) -> str:
    """
    Read the execution mode ("sequential" or "parallel") for a multi-critic
    fan-out from top-level critic_execution[critic_type] in
    .specify/pipeline.json. Defaults to "sequential" when absent, the
    config file is missing, or unparseable — critics commonly share one
    local Ollama GPU host, where different models mid-fanout would thrash
    VRAM/keep_alive pinning, so sequential is the safe default. "parallel"
    is opt-in per phase for critics that target independent endpoints (e.g.
    one local Ollama + one openai-compatible API).
    """
    raw = _load_raw_config()
    mode = raw.get("critic_execution", {}).get(critic_type, "sequential")
    return mode if mode in ("sequential", "parallel") else "sequential"


# Mirrored in pipeline_status.py, which must stay stdlib-only and can't import this.
STAGES_OFF_BY_DEFAULT = frozenset({"validate"})


def is_stage_enabled(stage: str) -> bool:
    """
    Whether a toggleable pipeline stage ("spec", "test", "docs" or "validate") is
    enabled for this project, per the top-level "stages" object in
    .specify/pipeline.json. When the config file is missing, has no "stages"
    key, or has no entry for this specific stage, spec, test and docs default
    to enabled and validate to disabled — validate can't run without the
    project-supplied "validation" block, so it is opt-in.
    """
    default = stage not in STAGES_OFF_BY_DEFAULT
    raw = _load_raw_config()
    stages = raw.get("stages")
    if not isinstance(stages, dict):
        return default
    stage_entry = stages.get(stage)
    if not isinstance(stage_entry, dict):
        return default
    return bool(stage_entry.get("enabled", default))


def load_validation_config() -> dict | None:
    """The top-level "validation" object from .specify/pipeline.json — the
    project-supplied deploy/auth contract ch_6_validate_auto.py runs against —
    or None if it is missing or not an object."""
    validation = _load_raw_config().get("validation")
    return validation if isinstance(validation, dict) else None


def agent_constitution(stage: str, spec_dir: Path | None = None) -> str:
    """constitution.md as `stage`'s authoring agents (generation, revision,
    fix) see it: only the sections .specify/pipeline.json's
    constitution_sections.<stage> names, or all of it. The whole document was
    about 20k tokens re-read on every turn of every agent. Critics keep the
    whole document, since they judge compliance with all of it."""
    sections = _load_raw_config().get("constitution_sections")
    headings = sections.get(stage) if isinstance(sections, dict) else None
    if not (isinstance(headings, list) and all(isinstance(h, str) for h in headings)):
        headings = []
    excerpt = files.constitution_excerpt(files.read_file(files.CONSTITUTION_PATH), headings)
    return files.with_accepted_amendments(excerpt, spec_dir) if spec_dir else excerpt


def load_allowed_skipped_tests() -> list[str]:
    """Glob patterns, from .specify/pipeline.json's ci.allow_skipped, for test
    files the implement stage's CI may skip entirely on purpose."""
    ci = _load_raw_config().get("ci")
    patterns = ci.get("allow_skipped") if isinstance(ci, dict) else None
    return [p for p in patterns if isinstance(p, str)] if isinstance(patterns, list) else []


def load_claude_model(critic_type: str) -> str | None:
    """
    Resolve which Claude model, if any, is explicitly configured for this
    critic_type in .specify/pipeline.json. Returns the model string (which
    may itself be None, meaning "inherit whatever the invoking session
    already defaults to") when this phase resolves to provider "claude", or
    None when it resolves to a local backend instead (use
    load_local_llm_config(s) for that case) — callers only need to consult
    this on the "no local backend configured" path, mirroring the symmetry
    between the local and Claude resolution paths.

    A list-shaped critics[critic_type] (multi-critic fan-out) has no single
    Claude model to resolve — returns None; "claude" isn't meaningful for an
    individual local-critic subprocess fan-out element anyway (see
    load_local_llm_configs).
    """
    raw = _load_raw_config()
    override = raw.get("critics", {}).get(critic_type)
    if isinstance(override, list):
        return None
    resolved = _resolve_entry(raw, override)
    return resolved["model"] if resolved["provider"] == "claude" else None


def load_claude_generation_model(stage: str) -> str | None:
    """Generation counterpart to load_claude_model — resolves from the
    top-level "generation" object instead of "critics". A list-shaped
    generation[stage] (not a valid shape — generation has no multi-backend
    fan-out) returns None, same as load_claude_model does for a list-shaped
    critics[critic_type]."""
    raw = _load_raw_config()
    override = raw.get("generation", {}).get(stage)
    if isinstance(override, list):
        return None
    resolved = _resolve_entry(raw, override)
    return resolved["model"] if resolved["provider"] == "claude" else None


_DEFAULT_MAX_TURNS = 40


def _resolve_generation_entry(raw: dict, stage_override: str | dict | None) -> dict | None:
    """
    Generation counterpart to _resolve_entry: reuses it for the shared
    provider/model/transport/num_ctx/max_ctx/keep_alive/num_gpu/num_predict/
    temperature surface, then layers on the generation-only agentic-loop
    fields, each resolved from the same effective entry _resolve_entry used
    (stage_override, or raw['default'] when stage_override is "default"/
    absent) -> a hardcoded default:

    - max_turns: tool-call round budget before the loop raises
      local_agent_loop.LocalAgentError (default 40).
    - command_timeout_s / output_max_bytes / deny_patterns: passed straight
      through to local_tools.BashSandboxConfig by the caller; absent here
      unless explicitly set, so BashSandboxConfig's own defaults apply.

    Returns None if this stage doesn't resolve to a local backend (provider
    "claude" — see load_claude_generation_model for that case).
    """
    resolved = _resolve_entry(raw, stage_override)
    if not _is_local_backend(resolved):
        return None

    entry = raw.get("default", {}) if stage_override in (None, "default") else stage_override
    resolved["max_turns"] = int(entry.get("max_turns", _DEFAULT_MAX_TURNS))
    if "command_timeout_s" in entry:
        resolved["command_timeout_s"] = int(entry["command_timeout_s"])
    if "output_max_bytes" in entry:
        resolved["output_max_bytes"] = int(entry["output_max_bytes"])
    if "deny_patterns" in entry:
        resolved["deny_patterns"] = list(entry["deny_patterns"])
    return resolved


def load_local_llm_generation_config(stage: str) -> dict | None:
    """
    Read .specify/pipeline.json and resolve the local-agentic-loop config
    for the given generation stage ("spec"/"plan"/"tasks"/"test"/"implement"/
    "docs"/"validate"), from the top-level "generation" object — a sibling to
    "critics", not a variant of it (see agent_common/local_agent_loop.py's
    module docstring for why generation needs its own top-level section).
    One entry covers every agent role for that stage: initial generation,
    revision, fix, and CI-fix all resolve through the same config.

    Returns None if this stage resolves to provider "claude" (see
    load_claude_generation_model for that case), or if generation[stage] is
    list-shaped — generation has no multi-backend fan-out counterpart to
    critics' list shape, so a list here is simply not a valid entry.
    Callers (run_generation) treat either case identically to "no local LLM
    configured for this stage" and fall back to the existing Claude Agent
    SDK path.
    """
    raw = _load_raw_config()
    stage_override = raw.get("generation", {}).get(stage)
    if isinstance(stage_override, list):
        return None
    return _resolve_generation_entry(raw, stage_override)


def _build_request(url: str, **kwargs) -> urllib.request.Request:
    """Thin wrapper so the S310 (audit URL scheme) note lives in one place:
    ollama_url's scheme is validated once, at config load time, in
    load_local_llm_config()."""
    return urllib.request.Request(url, **kwargs)  # noqa: S310


def _urlopen(url_or_request: str | urllib.request.Request, timeout: float):
    """See _build_request — same audit note."""
    return urllib.request.urlopen(url_or_request, timeout=timeout)  # noqa: S310


def _configured_local_entries() -> list[dict]:
    """Every distinct local/hosted backend pipeline.json can resolve to, across
    the default, every critics entry (list elements included), and every
    generation entry."""
    raw = _load_raw_config()
    overrides: list = [None]
    for entry in raw.get("critics", {}).values():
        overrides.extend(entry if isinstance(entry, list) else [entry])
    overrides.extend(e for e in raw.get("generation", {}).values() if not isinstance(e, list))
    unique: dict[tuple, dict] = {}
    for override in overrides:
        resolved = _resolve_entry(raw, override)
        if _is_local_backend(resolved):
            endpoint = resolved.get("base_url") or resolved.get("ollama_url")
            unique[(resolved["provider"], endpoint, resolved["model"])] = resolved
    return list(unique.values())


def _provider_problem(config: dict) -> str | None:
    """Why config's model can't be used right now, or None if it looks usable.
    A provider that doesn't implement model listing (HTTP 404 on it) can't be
    verified this way and is given the benefit of the doubt."""
    model = config["model"]
    if config["provider"] == "openai-compatible":
        api_key = openai_compatible.api_key(config["api_key_env"])
        if not api_key:
            return f"{config['api_key_env']} is not set"
        req = _build_request(
            f"{config['base_url']}/models", headers={"Authorization": f"Bearer {api_key}"}
        )
    else:
        req = _build_request(f"{config['ollama_url']}/api/tags")
    try:
        with _urlopen(req, timeout=15) as resp:
            listing = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return None if e.code == 404 else f"model listing failed: HTTP {e.code} {e.reason}"
    except (OSError, ValueError) as e:
        return f"provider unreachable: {e}"
    if config["provider"] == "openai-compatible":
        available = {m.get("id") for m in listing.get("data", [])}
    else:
        available = {m.get("name") for m in listing.get("models", [])}
    if model in available or f"{model}:latest" in available:
        return None
    return "model is not offered by the provider (removed, renamed, or end-of-life?)"


def check_providers(log) -> None:
    """Fail fast, before any generation, if a configured hosted/local model is
    unusable. specs/001 generated a whole plan before its critics hit a missing
    NVIDIA_API_KEY, then an end-of-life (410) and a missing (404) model — four
    runs lost; specs/084 lost three more to a 404."""
    problems = [
        f"  {c['model']} ({c['provider']}): {problem}"
        for c in _configured_local_entries()
        if (problem := _provider_problem(c))
    ]
    if problems:
        log("ERROR: .specify/pipeline.json names model(s) that can't be used:")
        for line in problems:
            log(line)
        log("Fix the key/model in pipeline.json (or switch that entry to Claude) and re-run.")
        sys.exit(1)


def _fmt_bytes(b: int) -> str:
    if b >= 1024**3:
        return f"{b / 1024**3:.1f} GB"
    if b >= 1024**2:
        return f"{b // 1024**2} MB"
    return f"{b} B"


def _get_ps_entry(ollama_url: str, model: str) -> dict | None:
    """Return the /api/ps entry for model, or None if not loaded / unreachable."""
    try:
        with _urlopen(f"{ollama_url}/api/ps", timeout=3) as resp:
            data = json.loads(resp.read())
    except Exception:
        return None
    for entry in data.get("models", []):
        name = entry.get("name", "")
        if name == model or name.startswith(model + ":"):
            return entry
    return None


def char_token_estimate(text: str) -> int:
    """Tokenizer-free token estimate, biased high: overestimating wastes a
    little context; underestimating gets the prompt truncated or rejected."""
    return math.ceil(len(text) / 3.3)


def _estimate_prompt_tokens(ollama_url: str, model: str, prompt: str) -> int:
    """
    Return an estimated token count for prompt under model's tokenizer.

    Tries Ollama's (experimental, not yet in the stable API as of writing) native
    POST /api/tokenize endpoint for an exact, model-aligned count. Falls back to a
    character-based heuristic — deliberately biased to overestimate, since
    Ollama silently truncates a prompt that exceeds the loaded num_ctx (no error),
    so undercounting is far more costly than a bit of wasted VRAM.

    A 404 (route doesn't exist in this Ollama version) is cached per ollama_url for
    the life of the process, so it isn't retried on every call. Any other failure
    (timeout, malformed body) falls back for just that call, since it may be
    transient on a reachable endpoint.
    """
    if ollama_url not in _tokenize_unavailable:
        try:
            payload = json.dumps({"model": model, "content": prompt}).encode("utf-8")
            req = _build_request(
                f"{ollama_url}/api/tokenize",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read())
            tokens = data.get("tokens")
            if isinstance(tokens, list):
                return len(tokens)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                _tokenize_unavailable.add(ollama_url)
        except Exception:  # noqa: S110 — best-effort probe, heuristic fallback below covers it
            pass  # transient failure on a reachable endpoint — retry next call

    return char_token_estimate(prompt)


def estimate_num_ctx(
    ollama_url: str,
    model: str,
    prompt: str,
    num_predict: int | None = None,
    max_ctx: int | None = None,
    min_ctx: int = 2048,
    round_to: int = 256,
    margin: float = 1.15,
) -> int:
    """
    Compute a right-sized num_ctx for prompt: estimated prompt tokens plus headroom
    for generated tokens (num_predict, or a default reserve if unset — Ollama's own
    default is "generate until natural stop," which can be large for reasoning
    models), padded by margin, rounded up to the nearest round_to, floored at
    min_ctx.

    round_to is a small linear increment, not a power-of-two bucket: num_ctx has no
    power-of-two requirement (KV-cache allocation is linear in it), so a large
    bucket would waste VRAM for nothing. The only reason to round at all is to
    avoid reloading the model (expensive) over trivial prompt-size drift between
    calls — a small increment already achieves that.

    If the computed size exceeds max_ctx, clamps to it and logs a warning
    (best-effort, not a hard failure — the caller may see truncated results, same
    as the existing VRAM-spillage warning in _log_vram_state is informational
    rather than fatal).
    """
    tokens = _estimate_prompt_tokens(ollama_url, model, prompt)
    reserve = num_predict if num_predict is not None else _DEFAULT_PREDICT_RESERVE
    raw = math.ceil((tokens + reserve) * margin)
    result = max(min_ctx, math.ceil(raw / round_to) * round_to)

    if max_ctx is not None and result > max_ctx:
        print(
            f"[ollama] estimated ~{tokens} prompt tokens need ctx={result}, "
            f"but max_ctx={max_ctx} — clamping (results may be truncated; consider raising max_ctx)",
            flush=True,
        )
        result = max_ctx

    return result


def _log_vram_state(ollama_url: str, model: str) -> None:
    """
    Query Ollama's /api/ps and log how much of the model is in VRAM vs system RAM.
    Best-effort: silent no-op if unreachable or model not yet listed.
    """
    entry = _get_ps_entry(ollama_url, model)
    if entry is None:
        return
    size_vram = entry.get("size_vram", 0)
    size_total = entry.get("size", size_vram)
    size_ram = max(0, size_total - size_vram)
    ctx = entry.get("context_length", "?")
    spillage = " (spillage — reduce num_ctx in pipeline.json)" if size_ram > 0 else " ✓"
    print(
        f"[ollama] {entry['name']} — ctx: {ctx} — VRAM: {_fmt_bytes(size_vram)}, RAM: {_fmt_bytes(size_ram)}{spillage}",
        flush=True,
    )


def _ensure_model_context(
    ollama_url: str, model: str, num_ctx: int | None = None, keep_alive=None, num_gpu=None
) -> None:
    """
    Ensure the model is loaded with at least the requested num_ctx, and the
    requested num_gpu.

    Ollama won't shrink an already-loaded model's context on its own, and the
    OpenAI-compatible endpoint ignores options.num_ctx at load time — so when the
    loaded context is smaller than requested, this unloads the model and reloads it
    via the native /api/generate endpoint (which does respect num_ctx at load
    time), pinned with keep_alive=-1. When num_ctx is None, it only preloads if
    nothing is loaded yet (to apply num_gpu); an already-loaded model is left
    alone. A loaded context that's already >= requested is also left alone — this
    is a high-water mark, not an exact match, so num_ctx values that fluctuate
    slightly across calls (e.g. auto-sized from varying prompt lengths) don't
    trigger a reload on every call, only when growth genuinely requires it.

    If a forced num_gpu doesn't fit in VRAM, retries once without it so Ollama falls
    back to its own auto-split rather than leaving the model unloaded.
    """
    entry = _get_ps_entry(ollama_url, model)
    current_ctx = entry.get("context_length") if entry else None
    if entry is not None and (
        num_ctx is None or (current_ctx is not None and current_ctx >= num_ctx)
    ):
        return  # already loaded, and either we don't care about its context or it's big enough

    if current_ctx is not None:
        print(
            f"[ollama] model loaded at ctx={current_ctx}, want ctx={num_ctx} — reloading at correct size",
            flush=True,
        )
        try:
            unload_payload = json.dumps({"model": model, "keep_alive": 0}).encode("utf-8")
            req = _build_request(
                f"{ollama_url}/api/generate",
                data=unload_payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with _urlopen(req, timeout=30):
                pass
        except Exception as e:
            print(f"[ollama] unload request failed (best-effort): {e}", flush=True)
    else:
        print(
            f"[ollama] preloading {model}" + (f" at ctx={num_ctx}" if num_ctx is not None else ""),
            flush=True,
        )

    # Preload via the native endpoint, which respects options.num_ctx at model-load
    # time (unlike /v1/chat/completions).
    def _preload(options: dict) -> None:
        preload_body = {
            "model": model,
            "options": options,
            "keep_alive": keep_alive if keep_alive is not None else -1,
        }
        req = _build_request(
            f"{ollama_url}/api/generate",
            data=json.dumps(preload_body).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _urlopen(req, timeout=120):
            pass

    options: dict = {}
    if num_ctx is not None:
        options["num_ctx"] = num_ctx
    if num_gpu is not None:
        options["num_gpu"] = num_gpu
    try:
        _preload(options)
    except Exception:
        if num_gpu is not None:
            print(
                f"[ollama] num_gpu={num_gpu} failed to load — falling back to auto GPU split",
                flush=True,
            )
            with contextlib.suppress(Exception):
                _preload({"num_ctx": num_ctx} if num_ctx is not None else {})
        # else: best-effort; inference will still proceed


def _build_chat_request(prompt: str, config: dict) -> urllib.request.Request:
    """Build the /api/chat streaming request. Uses the native endpoint rather than
    /v1/chat/completions because the OpenAI-compatible one ignores options.num_ctx
    at load time, defeating VRAM optimisation."""
    url = f"{config['ollama_url']}/api/chat"
    options: dict = {"temperature": config.get("temperature", 0.1)}
    if config.get("num_ctx"):
        options["num_ctx"] = config["num_ctx"]
    if config.get("num_predict"):
        options["num_predict"] = config["num_predict"]
    body: dict = {
        "model": config["model"],
        "messages": [{"role": "user", "content": prompt}],
        "stream": True,
        "think": False,
        "options": options,
    }
    if config.get("json_mode", True):
        body["format"] = "json"
    if "keep_alive" in config:
        body["keep_alive"] = config["keep_alive"]
    payload = json.dumps(body).encode("utf-8")

    return _build_request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )


def _record_usage(config: dict | None, response: dict) -> None:
    if config is not None:
        usage.record(config, response.get("prompt_eval_count"), response.get("eval_count"))


def _stream_chat_response(
    req: urllib.request.Request,
    progress_fn=None,
    progress_interval: int = 250,
    config: dict | None = None,
) -> str:
    """Consume a streaming /api/chat response, invoking progress_fn(token_count,
    elapsed_s) every progress_interval content tokens for logging heartbeats.
    With config, the final chunk's token counts go to the usage log."""
    content_parts = []
    token_count = 0
    thinking_count = 0
    start = time.monotonic()

    with _urlopen(req, timeout=300) as resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8").strip()
            if not line:
                continue
            try:
                chunk = json.loads(line)
                if chunk.get("done"):
                    _record_usage(config, chunk)
                    break
                msg = chunk.get("message", {})
                thinking = msg.get("thinking", "")
                if thinking:
                    thinking_count += len(thinking.split())
                    if thinking_count % progress_interval == 0:
                        print(
                            f"[ollama] thinking... {thinking_count} tokens ({time.monotonic() - start:.0f}s elapsed)",
                            flush=True,
                        )
                token = msg.get("content", "")
                if token:
                    content_parts.append(token)
                    token_count += 1
                    if progress_fn and token_count % progress_interval == 0:
                        progress_fn(token_count, time.monotonic() - start)
            except (KeyError, json.JSONDecodeError):
                continue

    if progress_fn and token_count > 0:
        progress_fn(token_count, time.monotonic() - start, done=True)

    return "".join(content_parts)


def call_local_llm(
    prompt: str, config: dict, progress_fn=None, progress_interval: int = 250
) -> str:
    """
    Send prompt to Ollama via the native /api/chat endpoint (streaming, to keep the
    socket alive during generation). Thinking mode disabled for lower latency;
    format="json" grammar-constrains decoding to valid JSON.

    progress_fn: optional callable(token_count, elapsed_s) invoked every
                 progress_interval content tokens, for logging heartbeats.

    If config has no explicit num_ctx but does have max_ctx, num_ctx is computed
    per-call from prompt via estimate_num_ctx (see there for the sizing/clamping
    rules), on a local copy of config — the caller's dict is never mutated.
    """
    if config.get("num_ctx") is None and config.get("max_ctx") is not None:
        config = {
            **config,
            "num_ctx": estimate_num_ctx(
                config["ollama_url"],
                config["model"],
                prompt,
                num_predict=config.get("num_predict"),
                max_ctx=config["max_ctx"],
            ),
        }

    req = _build_chat_request(prompt, config)

    # num_gpu is a model-load-time decision already applied (with fallback) by
    # _ensure_model_context(); repeating it here on every call would trigger an
    # unguarded reload whenever the fallback took a different value.
    if config.get("num_ctx") or config.get("num_gpu") is not None:
        _ensure_model_context(
            config["ollama_url"],
            config["model"],
            config.get("num_ctx"),
            config.get("keep_alive"),
            config.get("num_gpu"),
        )

    result = _stream_chat_response(req, progress_fn, progress_interval, config=config)

    _log_vram_state(config["ollama_url"], config["model"])

    return result


def _call_configured_llm(prompt: str, config: dict, progress_fn=None) -> str:
    """Dispatch to the transport matching config["provider"] (default "ollama")."""
    if config.get("provider", "ollama") == "openai-compatible":
        return openai_compatible.call_openai_compatible_llm(prompt, config, progress_fn=progress_fn)
    return call_local_llm(prompt, config, progress_fn=progress_fn)


# --- Tool-calling transport for the local agentic generation loop ---
#
# The functions above (call_local_llm, _build_chat_request) are the critic
# transport: one prompt in, one JSON string out, format="json" grammar-
# constrained. The functions below are the sibling transport for
# local_agent_loop.py's multi-turn tool-calling loop: a canonical
# provider-agnostic message list in, one turn's {"content", "tool_calls"}
# out, no forced JSON mode (a turn's final content is free text, not
# necessarily JSON). See local_agent_loop.py's module docstring for the
# canonical message shape. Kept as new, separate functions rather than
# branching the existing ones on `tools`, so the well-tested critic path is
# untouched.


def _to_ollama_wire_messages(messages: list[dict]) -> list[dict]:
    """Translate the canonical message list into Ollama's /api/chat wire
    format. Ollama's tool_calls entries carry only {"function": {"name",
    "arguments"}} — no id — and its "tool" role messages are matched back to
    the call positionally within the conversation, not by id, so the
    canonical tool_call_id is simply dropped on the way out."""
    wire = []
    for m in messages:
        role = m["role"]
        if role == "assistant" and m.get("tool_calls"):
            wire.append(
                {
                    "role": "assistant",
                    "content": m.get("content") or "",
                    "tool_calls": [
                        {"function": {"name": tc["name"], "arguments": tc["arguments"]}}
                        for tc in m["tool_calls"]
                    ],
                }
            )
        elif role == "tool":
            wire.append({"role": "tool", "content": m["content"]})
        else:
            wire.append({"role": role, "content": m.get("content") or ""})
    return wire


def _parse_ollama_chat_message(message: dict) -> dict:
    """Parse one Ollama /api/chat response 'message' object into the
    canonical turn shape {"content": str|None, "tool_calls": [{"id","name",
    "arguments"}]}. Ollama's tool_calls carry no id, so one is synthesized
    per call — used only to pair a later tool-result message back to this
    call within our own in-process loop state; never sent back to Ollama
    (see _to_ollama_wire_messages, which drops it again)."""
    raw_tool_calls = message.get("tool_calls") or []
    tool_calls = [
        {
            "id": f"call_{uuid.uuid4().hex[:8]}",
            "name": tc.get("function", {}).get("name", ""),
            "arguments": tc.get("function", {}).get("arguments") or {},
        }
        for tc in raw_tool_calls
    ]
    return {"content": message.get("content") or None, "tool_calls": tool_calls}


def _build_chat_turn_request(
    messages: list[dict], config: dict, tools: list[dict]
) -> urllib.request.Request:
    """Build a non-streaming /api/chat request carrying `tools`, for the
    generation agentic loop. Unlike _build_chat_request (critics), this
    never forces format="json"."""
    url = f"{config['ollama_url']}/api/chat"
    options: dict = {"temperature": config.get("temperature", 0.1)}
    if config.get("num_ctx"):
        options["num_ctx"] = config["num_ctx"]
    if config.get("num_predict"):
        options["num_predict"] = config["num_predict"]
    body: dict = {
        "model": config["model"],
        "messages": _to_ollama_wire_messages(messages),
        "tools": tools,
        "stream": False,
        "think": False,
        "options": options,
    }
    if "keep_alive" in config:
        body["keep_alive"] = config["keep_alive"]
    payload = json.dumps(body).encode("utf-8")

    return _build_request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )


def call_local_llm_turn(messages: list[dict], config: dict, tools: list[dict]) -> dict:
    """
    Non-streaming single-turn call to Ollama's native /api/chat with `tools`,
    for the local agentic generation loop (local_agent_loop.py). Returns the
    canonical turn shape {"content": str|None, "tool_calls": [...]}.

    Reuses the same num_ctx auto-sizing and model-context management as
    call_local_llm (critics): num_ctx is estimated from the serialized
    request when only max_ctx is set, and _ensure_model_context preloads/
    reloads the model as needed. Non-streaming (stream: false) trades away
    live token progress for simpler, more robust tool_call parsing — there
    is no incremental tool-call-argument-delta assembly to get right.
    """
    if config.get("num_ctx") is None and config.get("max_ctx") is not None:
        serialized = json.dumps(_to_ollama_wire_messages(messages))
        config = {
            **config,
            "num_ctx": estimate_num_ctx(
                config["ollama_url"],
                config["model"],
                serialized,
                num_predict=config.get("num_predict"),
                max_ctx=config["max_ctx"],
            ),
        }

    req = _build_chat_turn_request(messages, config, tools)

    if config.get("num_ctx") or config.get("num_gpu") is not None:
        _ensure_model_context(
            config["ollama_url"],
            config["model"],
            config.get("num_ctx"),
            config.get("keep_alive"),
            config.get("num_gpu"),
        )

    with _urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())

    _log_vram_state(config["ollama_url"], config["model"])
    _record_usage(config, data)

    return _parse_ollama_chat_message(data.get("message", {}))


def call_configured_llm_turn(messages: list[dict], config: dict, tools: list[dict]) -> dict:
    """Dispatch to the transport matching config["provider"] (default
    "ollama") — the tool-calling counterpart to _call_configured_llm."""
    if config.get("provider", "ollama") == "openai-compatible":
        return openai_compatible.call_openai_compatible_turn(messages, config, tools)
    return call_local_llm_turn(messages, config, tools)


def strip_fences(text: str) -> str:
    """Strip markdown code fences from an LLM response that was supposed to be raw JSON."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _resolve_cli_config(critic_type: str, critic_id: str | None) -> dict | None:
    """Resolve the config a standalone critic-script CLI invocation should use:
    a specific list entry when critic_id is given (multi-critic fan-out), else
    the single-critic config — unchanged lookup from before multi-critic
    support existed."""
    if critic_id:
        return next((c for c in load_local_llm_configs(critic_type) if c["id"] == critic_id), None)
    return load_local_llm_config(critic_type)


def _log_cli_result(
    label: str, iteration: int, result: dict, result_path: Path, summary_style: str
) -> None:
    status = result.get("status", "FAIL")
    if summary_style == "confidence":
        confidence = result.get("confidence", 0)
        blocking = len(result.get("blocking_issues", []))
        if status == "PASS":
            print(
                f"[{label}] iteration {iteration} → PASS (confidence {confidence}/10) → {result_path}",
                flush=True,
            )
        else:
            print(
                f"[{label}] iteration {iteration} → FAIL ({blocking} blocking issue(s), confidence {confidence}/10) → {result_path}",
                flush=True,
            )
    else:
        violations = result.get("violations", [])
        blocking = sum(
            1 for v in violations if isinstance(v, dict) and v.get("severity") == "BLOCKING"
        )
        warnings = sum(
            1 for v in violations if isinstance(v, dict) and v.get("severity") == "WARNING"
        )
        if status == "PASS":
            print(f"[{label}] iteration {iteration} → PASS → {result_path}", flush=True)
        else:
            print(
                f"[{label}] iteration {iteration} → FAIL ({blocking} blocking, {warnings} warning) → {result_path}",
                flush=True,
            )


class _BadCriticOutputError(Exception):
    """A critic response that might succeed on a second call — truncated,
    empty, unparseable, or schema-invalid — carrying the raw text to persist
    if the retry fails too."""

    def __init__(self, reason: str, message: str, raw: str):
        super().__init__(message)
        self.reason = reason
        self.raw = raw


def _parse_critic_response(raw: str, summary_style: str) -> dict:
    cleaned = strip_fences(raw)
    if not cleaned:
        raise _BadCriticOutputError("empty", "LLM returned an empty response", raw)
    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise _BadCriticOutputError(
            "unparseable", f"could not parse LLM response as JSON: {e}: {cleaned[:500]}", raw
        ) from e
    try:
        resume_state.normalize_result(result, summary_style)
    except resume_state.GateSchemaError as e:
        raise _BadCriticOutputError(
            "schema-invalid", f"LLM response {e}: {cleaned[:500]}", raw
        ) from e
    return result


def _adjust_for_retry(
    label: str, config: dict, prompt: str, error: _BadCriticOutputError
) -> tuple[dict, str]:
    """An identical retry repeats a deterministic failure. laguna-xs answered
    a bare `{}` or nothing under JSON mode ~20 times across the live runs, and
    a schema miss repeats unless the model is told which keys it left out."""
    no_content = strip_fences(error.raw) in ("", "{}")
    if error.reason in ("empty", "schema-invalid") and no_content and config.get("json_mode", True):
        print(f"[{label}] retrying with json_mode off (JSON mode gave no content)", flush=True)
        return {**config, "json_mode": False}, prompt
    if error.reason == "schema-invalid":
        return config, (
            f"{prompt}\n\nYour previous answer was rejected: {str(error).split(':', 1)[0]}. "
            "Answer again with every required top-level key."
        )
    return config, prompt


def _call_and_parse_critic(
    label: str,
    prompt: str,
    config: dict,
    progress_fn,
    summary_style: str,
    spec_dir: Path,
    result_prefix: str,
    critic_id: str | None,
    iteration: int,
) -> dict:
    """Call the configured LLM and parse its verdict, retrying once when the
    output itself was bad (truncated, empty, unparseable, schema-invalid) — a
    transient miss, not a model malfunction (hosted models returned 0-byte or
    `{}` bodies in specs/002-005 and 084). Transport errors were already retried
    by the transport. Persists the raw response and exits if the retry fails too."""
    for attempt in (1, 2):
        try:
            try:
                raw = _call_configured_llm(prompt, config, progress_fn=progress_fn)
            except openai_compatible.TruncatedResponseError as e:
                raise _BadCriticOutputError("truncated", str(e), e.partial_content) from e
            return _parse_critic_response(raw, summary_style)
        except _BadCriticOutputError as e:
            if attempt == 1:
                print(f"[{label}] WARNING: {e} — retrying once...", flush=True)
                config, prompt = _adjust_for_retry(label, config, prompt, e)
                continue
            print(f"[{label}] ERROR: {e}", flush=True)
            failure_path = _persist_raw_failure(
                spec_dir, result_prefix, critic_id, iteration, e.raw, e.reason
            )
            print(f"[{label}] Full raw response saved to {failure_path}", flush=True)
            sys.exit(1)
        except Exception as e:
            print(f"[{label}] ERROR: local LLM call failed: {e}", flush=True)
            sys.exit(_UNREACHABLE_EXIT_CODE)
    raise AssertionError("unreachable")


def run_local_critic_cli(
    critic_type: str,
    result_prefix: str,
    build_prompt: Callable[..., str],
    summary_style: str = "violations",
    max_reduction: int = 0,
) -> None:
    """
    Shared CLI driver for a standalone local-LLM critic script (ch_1_plan_critic.py,
    ch_1_plan_architecture_critic.py, etc). Callers only supply build_prompt(spec_dir, iteration)
    -> str; this handles arg parsing, config loading, the model call, and writing
    the result.

    critic_type doubles as the pipeline.json config key and the log-line label —
    both were previously separate params, but they diverged only cosmetically
    (e.g. "plan-critic" vs "plan"), so a single value now serves both purposes.

    summary_style: "violations" counts BLOCKING/WARNING entries in
    result["violations"] (plan/tasks/test/implement critics); "confidence" reports
    result["confidence"] and len(result["blocking_issues"]) (architecture/quality
    reviews).

    --critic-id (multi-critic fan-out only): when passed, resolves config via
    load_local_llm_configs(critic_type) filtered to that id instead of
    load_local_llm_config, and writes to {result_prefix}-raw/{critic_id}-
    {iteration}.json instead of the canonical {result_prefix}-{iteration}.json.
    Absent, this function behaves exactly as it did before multi-critic support
    existed — orchestrator.run_gate only passes --critic-id when >1 critic is
    configured for critic_type.

    max_reduction: when > 0, build_prompt also takes a reduction level
    (0..max_reduction), each dropping more non-essential context; the first
    level whose prompt fits the critic's token budget is sent (see
    _build_within_budget).

    Exit codes: 0 success, 1 runtime error, 2 local LLM not configured,
    5 (_UNREACHABLE_EXIT_CODE) the model endpoint never answered.
    """
    parser = argparse.ArgumentParser(description=f"{critic_type} using local LLM")
    parser.add_argument(
        "--feature", help="Feature folder name (derived from git branch if omitted)"
    )
    parser.add_argument("--iteration", type=int, help="Iteration number (auto-detected if omitted)")
    parser.add_argument(
        "--critic-id",
        help="Run only the critic config with this id from a list-shaped "
        "critics[critic_type] entry (multi-critic fan-out).",
    )
    args = parser.parse_args()

    config = _resolve_cli_config(critic_type, args.critic_id)
    if config is None:
        sys.exit(2)

    label = f"{critic_type}:{args.critic_id}" if args.critic_id else critic_type

    feature = args.feature or git.get_feature_from_branch(critic_type)
    spec_dir = Path(f"specs/{feature}")
    usage.bind(spec_dir, label)
    iteration = (
        args.iteration
        if args.iteration is not None
        else resume_state.next_iteration(spec_dir, result_prefix)
    )

    try:
        prompt = _build_within_budget(
            label, build_prompt, spec_dir, iteration, config, max_reduction
        )
    except files.NoChangedFilesError as e:
        print(f"[{label}] ERROR: nothing to review: {e}", flush=True)
        sys.exit(1)

    print(
        f"[{label}] Running iteration {iteration} via local LLM ({config['model']})...", flush=True
    )

    def _progress(token_count: int, elapsed_s: float, done: bool = False) -> None:
        if done:
            print(f"[{label}]   done — {token_count} tokens in {elapsed_s:.0f}s", flush=True)
        else:
            print(f"[{label}]   ... {token_count} tokens ({elapsed_s:.0f}s elapsed)", flush=True)

    result = _call_and_parse_critic(
        label,
        prompt,
        config,
        _progress,
        summary_style,
        spec_dir,
        result_prefix,
        args.critic_id,
        iteration,
    )
    result["iteration"] = iteration

    result_path = (
        spec_dir / f"{result_prefix}-raw" / f"{args.critic_id}-{iteration}.json"
        if args.critic_id
        else spec_dir / f"{result_prefix}-{iteration}.json"
    )
    files.write_file(result_path, json.dumps(result, indent=2))

    _log_cli_result(label, iteration, result, result_path, summary_style)


_DEFAULT_PROMPT_BUDGET_TOKENS = 100_000


def _build_within_budget(
    label: str,
    build_prompt: Callable[..., str],
    spec_dir: Path,
    iteration: int,
    config: dict,
    max_reduction: int,
) -> str:
    """Build the critic prompt at the lowest reduction level that fits the
    critic's budget — max_prompt_tokens, else num_ctx/max_ctx, else 100k.
    specs/084's test critic sent 454k tokens to a 262k-token model; checking
    before sending is what lets the critic degrade instead of failing."""
    budget = (
        config.get("max_prompt_tokens")
        or config.get("num_ctx")
        or config.get("max_ctx")
        or _DEFAULT_PROMPT_BUDGET_TOKENS
    )
    for level in range(max_reduction + 1):
        prompt = (
            build_prompt(spec_dir, iteration, level)
            if max_reduction
            else build_prompt(spec_dir, iteration)
        )
        estimate = char_token_estimate(prompt)
        if estimate <= budget:
            if level:
                print(
                    f"[{label}] prompt reduced to level {level}/{max_reduction} "
                    f"(~{estimate} tokens) to fit the {budget}-token budget",
                    flush=True,
                )
            return prompt
    reduced = " even fully reduced" if max_reduction else ""
    print(
        f"[{label}] WARNING: prompt is ~{estimate} tokens{reduced} — over the "
        f"{budget}-token budget; set max_prompt_tokens for this critic, or use a "
        "larger-context model",
        flush=True,
    )
    return prompt


def _persist_raw_failure(
    spec_dir: Path,
    result_prefix: str,
    critic_id: str | None,
    iteration: int,
    raw_text: str,
    reason: str,
) -> Path:
    """Persist a crashed critic's raw (unparsed/truncated/garbled) response to
    disk before the caller exits, so the near-miss verdict it may have been
    mid-way through writing (e.g. a FAIL with BLOCKING violations cut off by
    truncation) is recoverable from disk instead of only in console scrollback.
    See FOLLOWUP_HARNESS.md Bug 1."""
    stem = critic_id or "single"
    path = spec_dir / f"{result_prefix}-raw" / f"{stem}-{iteration}-FAILED-{reason}.txt"
    files.write_file(path, raw_text)
    return path


def _run_critic_subprocess(cmd: list, prefix: str = "") -> int:
    """
    Run a critic subprocess, streaming its output through sys.stdout in real time
    (so the *-auto.log file, teed by setup_log_file, shows critic progress — e.g.
    the "[ollama] thinking..." heartbeats — as it happens rather than only after
    the subprocess exits, which could otherwise be tens of minutes for a slow
    local model). Returns the process exit code.

    prefix: see console.stream_subprocess — used only for parallel multi-critic
    fan-out, where several subprocesses' output would otherwise interleave
    unattributed.

    Raises TimeoutError (via console.stream_subprocess's idle_timeout) if the
    subprocess produces no output for _CRITIC_IDLE_TIMEOUT_S — a hung critic call
    (e.g. a stuck upstream request) would otherwise stall the whole gate forever
    with no operator-visible signal. This is a genuine "no progress" timeout, not
    a flat wall-clock cap: a slow-but-still-streaming local model is unaffected.
    """
    return console.stream_subprocess(cmd, prefix=prefix, idle_timeout=_CRITIC_IDLE_TIMEOUT_S)


def _run_one_critic(
    log,
    label: str,
    script: Path,
    feature: str,
    iteration: int,
    raw_dir: Path,
    config: dict,
    prefix: str = "",
) -> dict:
    """
    Run a single critic (from a multi-critic fan-out) as a subprocess with
    --critic-id, reusing its raw result file if one already exists for this
    (critic_id, iteration) — the resume-idempotency check for the fan-out,
    kept local to run_gate's multi-critic branch so resume_state.py needs no
    changes. Returns {"id", "model", "result"} for build_reconcile_prompt.
    """
    raw_path = raw_dir / f"{config['id']}-{iteration}.json"
    if raw_path.exists():
        log(
            f"  {label} critic '{config['id']}' result for iteration {iteration} "
            f"already exists — reusing."
        )
    else:
        log(f"  running {label} critic '{config['id']}' ({config['model']})...")
        cmd = [
            sys.executable,
            str(script),
            "--feature",
            feature,
            "--iteration",
            str(iteration),
            "--critic-id",
            config["id"],
        ]
        try:
            returncode = _run_critic_subprocess(cmd, prefix=prefix)
        except TimeoutError as e:
            log(f"ERROR: critic '{config['id']}' timed out for {label} iteration {iteration}: {e}")
            raise CriticSubprocessError(str(e), unreachable=True) from e
        if returncode != 0:
            raise CriticSubprocessError(
                f"exit code {returncode} for iteration {iteration}",
                unreachable=returncode == _UNREACHABLE_EXIT_CODE,
            )
        if not raw_path.exists():
            raise CriticSubprocessError(f"did not write {raw_path}")
    return {
        "id": config["id"],
        "model": config["model"],
        "result": json.loads(raw_path.read_text(encoding="utf-8")),
    }


async def _gather_raw_critic_results(
    log,
    label: str,
    script: Path,
    feature: str,
    iteration: int,
    raw_dir: Path,
    configs: list[dict],
    mode: str,
    health: dict[str, int],
) -> list[dict]:
    """Run every critic in configs (sequentially, or concurrently via
    asyncio.to_thread when mode == 'parallel') and return the raw results of
    those that succeeded; failures are logged and dropped. health (critic id ->
    consecutive unreachable calls) is updated in place.

    Parallel mode uses return_exceptions=True so one critic's CriticSubprocessError
    can't strand an already-completed sibling critic's result.
    """
    if mode == "parallel":
        outcomes = await asyncio.gather(
            *(
                asyncio.to_thread(
                    _run_one_critic,
                    log,
                    label,
                    script,
                    feature,
                    iteration,
                    raw_dir,
                    config,
                    f"[{config['id']}] ",
                )
                for config in configs
            ),
            return_exceptions=True,
        )
    else:
        outcomes = []
        for config in configs:
            try:
                outcomes.append(
                    _run_one_critic(log, label, script, feature, iteration, raw_dir, config)
                )
            except CriticSubprocessError as e:
                outcomes.append(e)
    survivors = []
    for config, outcome in zip(configs, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            log(f"  {label} critic '{config['id']}' failed (continuing without it): {outcome}")
            if getattr(outcome, "unreachable", False):
                health[config["id"]] = health.get(config["id"], 0) + 1
        else:
            survivors.append(outcome)
            health[config["id"]] = 0
    return survivors


def _load_critic_health(spec_dir: Path) -> dict[str, int]:
    path = spec_dir / _CRITIC_HEALTH_FILE
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def _save_critic_health(spec_dir: Path, health: dict[str, int]) -> None:
    files.write_file(spec_dir / _CRITIC_HEALTH_FILE, json.dumps(health, indent=2))


async def _run_multi_critic_gate(
    log,
    critic_type: str,
    script: Path,
    feature: str,
    iteration: int,
    label: str,
    configs: list[dict],
    result_prefix: str | None,
    summary_style: str,
    build_reconcile_query: Callable[..., object] | None,
) -> bool:
    """The local-critic branch of run_gate: fan out to every configured critic
    (passing --critic-id, so list- and dict-shaped config resolve identically),
    then either adopt a lone critic's verdict as-is, synthesize a trivial PASS
    (all critics clean), or hand the combined raw findings to
    build_reconcile_query for the main harness (a Claude subagent, never a
    local LLM) to adjudicate into the canonical result. Returns False if every
    critic failed, so run_gate falls back to the Claude critic instead of
    aborting the stage (which happened six times across specs/001, 002, 084)."""
    if result_prefix is None:
        log(f"ERROR: run_gate was not given a result_prefix for {label}. Aborting.")
        sys.exit(1)

    spec_dir = Path(f"specs/{feature}")
    raw_dir = spec_dir / f"{result_prefix}-raw"
    mode = load_critic_execution_mode(critic_type)
    ids = ", ".join(f"{c['id']} ({c['model']})" for c in configs)
    log(f"Using {len(configs)} local LLM critic(s) for {label} ({mode}): {ids}...")

    health = _load_critic_health(spec_dir)
    # Tripped critics still count toward len(configs) below, so losing one
    # routes to reconciliation exactly as a timeout would — just without the wait.
    reachable = [c for c in configs if health.get(c["id"], 0) < _UNREACHABLE_TRIP_COUNT]
    for config in configs:
        if config not in reachable:
            log(
                f"  skipping {label} critic '{config['id']}': its endpoint was unreachable on "
                f"{health[config['id']]} consecutive calls this feature (reset by deleting "
                f"{spec_dir / _CRITIC_HEALTH_FILE})."
            )
    raw_results = await _gather_raw_critic_results(
        log, label, script, feature, iteration, raw_dir, reachable, mode, health
    )
    _save_critic_health(spec_dir, health)
    if not raw_results:
        log(f"ALL {len(configs)} LOCAL CRITIC(S) FAILED for {label} — falling back to Claude.")
        return False

    canonical_path = spec_dir / f"{result_prefix}-{iteration}.json"
    if len(configs) == 1:
        files.write_file(canonical_path, json.dumps(raw_results[0]["result"], indent=2))
        return True

    # A trivial pass requires every configured critic to have actually run —
    # a crashed critic must never be silently counted as agreement with the
    # survivor(s). See FOLLOWUP_HARNESS.md Bug 1.
    if len(raw_results) == len(configs) and critic_reconcile.all_clean_pass(raw_results):
        canonical = critic_reconcile.synthesize_trivial_pass(raw_results, iteration, summary_style)
        files.write_file(canonical_path, json.dumps(canonical, indent=2))
        log(
            f"All {len(raw_results)}/{len(configs)} critics returned a clean PASS for {label} "
            "— skipping reconciliation."
        )
        return True

    if len(raw_results) < len(configs):
        log(
            f"Only {len(raw_results)}/{len(configs)} critics for {label} produced a usable "
            "result — routing to reconciliation instead of a trivial pass."
        )

    if build_reconcile_query is None:
        log(
            f"ERROR: {label} has {len(configs)} critics configured but no reconciliation "
            f"query builder wired up. Aborting."
        )
        sys.exit(1)

    log(f"Critics reported findings for {label} — running reconciliation...")
    claude_model = load_claude_model(critic_type)
    await console.stream_query(
        build_reconcile_query(iteration, raw_results, claude_model, critics_configured=len(configs))
    )
    if not canonical_path.exists():
        log(f"ERROR: reconciliation did not write {canonical_path}. Aborting.")
        sys.exit(1)
    return True


async def run_gate(
    log,
    critic_type: str,
    script_name: str,
    feature: str,
    iteration: int,
    label: str,
    claude_fallback: Callable[[str | None], object],
    result_prefix: str | None = None,
    summary_style: str = "violations",
    build_reconcile_query: Callable[..., object] | None = None,
) -> None:
    """
    Run one review gate for the *-auto.py orchestrators.

    - 0 configured critics: fall back to Claude (claude_fallback) — unchanged
      from before multi-critic support existed, except claude_fallback now
      receives whichever Claude model (if any) is configured for critic_type.
    - 1+ configured critics: see _run_multi_critic_gate. A single critic used
      to take a separate subprocess path without --critic-id, which silently
      exited 2 and fell back to Claude for a one-element list-shaped entry
      while the log still named the local model.

    claude_fallback: 1-arg callable (the resolved Claude model, or None to
    inherit the invoking session's default) returning the async iterator of
    SDK messages, e.g. `lambda model: query(prompt=..., options=driving_agent_options(..., model=model))`.
    Only invoked when zero critics resolve.

    result_prefix is required whenever a local critic is configured;
    build_reconcile_query only when >1 critic can resolve for critic_type.
    """
    configs = load_local_llm_configs(critic_type)
    script = Path(__file__).parent.parent / script_name

    if configs and await _run_multi_critic_gate(
        log,
        critic_type,
        script,
        feature,
        iteration,
        label,
        configs,
        result_prefix,
        summary_style,
        build_reconcile_query,
    ):
        return

    claude_model = load_claude_model(critic_type)
    await console.stream_query(claude_fallback(claude_model))
