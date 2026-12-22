#!/usr/bin/env python3
"""Pure-Python chained schema migration engine for `.agents/planner_profile.json`."""

from __future__ import annotations

import copy
from typing import Any, Callable

CURRENT_SCHEMA_VERSION = 5
CURRENT_DOCS_FORMAT_VERSION = 1

DEFAULT_MEMORY_DOCS = [
    ".agents/docs/PROJECT_HISTORY.md",
    ".agents/docs/SAVED_IDEAS.md",
    "AGENTS.md",
]

DEFAULT_READ_BUDGET = {
    "max_full_read_lines": 300,
    "max_slice_lines": 250,
}

DEFAULT_SECRET_GUARD = {
    "enabled": True,
}

DEFAULT_BLAST_RADIUS = {
    "simple_tier_max_files": 3,
}

DEFAULT_CODE_WEIGHT_LIMITS = {
    "enabled": True,
    "warn_lines": 1500,
    "warn_lines_all": 2000,
}

DEFAULT_PARTIAL_CLASS_RATCHET: dict[str, Any] = {
    "enabled": False,
    "mode": "observe",
    "max_aggregate_lines": 2000,
    "max_partials": 6,
    "max_fields": 80,
    "baseline": {},
}

DEFAULT_FILE_BUDGET_LIMITS: dict[str, Any] = {
    "enabled": True,
    "warn_files": 850,
    "fail_files": 920,
    "hard_platform_cap": 999,
}

DEFAULT_MEMORY_WEIGHT_LIMITS = {
    "project_history_max_lines": 150,
    "project_history_max_kb": 28,
    "external_sync_max_kb": 48,
}

DEFAULT_DELEGATION_CONFIG: dict[str, Any] = {
    "enabled": True,
    "thin_coordinator_min_tier": 2,
    "max_subagent_reply_lines": 20,
    "require_explicit_model": True,
    "prefer_cheap_models": True,
    "enforce_google_only": True,
    "ban_pro_xhigh_alias": True,
    "l3_qa_require_planner_turn": True,
    "l3_planner_model": "gemini-4-neon-high",
    "execution_phase_model_patterns": ["hydrogen", "helium"],
    "model_advisor": {
        "enabled": True,
        "phase_gate_switch_first": True,
        "pause_after_plan_for_fresh_chat": True,
    },
    "exempt_subagent_types": ["image-generator"],
    "model_tiers": {
        "trivial": "flash_lite",
        "routine": "flash",
        "complex": "pro",
    },
    "allowed_model_vendors": ["google", "gemini"],
    "blocked_model_patterns": [
        "claude", "anthropic", "opus", "sonnet", "haiku",
        "gpt-", "gpt4", "gpt5", "chatgpt", "openai",
        "o1-", "o3-", "o4-", "codex",
    ],
    "sequential_proot_ops": ["dotnet_build", "heavy_tests", "git_push"],
    "sub_subagent": {
        "allow_nesting": True,
        "default_model": "flash_lite",
        "swarm_medium_model": "gemini-helium-medium",
        "allow_medium_tier": True,
    },
    "wave_orchestration": {
        "enabled": True,
        "default_mode": "seq",
        "max_width_termux": 0,
        "max_width_local": 0,
        "lease_ttl_secs": 3600,
        "enable_lease_guard": True,
        "shared_hotspots": [
            "**/AndroidStrings*.cs",
            ".agents/docs/HANDOFF.md",
            ".agents/docs/PLANS_HUB.md",
            ".agents/docs/PROJECT_HISTORY.md",
            ".agents/docs/EXTERNAL_AI_SYNC.md",
            "**/AppSettingsStore.cs",
            "*.csproj",
            "**/AndroidManifest.xml",
            ".agents/planner_profile.json",
        ],
        "barrier_deferred_locks": [
            "proot_build",
            "heavy_tests",
            "verify_all",
            "ledgers",
        ],
        "flat_workflow": True,
        "forbid_nested_captain_in_workflow": True,
        "max_cubicle_receipt_bytes": 600,
        "default_ro_model": "flash_lite",
        "default_write_model": "flash",
        "require_explicit_workflow_model": True,
        "enforce_termux_width_guard": False,
        "enforce_workflow_over_manual": True,
        "manual_subagent_limit_with_active_bp": 1,
    },
}

DEFAULT_BLUEPRINT_CONFIG: dict[str, Any] = {
    "dir": ".agents/docs/blueprints",
    "hub_file": ".agents/docs/PLANS_HUB.md",
    "archive_ledger": ".agents/docs/archive/BLUEPRINTS_DONE_LEDGER.md",
    "archive_tarball": ".agents/docs/archive/blueprints_done.tar.gz",
    "min_score": 85,
    "max_lines": 350,
    "max_kb": 24,
    "mini_max_lines": 35,
    "mini_max_kb": 4,
    "compact_max_lines": 65,
    "compact_max_kb": 10,
    "max_line_chars_warn": 600,
    "max_h2_ratio": 0.25,
    "tiered_formats": True,
    "strict_verify": False,
    "require_by_default": False,
    "default_min_tier": 1,
    "require_pre_resume_hygiene": True,
}


def resolve_delegation_config(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge profile `delegation` overrides cleanly onto DEFAULT_DELEGATION_CONFIG."""
    merged = copy.deepcopy(DEFAULT_DELEGATION_CONFIG)
    raw_del = profile.get("delegation") if isinstance(profile, dict) else None
    if not isinstance(raw_del, dict):
        return merged
    for key, val in raw_del.items():
        if val is None:
            continue
        if isinstance(merged.get(key), dict) and isinstance(val, dict):
            sub = copy.deepcopy(merged[key])
            for sub_k, sub_v in val.items():
                if sub_v is not None:
                    sub[sub_k] = copy.deepcopy(sub_v)
            merged[key] = sub
        else:
            merged[key] = copy.deepcopy(val)
    return merged


DEFAULT_ADVERSARIAL_QA_CONFIG: dict[str, Any] = {
    "enabled": False,
    "contracts_file": ".agents/qa/regression_contracts.json",
    "strict_verify": True,
    "require_cold_context_subagent": True,
    "destroyer_model_tier": "flash",
    "gate_command": "",
    "max_critical": 0,
    "max_high": 0,
    "max_geom": 0,
    "max_exit_crash_new": 0,
    "max_frame_p95_ms": 12.0,
    "max_contracts_failed": 0,
    "require_soak_pass": True,
}


def resolve_blueprint_config(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge profile `blueprint` overrides cleanly onto DEFAULT_BLUEPRINT_CONFIG."""
    merged = copy.deepcopy(DEFAULT_BLUEPRINT_CONFIG)
    raw_bp = profile.get("blueprint") if isinstance(profile, dict) else None
    if not isinstance(raw_bp, dict):
        return merged
    for key, val in raw_bp.items():
        if val is not None:
            merged[key] = copy.deepcopy(val)
    return merged


def resolve_adversarial_qa_config(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge profile `adversarial_qa` overrides cleanly onto DEFAULT_ADVERSARIAL_QA_CONFIG."""
    merged = copy.deepcopy(DEFAULT_ADVERSARIAL_QA_CONFIG)
    raw_qa = profile.get("adversarial_qa") if isinstance(profile, dict) else None
    if not isinstance(raw_qa, dict):
        return merged
    for key, val in raw_qa.items():
        if val is not None:
            merged[key] = copy.deepcopy(val)
    return merged


DEFAULT_TOKEN_BUDGET_CONFIG: dict[str, Any] = {
    "enabled": True,
    "ratchet_enabled": False,
    "session_start_max_chars": 1200,
    "pre_invocation_max_chars": 1250,
    "pre_invocation_t0_max_chars": 0,
    "pre_invocation_repeat_max_chars": 300,
    "session_dedup_enabled": True,
    "max_closeout_pass_lines": 6,
    "doc_caps": {
        "AGENTS.md": 16000,
        ".agents/docs/HANDOFF.md": 1400,
        ".agents/docs/PLANS_HUB.md": 16000,
        ".agents/docs/COHERENCE_HUB.md": 4500,
        ".agents/plugins/dynamic-fractal-planner/rules/AGENTS.md": 12000,
        ".agents/plugins/dynamic-fractal-planner/skills/dynamic-planner/SKILL.md": 9500,
        ".agents/plugins/dynamic-fractal-planner/skills/sota-blueprint/SKILL.md": 9500,
    },
    "doc_baselines": {},
}


def resolve_partial_class_ratchet_config(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge `code_weight_limits.partial_class_ratchet` onto DEFAULT_PARTIAL_CLASS_RATCHET."""
    merged = copy.deepcopy(DEFAULT_PARTIAL_CLASS_RATCHET)
    cw = profile.get("code_weight_limits") if isinstance(profile, dict) else None
    raw_pcr = cw.get("partial_class_ratchet") if isinstance(cw, dict) else None
    if not isinstance(raw_pcr, dict):
        return merged
    for key, val in raw_pcr.items():
        if val is None:
            continue
        if key == "baseline" and isinstance(val, dict):
            merged["baseline"] = copy.deepcopy(val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def resolve_file_budget_config(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge `file_budget_limits` onto DEFAULT_FILE_BUDGET_LIMITS without mutating input."""
    merged = copy.deepcopy(DEFAULT_FILE_BUDGET_LIMITS)
    raw_fb = profile.get("file_budget_limits") if isinstance(profile, dict) else None
    if not isinstance(raw_fb, dict):
        return merged
    for key, val in raw_fb.items():
        if val is not None:
            merged[key] = copy.deepcopy(val)
    return merged


def resolve_token_budget_config(profile: dict[str, Any] | None = None) -> dict[str, Any]:
    """Merge profile `token_budget` overrides cleanly onto DEFAULT_TOKEN_BUDGET_CONFIG."""
    merged = copy.deepcopy(DEFAULT_TOKEN_BUDGET_CONFIG)
    raw_tb = profile.get("token_budget") if isinstance(profile, dict) else None
    if not isinstance(raw_tb, dict):
        return merged
    for key, val in raw_tb.items():
        if val is None:
            continue
        if key in ("doc_caps", "doc_baselines") and isinstance(val, dict):
            sub = copy.deepcopy(merged.get(key) or {})
            for sk, sv in val.items():
                if sv is not None:
                    sub[str(sk)] = int(sv)
            merged[key] = sub
        else:
            merged[key] = copy.deepcopy(val)
    return merged

MigratorFn = Callable[[dict[str, Any]], dict[str, Any]]


def parse_semver(raw: Any) -> tuple[int, int, int]:
    """Parse a semantic version string like '2.9.0' or 'v2.9.0-r1' into (major, minor, patch)."""
    text = str(raw or "").strip().lstrip("vV")
    if not text:
        return (0, 0, 0)
    core = text.split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    nums: list[int] = []
    for part in parts[:3]:
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def compare_semver(a: Any, b: Any) -> int:
    """Compare two semver strings: return -1 if a < b, 0 if equal, 1 if a > b."""
    pa, pb = parse_semver(a), parse_semver(b)
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def migrate_v1_to_v2(data: dict[str, Any]) -> dict[str, Any]:
    """Losslessly migrate a v1 profile (missing or schema_version=1) to schema v2."""
    out = copy.deepcopy(data)
    out["schema_version"] = 2

    if "build_rules" not in out or out.get("build_rules") is None:
        rules: list[dict[str, Any]] = []
        verify_cmd = str(out.get("verify_command") or "").strip()
        verify_non_code = str(out.get("verify_non_code_command") or "").strip()
        build_exts = [str(e) for e in (out.get("build_extensions") or []) if str(e).strip()]

        if verify_cmd:
            rule: dict[str, Any] = {
                "label": "verify_command",
                "command": verify_cmd,
                "run_on_force": True,
            }
            if build_exts:
                rule["trigger_extensions"] = build_exts
            rules.append(rule)

        if verify_non_code and verify_non_code != verify_cmd:
            rules.append({
                "label": "verify_non_code_command",
                "command": verify_non_code,
                "run_on_force": False,
                "run_without_build": True,
            })

        out["build_rules"] = rules

    raw_mf = out.get("memory_feedback")
    mf = copy.deepcopy(raw_mf) if isinstance(raw_mf, dict) else {}
    mf.setdefault("enabled", True)
    mf.setdefault("min_code_files", 2)
    if not isinstance(mf.get("docs"), list) or not mf.get("docs"):
        mf["docs"] = list(DEFAULT_MEMORY_DOCS)
    out["memory_feedback"] = mf

    return out


def migrate_v2_to_v3(data: dict[str, Any]) -> dict[str, Any]:
    """Losslessly migrate a v2 profile to schema v3."""
    out = copy.deepcopy(data)
    out["schema_version"] = 3

    mode = str(out.get("planner_mode") or "").strip().lower()
    if mode not in ("lean", "strict", "auto"):
        out["planner_mode"] = "lean"
    else:
        out["planner_mode"] = mode

    raw_rb = out.get("read_budget")
    rb = copy.deepcopy(raw_rb) if isinstance(raw_rb, dict) else {}
    rb.setdefault("max_full_read_lines", DEFAULT_READ_BUDGET["max_full_read_lines"])
    rb.setdefault("max_slice_lines", DEFAULT_READ_BUDGET["max_slice_lines"])
    out["read_budget"] = rb

    raw_sg = out.get("secret_guard")
    sg = copy.deepcopy(raw_sg) if isinstance(raw_sg, dict) else {}
    sg.setdefault("enabled", DEFAULT_SECRET_GUARD["enabled"])
    out["secret_guard"] = sg

    raw_br = out.get("blast_radius")
    br = copy.deepcopy(raw_br) if isinstance(raw_br, dict) else {}
    br.setdefault("simple_tier_max_files", DEFAULT_BLAST_RADIUS["simple_tier_max_files"])
    out["blast_radius"] = br

    return out


def migrate_v3_to_v4(data: dict[str, Any]) -> dict[str, Any]:
    """Losslessly migrate a v3 profile to schema v4 (universal code/memory bloat limits)."""
    out = copy.deepcopy(data)
    out["schema_version"] = 4

    raw_cw = out.get("code_weight_limits")
    cw = copy.deepcopy(raw_cw) if isinstance(raw_cw, dict) else {}
    cw.setdefault("enabled", DEFAULT_CODE_WEIGHT_LIMITS["enabled"])
    cw.setdefault("warn_lines", DEFAULT_CODE_WEIGHT_LIMITS["warn_lines"])
    cw.setdefault("warn_lines_all", DEFAULT_CODE_WEIGHT_LIMITS["warn_lines_all"])
    out["code_weight_limits"] = cw

    raw_mw = out.get("memory_weight_limits")
    mw = copy.deepcopy(raw_mw) if isinstance(raw_mw, dict) else {}
    mw.setdefault("project_history_max_lines", DEFAULT_MEMORY_WEIGHT_LIMITS["project_history_max_lines"])
    mw.setdefault("project_history_max_kb", DEFAULT_MEMORY_WEIGHT_LIMITS["project_history_max_kb"])
    mw.setdefault("external_sync_max_kb", DEFAULT_MEMORY_WEIGHT_LIMITS["external_sync_max_kb"])
    out["memory_weight_limits"] = mw

    return out


def migrate_v4_to_v5(data: dict[str, Any]) -> dict[str, Any]:
    """Losslessly migrate a v4 profile to schema v5 (delegation, partial ratchet & file budget preserved)."""
    out = copy.deepcopy(data)
    out["schema_version"] = 5
    out["delegation"] = resolve_delegation_config(out)
    if isinstance(out.get("code_weight_limits"), dict) and isinstance(out["code_weight_limits"].get("partial_class_ratchet"), dict):
        out["code_weight_limits"]["partial_class_ratchet"] = resolve_partial_class_ratchet_config(out)
    if isinstance(out.get("file_budget_limits"), dict):
        out["file_budget_limits"] = copy.deepcopy(out["file_budget_limits"])
    return out


MIGRATORS: dict[int, MigratorFn] = {
    1: migrate_v1_to_v2,
    2: migrate_v2_to_v3,
    3: migrate_v3_to_v4,
    4: migrate_v4_to_v5,
}


def migrate_profile(
    data: dict[str, Any],
    migrators: dict[int, MigratorFn] | None = None,
    target_version: int | None = None,
) -> tuple[dict[str, Any], int, list[str]]:
    """Deterministically apply chained migrations from the profile's schema_version.

    Returns `(migrated_data, resolved_schema_version, warnings)`.
    Never mutates `data` in place. Emits a non-fatal warning if the profile's
    `schema_version` exceeds `target_version` (`CURRENT_SCHEMA_VERSION`).
    """
    if not isinstance(data, dict):
        return {}, 1, ["Invalid planner_profile.json root (expected object); using defaults."]

    out = copy.deepcopy(data)
    warnings: list[str] = []
    active_migrators = MIGRATORS if migrators is None else migrators
    target = CURRENT_SCHEMA_VERSION if target_version is None else int(target_version)

    raw_ver = out.get("schema_version")
    if raw_ver is None:
        ver = 1
    elif isinstance(raw_ver, bool):
        warnings.append(f"Invalid boolean schema_version {raw_ver!r}; treating as v1.")
        ver = 1
    else:
        try:
            ver = int(raw_ver)
        except (TypeError, ValueError):
            warnings.append(f"Unparseable schema_version {raw_ver!r}; treating as v1.")
            ver = 1
        if ver < 1:
            warnings.append(f"Non-positive schema_version {ver}; treating as v1.")
            ver = 1

    if ver > target:
        warnings.append(
            f"Profile schema_version {ver} is newer than supported v{target}; "
            "keeping fields intact without downgrading."
        )
        return out, ver, warnings

    while ver < target:
        migrator = active_migrators.get(ver)
        if migrator is None:
            warnings.append(
                f"Missing schema migrator for v{ver} -> v{ver + 1}; stopping at v{ver}."
            )
            break
        out = migrator(out)
        ver += 1
        out["schema_version"] = ver

    return out, ver, warnings
