#!/usr/bin/env python3
"""Universal Adversarial QA Gate, Frozen Regression Contracts & Cold-Context Destroyer Prompt Engine.

Part of `dynamic-fractal-planner` (`v2.20.0+`). Pure Python stdlib (zero external deps).
Provides:
1. Frozen "1 bug = 1 permanent automated test first" regression contract schema & offline verifier.
2. Blocking QA Gate verdict evaluator (`CRITICAL=0, HIGH=0, GEOM=0, EXIT_CRASH_NEW=0, P95<=12ms, CONTRACTS=0`).
3. Isolated Cold-Context Adversarial QA subagent prompt builder + converging Fixer loop (zero builder rationale / chat leakage).
4. CLI (`plan_tool.py qa {status|verify-contracts|gate|shards|prompt|fix-prompt|emit-loop|add-contract}`).
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
HOOKS_DIR = SCRIPTS_DIR.parent / "hooks"
for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from planner_state import load_project_profile  # noqa: E402
from schema_migrations import DEFAULT_ADVERSARIAL_QA_CONFIG, resolve_adversarial_qa_config  # noqa: E402

GEOM_DEFECT_CATEGORIES = frozenset({
    "ui_screen_overflow",
    "ui_parent_horizontal_clip",
    "ui_sibling_overlap",
    "ui_zero_size_visible",
    "ui_zero_size_button",
    "ui_zero_size_interactive",
    "ui_button_text_ellipsized",
    "ui_text_hard_clipped",
    "ui_crushed_touch_target",
    "ui_wcag_contrast_fail",
    "ui_visual_regression_ssim",
    "reflow_layout_defect",
})

EXIT_CRASH_CATEGORIES = frozenset({
    "exit_info_crash",
    "exit_info_anr",
    "exit_info_lmkd_fg",
    "external_watchdog_anr",
    "external_watchdog_pid_restart",
    "external_watchdog_crash",
    "soak_fatal_crash",
})

VALID_CONTRACT_SEVERITIES = frozenset({"CRITICAL", "HIGH", "MEDIUM"})
VALID_CONTRACT_MODES = frozenset({"offline", "live", "hybrid"})
VALID_CONTRACT_STATUSES = frozenset({"frozen", "waived"})
VALID_OFFLINE_CHECK_KINDS = frozenset({
    "file_exists",
    "file_contains_regex",
    "file_forbids_regex",
    "json_key_equals",
})
CONTRACT_ID_RE = re.compile(r"^REG-[A-Z0-9][A-Z0-9_-]{2,64}$")


def resolve_contracts_path(repo: Path, profile: dict[str, Any] | None = None, explicit: str = "") -> Path:
    if explicit:
        p = Path(explicit)
        return p if p.is_absolute() else (repo / p)
    cfg = resolve_adversarial_qa_config(profile)
    rel = str(cfg.get("contracts_file") or DEFAULT_ADVERSARIAL_QA_CONFIG["contracts_file"])
    p = Path(rel)
    return p if p.is_absolute() else (repo / p)


def load_contracts_registry(path: Path) -> tuple[dict[str, Any] | None, list[str]]:
    """Load and parse a frozen regression contracts JSON registry."""
    if not path.is_file():
        return None, [f"Contracts registry not found: {path}"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return None, [f"Invalid JSON in contracts registry `{path}`: {exc}"]
    if not isinstance(data, dict):
        return None, [f"Contracts registry `{path}` root must be a JSON object"]
    return data, []


def validate_contracts_registry(data: dict[str, Any]) -> list[str]:
    """Validate schema, immutability, anti-tampering, and 1-bug=1-test invariants."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["Registry root must be an object"]
    ver = data.get("version")
    if ver != 1:
        errors.append(f"Unsupported contracts schema version: {ver!r} (expected 1)")
    contracts = data.get("contracts")
    if not isinstance(contracts, list):
        errors.append("`contracts` must be a list")
        return errors

    seen_ids: set[str] = set()
    for idx, item in enumerate(contracts):
        prefix = f"contracts[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: entry must be a JSON object")
            continue
        cid = str(item.get("id") or "").strip()
        if not cid or not CONTRACT_ID_RE.match(cid):
            errors.append(f"{prefix}: invalid or missing `id` ({cid!r}); must match REG-[A-Z0-9_-]+")
        elif cid in seen_ids:
            errors.append(f"{prefix}: duplicate contract id `{cid}`")
        else:
            seen_ids.add(cid)

        for req_k in ("bug_ref", "title", "domain", "test_ref"):
            if not str(item.get(req_k) or "").strip():
                errors.append(f"{cid or prefix}: missing required non-empty `{req_k}` (1-bug=1-test rule)")

        sev = str(item.get("severity") or "").upper()
        if sev not in VALID_CONTRACT_SEVERITIES:
            errors.append(f"{cid or prefix}: invalid severity `{sev}`")

        mode = str(item.get("mode") or "").lower()
        if mode not in VALID_CONTRACT_MODES:
            errors.append(f"{cid or prefix}: invalid mode `{mode}` (expected offline|live|hybrid)")

        status = str(item.get("status") or "").lower()
        if status not in VALID_CONTRACT_STATUSES:
            errors.append(
                f"{cid or prefix}: invalid status `{status}` (silently disabling frozen contracts is forbidden; use `frozen` or documented `waived`)"
            )
        elif status == "waived" and len(str(item.get("waiver_reason") or "").strip()) < 10:
            errors.append(f"{cid or prefix}: `status=waived` requires a substantive `waiver_reason` (>=10 chars)")

        if item.get("immutable") is False and status != "waived":
            errors.append(f"{cid or prefix}: frozen contracts must keep `immutable: true`")

        offline_checks = item.get("offline_checks")
        live_check = item.get("live_check")
        has_off = isinstance(offline_checks, list) and len(offline_checks) > 0
        has_live = isinstance(live_check, dict) and bool(live_check.get("kind"))

        if mode == "offline" and not has_off:
            errors.append(f"{cid or prefix}: mode=offline requires >=1 `offline_checks`")
        if mode == "live" and not has_live:
            errors.append(f"{cid or prefix}: mode=live requires `live_check` descriptor")
        if mode == "hybrid" and not (has_off and has_live):
            errors.append(f"{cid or prefix}: mode=hybrid requires both `offline_checks` and `live_check`")

        if isinstance(offline_checks, list):
            for c_idx, chk in enumerate(offline_checks):
                if not isinstance(chk, dict):
                    errors.append(f"{cid or prefix}.offline_checks[{c_idx}]: must be an object")
                    continue
                kind = str(chk.get("kind") or "")
                if kind not in VALID_OFFLINE_CHECK_KINDS:
                    errors.append(f"{cid or prefix}.offline_checks[{c_idx}]: unknown kind `{kind}`")
                    continue
                if not str(chk.get("path") or "").strip():
                    errors.append(f"{cid or prefix}.offline_checks[{c_idx}]: missing `path`")
                if kind in ("file_contains_regex", "file_forbids_regex"):
                    pat = chk.get("pattern")
                    if not isinstance(pat, str) or not pat:
                        errors.append(f"{cid or prefix}.offline_checks[{c_idx}]: missing regex `pattern`")
                    else:
                        try:
                            re.compile(pat, re.MULTILINE)
                        except re.error as exc:
                            errors.append(f"{cid or prefix}.offline_checks[{c_idx}]: invalid regex: {exc}")
                elif kind == "json_key_equals":
                    if not str(chk.get("key") or "").strip():
                        errors.append(f"{cid or prefix}.offline_checks[{c_idx}]: missing `key`")
                    if "expected" not in chk:
                        errors.append(f"{cid or prefix}.offline_checks[{c_idx}]: missing `expected`")
    return errors


def _lookup_dotted_json_key(obj: Any, dotted_key: str) -> tuple[bool, Any]:
    cur = obj
    for part in dotted_key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def evaluate_offline_contracts(repo: Path, data: dict[str, Any]) -> dict[str, Any]:
    """Deterministically execute all offline frozen regression contracts against `repo`."""
    schema_errors = validate_contracts_registry(data)
    contracts = data.get("contracts") if isinstance(data, dict) else []
    if not isinstance(contracts, list):
        contracts = []

    results: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    passed_count = 0
    failed_count = 0
    waived_count = 0
    live_only_count = 0

    for item in contracts:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "REG-UNKNOWN")
        status = str(item.get("status") or "frozen").lower()
        sev = str(item.get("severity") or "HIGH").upper()
        title = str(item.get("title") or cid)
        mode = str(item.get("mode") or "offline").lower()
        if status == "waived":
            waived_count += 1
            results.append({"id": cid, "status": "waived", "mode": mode, "severity": sev, "detail": item.get("waiver_reason", "")})
            continue

        checks = item.get("offline_checks") or []
        if not checks:
            live_only_count += 1
            results.append({"id": cid, "status": "live_only", "mode": mode, "severity": sev, "detail": "evaluated on live target"})
            continue

        check_errors: list[str] = []
        for chk in checks:
            if not isinstance(chk, dict):
                continue
            kind = str(chk.get("kind") or "")
            rel = str(chk.get("path") or "").replace("\\", "/")
            full = repo / rel
            if kind == "file_exists":
                if not full.is_file():
                    check_errors.append(f"file missing: `{rel}`")
                continue
            if not full.is_file():
                check_errors.append(f"file missing for `{kind}`: `{rel}`")
                continue
            raw_text = full.read_text(encoding="utf-8", errors="ignore")
            if kind == "file_contains_regex":
                pat = str(chk.get("pattern") or "")
                flags = re.MULTILINE | (re.DOTALL if chk.get("dotall") else 0)
                if not re.search(pat, raw_text, flags):
                    msg = str(chk.get("message") or f"`{rel}` missing required pattern `{pat}`")
                    check_errors.append(msg)
            elif kind == "file_forbids_regex":
                pat = str(chk.get("pattern") or "")
                flags = re.MULTILINE | (re.DOTALL if chk.get("dotall") else 0)
                if re.search(pat, raw_text, flags):
                    msg = str(chk.get("message") or f"`{rel}` matched forbidden pattern `{pat}`")
                    check_errors.append(msg)
            elif kind == "json_key_equals":
                try:
                    parsed = json.loads(raw_text)
                except Exception as exc:
                    check_errors.append(f"`{rel}` invalid JSON: {exc}")
                    continue
                found, actual = _lookup_dotted_json_key(parsed, str(chk.get("key") or ""))
                expected = chk.get("expected")
                if not found or actual != expected:
                    check_errors.append(
                        f"`{rel}` key `{chk.get('key')}` expected {expected!r}, got {actual!r}"
                    )

        if check_errors:
            failed_count += 1
            entry = {
                "id": cid,
                "status": "FAIL",
                "mode": mode,
                "severity": sev,
                "title": title,
                "bug_ref": str(item.get("bug_ref") or ""),
                "test_ref": str(item.get("test_ref") or ""),
                "errors": check_errors,
            }
            results.append(entry)
            failures.append(entry)
        else:
            passed_count += 1
            results.append({"id": cid, "status": "PASS", "mode": mode, "severity": sev, "title": title})

    ok = (len(schema_errors) == 0) and (failed_count == 0)
    return {
        "ok": ok,
        "schemaErrors": schema_errors,
        "total": len(contracts),
        "offlineChecked": passed_count + failed_count,
        "passed": passed_count,
        "failed": failed_count,
        "waived": waived_count,
        "liveOnly": live_only_count,
        "results": results,
        "failures": failures,
    }


def evaluate_qa_gate(
    report: dict[str, Any] | None = None,
    contracts_eval: dict[str, Any] | None = None,
    thresholds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate a QA run report + contracts result against blocking Adversarial QA Gate thresholds.

    Default blocking policy:
      CRITICAL == 0, HIGH == 0, GEOM == 0, EXIT_CRASH_NEW == 0, P95 <= 12.0 ms, CONTRACTS_FAIL == 0.
    Historical archive findings (`origin == 'historical_archive'`) are strictly non-blocking.
    """
    cfg = copy.deepcopy(DEFAULT_ADVERSARIAL_QA_CONFIG)
    if isinstance(thresholds, dict):
        for k, v in thresholds.items():
            if v is not None:
                cfg[k] = v

    rep = report if isinstance(report, dict) else {}
    findings = rep.get("findings") if isinstance(rep.get("findings"), list) else []
    active = [f for f in findings if isinstance(f, dict) and str(f.get("origin") or "live_triggered") != "historical_archive"]

    crit_count = sum(1 for f in active if str(f.get("severity") or "").upper() == "CRITICAL")
    high_count = sum(1 for f in active if str(f.get("severity") or "").upper() == "HIGH")
    geom_count = sum(
        1 for f in active
        if str(f.get("category") or "") in GEOM_DEFECT_CATEGORIES
        and str(f.get("severity") or "").upper() in ("CRITICAL", "HIGH")
    )
    exit_crash_from_findings = sum(1 for f in active if str(f.get("category") or "") in EXIT_CRASH_CATEGORIES)

    q2 = rep.get("q2GateSummary") if isinstance(rep.get("q2GateSummary"), dict) else {}
    exit_crash_from_q2 = int(q2.get("exitInfoNewFatal") or 0)
    exit_crash_new = max(exit_crash_from_findings, exit_crash_from_q2)

    p95_val = 0.0
    cpu_p95 = q2.get("frameCpuP95Ms")
    raw_p95 = q2.get("frameP95Ms")
    total_frames = int(q2.get("totalFrames") or 0)
    if isinstance(cpu_p95, (int, float)) and float(cpu_p95) > 0:
        p95_val = float(cpu_p95)
    elif isinstance(raw_p95, (int, float)) and float(raw_p95) > 0:
        p95_val = float(raw_p95)
    frame_sample_valid = (total_frames >= 10) or (p95_val > 0 and "totalFrames" not in q2)

    q3 = rep.get("q3SoakSummary") if isinstance(rep.get("q3SoakSummary"), dict) else {}
    soak_ran = int(q3.get("cycles") or 0) > 0
    soak_failed = bool(soak_ran and (q3.get("passed") is False))

    q4 = rep.get("q4GateSummary") if isinstance(rep.get("q4GateSummary"), dict) else {}
    contracts_failed = int(q4.get("failed") or 0)
    contracts_passed = int(q4.get("passed") or 0)
    contracts_total = int(q4.get("total") or 0)
    schema_errors: list[str] = list(q4.get("schemaErrors") or [])

    if isinstance(contracts_eval, dict):
        contracts_failed = max(contracts_failed, int(contracts_eval.get("failed") or 0))
        if contracts_total == 0:
            contracts_passed = int(contracts_eval.get("passed") or 0)
            contracts_total = int(contracts_eval.get("offlineChecked") or contracts_eval.get("total") or 0)
        for err in contracts_eval.get("schemaErrors") or []:
            if err not in schema_errors:
                schema_errors.append(str(err))

    # Also count live regression_contract_failed findings if not already reflected
    reg_findings = sum(1 for f in active if str(f.get("category") or "") == "regression_contract_failed")
    contracts_failed = max(contracts_failed, reg_findings)

    max_crit = int(cfg.get("max_critical", 0))
    max_high = int(cfg.get("max_high", 0))
    max_geom = int(cfg.get("max_geom", 0))
    max_exit = int(cfg.get("max_exit_crash_new", 0))
    max_p95 = float(cfg.get("max_frame_p95_ms", 12.0))
    max_c_fail = int(cfg.get("max_contracts_failed", 0))

    reasons: list[str] = []
    if rep and rep.get("ok") is False:
        reasons.append(f"runner_failed:{rep.get('error', 'unknown')}")
    if crit_count > max_crit:
        reasons.append(f"CRITICAL={crit_count}>{max_crit}")
    if high_count > max_high:
        reasons.append(f"HIGH={high_count}>{max_high}")
    if geom_count > max_geom:
        reasons.append(f"GEOM={geom_count}>{max_geom}")
    if exit_crash_new > max_exit:
        reasons.append(f"EXIT_CRASH_NEW={exit_crash_new}>{max_exit}")
    if frame_sample_valid and p95_val > max_p95:
        reasons.append(f"P95={p95_val:.2f}ms>{max_p95:.1f}ms")
    if soak_failed and bool(cfg.get("require_soak_pass", True)):
        reasons.append("SOAK_V11=FAIL")
    if schema_errors:
        reasons.append(f"CONTRACT_SCHEMA_ERRORS={len(schema_errors)}")
    if contracts_failed > max_c_fail:
        reasons.append(f"CONTRACTS_FAIL={contracts_failed}>{max_c_fail}")

    passed = len(reasons) == 0
    verdict = "PASS" if passed else "FAIL"
    summary_line = (
        f"QA_GATE|VERDICT={verdict}|CRIT={crit_count}|HIGH={high_count}|GEOM={geom_count}|"
        f"EXIT_CRASH_NEW={exit_crash_new}|P95={p95_val:.1f}ms|"
        f"CONTRACTS={contracts_passed}/{contracts_total}(fail={contracts_failed})"
        + (f"|REASONS={','.join(reasons)}" if reasons else "|REASONS=none")
    )
    return {
        "ok": passed,
        "verdict": verdict,
        "metrics": {
            "critical": crit_count,
            "high": high_count,
            "geom": geom_count,
            "exitCrashNew": exit_crash_new,
            "frameP95Ms": round(p95_val, 2),
            "soakFailed": soak_failed,
            "contractsPassed": contracts_passed,
            "contractsTotal": contracts_total,
            "contractsFailed": contracts_failed,
            "schemaErrorCount": len(schema_errors),
        },
        "thresholds": {
            "maxCritical": max_crit,
            "maxHigh": max_high,
            "maxGeom": max_geom,
            "maxExitCrashNew": max_exit,
            "maxFrameP95Ms": max_p95,
            "maxContractsFailed": max_c_fail,
        },
        "reasons": reasons,
        "summaryLine": summary_line,
    }


def _norm_qa_path(path_str: Any) -> str:
    return str(path_str or "").replace("\\", "/").strip().lstrip("./")


def infer_qa_domain(path_str: str) -> str:
    """Infer a deterministic domain/subsystem boundary label from a file path."""
    norm = _norm_qa_path(path_str)
    parts = [seg for seg in norm.split("/") if seg]
    if len(parts) <= 1:
        return "root"
    dirs = parts[:-1]
    if len(dirs) == 1:
        return dirs[0]
    if dirs[0] == ".agents" and len(dirs) >= 4 and dirs[1] == "plugins":
        return "/".join(dirs[:4])
    if dirs[0].lower() in {"cavernsamples", "src", "packages", "apps", "modules"} and len(dirs) >= 3:
        return "/".join(dirs[:3])
    return "/".join(dirs[:2])


def _load_callers_map(raw: Any, ws_root: Path | None = None) -> dict[str, list[str]]:
    """Parse callers_map from dict, inline JSON, @file path, or file path."""
    if not raw:
        return {}
    data: Any = raw
    if isinstance(raw, Path):
        if not raw.is_file():
            raise FileNotFoundError(f"callers_json file not found: {raw}")
        data = json.loads(raw.read_text(encoding="utf-8"))
    elif isinstance(raw, str):
        txt = raw.strip()
        if not txt:
            return {}
        if txt.startswith("@"):
            ref = txt[1:].strip()
            fp = Path(ref) if Path(ref).is_absolute() else ((ws_root or Path.cwd()) / ref)
            if not fp.is_file():
                raise FileNotFoundError(f"callers_json file not found: {fp}")
            data = json.loads(fp.read_text(encoding="utf-8"))
        elif txt.startswith("{"):
            data = json.loads(txt)
        else:
            fp = Path(txt) if Path(txt).is_absolute() else ((ws_root or Path.cwd()) / txt)
            if not fp.is_file():
                raise FileNotFoundError(f"callers_json file not found: {fp}")
            data = json.loads(fp.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("callers_map must be a JSON object mapping file -> list[caller].")
    out: dict[str, list[str]] = {}
    for k, v in data.items():
        nk = _norm_qa_path(k)
        if not nk:
            continue
        vals = [v] if isinstance(v, str) else list(v or [])
        seen: set[str] = set()
        cleaned: list[str] = []
        for item in vals:
            nc = _norm_qa_path(item)
            if nc and nc != nk and nc not in seen:
                seen.add(nc)
                cleaned.append(nc)
        if cleaned:
            out[nk] = cleaned
    return out


def _common_domain_parent(dom_a: str, dom_b: str) -> str:
    pa = [p for p in dom_a.split("/") if p]
    pb = [p for p in dom_b.split("/") if p]
    shared: list[str] = []
    for x, y in zip(pa, pb):
        if x != y:
            break
        shared.append(x)
    return "/".join(shared)


def select_qa_shards_for_round(
    shards: list[dict[str, Any]],
    delta_files: list[str] | tuple[str, ...] | None = None,
    callers_map: dict[str, list[str] | tuple[str, ...] | set[str]] | None = None,
    round_num: int = 1,
) -> list[dict[str, Any]]:
    """Return full shards on R1, or incremental delta + caller-impacted shards on R2+."""
    r_num = max(1, int(round_num))
    if r_num < 2 or not delta_files:
        return list(shards)
    norm_delta = [_norm_qa_path(f) for f in delta_files if _norm_qa_path(f)]
    if not norm_delta:
        return list(shards)
    impacted: set[str] = set(norm_delta)
    norm_callers: dict[str, list[str]] = {}
    for k, v in (callers_map or {}).items():
        nk = _norm_qa_path(k)
        if nk:
            norm_callers[nk] = [_norm_qa_path(c) for c in ([v] if isinstance(v, str) else list(v or [])) if _norm_qa_path(c)]
    for df in norm_delta:
        for caller in norm_callers.get(df, []):
            impacted.add(caller)
    selected = [copy.deepcopy(s) for s in shards if set(s.get("files") or []) & impacted]
    return selected


def build_qa_shards(
    changed_files: list[str] | tuple[str, ...] | None,
    callers_map: dict[str, list[str] | tuple[str, ...] | set[str]] | None = None,
    max_shards: int = 6,
    *,
    delta_files: list[str] | tuple[str, ...] | None = None,
    round_num: int = 1,
) -> list[dict[str, Any]]:
    """Group changed files + immediate callers by domain boundary into disjoint QA shards."""
    m_shards = max(1, int(max_shards))
    r_num = max(1, int(round_num))

    norm_changed: list[str] = []
    seen_changed: set[str] = set()
    for f in (changed_files or []):
        nf = _norm_qa_path(f)
        if nf and nf not in seen_changed:
            seen_changed.add(nf)
            norm_changed.append(nf)
    norm_delta: list[str] = []
    for f in (delta_files or []):
        nf = _norm_qa_path(f)
        if nf:
            norm_delta.append(nf)
            if r_num >= 2 and nf not in seen_changed:
                seen_changed.add(nf)
                norm_changed.append(nf)
    if not norm_changed:
        return []

    norm_callers: dict[str, list[str]] = {}
    for k, v in (callers_map or {}).items():
        nk = _norm_qa_path(k)
        if not nk:
            continue
        vals = [v] if isinstance(v, str) else list(v or [])
        c_list: list[str] = []
        c_seen: set[str] = set()
        for item in vals:
            nc = _norm_qa_path(item)
            if nc and nc != nk and nc not in c_seen:
                c_seen.add(nc)
                c_list.append(nc)
        if c_list:
            norm_callers[nk] = c_list

    buckets: dict[str, dict[str, Any]] = {}
    file_to_domain: dict[str, str] = {}
    for nf in norm_changed:
        dom = infer_qa_domain(nf)
        file_to_domain[nf] = dom
        if dom not in buckets:
            buckets[dom] = {"domain": dom, "domains": [dom], "changed_files": [], "caller_files": []}
        buckets[dom]["changed_files"].append(nf)

    # Assign each external immediate caller to at most one domain shard (most-referenced, then domain order).
    caller_votes: dict[str, dict[str, int]] = {}
    for nf in norm_changed:
        dom = file_to_domain[nf]
        for caller in norm_callers.get(nf, []):
            if caller in seen_changed:
                continue
            votes = caller_votes.setdefault(caller, {})
            votes[dom] = votes.get(dom, 0) + 1

    domain_order = {dom: idx for idx, dom in enumerate(buckets.keys())}
    for caller in sorted(caller_votes.keys()):
        votes = caller_votes[caller]
        winner = min(votes.keys(), key=lambda d: (-votes[d], domain_order.get(d, 0), d))
        buckets[winner]["caller_files"].append(caller)

    bucket_list = list(buckets.values())
    while len(bucket_list) > m_shards:
        best_pair: tuple[int, int, str] | None = None
        best_indices: tuple[int, int] = (0, 1)
        for i in range(len(bucket_list)):
            for j in range(i + 1, len(bucket_list)):
                ba, bb = bucket_list[i], bucket_list[j]
                parent = _common_domain_parent(ba["domain"], bb["domain"])
                parent_bonus = 0 if parent else 1
                size_a = len(ba["changed_files"]) + len(ba["caller_files"])
                size_b = len(bb["changed_files"]) + len(bb["caller_files"])
                score = (parent_bonus, size_a + size_b, f"{ba['domain']}|{bb['domain']}")
                if best_pair is None or score < best_pair:
                    best_pair = score
                    best_indices = (i, j)
        i, j = best_indices
        ba, bb = bucket_list[i], bucket_list[j]
        parent = _common_domain_parent(ba["domain"], bb["domain"])
        merged_dom = parent or ba["domain"]
        merged_domains = sorted(set(ba["domains"]) | set(bb["domains"]))
        merged_changed = list(dict.fromkeys(ba["changed_files"] + bb["changed_files"]))
        merged_callers = list(dict.fromkeys(ba["caller_files"] + bb["caller_files"]))
        bucket_list[i] = {
            "domain": merged_dom,
            "domains": merged_domains,
            "changed_files": merged_changed,
            "caller_files": merged_callers,
        }
        bucket_list.pop(j)

    shards: list[dict[str, Any]] = []
    for idx, b in enumerate(bucket_list, 1):
        changed_part = list(b["changed_files"])
        caller_part = [c for c in b["caller_files"] if c not in set(changed_part)]
        shards.append({
            "shard_id": f"QA_SHARD_{idx}",
            "domain": b["domain"],
            "domains": list(b["domains"]),
            "changed_files": changed_part,
            "caller_files": caller_part,
            "files": changed_part + caller_part,
        })

    if r_num >= 2 and norm_delta:
        return select_qa_shards_for_round(shards, delta_files=norm_delta, callers_map=norm_callers, round_num=r_num)
    return shards


def parse_verify_receipt(
    verify_receipt: str | Path | dict[str, Any] | None,
    ws_root: Path | None = None,
) -> dict[str, Any] | None:
    """Parse an offloaded verify receipt from dict, file path, @path, inline JSON, or raw string."""
    if verify_receipt is None:
        return None
    raw_obj: Any = verify_receipt
    source = "inline"
    if isinstance(verify_receipt, Path):
        if not verify_receipt.is_file():
            return None
        source = str(verify_receipt.name)
        text = verify_receipt.read_text(encoding="utf-8", errors="ignore").strip()
        if not text:
            return None
        raw_obj = json.loads(text) if text.lstrip().startswith("{") else text
    elif isinstance(verify_receipt, str):
        txt = verify_receipt.strip()
        if not txt:
            return None
        if txt.startswith("@"):
            ref = txt[1:].strip()
            fp = Path(ref) if Path(ref).is_absolute() else ((ws_root or Path.cwd()) / ref)
            if not fp.is_file():
                raise FileNotFoundError(f"verify receipt file not found: {fp}")
            source = fp.name
            text = fp.read_text(encoding="utf-8", errors="ignore").strip()
            raw_obj = json.loads(text) if text.lstrip().startswith("{") else text
        elif txt.lstrip().startswith("{"):
            source = "json"
            try:
                raw_obj = json.loads(txt)
            except json.JSONDecodeError:
                raw_obj = txt
        else:
            cand = Path(txt) if Path(txt).is_absolute() else ((ws_root or Path.cwd()) / txt)
            if "\n" not in txt and len(txt) <= 260 and cand.is_file():
                source = cand.name
                text = cand.read_text(encoding="utf-8", errors="ignore").strip()
                if not text:
                    return None
                if text.lstrip().startswith("{"):
                    try:
                        raw_obj = json.loads(text)
                    except json.JSONDecodeError:
                        raw_obj = text
                else:
                    raw_obj = text
            else:
                raw_obj = txt

    if isinstance(raw_obj, dict):
        cmds_raw = (
            raw_obj.get("cmds")
            or raw_obj.get("commands")
            or raw_obj.get("suites")
            or raw_obj.get("verified_cmds")
            or raw_obj.get("verify_cmds")
            or ([] if not raw_obj.get("cmd") else [raw_obj.get("cmd")])
        )
        cmds = [str(c).strip() for c in ([cmds_raw] if isinstance(cmds_raw, str) else list(cmds_raw or [])) if str(c).strip()]
        if "ok" in raw_obj:
            ok = bool(raw_obj.get("ok"))
        elif "passed" in raw_obj:
            ok = bool(raw_obj.get("passed"))
        else:
            ok = str(raw_obj.get("status") or "PASS").strip().upper() not in {"FAIL", "FAILED", "ERROR"}
        status = str(raw_obj.get("status") or ("PASS" if ok else "FAIL")).strip().upper()
        src = str(raw_obj.get("source") or source).strip() or "offloaded"
        summary = str(raw_obj.get("summary") or raw_obj.get("explicit_receipt") or raw_obj.get("detail") or "").strip()
        return {
            "present": True,
            "ok": ok,
            "status": status,
            "cmds": cmds,
            "summary": summary[:220],
            "source": src,
        }

    s_txt = " ".join(str(raw_obj).splitlines()).strip()
    if not s_txt:
        return None
    ok = "FAIL" not in s_txt.upper()
    return {
        "present": True,
        "ok": ok,
        "status": "PASS" if ok else "FAIL",
        "cmds": [],
        "summary": s_txt[:220],
        "source": source,
    }


def format_verify_receipt_lines(receipt: dict[str, Any] | None) -> list[str]:
    """Render concise VERIFY_RECEIPT| lines prohibiting redundant heavy suite re-runs."""
    if not receipt or not receipt.get("present"):
        return []
    cmds = [str(c).strip() for c in (receipt.get("cmds") or []) if str(c).strip()]
    summary = str(receipt.get("summary") or "").strip()
    cmds_desc = "; ".join(cmds[:6]) if cmds else (summary[:160] or "pre-verified_suite")
    head = f"VERIFY_RECEIPT|status={receipt.get('status', 'PASS')}|source={receipt.get('source', 'offloaded')}|cmds={cmds_desc}"
    if cmds and summary:
        head += f"|summary={summary[:100]}"
    return [
        head,
        f"FORBIDDEN: Destroyer `inherit` [L3] cubicles (Planning turn `gemini-4-neon-high`) MUST NOT re-run heavy test/build suites already verified in VERIFY_RECEIPT ({cmds_desc}). "
        "Focus strictly on targeted semantic/adversarial code inspection, edge/race analysis, & frozen contract checks.",
    ]


def build_cold_context_qa_prompt(
    goal: str | Path = "",
    changed_files: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    profile: dict[str, Any] | None = None,
    contracts_count: int = 0,
    round_num: int = 1,
    max_rounds: int = 3,
    *,
    sharded: bool = False,
    shard_id: str = "",
    shard_domain: str = "",
    callers_map: dict[str, list[str] | tuple[str, ...] | set[str]] | None = None,
    delta_files: list[str] | None = None,
    max_shards: int = 6,
    verify_receipt: str | Path | dict[str, Any] | None = None,
    ws_root: Path | None = None,
) -> dict[str, Any]:
    """Generate a strictly isolated Cold-Context Adversarial QA Destroyer prompt.

    Deliberately excludes builder rationale, chat history, or self-justification to eliminate
    author confirmation bias. Provides ONLY acceptance criteria, changed paths, frozen contract
    commands, blocking gate thresholds, and converging multi-round verdict protocol.
    """
    cfg = resolve_adversarial_qa_config(profile)
    r_num = max(1, int(round_num))
    m_rounds = max(r_num, int(max_rounds))
    if isinstance(goal, Path):
        clean_goal = f"Verify workspace `{goal.name}` changes without regressions."
    else:
        clean_goal = str(goal or "").strip() or "Verify changed product flows without regressions."
    files = [_norm_qa_path(f) for f in (changed_files or []) if _norm_qa_path(f)]
    norm_delta = [_norm_qa_path(f) for f in (delta_files or []) if _norm_qa_path(f)]
    acc = [str(a).strip() for a in (acceptance_criteria or []) if str(a).strip()]
    gate_cmd = str(cfg.get("gate_command") or "").strip()
    contracts_file = str(cfg.get("contracts_file") or DEFAULT_ADVERSARIAL_QA_CONFIG["contracts_file"])
    model_tier = str(cfg.get("destroyer_model_tier") or "flash").strip() or "flash"
    parsed_receipt = parse_verify_receipt(verify_receipt, ws_root=ws_root)
    shards: list[dict[str, Any]] = (
        build_qa_shards(files, callers_map=callers_map, max_shards=max_shards, delta_files=norm_delta, round_num=r_num)
        if (sharded and not shard_id and files)
        else []
    )

    thresh_str = (
        f"CRITICAL<={int(cfg.get('max_critical', 0))}, "
        f"HIGH<={int(cfg.get('max_high', 0))}, "
        f"GEOM<={int(cfg.get('max_geom', 0))}, "
        f"EXIT_CRASH_NEW<={int(cfg.get('max_exit_crash_new', 0))}, "
        f"P95<={float(cfg.get('max_frame_p95_ms', 12.0)):.1f}ms, "
        f"CONTRACTS_FAIL<={int(cfg.get('max_contracts_failed', 0))}"
    )

    lines = [
        f"ROLE: COLD_CONTEXT_ADVERSARIAL_QA_DESTROYER (Round {r_num}/{m_rounds}; fresh 1-shot isolated subagent; zero builder context).",
        "MANDATE: Assume hidden defects exist. Never trust builder summaries; prove everything via deterministic tools & evidence.",
        f"TARGET_SPEC: {clean_goal}",
    ]
    if acc:
        lines.append("ACCEPTANCE_CRITERIA:")
        for idx, item in enumerate(acc[:8], 1):
            lines.append(f"  {idx}. {item}")
    if files:
        lines.append("CHANGED_FILES: " + ", ".join(files[:20]))
    if sharded:
        mode_lbl = "R2+ incremental delta+callers" if r_num >= 2 else "R1 full domain-sharded"
        if shard_id or shard_domain:
            lines.append(f"SHARD_CONTEXT: id={shard_id or 'QA_SHARD_1'} | domain={shard_domain or 'all'} | mode={mode_lbl}")
            lines.append("SHARD_BOUNDARY: Audit ONLY files in this shard + immediate callers; do NOT drift into sibling disjoint shards.")
        elif shards:
            lines.append(f"SHARD_PLAN: mode={mode_lbl} | shards={len(shards)}")
            for sh in shards[:8]:
                lines.append(f"  - {sh['shard_id']} ({sh['domain']}): {', '.join(sh['files'][:10])}")
        else:
            lines.append(f"SHARD_MODE: {mode_lbl}")
    if r_num >= 2 and norm_delta:
        lines.append("INCREMENTAL_R2_DELTA: " + ", ".join(norm_delta[:20]))
    for r_line in format_verify_receipt_lines(parsed_receipt):
        lines.append(r_line)
    lines.append(
        f"FROZEN_CONTRACTS: `{contracts_file}` ({contracts_count} registered). "
        "ENFORCE 1-bug=1-test-first: every newly discovered defect MUST be recorded as a permanent contract before fixing."
    )
    receipt_cmds_blob = " ".join(parsed_receipt.get("cmds") or []) if parsed_receipt else ""
    if gate_cmd and gate_cmd not in receipt_cmds_blob:
        lines.append(f"EXEC_GATE_CMD: `{gate_cmd}`")
    lines.append(f"BLOCKING_THRESHOLDS: {thresh_str}")
    lines.append(
        "OUTPUT_FORMAT (<=20L): Line 1 MUST be exact `VERDICT: PASS|FAIL | CRIT=<n> HIGH=<n> MED=<n>` "
        "followed by `QA_GATE|VERDICT=PASS|FAIL|CRIT=..|HIGH=..|GEOM=..|EXIT_CRASH_NEW=..|P95=..ms|CONTRACTS=..`; "
        "append compact repro lines ONLY for failures (`[SEV] category @ file/vector -> exact repro`)."
    )
    lines.append(
        f"CONVERGENCE_LOOP (Round {r_num}/{m_rounds}): ANY `CRIT > 0` or `HIGH > 0` causes FAIL -> "
        "coordinator spawns a fresh `flash` Fixer subagent (`qa fix-prompt`) -> coordinator spawns a NEW fresh "
        f"Cold-Context Destroyer round (`round_num + 1`) until `CRIT == 0 && HIGH == 0` (up to `max_rounds={m_rounds}`). "
        "Zero inline coordinator edits."
    )
    lines.append(
        "PLANNER_TURN_ONLY: [L3] / Cold-Ctx QA Destroyer MUST run from Planning turn (`gemini-4-neon-high`, `model='inherit'`); "
        "if in Execution phase (`hydrogen-high`), STOP & hand back via `enter_plan_mode` BEFORE running QA or shipping."
    )
    return {
        "isolated": True,
        "stripBuilderHistory": True,
        "round": r_num,
        "maxRounds": m_rounds,
        "sharded": bool(sharded),
        "shardId": str(shard_id or ""),
        "shardDomain": str(shard_domain or ""),
        "incrementalRound": r_num >= 2,
        "shards": shards,
        "verifyReceipt": parsed_receipt,
        "recommendedModelTier": model_tier,
        "thresholds": thresh_str,
        "gateCommand": gate_cmd,
        "contractsFile": contracts_file,
        "prompt": "\n".join(lines),
    }


def build_qa_fixer_prompt(
    findings_text: str,
    scope_files: list[str] | None = None,
    round_num: int = 1,
) -> dict[str, Any]:
    """Generate a bounded `[MANUAL_SLICE]` `flash` Fixer subagent prompt for QA Destroyer findings."""
    r_num = max(1, int(round_num))
    clean_findings = str(findings_text or "").strip() or "No findings provided."
    files = [str(f).replace("\\", "/").strip() for f in (scope_files or []) if str(f).strip()]
    lines = [
        f"[MANUAL_SLICE] ROLE: QA_FIXER_SUBAGENT (Round {r_num}; Model=flash; bounded scoped slice).",
        "MANDATE: Fix EVERY listed CRIT and HIGH finding cleanly at root cause (no workarounds or silent suppression).",
        "NO_WEAKENING: FORBIDDEN: weakening, skipping, deleting, or relaxing any test assertion, regression contract, or QA threshold.",
        "REGRESSION_COVERAGE: Add/update permanent automated regression test(s) & frozen contract(s) (`1-bug=1-test-first`) for every fixed defect.",
        "COORDINATOR_DIET: Keep main coordinator thin (zero inline coordinator edits); reply <=20L symbolic EN w/ fixed IDs, test refs, & touched paths.",
        "VERIFY_DISCIPLINE: Run ONLY targeted tests for touched scope; avoid heavy full-suite commands unless explicitly owned (`1-verify-owner`).",
    ]
    if files:
        lines.append("SCOPE_FILES: " + ", ".join(files[:30]))
    lines.append("FINDINGS:")
    lines.append(clean_findings)
    return {
        "prompt": "\n".join(lines),
        "round": r_num,
        "scope_files": files,
        "recommendedModelTier": "flash",
    }


def _default_qa_loop_cmds(repo: Path, profile: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Resolve sensible default verify and final-gate commands for a repository."""
    embedded_verify = repo / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts" / "verify_universal.py"
    verify_script = (
        ".agents/plugins/dynamic-fractal-planner/scripts/verify_universal.py"
        if embedded_verify.is_file()
        else str((SCRIPTS_DIR / "verify_universal.py").resolve())
    )
    verify_cmds = [f"python3 -B {verify_script} --git-stat"]
    cfg = resolve_adversarial_qa_config(profile)
    gate_cmd = str(cfg.get("gate_command") or "").strip()
    final_cmds = list(verify_cmds)
    if gate_cmd and gate_cmd not in final_cmds:
        final_cmds.append(gate_cmd)
    return verify_cmds, final_cmds


def _expand_file_args(raw_items: list[str] | tuple[str, ...] | None) -> list[str]:
    out: list[str] = []
    for item in (raw_items or []):
        for part in str(item or "").split(","):
            norm = _norm_qa_path(part)
            if norm:
                out.append(norm)
    return list(dict.fromkeys(out))


def _resolve_receipt_arg(verify_receipt: str | Path | dict[str, Any] | None) -> str:
    if verify_receipt is None:
        return ""
    if isinstance(verify_receipt, dict):
        return json.dumps(verify_receipt, ensure_ascii=False)
    return str(verify_receipt).strip()


def emit_converging_qa_workflow(
    repo_root: Path | str,
    out_path: Path | str,
    verify_cmds: list[str] | tuple[str, ...] | None = None,
    final_cmds: list[str] | tuple[str, ...] | None = None,
    max_rounds: int = 3,
    *,
    goal: str = "",
    scope_files: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    artifact_dir: Path | str | None = None,
    sharded: bool = False,
    verify_receipt: str | Path | dict[str, Any] | None = None,
    callers_map: dict[str, list[str] | tuple[str, ...] | set[str]] | None = None,
    max_shards: int = 6,
) -> Path:
    """Emit a `_WorkflowAstAuditor`-clean `run_workflow` script executing the converging QA loop off-coordinator."""
    repo = Path(repo_root).expanduser().resolve()
    out = Path(out_path).expanduser()
    if not out.is_absolute():
        out = (repo / out).resolve()
    else:
        out = out.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    profile = load_project_profile(repo)
    def_verify, def_final = _default_qa_loop_cmds(repo, profile)
    v_cmds = [str(c).strip() for c in (verify_cmds or []) if str(c).strip()] or def_verify
    f_cmds = [str(c).strip() for c in (final_cmds or []) if str(c).strip()] or def_final
    m_rounds = max(1, int(max_rounds))
    m_shards = max(1, int(max_shards))
    clean_goal = str(goal or "").strip() or "Verify workspace changes without regressions."
    clean_scope = _expand_file_args(scope_files)
    clean_acc = [str(a).strip() for a in (acceptance_criteria or []) if str(a).strip()]
    clean_callers = _load_callers_map(callers_map, ws_root=repo) if callers_map else {}
    clean_receipt = _resolve_receipt_arg(verify_receipt)
    plan_cli = str((SCRIPTS_DIR / "plan_tool.py").resolve())
    art_default = str(Path(artifact_dir).expanduser().resolve()) if artifact_dir else str(out.parent)

    try:
        from wave_scheduler import is_termux_constrained  # noqa: E402

        termux_cap = bool(is_termux_constrained(repo))
    except Exception:
        termux_cap = False
    max_conc = max(1, min(m_shards, 2)) if termux_cap else m_shards

    extra_prompt_toks: list[str] = []
    if clean_scope:
        extra_prompt_toks.append("--files")
        extra_prompt_toks.extend(clean_scope)
    for acc_item in clean_acc:
        extra_prompt_toks.append("--acceptance")
        extra_prompt_toks.append(acc_item)
    if clean_receipt:
        extra_prompt_toks.extend(["--verify-receipt", clean_receipt])
    extra_prompt_args_src = (", " + ", ".join(repr(t) for t in extra_prompt_toks)) if extra_prompt_toks else ""
    acc_args_toks: list[str] = []
    for acc_item in clean_acc:
        acc_args_toks.append("--acceptance")
        acc_args_toks.append(acc_item)
    acc_args_src = (", " + ", ".join(repr(t) for t in acc_args_toks)) if acc_args_toks else ""

    if not sharded:
        script = f'''#!/usr/bin/env python3
"""Auto-generated Converging Adversarial QA Loop `run_workflow` script (`max_rounds={m_rounds}`; PLANNER_TURN_ONLY: `gemini-4-neon-high`, !Execution `hydrogen-high`)."""
import json, os, pathlib, subprocess, sys, tempfile

REPO_ROOT = {json.dumps(str(repo))}
PLAN_CLI = {json.dumps(plan_cli)}
DEFAULT_ART_DIR = {json.dumps(art_default)}
QA_GOAL = {json.dumps(clean_goal)}
SCOPE_FILES = {repr(clean_scope)}
VERIFY_CMDS = {repr(v_cmds)}
FINAL_CMDS = {repr(f_cmds)}
MAX_ROUNDS = {m_rounds}

VERIFY_SCHEMA = {{
    "type": "object",
    "additionalProperties": False,
    "properties": {{
        "ok": {{"type": "boolean"}},
        "failed_cmd": {{"type": "string"}},
        "error_summary": {{"type": "string"}},
        "touched_files": {{"type": "array", "items": {{"type": "string"}}}},
    }},
    "required": ["ok", "failed_cmd", "error_summary", "touched_files"],
}}

FIXER_SCHEMA = {{
    "type": "object",
    "additionalProperties": False,
    "properties": {{
        "ok": {{"type": "boolean"}},
        "fixed_ids": {{"type": "array", "items": {{"type": "string"}}}},
        "files_modified": {{"type": "array", "items": {{"type": "string"}}}},
        "summary": {{"type": "string"}},
    }},
    "required": ["ok", "fixed_ids", "files_modified", "summary"],
}}

DESTROYER_SCHEMA = {{
    "type": "object",
    "additionalProperties": False,
    "properties": {{
        "verdict": {{"type": "string", "enum": ["PASS", "FAIL"]}},
        "crit": {{"type": "integer", "minimum": 0}},
        "high": {{"type": "integer", "minimum": 0}},
        "med": {{"type": "integer", "minimum": 0}},
        "findings": {{"type": "string"}},
        "scope_files": {{"type": "array", "items": {{"type": "string"}}}},
    }},
    "required": ["verdict", "crit", "high", "med", "findings", "scope_files"],
}}


def _plan_env():
    art = os.environ.get("PLANNER_ARTIFACT_DIR") or os.environ.get("CAVERN_ARTIFACT_DIR") or DEFAULT_ART_DIR
    return {{**os.environ, "PLANNER_ARTIFACT_DIR": art, "CAVERN_ARTIFACT_DIR": art, "PLANNER_WORKSPACE_ROOT": REPO_ROOT}}


async def _run_verify_with_repair(phase_label, cmds, runner_role, fixer_role, max_repairs):
    cmd_lines = "\\n".join(f"  {{i}}. {{c}}" for i, c in enumerate(cmds, 1))
    last_res = {{"ok": False, "failed_cmd": "", "error_summary": "not run", "touched_files": []}}
    for attempt in range(max_repairs + 1):
        runner_prompt = (
            f"{{phase_label}} — SINGLE VERIFY OWNER (`1-verify-owner`, attempt {{attempt + 1}}/{{max_repairs + 1}}).\\n"
            f"Run these commands SEQUENTIALLY in `{{REPO_ROOT}}` (stop on first non-zero exit):\\n{{cmd_lines}}\\n"
            "FORBIDDEN: parallel heavy commands, weakening/skipping tests or thresholds, git commit/push.\\n"
            "Return JSON via finish: {{ok, failed_cmd, error_summary, touched_files}}."
        )
        res = await agent(
            runner_prompt,
            schema=VERIFY_SCHEMA,
            role=runner_role if attempt == 0 else f"{{runner_role}} Retry {{attempt}}",
            type_name="self",
            workspace="inherit",
            model="flash",
        )
        if isinstance(res, dict) and res.get("ok") is True:
            return True, res
        last_res = res if isinstance(res, dict) else {{"ok": False, "failed_cmd": "", "error_summary": str(res), "touched_files": []}}
        if attempt >= max_repairs:
            return False, last_res
        failed_cmd = str(last_res.get("failed_cmd") or "")
        err_summary = str(last_res.get("error_summary") or "Verification command failed.")
        fixer_prompt = (
            f"[MANUAL_SLICE] {{phase_label}} — VERIFY FIXER (repair {{attempt + 1}}/{{max_repairs}}; Model=flash).\\n"
            f"Failed command: `{{failed_cmd}}`\\n"
            f"Failure output:\\n{{err_summary}}\\n"
            "Fix root cause cleanly in minimal scoped files.\\n"
            "FORBIDDEN: weakening, skipping, deleting, or relaxing any test assertion, regression contract, or QA threshold.\\n"
            "Return JSON via finish: {{ok, fixed_ids, files_modified, summary}}."
        )
        await agent(
            fixer_prompt,
            schema=FIXER_SCHEMA,
            role=f"{{fixer_role}} #{{attempt + 1}}",
            type_name="self",
            workspace="inherit",
            model="flash",
        )
    return False, last_res


async def main():
    phase("Phase 1: Pre-QA Verify")
    p1_ok, p1_res = await _run_verify_with_repair("Phase 1 Pre-QA Verify", VERIFY_CMDS, "Verify Runner", "Verify Fixer", 2)
    if not p1_ok:
        log(f"QA_PHASE1_ABORT|err={{str((p1_res or {{}}).get('error_summary') or '')[:160]}}")
        return "QA_LOOP_DONE|converged=False|rounds=0|crit=0|high=0|final_ok=False"

    converged = False
    rounds_run = 0
    last_crit = 0
    last_high = 0

    with tempfile.TemporaryDirectory(prefix="dfp_qa_loop_") as tmp_dir:
        for r in range(1, MAX_ROUNDS + 1):
            rounds_run = r
            phase(f"Phase 2: QA Round {{r}}/{{MAX_ROUNDS}}")
            p_res = subprocess.run(
                [sys.executable, "-B", PLAN_CLI, "--workspace", REPO_ROOT, "qa", "prompt", "--goal", QA_GOAL{extra_prompt_args_src}, "--round", str(r), "--max-rounds", str(MAX_ROUNDS), "--json"],
                shell=False,
                env=_plan_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            if p_res.returncode != 0:
                raise RuntimeError(f"qa prompt failed ({{p_res.returncode}}): {{p_res.stderr or p_res.stdout}}")
            d_prompt = json.loads(p_res.stdout).get("prompt") or ""
            destroyer_prompt = (
                f"[L3] QA Destroyer Round {{r}}/{{MAX_ROUNDS}}.\\n{{d_prompt}}\\n"
                "Return structured JSON via finish: {{verdict ('PASS'|'FAIL'), crit (int), high (int), med (int), findings (str), scope_files (list[str])}}."
            )
            d_res = await agent(
                destroyer_prompt,
                schema=DESTROYER_SCHEMA,
                role=f"QA Destroyer R{{r}} [L3]",
                type_name="self",
                workspace="inherit",
                model="inherit",
            )
            verdict = str((d_res or {{}}).get("verdict") or "FAIL").strip().upper()
            crit = int((d_res or {{}}).get("crit") or 0)
            high = int((d_res or {{}}).get("high") or 0)
            med = int((d_res or {{}}).get("med") or 0)
            last_crit, last_high = crit, high
            log(f"QA_ROUND|r={{r}}/{{MAX_ROUNDS}}|verdict={{verdict}}|crit={{crit}}|high={{high}}|med={{med}}")
            if verdict == "PASS" and crit == 0 and high == 0:
                converged = True
                break

            findings_txt = str((d_res or {{}}).get("findings") or "").strip() or f"VERDICT={{verdict}} CRIT={{crit}} HIGH={{high}} MED={{med}}"
            findings_file = pathlib.Path(tmp_dir) / f"qa_findings_r{{r}}.txt"
            findings_file.write_text(findings_txt + "\\n", encoding="utf-8")
            raw_scope = (d_res or {{}}).get("scope_files") or SCOPE_FILES or []
            scope_csv = ",".join(str(x).strip() for x in raw_scope if str(x).strip())
            fp_res = subprocess.run(
                [sys.executable, "-B", PLAN_CLI, "--workspace", REPO_ROOT, "qa", "fix-prompt", "--findings", f"@{{findings_file}}", "--scope", scope_csv, "--round", str(r), "--json"],
                shell=False,
                env=_plan_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            if fp_res.returncode != 0:
                raise RuntimeError(f"qa fix-prompt failed ({{fp_res.returncode}}): {{fp_res.stderr or fp_res.stdout}}")
            f_prompt = json.loads(fp_res.stdout).get("prompt") or findings_txt
            fixer_prompt = (
                f"{{f_prompt}}\\n"
                "FORBIDDEN: weakening, skipping, deleting, or relaxing any test assertion, regression contract, or QA threshold.\\n"
                "Return JSON via finish: {{ok, fixed_ids, files_modified, summary}}."
            )
            await agent(
                fixer_prompt,
                schema=FIXER_SCHEMA,
                role=f"QA Fixer R{{r}}",
                type_name="self",
                workspace="inherit",
                model="flash",
            )
            rv_ok, _ = await _run_verify_with_repair(
                f"Phase 2 Round {{r}} Re-Verify",
                VERIFY_CMDS,
                f"Verify Runner R{{r}}",
                f"Verify Fixer R{{r}}",
                1,
            )
            if not rv_ok:
                log(f"QA_ROUND|r={{r}}|reverify=FAILED")

    phase("Phase 3: Final Verify Gate")
    final_ok, _ = await _run_verify_with_repair("Phase 3 Final Verify Gate", FINAL_CMDS, "Final Verify Gate", "Final Verify Fixer", 1)
    return f"QA_LOOP_DONE|converged={{converged}}|rounds={{rounds_run}}|crit={{last_crit}}|high={{last_high}}|final_ok={{bool(final_ok)}}"


_QA_SUMMARY = await main()
print(_QA_SUMMARY)
log(_QA_SUMMARY)
_QA_SUMMARY
'''
    else:
        script = f'''#!/usr/bin/env python3
"""Auto-generated Sharded Converging Adversarial QA Loop `run_workflow` script (`max_rounds={m_rounds}`, `max_shards={m_shards}`; PLANNER_TURN_ONLY: `gemini-4-neon-high`, !Execution `helium`/`hydrogen`)."""
import json, os, pathlib, subprocess, sys, tempfile

REPO_ROOT = {json.dumps(str(repo))}
PLAN_CLI = {json.dumps(plan_cli)}
DEFAULT_ART_DIR = {json.dumps(art_default)}
QA_GOAL = {json.dumps(clean_goal)}
SCOPE_FILES = {repr(clean_scope)}
CALLERS_MAP = {repr(clean_callers)}
VERIFY_CMDS = {repr(v_cmds)}
FINAL_CMDS = {repr(f_cmds)}
VERIFY_RECEIPT = {json.dumps(clean_receipt)}
MAX_ROUNDS = {m_rounds}
MAX_SHARDS = {m_shards}
MAX_CONCURRENCY = {max_conc}

VERIFY_SCHEMA = {{
    "type": "object",
    "additionalProperties": False,
    "properties": {{
        "ok": {{"type": "boolean"}},
        "failed_cmd": {{"type": "string"}},
        "error_summary": {{"type": "string"}},
        "touched_files": {{"type": "array", "items": {{"type": "string"}}}},
    }},
    "required": ["ok", "failed_cmd", "error_summary", "touched_files"],
}}

FIXER_SCHEMA = {{
    "type": "object",
    "additionalProperties": False,
    "properties": {{
        "ok": {{"type": "boolean"}},
        "fixed_ids": {{"type": "array", "items": {{"type": "string"}}}},
        "files_modified": {{"type": "array", "items": {{"type": "string"}}}},
        "summary": {{"type": "string"}},
    }},
    "required": ["ok", "fixed_ids", "files_modified", "summary"],
}}

DESTROYER_SCHEMA = {{
    "type": "object",
    "additionalProperties": False,
    "properties": {{
        "verdict": {{"type": "string", "enum": ["PASS", "FAIL"]}},
        "crit": {{"type": "integer", "minimum": 0}},
        "high": {{"type": "integer", "minimum": 0}},
        "med": {{"type": "integer", "minimum": 0}},
        "findings": {{"type": "string"}},
        "scope_files": {{"type": "array", "items": {{"type": "string"}}}},
    }},
    "required": ["verdict", "crit", "high", "med", "findings", "scope_files"],
}}


def _plan_env():
    art = os.environ.get("PLANNER_ARTIFACT_DIR") or os.environ.get("CAVERN_ARTIFACT_DIR") or DEFAULT_ART_DIR
    return {{**os.environ, "PLANNER_ARTIFACT_DIR": art, "CAVERN_ARTIFACT_DIR": art, "PLANNER_WORKSPACE_ROOT": REPO_ROOT}}


async def run_sharded_parallel(items, fn):
    out = []
    for i in range(0, len(items), MAX_CONCURRENCY):
        out.extend(await parallel(items[i : i + MAX_CONCURRENCY], fn))
    return out


async def run_shard_destroyer(shard, r_num, receipt_file_path):
    sid = str(shard.get("shard_id") or "QA_SHARD_1")
    sdom = str(shard.get("domain") or "all")
    sfiles = [str(x) for x in (shard.get("files") or []) if str(x).strip()]
    p_res = subprocess.run(
        [
            sys.executable,
            "-B",
            PLAN_CLI,
            "--workspace",
            REPO_ROOT,
            "qa",
            "prompt",
            "--goal",
            QA_GOAL{acc_args_src},
            "--round",
            str(r_num),
            "--max-rounds",
            str(MAX_ROUNDS),
            "--sharded",
            "--shard-id",
            sid,
            "--shard-domain",
            sdom,
            "--verify-receipt",
            receipt_file_path,
            "--json",
            "--files",
            *sfiles,
        ],
        shell=False,
        env=_plan_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if p_res.returncode != 0:
        raise RuntimeError(f"qa prompt failed ({{p_res.returncode}}): {{p_res.stderr or p_res.stdout}}")
    d_prompt = json.loads(p_res.stdout).get("prompt") or ""
    destroyer_prompt = (
        f"[L3] QA Destroyer Round {{r_num}}/{{MAX_ROUNDS}} ({{sid}} | {{sdom}}).\\n{{d_prompt}}\\n"
        "Return structured JSON via finish: {{verdict ('PASS'|'FAIL'), crit (int), high (int), med (int), findings (str), scope_files (list[str])}}."
    )
    res = await agent(
        destroyer_prompt,
        schema=DESTROYER_SCHEMA,
        role=f"QA Destroyer R{{r_num}} {{sid}} [L3]",
        type_name="self",
        workspace="inherit",
        model="inherit",
    )
    return sid, (res if isinstance(res, dict) else {{"verdict": "FAIL", "crit": 0, "high": 1, "med": 0, "findings": str(res), "scope_files": sfiles}})


async def _run_verify_with_repair(phase_label, cmds, runner_role, fixer_role, max_repairs):
    cmd_lines = "\\n".join(f"  {{i}}. {{c}}" for i, c in enumerate(cmds, 1))
    last_res = {{"ok": False, "failed_cmd": "", "error_summary": "not run", "touched_files": []}}
    for attempt in range(max_repairs + 1):
        runner_prompt = (
            f"{{phase_label}} — SINGLE VERIFY OWNER (`1-verify-owner`, attempt {{attempt + 1}}/{{max_repairs + 1}}).\\n"
            f"Run these commands SEQUENTIALLY in `{{REPO_ROOT}}` (stop on first non-zero exit):\\n{{cmd_lines}}\\n"
            "FORBIDDEN: parallel heavy commands, weakening/skipping tests or thresholds, git commit/push.\\n"
            "Return JSON via finish: {{ok, failed_cmd, error_summary, touched_files}}."
        )
        res = await agent(
            runner_prompt,
            schema=VERIFY_SCHEMA,
            role=runner_role if attempt == 0 else f"{{runner_role}} Retry {{attempt}}",
            type_name="self",
            workspace="inherit",
            model="flash",
        )
        if isinstance(res, dict) and res.get("ok") is True:
            return True, res
        last_res = res if isinstance(res, dict) else {{"ok": False, "failed_cmd": "", "error_summary": str(res), "touched_files": []}}
        if attempt >= max_repairs:
            return False, last_res
        failed_cmd = str(last_res.get("failed_cmd") or "")
        err_summary = str(last_res.get("error_summary") or "Verification command failed.")
        fixer_prompt = (
            f"[MANUAL_SLICE] {{phase_label}} — VERIFY FIXER (repair {{attempt + 1}}/{{max_repairs}}; Model=flash).\\n"
            f"Failed command: `{{failed_cmd}}`\\n"
            f"Failure output:\\n{{err_summary}}\\n"
            "Fix root cause cleanly in minimal scoped files.\\n"
            "FORBIDDEN: weakening, skipping, deleting, or relaxing any test assertion, regression contract, or QA threshold.\\n"
            "Return JSON via finish: {{ok, fixed_ids, files_modified, summary}}."
        )
        await agent(
            fixer_prompt,
            schema=FIXER_SCHEMA,
            role=f"{{fixer_role}} #{{attempt + 1}}",
            type_name="self",
            workspace="inherit",
            model="flash",
        )
    return False, last_res


def _build_phase1_receipt_payload():
    payload = {{"ok": True, "status": "PASS", "source": "phase1_1_verify_owner", "cmds": list(VERIFY_CMDS)}}
    if VERIFY_RECEIPT:
        raw_txt = VERIFY_RECEIPT
        cand = pathlib.Path(raw_txt) if pathlib.Path(raw_txt).is_absolute() else (pathlib.Path(REPO_ROOT) / raw_txt)
        if cand.is_file():
            raw_txt = cand.read_text(encoding="utf-8", errors="ignore").strip()
        if raw_txt.lstrip().startswith("{{"):
            try:
                parsed = json.loads(raw_txt)
                if isinstance(parsed, dict):
                    ext_cmds = parsed.get("cmds") or parsed.get("commands") or parsed.get("suites") or []
                    payload["cmds"] = list(dict.fromkeys([*payload["cmds"], *(str(c) for c in ext_cmds)]))
                    if parsed.get("summary"):
                        payload["summary"] = str(parsed.get("summary"))
                    return payload
            except Exception:
                pass
        payload["summary"] = raw_txt[:200]
    return payload


async def main():
    phase("Phase 1: Pre-QA Verify")
    p1_ok, p1_res = await _run_verify_with_repair("Phase 1 Pre-QA Verify", VERIFY_CMDS, "Verify Runner", "Verify Fixer", 2)
    if not p1_ok:
        log(f"QA_PHASE1_ABORT|err={{str((p1_res or {{}}).get('error_summary') or '')[:160]}}")
        return "QA_LOOP_DONE|converged=False|rounds=0|crit=0|high=0|final_ok=False"

    converged = False
    rounds_run = 0
    last_crit = 0
    last_high = 0
    delta_files = []

    with tempfile.TemporaryDirectory(prefix="dfp_qa_loop_") as tmp_dir:
        receipt_file = pathlib.Path(tmp_dir) / "qa_verify_receipt.json"
        receipt_file.write_text(json.dumps(_build_phase1_receipt_payload(), ensure_ascii=False), encoding="utf-8")
        receipt_path_str = str(receipt_file)
        callers_file = pathlib.Path(tmp_dir) / "qa_callers_map.json"
        callers_file.write_text(json.dumps(CALLERS_MAP, ensure_ascii=False), encoding="utf-8")

        for r in range(1, MAX_ROUNDS + 1):
            rounds_run = r
            phase(f"Phase 2: Sharded QA Round {{r}}/{{MAX_ROUNDS}}")
            all_scope = list(dict.fromkeys([*SCOPE_FILES, *delta_files]))
            s_res = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    PLAN_CLI,
                    "--workspace",
                    REPO_ROOT,
                    "qa",
                    "shards",
                    "--round",
                    str(r),
                    "--max-shards",
                    str(MAX_SHARDS),
                    "--callers-json",
                    f"@{{callers_file}}",
                    "--delta-files",
                    *delta_files,
                    "--json",
                    "--files",
                    *all_scope,
                ],
                shell=False,
                env=_plan_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            if s_res.returncode != 0:
                raise RuntimeError(f"qa shards failed ({{s_res.returncode}}): {{s_res.stderr or s_res.stdout}}")
            active_shards = json.loads(s_res.stdout).get("shards") or [
                {{"shard_id": "QA_SHARD_1", "domain": "all", "files": list(delta_files or SCOPE_FILES)}}
            ]
            shard_outputs = await run_sharded_parallel(
                active_shards,
                lambda sh: run_shard_destroyer(sh, r, receipt_path_str),
            )
            crit = sum(int(sr.get("crit") or 0) for _, sr in shard_outputs)
            high = sum(int(sr.get("high") or 0) for _, sr in shard_outputs)
            med = sum(int(sr.get("med") or 0) for _, sr in shard_outputs)
            any_fail = any(str(sr.get("verdict") or "FAIL").strip().upper() != "PASS" for _, sr in shard_outputs)
            verdict = "PASS" if (not any_fail and crit == 0 and high == 0) else "FAIL"
            last_crit, last_high = crit, high
            log(f"QA_ROUND|r={{r}}/{{MAX_ROUNDS}}|shards={{len(active_shards)}}|verdict={{verdict}}|crit={{crit}}|high={{high}}|med={{med}}")
            if verdict == "PASS" and crit == 0 and high == 0:
                converged = True
                break

            finding_chunks = []
            merged_scope = []
            for sid, sr in shard_outputs:
                s_ver = str(sr.get("verdict") or "FAIL").strip().upper()
                s_crit = int(sr.get("crit") or 0)
                s_high = int(sr.get("high") or 0)
                if s_ver != "PASS" or s_crit > 0 or s_high > 0:
                    ft = str(sr.get("findings") or "").strip() or f"VERDICT={{s_ver}} CRIT={{s_crit}} HIGH={{s_high}}"
                    finding_chunks.append(f"[{{sid}}] {{ft}}")
                    for sf in (sr.get("scope_files") or []):
                        if str(sf).strip() and str(sf).strip() not in merged_scope:
                            merged_scope.append(str(sf).strip())
            findings_txt = "\\n".join(finding_chunks) or f"VERDICT={{verdict}} CRIT={{crit}} HIGH={{high}} MED={{med}}"
            findings_file = pathlib.Path(tmp_dir) / f"qa_findings_r{{r}}.txt"
            findings_file.write_text(findings_txt + "\\n", encoding="utf-8")
            raw_scope = merged_scope or SCOPE_FILES or []
            scope_csv = ",".join(str(x).strip() for x in raw_scope if str(x).strip())
            fp_res = subprocess.run(
                [sys.executable, "-B", PLAN_CLI, "--workspace", REPO_ROOT, "qa", "fix-prompt", "--findings", f"@{{findings_file}}", "--scope", scope_csv, "--round", str(r), "--json"],
                shell=False,
                env=_plan_env(),
                capture_output=True,
                text=True,
                check=False,
            )
            if fp_res.returncode != 0:
                raise RuntimeError(f"qa fix-prompt failed ({{fp_res.returncode}}): {{fp_res.stderr or fp_res.stdout}}")
            f_prompt = json.loads(fp_res.stdout).get("prompt") or findings_txt
            fixer_prompt = (
                f"{{f_prompt}}\\n"
                "FORBIDDEN: weakening, skipping, deleting, or relaxing any test assertion, regression contract, or QA threshold.\\n"
                "Return JSON via finish: {{ok, fixed_ids, files_modified, summary}}."
            )
            fx_res = await agent(
                fixer_prompt,
                schema=FIXER_SCHEMA,
                role=f"QA Fixer R{{r}}",
                type_name="self",
                workspace="inherit",
                model="flash",
            )
            rv_ok, rv_res = await _run_verify_with_repair(
                f"Phase 2 Round {{r}} Re-Verify",
                VERIFY_CMDS,
                f"Verify Runner R{{r}}",
                f"Verify Fixer R{{r}}",
                1,
            )
            if not rv_ok:
                log(f"QA_ROUND|r={{r}}|reverify=FAILED")
            next_delta = []
            for df in [
                *((fx_res or {{}}).get("files_modified") or []),
                *((rv_res or {{}}).get("touched_files") or []),
            ]:
                s_df = str(df).strip()
                if s_df and s_df not in next_delta:
                    next_delta.append(s_df)
            delta_files = next_delta or list(raw_scope)

    phase("Phase 3: Final Verify Gate")
    final_ok, _ = await _run_verify_with_repair("Phase 3 Final Verify Gate", FINAL_CMDS, "Final Verify Gate", "Final Verify Fixer", 1)
    return f"QA_LOOP_DONE|converged={{converged}}|rounds={{rounds_run}}|crit={{last_crit}}|high={{last_high}}|final_ok={{bool(final_ok)}}"


_QA_SUMMARY = await main()
print(_QA_SUMMARY)
log(_QA_SUMMARY)
_QA_SUMMARY
'''
    out.write_text(script, encoding="utf-8")
    return out


def add_regression_contract(
    path: Path,
    *,
    contract_id: str,
    bug_ref: str,
    title: str,
    domain: str,
    test_ref: str,
    severity: str = "HIGH",
    mode: str = "offline",
    check_file: str = "",
    must_match: str = "",
    forbid_match: str = "",
    live_kind: str = "",
) -> tuple[bool, str]:
    """Append a new frozen 1-bug=1-test contract to `regression_contracts.json`."""
    if path.is_file():
        data, errs = load_contracts_registry(path)
        if errs or data is None:
            return False, "; ".join(errs)
    else:
        data = {
            "version": 1,
            "policy": "1-bug=1-permanent-automated-test-first",
            "contracts": [],
        }

    cid = contract_id.strip().upper()
    if any(isinstance(c, dict) and c.get("id") == cid for c in data.get("contracts") or []):
        return False, f"Contract `{cid}` already exists (frozen contracts are immutable)"

    offline_checks: list[dict[str, Any]] = []
    if check_file and must_match:
        offline_checks.append({
            "kind": "file_contains_regex",
            "path": check_file.replace("\\", "/"),
            "pattern": must_match,
        })
    if check_file and forbid_match:
        offline_checks.append({
            "kind": "file_forbids_regex",
            "path": check_file.replace("\\", "/"),
            "pattern": forbid_match,
        })
    if check_file and not must_match and not forbid_match:
        offline_checks.append({
            "kind": "file_exists",
            "path": check_file.replace("\\", "/"),
        })

    entry: dict[str, Any] = {
        "id": cid,
        "bug_ref": bug_ref.strip(),
        "title": title.strip(),
        "domain": domain.strip(),
        "severity": severity.strip().upper(),
        "status": "frozen",
        "immutable": True,
        "mode": mode.strip().lower(),
        "test_ref": test_ref.strip(),
        "added_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "offline_checks": offline_checks,
    }
    if live_kind:
        entry["live_check"] = {"kind": live_kind.strip()}

    candidate = copy.deepcopy(data)
    candidate["contracts"].append(entry)
    val_errs = validate_contracts_registry(candidate)
    if val_errs:
        return False, "; ".join(val_errs)

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(candidate, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return True, f"Added frozen contract `{cid}` to `{path}`"


def check_adversarial_qa_contracts(
    repo: Path,
    profile: dict[str, Any],
    fails: list[str],
    warns: list[str],
) -> None:
    """Static guardrail hook called by `verify_universal.py` when a contracts registry exists."""
    cfg = resolve_adversarial_qa_config(profile)
    cpath = resolve_contracts_path(repo, profile)
    if not cpath.is_file():
        return
    data, load_errs = load_contracts_registry(cpath)
    if load_errs or data is None:
        for e in load_errs:
            fails.append(f"qa_contracts: {e}")
        return
    ev = evaluate_offline_contracts(repo, data)
    for err in ev.get("schemaErrors") or []:
        fails.append(f"qa_contracts schema: {err}")
    strict = bool(cfg.get("strict_verify", True))
    sink = fails if strict else warns
    for fail_item in ev.get("failures") or []:
        errs_s = "; ".join(fail_item.get("errors") or [])
        sink.append(f"qa_contract FAIL `{fail_item['id']}` ({fail_item.get('bug_ref', '')}): {errs_s}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="qa_gate.py", description="Universal Adversarial QA Gate & Frozen Regression Contracts.")
    parser.add_argument("--workspace", default=None, help="Workspace root override.")
    sub = parser.add_subparsers(dest="qa_cmd", required=True)

    p_st = sub.add_parser("status", help="Show QA Gate config and frozen regression contract counts.")
    p_st.add_argument("--contracts", default="")
    p_st.add_argument("--json", action="store_true")

    p_vc = sub.add_parser("verify-contracts", help="Validate & run all offline frozen regression contracts.")
    p_vc.add_argument("--contracts", default="")
    p_vc.add_argument("--strict", action="store_true")
    p_vc.add_argument("--json", action="store_true")

    p_gt = sub.add_parser("gate", help="Evaluate a QA JSON report + offline contracts against blocking thresholds.")
    p_gt.add_argument("--report", default="", help="Path to JSON QA report (e.g. cavern_bug_hunter.py --out-json).")
    p_gt.add_argument("--contracts", default="", help="Optional path to regression_contracts.json.")
    p_gt.add_argument("--no-contracts", action="store_true", help="Skip offline contracts evaluation.")
    p_gt.add_argument("--json", action="store_true")

    p_sh = sub.add_parser("shards", help="Group changed files + callers into disjoint domain QA shards.")
    p_sh.add_argument("--files", nargs="*", default=[])
    p_sh.add_argument("--delta-files", nargs="*", default=[])
    p_sh.add_argument("--callers-json", default="", help="JSON object or @path mapping file -> [caller_files].")
    p_sh.add_argument("--max-shards", type=int, default=6)
    p_sh.add_argument("--round", type=int, default=1)
    p_sh.add_argument("--json", action="store_true")

    p_pr = sub.add_parser("prompt", help="Generate isolated Cold-Context Adversarial QA Destroyer subagent prompt.")
    p_pr.add_argument("--goal", required=True)
    p_pr.add_argument("--files", nargs="*", default=[])
    p_pr.add_argument("--delta-files", nargs="*", default=[])
    p_pr.add_argument("--acceptance", action="append", default=[])
    p_pr.add_argument("--contracts", default="")
    p_pr.add_argument("--round", type=int, default=1)
    p_pr.add_argument("--max-rounds", type=int, default=3)
    p_pr.add_argument("--sharded", action="store_true")
    p_pr.add_argument("--shard-id", default="")
    p_pr.add_argument("--shard-domain", default="")
    p_pr.add_argument("--callers-json", default="")
    p_pr.add_argument("--max-shards", type=int, default=6)
    p_pr.add_argument("--verify-receipt", default="", help="Optional verify receipt path, @path, JSON, or string.")
    p_pr.add_argument("--json", action="store_true")

    p_fp = sub.add_parser("fix-prompt", help="Generate bounded [MANUAL_SLICE] flash Fixer subagent prompt for QA findings.")
    p_fp.add_argument("--findings", required=True, help="Findings text or @path to findings file.")
    p_fp.add_argument("--scope", default="", help="Comma-separated list of scoped files.")
    p_fp.add_argument("--round", type=int, default=1)
    p_fp.add_argument("--json", action="store_true")

    p_el = sub.add_parser("emit-loop", help="Emit _WorkflowAstAuditor-clean run_workflow script for converging QA loop.")
    p_el.add_argument("--out", required=True, help="Output path for the generated workflow script.")
    p_el.add_argument("--verify-cmd", action="append", default=[], help="Sequential verify command (repeatable).")
    p_el.add_argument("--final-cmd", action="append", default=[], help="Sequential final verify gate command (repeatable).")
    p_el.add_argument("--max-rounds", type=int, default=3)
    p_el.add_argument("--goal", default="")
    p_el.add_argument("--files", nargs="*", default=[])
    p_el.add_argument("--acceptance", action="append", default=[])
    p_el.add_argument("--artifact-dir", default="")
    p_el.add_argument("--sharded", action="store_true")
    p_el.add_argument("--callers-json", default="")
    p_el.add_argument("--max-shards", type=int, default=6)
    p_el.add_argument("--verify-receipt", default="", help="Optional verify receipt path, @path, JSON, or string.")
    p_el.add_argument("--json", action="store_true")

    p_add = sub.add_parser("add-contract", help="Append a new frozen 1-bug=1-test regression contract.")
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--bug", required=True)
    p_add.add_argument("--title", required=True)
    p_add.add_argument("--domain", default="software")
    p_add.add_argument("--severity", choices=("CRITICAL", "HIGH", "MEDIUM"), default="HIGH")
    p_add.add_argument("--mode", choices=("offline", "live", "hybrid"), default="offline")
    p_add.add_argument("--test-ref", required=True)
    p_add.add_argument("--file", default="")
    p_add.add_argument("--must-match", default="")
    p_add.add_argument("--forbid-match", default="")
    p_add.add_argument("--live-kind", default="")
    p_add.add_argument("--contracts", default="")

    args = parser.parse_args(argv)
    ws_root = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd().resolve()
    profile = load_project_profile(ws_root)
    cfg = resolve_adversarial_qa_config(profile)

    if args.qa_cmd == "status":
        cpath = resolve_contracts_path(ws_root, profile, args.contracts)
        present = cpath.is_file()
        ev: dict[str, Any] = {}
        if present:
            data, errs = load_contracts_registry(cpath)
            ev = evaluate_offline_contracts(ws_root, data) if (data and not errs) else {"ok": False, "schemaErrors": errs}
        out = {
            "enabled": bool(cfg.get("enabled", True)),
            "contractsFile": str(cpath),
            "contractsPresent": present,
            "thresholds": {
                "maxCritical": cfg["max_critical"],
                "maxHigh": cfg["max_high"],
                "maxGeom": cfg["max_geom"],
                "maxExitCrashNew": cfg["max_exit_crash_new"],
                "maxFrameP95Ms": cfg["max_frame_p95_ms"],
                "maxContractsFailed": cfg["max_contracts_failed"],
            },
            "gateCommand": cfg.get("gate_command", ""),
            "contractsSummary": ev,
        }
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            print(
                f"QA_STATUS|enabled={out['enabled']}|contracts={ev.get('passed', 0)}/{ev.get('offlineChecked', 0)} "
                f"(total={ev.get('total', 0)}, fail={ev.get('failed', 0)})|"
                f"CRIT<={cfg['max_critical']}|HIGH<={cfg['max_high']}|GEOM<={cfg['max_geom']}|"
                f"EXIT<={cfg['max_exit_crash_new']}|P95<={cfg['max_frame_p95_ms']}ms"
            )
        return 0

    if args.qa_cmd == "verify-contracts":
        cpath = resolve_contracts_path(ws_root, profile, args.contracts)
        data, errs = load_contracts_registry(cpath)
        if errs or data is None:
            out = {"ok": False, "schemaErrors": errs, "failed": 0, "total": 0}
        else:
            out = evaluate_offline_contracts(ws_root, data)
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
        else:
            status_tag = "PASS" if out["ok"] else "FAIL"
            print(
                f"QA_CONTRACTS|{status_tag}|total={out.get('total', 0)}|offline_pass={out.get('passed', 0)}|"
                f"fail={out.get('failed', 0)}|live_only={out.get('liveOnly', 0)}|waived={out.get('waived', 0)}"
            )
            for err in out.get("schemaErrors") or []:
                print(f"  [SCHEMA] {err}")
            for f in out.get("failures") or []:
                print(f"  [FAIL] {f['id']} ({f.get('bug_ref', '')}): {'; '.join(f.get('errors') or [])}")
        return 0 if out["ok"] else 2

    if args.qa_cmd == "gate":
        rep: dict[str, Any] = {}
        if args.report:
            rp = Path(args.report)
            if not rp.is_file():
                print(f"QA_GATE|VERDICT=FAIL|REASONS=report_missing:{rp}")
                return 2
            rep = json.loads(rp.read_text(encoding="utf-8"))
        c_eval: dict[str, Any] | None = None
        if not args.no_contracts:
            cpath = resolve_contracts_path(ws_root, profile, args.contracts)
            if cpath.is_file():
                data, errs = load_contracts_registry(cpath)
                c_eval = evaluate_offline_contracts(ws_root, data) if (data and not errs) else {"ok": False, "schemaErrors": errs, "failed": 1}
        verdict = evaluate_qa_gate(rep, c_eval, cfg)
        if args.json:
            print(json.dumps(verdict, indent=2, ensure_ascii=False))
        else:
            print(verdict["summaryLine"])
        return 0 if verdict["ok"] else 2

    if args.qa_cmd == "shards":
        files_in = _expand_file_args(args.files)
        delta_in = _expand_file_args(args.delta_files)
        try:
            cmap = _load_callers_map(args.callers_json, ws_root=ws_root)
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            print(f"QA_SHARDS|ERROR={exc}", file=sys.stderr)
            return 2
        shards = build_qa_shards(
            files_in,
            callers_map=cmap,
            max_shards=args.max_shards,
            delta_files=delta_in,
            round_num=args.round,
        )
        out_sh = {
            "ok": True,
            "round": max(1, int(args.round)),
            "incremental": max(1, int(args.round)) >= 2 and bool(delta_in),
            "maxShards": max(1, int(args.max_shards)),
            "count": len(shards),
            "disjoint": True,
            "shards": shards,
        }
        if args.json:
            print(json.dumps(out_sh, indent=2, ensure_ascii=False))
        else:
            print(
                f"QA_SHARDS|round={out_sh['round']}|incremental={out_sh['incremental']}|"
                f"count={out_sh['count']}|max={out_sh['maxShards']}"
            )
            for sh in shards:
                print(f"  {sh['shard_id']} [{sh['domain']}]: {', '.join(sh['files'])}")
        return 0

    if args.qa_cmd == "prompt":
        cpath = resolve_contracts_path(ws_root, profile, args.contracts)
        c_count = 0
        if cpath.is_file():
            data, errs = load_contracts_registry(cpath)
            if data and not errs:
                c_count = len(data.get("contracts") or [])
        try:
            cmap = _load_callers_map(args.callers_json, ws_root=ws_root)
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            print(f"QA_PROMPT|ERROR={exc}", file=sys.stderr)
            return 2
        try:
            built = build_cold_context_qa_prompt(
                args.goal,
                changed_files=_expand_file_args(args.files),
                acceptance_criteria=args.acceptance,
                profile=profile,
                contracts_count=c_count,
                round_num=args.round,
                max_rounds=args.max_rounds,
                sharded=bool(args.sharded),
                shard_id=args.shard_id,
                shard_domain=args.shard_domain,
                callers_map=cmap,
                delta_files=_expand_file_args(args.delta_files),
                max_shards=args.max_shards,
                verify_receipt=args.verify_receipt or None,
                ws_root=ws_root,
            )
        except FileNotFoundError as exc:
            print(f"QA_PROMPT|ERROR={exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(built, indent=2, ensure_ascii=False))
        else:
            print(built["prompt"])
        return 0

    if args.qa_cmd == "fix-prompt":
        raw_findings = str(args.findings or "")
        if raw_findings.startswith("@"):
            ref = raw_findings[1:].strip()
            fp = Path(ref) if Path(ref).is_absolute() else (ws_root / ref)
            if not fp.is_file():
                print(f"QA_FIX_PROMPT|ERROR=findings_file_not_found:{fp}", file=sys.stderr)
                return 2
            findings_text = fp.read_text(encoding="utf-8", errors="ignore")
        else:
            findings_text = raw_findings
        scope_files = [s.strip() for s in str(args.scope or "").split(",") if s.strip()]
        built = build_qa_fixer_prompt(findings_text, scope_files=scope_files, round_num=args.round)
        if args.json:
            print(json.dumps(built, indent=2, ensure_ascii=False))
        else:
            print(built["prompt"])
        return 0

    if args.qa_cmd == "emit-loop":
        try:
            cmap = _load_callers_map(args.callers_json, ws_root=ws_root)
        except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
            print(f"QA_EMIT_LOOP|ERROR={exc}", file=sys.stderr)
            return 2
        out_p = emit_converging_qa_workflow(
            ws_root,
            args.out,
            args.verify_cmd,
            args.final_cmd,
            max_rounds=args.max_rounds,
            goal=args.goal,
            scope_files=_expand_file_args(args.files),
            acceptance_criteria=args.acceptance,
            artifact_dir=args.artifact_dir or None,
            sharded=bool(args.sharded),
            verify_receipt=args.verify_receipt or None,
            callers_map=cmap,
            max_shards=args.max_shards,
        )
        def_v, def_f = _default_qa_loop_cmds(ws_root, profile)
        v_cmds = [str(c).strip() for c in (args.verify_cmd or []) if str(c).strip()] or def_v
        f_cmds = [str(c).strip() for c in (args.final_cmd or []) if str(c).strip()] or def_f
        res_out = {
            "ok": True,
            "outPath": str(out_p),
            "maxRounds": max(1, int(args.max_rounds)),
            "sharded": bool(args.sharded),
            "maxShards": max(1, int(args.max_shards)),
            "verifyReceipt": str(args.verify_receipt or ""),
            "verifyCmds": v_cmds,
            "finalCmds": f_cmds,
        }
        if args.json:
            print(json.dumps(res_out, indent=2, ensure_ascii=False))
        else:
            print(
                f"QA_EMIT_LOOP|out={out_p}|max_rounds={res_out['maxRounds']}|"
                f"sharded={res_out['sharded']}|verify_cmds={len(v_cmds)}|final_cmds={len(f_cmds)}"
            )
        return 0

    if args.qa_cmd == "add-contract":
        cpath = resolve_contracts_path(ws_root, profile, args.contracts)
        ok, msg = add_regression_contract(
            cpath,
            contract_id=args.id,
            bug_ref=args.bug,
            title=args.title,
            domain=args.domain,
            test_ref=args.test_ref,
            severity=args.severity,
            mode=args.mode,
            check_file=args.file,
            must_match=args.must_match,
            forbid_match=args.forbid_match,
            live_kind=args.live_kind,
        )
        print(msg)
        return 0 if ok else 2

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
