#!/usr/bin/env python3
"""Capability Activation & Adoption Ratchet Governor (DFP v2.28.2, stdlib-only)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
_PLUGIN_ROOT = _SCRIPTS_DIR.parent
_HOOKS_DIR = _PLUGIN_ROOT / "hooks"

for _extra_dir in (_SCRIPTS_DIR, _HOOKS_DIR):
    if str(_extra_dir) not in sys.path:
        sys.path.insert(0, str(_extra_dir))

VALID_TRIGGER_KINDS = (
    "state_hook",
    "pre_tool_guard",
    "verify_check",
    "cli_gate",
    "post_tool_hook",
)
FORBIDDEN_TRIGGER_KINDS = ("", "prose_only", "keyword_only")
EXEMPT_SUBAGENT_TYPES = frozenset({"research", "browser", "image-generator"})
NON_IMPL_MARKERS = (
    "destroyer",
    "red-team",
    "red team",
    "cold-context",
    "qa gate",
    "meta-auditor",
    "read-only",
)
_OUTCOME_KEYS = ("eligible", "used", "redirected", "bypassed")


def _plugin_dir_for(repo: Path) -> Path:
    """Resolve the active DFP plugin root directory for `repo`."""
    if (repo / "plugin.json").is_file():
        return repo
    emb = repo / ".agents" / "plugins" / "dynamic-fractal-planner"
    return emb if (emb / "plugin.json").is_file() else _PLUGIN_ROOT


def _read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object from disk, returning an empty dict on error."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_raw_capabilities(repo: Path) -> Any:
    """Return raw `capabilities` section from `scripts/domains.json`."""
    pdir = _plugin_dir_for(repo)
    dom = _read_json(pdir / "scripts" / "domains.json")
    return dom.get("capabilities")


def load_capability_registry(repo: Path) -> dict[str, dict[str, Any]]:
    """Load registered capability contracts from `scripts/domains.json["capabilities"]`."""
    raw = _read_raw_capabilities(repo)
    if not isinstance(raw, dict):
        return {}
    return {
        str(cid): spec
        for cid, spec in raw.items()
        if isinstance(spec, dict)
    }


def audit_capability_contracts(repo: Path) -> dict[str, Any]:
    """Validate structural activation contracts for all registered capabilities."""
    fails: list[str] = []
    warns: list[str] = []
    pdir = _plugin_dir_for(repo)
    raw = _read_raw_capabilities(repo)

    if not isinstance(raw, dict) or not raw:
        fails.append("CAPABILITY|Missing or empty `capabilities` registry in `scripts/domains.json`.")
        return {"ok": False, "count": 0, "fails": fails, "warns": warns}

    meta_governance = None
    for cid, spec in raw.items():
        if not isinstance(spec, dict):
            fails.append(f"CAPABILITY|{cid}: contract entry must be a JSON object.")
            continue

        trigger_kind = str(spec.get("trigger_kind") or "").strip()
        if trigger_kind in FORBIDDEN_TRIGGER_KINDS or trigger_kind not in VALID_TRIGGER_KINDS:
            fails.append(
                f"CAPABILITY|{cid}: invalid trigger_kind `{trigger_kind}` "
                "(must be state_hook|pre_tool_guard|verify_check|cli_gate|post_tool_hook)."
            )

        hook_rel = str(spec.get("activation_hook") or "").strip()
        if not hook_rel or Path(hook_rel).is_absolute() or not (pdir / hook_rel).is_file():
            fails.append(f"CAPABILITY|{cid}: missing activation_hook `{hook_rel}` under plugin root.")

        legacy_guard = str(spec.get("legacy_guard") or "").strip()
        if legacy_guard:
            if meta_governance is None:
                import meta_governance as _mg

                meta_governance = _mg
            if legacy_guard not in meta_governance.GUARD_RULE_TIERS:
                fails.append(
                    f"CAPABILITY|{cid}: legacy_guard `{legacy_guard}` "
                    "not found in meta_governance.GUARD_RULE_TIERS."
                )

        telemetry_event = str(spec.get("telemetry_event") or "").strip()
        if not telemetry_event:
            fails.append(f"CAPABILITY|{cid}: missing `telemetry_event` field.")

    return {
        "ok": len(fails) == 0,
        "count": len(raw),
        "fails": fails,
        "warns": warns,
    }


def _parse_bp_meta(text: str) -> dict[str, str]:
    """Extract lowercase key-value pairs from the `BP_META|` line in a blueprint."""
    for raw_ln in text.splitlines():
        s = raw_ln.strip()
        if s.startswith("BP_META|"):
            kv: dict[str, str] = {}
            for tok in s.split("|")[1:]:
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    kv[k.strip().lower()] = v.strip()
            return kv
    return {}


def detect_active_wave_blueprint(
    repo: Path,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Detect an ACTIVE blueprint with >=2 pending SLICE_DAG waves requiring workflow orchestration."""
    import schema_migrations
    import wave_scheduler

    bp_cfg = schema_migrations.resolve_blueprint_config(profile)
    raw_dir = str(bp_cfg.get("dir") or ".agents/docs/blueprints")
    bp_dir = Path(raw_dir) if Path(raw_dir).is_absolute() else (repo / raw_dir)
    if not bp_dir.is_dir():
        return None

    for bp_file in sorted(bp_dir.glob("BP_*.md")):
        text = bp_file.read_text(encoding="utf-8", errors="ignore")
        meta = _parse_bp_meta(text)
        if not meta or meta.get("status", "").strip().upper() != "ACTIVE":
            continue

        bp_id = meta.get("id") or bp_file.stem
        h1_wave = meta.get("h1_wave", "").strip()
        completed_raw = meta.get("completed_waves", "")
        completed_upper = {x.strip().upper() for x in completed_raw.split(",") if x.strip()}
        completed_exact = {x.strip() for x in completed_raw.split(",") if x.strip()}
        if h1_wave and h1_wave.upper() in completed_upper:
            continue

        parsed = wave_scheduler.parse_blueprint_waves(bp_file)
        dag_records = parsed.get("dag_records") or []
        if len(dag_records) < 2:
            continue

        bp_id = str(parsed.get("bp_id") or bp_id)
        cp = wave_scheduler.load_checkpoint(repo, bp_id)
        cp_done = {
            str(k)
            for k, v in (cp.get("waves") or {}).items()
            if isinstance(v, dict) and v.get("status") == "done"
        }
        done_set = cp_done | completed_exact

        pending = [
            w
            for w in (parsed.get("waves") or [])
            if not w.get("is_done")
            and w.get("id") not in done_set
            and str(w.get("id") or "").upper() not in completed_upper
        ]
        if len(pending) >= 2:
            try:
                bp_rel = bp_file.relative_to(repo).as_posix()
            except ValueError:
                bp_rel = str(bp_file)
            emit_cmd = (
                "python3 -B .agents/plugins/dynamic-fractal-planner/scripts/plan_tool.py "
                f"wave schedule {bp_rel} --mode parallel --emit-workflow /tmp/wave_{bp_id.lower()[:20]}.py"
            )
            return {
                "bp_id": bp_id,
                "bp_rel": bp_rel,
                "pending_slices": [w["id"] for w in pending],
                "count": len(pending),
                "emit_cmd": emit_cmd,
            }
    return None


def format_wave_orch_cue(bp_info: dict[str, Any] | None, *, explicit_mode: bool = False) -> str:
    """Format the PreInvocation `[WAVE_ORCH|MAX_PAR]` cue from active BP state or explicit mode."""
    if bp_info:
        return (
            f"[WAVE_ORCH|MAX_PAR] Active BP `{bp_info['bp_id']}` ({bp_info['count']} slices) "
            f"-> `{bp_info['emit_cmd']}` && `run_workflow` (DAG-parallel, 1-verify-owner)."
        )
    if explicit_mode:
        return (
            "[WAVE_ORCH|MAX_PAR] Run `plan_tool.py wave {schedule|fanout|stage1-3}` "
            "-> flat 1-slice cubicles (`flash_lite`/`flash`, `[LEASE:]`, DAG-parallel, 1-verify-owner, O(1) root ctx)."
        )
    return ""


def _subagent_text(args: dict[str, Any]) -> str:
    """Combine subagent role and prompt fields in lowercase for marker inspection."""
    if not isinstance(args, dict):
        return ""
    role = args.get("Role") or args.get("role") or ""
    prompt = args.get("Prompt") or args.get("prompt") or ""
    return f"{role} {prompt}".lower()


def has_manual_slice_optout(args: dict[str, Any]) -> bool:
    """Return True when the subagent invocation explicitly declares `[MANUAL_SLICE]`."""
    return "[manual_slice]" in _subagent_text(args)


def is_impl_subagent_call(args: dict[str, Any], cfg: dict[str, Any] | None = None) -> bool:
    """Return True if an `invoke_subagent` call looks like an implementation worker."""
    if not isinstance(args, dict) or has_manual_slice_optout(args):
        return False
    type_name = str(args.get("TypeName") or args.get("typeName") or "").strip().lower()
    extra_exempt = {str(x).strip().lower() for x in ((cfg or {}).get("exempt_subagent_types") or [])}
    if type_name in EXEMPT_SUBAGENT_TYPES or type_name in extra_exempt:
        return False
    text = _subagent_text(args)
    if any(marker in text for marker in NON_IMPL_MARKERS):
        return False
    return True


def record_capability_adoption(cap_id: str, outcome: str, *, detail: str = "") -> None:
    """Emit a capability `adoption_obs` telemetry event via `planner_state`."""
    try:
        import planner_state

        planner_state.record_telemetry(
            "adoption_obs",
            {"cap": cap_id, "outcome": outcome, "detail": detail[:80]},
        )
    except Exception:
        pass


def evaluate_manual_subagent_redirect(
    repo: Path,
    args: dict[str, Any],
    cfg: dict[str, Any],
    hook_state: dict[str, Any] | None,
    *,
    profile: dict[str, Any] | None = None,
) -> tuple[str, str] | None:
    """Decide whether to deny a manual impl subagent in favor of `run_workflow` wave execution."""
    wo = (cfg.get("wave_orchestration") or {}) if isinstance(cfg, dict) else {}
    if not wo.get("enforce_workflow_over_manual", True):
        return None
    hs = hook_state if isinstance(hook_state, dict) else {}
    if int(hs.get("workflows_run") or 0) > 0:
        return None
    bp_info = detect_active_wave_blueprint(repo, profile=profile)
    if not bp_info:
        return None
    if has_manual_slice_optout(args):
        record_capability_adoption("wave_workflow", "bypassed", detail=bp_info["bp_id"])
        return None
    if not is_impl_subagent_call(args, cfg):
        return None

    limit = max(1, int(wo.get("manual_subagent_limit_with_active_bp", 1)))
    used_or_attempted = max(
        int(hs.get("manual_impl_subagents") or 0),
        int(hs.get("manual_impl_subagent_attempts") or 0),
    )
    if used_or_attempted >= limit:
        record_capability_adoption("wave_workflow", "redirected", detail=bp_info["bp_id"])
        msg = (
            f"DENY|use_wave_workflow: Active BP `{bp_info['bp_id']}` has "
            f"{bp_info['count']} pending SLICE_DAG slices -> run `{bp_info['emit_cmd']}` "
            "&& `run_workflow` (or `[MANUAL_SLICE]`)."
        )
        return (msg, "DENY:use_wave_workflow")
    return None


def summarize_capability_adoption(metrics_path: Path, repo: Path) -> dict[str, Any]:
    """Summarize `.metrics.jsonl` `adoption_obs` counts and identify underused capabilities."""
    reg = load_capability_registry(repo)
    counts: dict[str, dict[str, int]] = {
        cid: {k: 0 for k in _OUTCOME_KEYS}
        for cid in reg
    }

    if metrics_path.is_file():
        for line in metrics_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if not isinstance(entry, dict) or entry.get("ev") != "adoption_obs":
                continue
            cap = str(entry.get("cap") or "")
            outcome = str(entry.get("outcome") or "")
            if cap in counts and outcome in counts[cap]:
                counts[cap][outcome] += 1

    caps_summary: dict[str, dict[str, Any]] = {}
    underused: list[dict[str, Any]] = []
    for cid, spec in reg.items():
        c = counts[cid]
        eligible = c["eligible"]
        used = c["used"]
        redirected = c["redirected"]
        bypassed = c["bypassed"]
        denom = max(1, used + bypassed) if (used + bypassed) > 0 else eligible
        rate = round(used / denom, 4) if (used + bypassed + eligible) > 0 else 1.0
        min_rate = float(spec.get("min_adoption_rate", 0.5))

        summary = {
            "cap": cid,
            "eligible": eligible,
            "used": used,
            "redirected": redirected,
            "bypassed": bypassed,
            "rate": rate,
            "min_adoption_rate": min_rate,
        }
        caps_summary[cid] = summary
        if (eligible >= 3 and used == 0) or ((used + bypassed) >= 3 and rate < min_rate):
            underused.append(summary)

    return {
        "registered": len(reg),
        "caps": caps_summary,
        "underused": underused,
    }
