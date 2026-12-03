#!/usr/bin/env python3
"""W64 Cloudflare DO Multi-Account Subagent & Cooperative Mesh Engine (`mesh_coordinator.py`).

100% Antigravity-independent (`0` phone/Antigravity dependency, `$0` API cost, `0` plaintext bytes in Cloudflare DO).
Supports two cooperative multi-account execution modes across free Google AI Studio browser tabs (or optional Termux peers):

1. **Mode 1 — On-Demand Cold-Context Subagents (`subagent-spawn` -> `subagent-work` -> `subagent-complete` -> `subagent-apply`):**
   - Primary Account A spawns a tool-bearing cold-context subagent job (`destroyer`, `pole_a`, `pole_b`, `verifier`, `worker`)
     anchored on the current workspace baseline (`baseSha256`) + an E2E-encrypted pre-push workspace diff overlay
     (so Account B sees Account A's unpushed edits without polluting GitHub `master`).
   - Account A cleanly pauses its turn (`0` idle polling tokens burned) and prompts the user to send `"."` in Account B.
   - Account B runs `flight_recorder.py resume` (or any CLI command), sees `SUBAGENT_JOB_PENDING|`, claims the job via
     `omni_agent.py mesh subagent-work`, applies the E2E pre-push overlay with automatic `/tmp/.dfp_undo/` backup, executes
     full workspace verification/review, and submits a `<=20L` E2E-encrypted verdict (+ optional edit delta) via
     `omni_agent.py mesh subagent-complete`.
   - Account A resumes on `"."` and runs `omni_agent.py mesh subagent-apply` to ingest the `<=20L` cold-context verdict
     (and optional delta bundle).

2. **Mode 2 — Parallel Multi-Account `SLICE_DAG|` Cooperative Mesh (`plan-init` -> `claim` -> `heartbeat` -> `stage` -> `integrate`):**
   - Primary Account A compiles a Blueprint's `SLICE|` + `SLICE_DAG|` into E2E-encrypted Cloudflare DO mesh slices.
   - Multiple AI Studio accounts claim disjoint slices (`0` duplicate claims, `0` overlapping file-write glob leases via DO
     `blockConcurrencyWhile` CAS + `240s` TTL reaper).
   - Workers stage completed slice delta bundles E2E to Cloudflare DO (`0` direct parallel worker pushes to GitHub `master`).
   - Single-Integrator Account A verifies `baseSha256`, applies staged delta bundles in topological order, runs verification,
     and ships atomically via `omni_agent.py ship`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[1] if SCRIPT_DIR.parent.name == ".agents" else SCRIPT_DIR.parent
DFP_SCRIPTS_DIR = REPO_ROOT / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"

for _p in (SCRIPT_DIR, DFP_SCRIPTS_DIR):
    if _p.is_dir() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import flight_recorder as fr  # noqa: E402
import omni_protocol as proto  # noqa: E402

INLINE_OVERLAY_MAX_BYTES = 140 * 1024  # 140 KB inline in v4 envelope; larger overlays use /v1/blob/*
MAX_WAIT_SECONDS_HARD_CAP = 105  # Kill K4: clamp optional waiter <= 105s (well below AI Studio 180s turn timeout)
MAX_IDLE_TICKS_HARD_CAP = 4  # Kill K4: clamp optional waiter <= 4 idle ticks
MAX_VERDICT_LINES = 20


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _active_subagent_state_path(workspace: Path) -> Path:
    ws_hash = hashlib.sha256(str(Path(workspace).resolve()).encode("utf-8")).hexdigest()[:12]
    return Path("/tmp") / f".dfp_active_subagent_{ws_hash}.json"


def _active_mesh_claim_path(workspace: Path) -> Path:
    ws_hash = hashlib.sha256(str(Path(workspace).resolve()).encode("utf-8")).hexdigest()[:12]
    return Path("/tmp") / f".dfp_active_mesh_claim_{ws_hash}.json"


def _manifest_to_hashes(manifest: Mapping[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel, meta in dict(manifest).items():
        if isinstance(meta, dict):
            out[str(rel)] = str(meta.get("sha256") or "")
        else:
            out[str(rel)] = str(meta or "")
    return out


def _scan_workspace_hashes(workspace: Path) -> dict[str, str]:
    return _manifest_to_hashes(proto.build_workspace_manifest(Path(workspace).resolve()))


def _resolve_fr_local_dir(workspace: Path) -> Path:
    ws_cand = Path(workspace).resolve() / ".agents" / ".flight_recorder"
    if (ws_cand / "baseline_manifest.json").is_file():
        return ws_cand
    return fr.DEFAULT_LOCAL_DIR


def resolve_workspace_base_sha256(workspace: Path) -> tuple[str, dict[str, str]]:
    """Return `(base_sha256, baseline_hashes)` anchored on cached GitHub HEAD blobs or local Flight Recorder baseline."""
    ws = Path(workspace).resolve()
    local_dir = _resolve_fr_local_dir(ws)
    base_hashes = _manifest_to_hashes(fr.load_local_baseline(local_dir))
    if not base_hashes:
        base_hashes = _scan_workspace_hashes(ws)
    try:
        import aistudio_guard_core as agc  # noqa: E402

        gh_cache_path = agc.resolve_gh_head_cache_path(ws)
        if gh_cache_path.is_file():
            raw_cache = json.loads(gh_cache_path.read_text(encoding="utf-8"))
            if isinstance(raw_cache, dict) and isinstance(raw_cache.get("blobs"), dict) and raw_cache["blobs"]:
                head_sha = str(raw_cache.get("head_sha") or "").strip().lower()
                if len(head_sha) >= 7:
                    padded = hashlib.sha256(f"gh-head:{head_sha}".encode("utf-8")).hexdigest()
                    return padded, base_hashes
    except Exception:
        pass

    digest_input = "\n".join(f"{k}:{v}" for k, v in sorted(base_hashes.items()))
    return hashlib.sha256(digest_input.encode("utf-8")).hexdigest(), base_hashes


def compute_unpushed_delta_bundle(
    workspace: Path,
    *,
    scope_files: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Compute an in-memory delta bundle of unpushed workspace changes relative to the clean baseline."""
    ws = Path(workspace).resolve()
    base_sha256, base_hashes = resolve_workspace_base_sha256(ws)
    current_hashes = _scan_workspace_hashes(ws)

    changed_paths: list[str] = []
    deleted_paths: list[str] = []

    # Also check gitless GitHub HEAD SHA-1 cache so edits made before Flight Recorder baseline was initialized are caught
    gh_changed: set[str] = set()
    try:
        import aistudio_guard_core as agc  # noqa: E402

        gh_blobs = agc.load_github_head_blobs_cache(ws, fetch_live_if_missing=False)
        if isinstance(gh_blobs, dict) and gh_blobs:
            diff = agc.compute_github_head_diff(ws, gh_blobs=gh_blobs)
            if isinstance(diff, dict):
                gh_changed.update(diff.get("changed_files") or [])
                for d_rel in diff.get("deleted") or []:
                    if d_rel not in deleted_paths:
                        deleted_paths.append(d_rel)
    except Exception:
        pass

    for rel, cur_sha in sorted(current_hashes.items()):
        if base_hashes.get(rel) != cur_sha or rel in gh_changed:
            changed_paths.append(rel)

    for rel in sorted(base_hashes.keys()):
        if rel not in current_hashes and rel not in deleted_paths:
            deleted_paths.append(rel)

    if scope_files:
        norm_scope = [str(p).strip().lstrip("./") for p in scope_files if str(p).strip()]
        for s_rel in norm_scope:
            full = (ws / s_rel).resolve()
            if full.is_file() and s_rel not in changed_paths:
                changed_paths.append(s_rel)

    bundle = proto.pack_delta_bundle(ws, changed_paths, deleted_paths=deleted_paths)
    return base_sha256, bundle


def _update_guard_mesh_signals(
    workspace: Path,
    *,
    subagent_job_pending: dict[str, Any] | None = ...,  # type: ignore[assignment]
    subagent_done: dict[str, Any] | None = ...,  # type: ignore[assignment]
    mesh_active: dict[str, Any] | None = ...,  # type: ignore[assignment]
    mesh_signal: str | None = ...,  # type: ignore[assignment]
) -> None:
    """Update local `/tmp/.dfp_aistudio_state.json`, `/tmp/.dfp_guard_status.json`, and DO hook-state mirror."""
    ws = Path(workspace).resolve()
    try:
        import aistudio_guard_core as agc  # noqa: E402

        state = agc.load_aistudio_state(ws)
        if subagent_job_pending is not ...:
            state["subagent_job_pending"] = subagent_job_pending
        if subagent_done is not ...:
            state["subagent_done"] = subagent_done
        if mesh_active is not ...:
            state["mesh_active"] = mesh_active
        if mesh_signal is not ...:
            state["mesh_signal"] = mesh_signal
        agc.save_aistudio_state(ws, state)

        guard_st = agc.read_guard_status(ws)
        if subagent_job_pending is not ...:
            guard_st["subagent_job_pending"] = subagent_job_pending
        if subagent_done is not ...:
            guard_st["subagent_done"] = subagent_done
        if mesh_active is not ...:
            guard_st["mesh_active"] = mesh_active
        if mesh_signal is not ...:
            guard_st["mesh_signal"] = mesh_signal or ""
        guard_path = agc.resolve_guard_status_path(ws)
        guard_path.write_text(json.dumps(guard_st, indent=2, ensure_ascii=False), encoding="utf-8")
        agc.push_hook_state_to_do(ws, state)
    except Exception:
        pass


def _pack_encrypted_overlay(
    relay: str,
    pair_secret: str,
    admin_key: str,
    delta_bundle: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """Return `(inline_bundle_or_none, overlay_blob_id)` ensuring <=140KB inline or chunked `/v1/blob/*` upload."""
    files = delta_bundle.get("files") or []
    deleted = delta_bundle.get("deleted") or []
    if not files and not deleted:
        return {"files": [], "deleted": []}, ""
    raw_bytes = len(json.dumps(delta_bundle, ensure_ascii=False).encode("utf-8"))
    if raw_bytes <= INLINE_OVERLAY_MAX_BYTES:
        return delta_bundle, ""
    blob_res = proto.upload_encrypted_blob(
        relay,
        pair_secret,
        {"deltaBundle": delta_bundle},
        admin_key=admin_key,
        meta={"kind": "mesh_overlay_bundle", "files": len(files)},
    )
    return None, str(blob_res.get("blobId") or "")


def _unpack_encrypted_overlay(
    relay: str,
    pair_secret: str,
    admin_key: str,
    decrypted_payload: dict[str, Any],
    overlay_blob_id: str,
) -> dict[str, Any]:
    """Retrieve delta bundle either inline from decrypted envelope or from `/v1/blob/*`."""
    inline = decrypted_payload.get("deltaBundle")
    if isinstance(inline, dict) and ("files" in inline or "deleted" in inline):
        return inline
    bid = str(overlay_blob_id or decrypted_payload.get("overlayBlobId") or "").strip()
    if bid:
        blob_obj = proto.download_encrypted_blob(relay, pair_secret, bid, admin_key=admin_key)
        if isinstance(blob_obj, dict) and isinstance(blob_obj.get("deltaBundle"), dict):
            return blob_obj["deltaBundle"]
    return {"files": [], "deleted": []}


def _backup_files_before_overlay(workspace: Path, delta_bundle: dict[str, Any], job_id: str) -> dict[str, Any]:
    """Save pre-overlay file states so read-only cold-context review subagents can restore workspace cleanly."""
    ws = Path(workspace).resolve()
    backup_records: dict[str, dict[str, Any]] = {}
    paths = [str(f.get("path") or "") for f in (delta_bundle.get("files") or []) if f.get("path")]
    paths.extend(str(d) for d in (delta_bundle.get("deleted") or []) if d)
    for rel in paths:
        full = (ws / rel).resolve()
        try:
            full.relative_to(ws)
        except ValueError:
            continue
        if full.is_file():
            raw = full.read_bytes()
            try:
                import aistudio_guard_core as agc  # noqa: E402

                agc.snapshot_undo_before_overwrite(ws, rel, raw)
            except Exception:
                pass
            backup_records[rel] = {
                "existed": True,
                "sha256": hashlib.sha256(raw).hexdigest(),
                "contentB64": proto.base64.b64encode(raw).decode("ascii"),
            }
        else:
            backup_records[rel] = {"existed": False}
    return {"jobId": job_id, "files": backup_records}


def _restore_files_after_overlay(workspace: Path, backup_info: dict[str, Any]) -> list[str]:
    ws = Path(workspace).resolve()
    restored: list[str] = []
    files_map = backup_info.get("files") if isinstance(backup_info, dict) else {}
    if not isinstance(files_map, dict):
        return restored
    for rel, info in files_map.items():
        full = (ws / rel).resolve()
        try:
            full.relative_to(ws)
        except ValueError:
            continue
        if isinstance(info, dict) and info.get("existed"):
            raw = proto.base64.b64decode(str(info.get("contentB64") or "").encode("ascii"))
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_bytes(raw)
            restored.append(rel)
        elif full.is_file():
            full.unlink()
            restored.append(rel)
    return restored


def truncate_verdict_lines(text: str, max_lines: int = MAX_VERDICT_LINES) -> tuple[str, int]:
    """Clamp subagent/slice verdict summary to `<=20L` per Thin-Coordinator & QAS Q3 invariant."""
    lines = [ln.rstrip() for ln in str(text or "").strip().splitlines() if ln.strip()]
    if not lines:
        return "VERDICT|PASS", 1
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [f"... (+{len(lines) - (max_lines - 1)} truncated lines; <=20L cap)"]
    return "\n".join(lines), len(lines)


# ==================== MODE 1: ON-DEMAND COLD-CONTEXT SUBAGENTS ====================


def spawn_subagent(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    role: str = "destroyer",
    prompt: str,
    title: str = "",
    writes: list[str] | None = None,
    reads: list[str] | None = None,
    job_id: str = "",
    include_overlay: bool = True,
    termux_only: bool = False,
    admin_key: str = "",
) -> dict[str, Any]:
    """Enqueue an E2E-encrypted Mode 1 Cold-Context Subagent job with pre-push workspace diff overlay."""
    ws = Path(workspace).resolve()
    jid = job_id or f"sub_{role}_{int(time.time())}"
    write_list = [str(x).strip() for x in (writes or []) if str(x).strip()]
    read_list = [str(x).strip() for x in (reads or []) if str(x).strip()]

    if include_overlay:
        base_sha, delta_bundle = compute_unpushed_delta_bundle(ws, scope_files=read_list + write_list)
    else:
        base_sha, _ = resolve_workspace_base_sha256(ws)
        delta_bundle = {"files": [], "deleted": []}

    inline_bundle, overlay_blob_id = _pack_encrypted_overlay(relay, pair_secret, admin_key, delta_bundle)
    secret_payload = {
        "kind": "subagent_job",
        "jobId": jid,
        "role": role,
        "title": title or f"Cold-Context Subagent ({role})",
        "prompt": prompt,
        "writes": write_list,
        "reads": read_list,
        "baseSha256": base_sha,
        "overlayBlobId": overlay_blob_id,
        "deltaBundle": inline_bundle,
        "spawnedAtUtc": _utc_now(),
    }
    envelope = proto.encrypt_envelope(pair_secret, "mesh:subagent_job", secret_payload)
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/subagent-spawn",
        headers,
        {
            "jobId": jid,
            "role": role,
            "baseSha256": base_sha,
            "writes": write_list,
            "reads": read_list,
            "termuxOnly": bool(termux_only),
            "overlayBlobId": overlay_blob_id,
            "envelope": envelope,
        },
        timeout=20,
    )
    if st >= 400 or not isinstance(resp, dict) or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp}

    pending_meta = {"id": jid, "role": role, "baseSha256": base_sha, "spawnedAtUtc": secret_payload["spawnedAtUtc"]}
    _update_guard_mesh_signals(
        ws,
        subagent_job_pending=pending_meta,
        subagent_done=None,
        mesh_signal=f"SUBAGENT_JOB_PENDING|id={jid}|role={role}",
    )
    handoff_line = (
        f"SUBAGENT_SPAWNED|id={jid}|role={role}|overlay_files={len(delta_bundle.get('files') or [])}"
        f"|act=PAUSE_AND_SEND_DOT_IN_SECONDARY_ACCOUNT"
    )
    return {
        "ok": True,
        "jobId": jid,
        "role": role,
        "baseSha256": base_sha,
        "overlayFiles": [f.get("path") for f in (delta_bundle.get("files") or [])],
        "overlayBlobId": overlay_blob_id,
        "handoffLine": handoff_line,
        "userInstruction": 'Subagent job queued E2E. Pause this turn cleanly; send "." in your secondary AI Studio account tab, then send "." here when it finishes.',
    }


def work_pending_subagent(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    worker_id: str = "aistudio-subagent-b",
    role: str = "",
    job_id: str = "",
    apply_overlay: bool = True,
    is_termux_peer: bool = False,
    admin_key: str = "",
) -> dict[str, Any]:
    """Claim a pending Mode 1 Cold-Context Subagent job and apply its E2E pre-push workspace diff overlay."""
    ws = Path(workspace).resolve()
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/claim",
        headers,
        {
            "workerId": worker_id,
            "kind": "subagent",
            "role": role,
            "jobId": job_id,
            "isTermuxPeer": bool(is_termux_peer),
            "leaseTtlSec": 240,
        },
        timeout=20,
    )
    if st >= 400 or not isinstance(resp, dict) or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp}
    if not resp.get("claimed") or not isinstance(resp.get("slice"), dict):
        return {"ok": True, "claimed": False, "reason": "no_pending_subagent_job"}

    slice_obj = resp["slice"]
    opened = proto.decrypt_envelope(pair_secret, "mesh:subagent_job", slice_obj["envelope"])
    delta_bundle = _unpack_encrypted_overlay(
        relay,
        pair_secret,
        admin_key,
        opened,
        str(slice_obj.get("overlayBlobId") or ""),
    )

    applied_info: dict[str, Any] = {"written": [], "deleted": []}
    backup_info: dict[str, Any] = {}
    if apply_overlay and (delta_bundle.get("files") or delta_bundle.get("deleted")):
        backup_info = _backup_files_before_overlay(ws, delta_bundle, str(slice_obj["sliceId"]))
        applied_info = proto.apply_delta_bundle(ws, delta_bundle, allow_delete=True)

    pre_work_hashes = _scan_workspace_hashes(ws)
    active_record = {
        "jobId": slice_obj["sliceId"],
        "role": slice_obj.get("role") or opened.get("role") or "subagent",
        "workerId": worker_id,
        "leaseToken": slice_obj.get("leaseToken") or "",
        "baseSha256": slice_obj.get("baseSha256") or opened.get("baseSha256") or "",
        "writes": slice_obj.get("writes") or opened.get("writes") or [],
        "reads": slice_obj.get("reads") or opened.get("reads") or [],
        "prompt": opened.get("prompt") or "",
        "title": opened.get("title") or "",
        "backup": backup_info,
        "preWorkHashes": pre_work_hashes,
        "claimedAtUtc": _utc_now(),
    }
    _active_subagent_state_path(ws).write_text(
        json.dumps(active_record, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return {
        "ok": True,
        "claimed": True,
        "jobId": active_record["jobId"],
        "role": active_record["role"],
        "title": active_record["title"],
        "prompt": active_record["prompt"],
        "writes": active_record["writes"],
        "reads": active_record["reads"],
        "baseSha256": active_record["baseSha256"],
        "leaseToken": active_record["leaseToken"],
        "overlayApplied": applied_info,
    }


def complete_subagent(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    job_id: str = "",
    worker_id: str = "aistudio-subagent-b",
    verdict: str,
    ok: bool = True,
    lease_token: str = "",
    base_sha256: str = "",
    restore_overlay_if_readonly: bool = True,
    admin_key: str = "",
) -> dict[str, Any]:
    """Submit a `<=20L` E2E-encrypted cold-context subagent verdict (+ optional edit delta) to Cloudflare DO."""
    ws = Path(workspace).resolve()
    state_file = _active_subagent_state_path(ws)
    active: dict[str, Any] = {}
    if state_file.is_file():
        try:
            active = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            active = {}

    jid = job_id or str(active.get("jobId") or "")
    if not jid:
        return {"ok": False, "error": "Missing jobId (no active subagent claim found in /tmp)."}
    ltoken = lease_token or str(active.get("leaseToken") or "")
    bsha = base_sha256 or str(active.get("baseSha256") or "")
    if not bsha:
        bsha, _ = resolve_workspace_base_sha256(ws)
    allowed_writes = list(active.get("writes") or [])

    verdict_clamped, line_count = truncate_verdict_lines(verdict, MAX_VERDICT_LINES)

    # If the subagent was granted write leases, capture any edits it made during its turn
    result_delta: dict[str, Any] = {"files": [], "deleted": []}
    if allowed_writes:
        pre_hashes = active.get("preWorkHashes") if isinstance(active.get("preWorkHashes"), dict) else {}
        cur_hashes = _scan_workspace_hashes(ws)
        changed = [rel for rel, h in cur_hashes.items() if pre_hashes.get(rel) != h]
        deleted = [rel for rel in pre_hashes.keys() if rel not in cur_hashes]
        if changed or deleted:
            result_delta = proto.pack_delta_bundle(ws, changed, deleted_paths=deleted)

    inline_bundle, overlay_blob_id = _pack_encrypted_overlay(relay, pair_secret, admin_key, result_delta)
    result_payload = {
        "kind": "subagent_result",
        "jobId": jid,
        "workerId": worker_id,
        "ok": bool(ok),
        "verdict": verdict_clamped,
        "verdictLines": line_count,
        "baseSha256": bsha,
        "overlayBlobId": overlay_blob_id,
        "deltaBundle": inline_bundle,
        "completedAtUtc": _utc_now(),
    }
    envelope = proto.encrypt_envelope(pair_secret, "mesh:subagent_result", result_payload)
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/complete",
        headers,
        {
            "jobId": jid,
            "workerId": worker_id,
            "leaseToken": ltoken,
            "baseSha256": bsha,
            "ok": bool(ok),
            "verdictLines": line_count,
            "overlayBlobId": overlay_blob_id,
            "envelope": envelope,
        },
        timeout=20,
    )
    if st >= 400 or not isinstance(resp, dict) or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp}

    restored_files: list[str] = []
    if restore_overlay_if_readonly and not allowed_writes and isinstance(active.get("backup"), dict):
        restored_files = _restore_files_after_overlay(ws, active["backup"])

    if state_file.is_file():
        try:
            state_file.unlink()
        except Exception:
            pass

    _update_guard_mesh_signals(
        ws,
        subagent_job_pending=None,
        subagent_done={"id": jid, "verdict": "PASS" if ok else "FAIL", "lines": line_count},
        mesh_signal=f"SUBAGENT_DONE|id={jid}|verdict={'PASS' if ok else 'FAIL'}",
    )
    return {
        "ok": True,
        "jobId": jid,
        "status": resp.get("status", "staged"),
        "verdictLines": line_count,
        "verdict": verdict_clamped,
        "restoredReadonlyOverlay": restored_files,
        "userInstruction": 'Subagent verdict posted E2E. Switch back to Primary Account A and send "." to apply.',
    }


def apply_subagent_result(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    job_id: str = "",
    apply_writes: bool = True,
    admin_key: str = "",
) -> dict[str, Any]:
    """Pull & decrypt a completed Mode 1 Cold-Context Subagent verdict (+ optional delta bundle) in Primary Account A."""
    ws = Path(workspace).resolve()
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "GET",
        f"{proto.validate_https_url(relay)}/v1/mesh/status",
        headers,
        timeout=15,
    )
    if st >= 400 or not isinstance(resp, dict) or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp}

    slices = resp.get("slices") or []
    candidates = [
        s
        for s in slices
        if isinstance(s, dict)
        and s.get("kind") == "subagent"
        and s.get("status") in ("staged", "failed", "integrated")
        and (not job_id or s.get("sliceId") == job_id)
    ]
    if not candidates:
        return {"ok": False, "error": "No completed subagent result found in Cloudflare DO mesh state."}

    target = candidates[-1]
    res_obj = target.get("result") or {}
    env_box = res_obj.get("envelope")
    if not isinstance(env_box, dict):
        return {"ok": False, "error": "Subagent result missing v4 E2E envelope."}

    opened = proto.decrypt_envelope(pair_secret, "mesh:subagent_result", env_box)
    delta_bundle = _unpack_encrypted_overlay(
        relay,
        pair_secret,
        admin_key,
        opened,
        str(res_obj.get("overlayBlobId") or ""),
    )
    applied_info: dict[str, Any] = {"written": [], "deleted": []}
    if apply_writes and (delta_bundle.get("files") or delta_bundle.get("deleted")):
        applied_info = proto.apply_delta_bundle(ws, delta_bundle, allow_delete=True)

    # Mark integrated in DO
    bsha = str(target.get("baseSha256") or resp.get("baseSha256") or "")
    if target.get("status") == "staged" and bsha:
        proto.http_json(
            "POST",
            f"{proto.validate_https_url(relay)}/v1/mesh/integrate",
            headers,
            {"baseSha256": bsha, "sliceIds": [target["sliceId"]]},
            timeout=15,
        )

    _update_guard_mesh_signals(
        ws,
        subagent_job_pending=None,
        subagent_done=None,
        mesh_signal="",
    )
    return {
        "ok": True,
        "jobId": target["sliceId"],
        "role": target.get("role", "subagent"),
        "subagentOk": bool(opened.get("ok", True)),
        "verdictLines": int(opened.get("verdictLines") or 1),
        "verdict": str(opened.get("verdict") or ""),
        "appliedWrites": applied_info,
    }


# ==================== MODE 2: PARALLEL SLICE_DAG COOPERATIVE MESH ====================


def init_mesh_plan(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    blueprint_path: Path | None = None,
    wave_id: str = "",
    slices_spec: list[dict[str, Any]] | None = None,
    include_overlay: bool = True,
    admin_key: str = "",
) -> dict[str, Any]:
    """Initialize a Mode 2 Parallel `SLICE_DAG|` Cooperative Mesh wave in Cloudflare DO."""
    ws = Path(workspace).resolve()
    base_sha, delta_bundle = (
        compute_unpushed_delta_bundle(ws) if include_overlay else (resolve_workspace_base_sha256(ws)[0], {"files": [], "deleted": []})
    )
    inline_bundle, overlay_blob_id = _pack_encrypted_overlay(relay, pair_secret, admin_key, delta_bundle)

    raw_slices: list[dict[str, Any]] = []
    if slices_spec:
        raw_slices = list(slices_spec)
    elif blueprint_path is not None:
        import wave_scheduler as wsched  # noqa: E402

        bp_file = Path(blueprint_path).resolve()
        text = bp_file.read_text(encoding="utf-8", errors="replace")
        parsed = wsched.parse_blueprint_waves(text)
        waves_list = parsed.get("waves") if isinstance(parsed, dict) else []
        meta_map = wsched._resolve_wave_meta(parsed) if isinstance(parsed, dict) else {}
        for w in waves_list:
            sid = str(w.get("id") or "").strip()
            if not sid or w.get("is_done"):
                continue
            desc = str(w.get("scope") or w.get("description") or "")
            if "(SHIPPED)" in desc.upper():
                continue
            if wave_id and not sid.startswith(wave_id):
                continue
            meta = meta_map.get(sid) or {}
            raw_slices.append(
                {
                    "sliceId": sid,
                    "role": "worker",
                    "tier": meta.get("tier") or w.get("tier") or "L2",
                    "deps": list(meta.get("deps") or w.get("deps") or []),
                    "writes": list(meta.get("writes") or w.get("writes") or []),
                    "reads": list(meta.get("reads") or w.get("reads") or []),
                    "locks": list(meta.get("locks") or w.get("locks") or []),
                    "description": desc,
                    "gate": str(w.get("io") or w.get("gate") or ""),
                    "verifyCmd": str(w.get("probe") or w.get("verify_cmd") or ""),
                }
            )

    if not raw_slices:
        return {"ok": False, "error": "No unshipped slices found to initialize mesh wave."}

    # Filter deps to only those inside the active wave (already-shipped prior slices are satisfied)
    active_ids = {str(s.get("sliceId") or "") for s in raw_slices}
    wire_slices: list[dict[str, Any]] = []
    for s in raw_slices:
        sid = str(s["sliceId"])
        filtered_deps = [d for d in (s.get("deps") or []) if d in active_ids and d != sid]
        slice_secret = {
            "kind": "mesh_slice",
            "sliceId": sid,
            "description": str(s.get("description") or s.get("prompt") or ""),
            "gate": str(s.get("gate") or ""),
            "verifyCmd": str(s.get("verifyCmd") or ""),
            "writes": list(s.get("writes") or []),
            "reads": list(s.get("reads") or []),
            "baseSha256": base_sha,
            "overlayBlobId": overlay_blob_id,
            "deltaBundle": inline_bundle,
        }
        env_box = proto.encrypt_envelope(pair_secret, "mesh:slice_spec", slice_secret)
        wire_slices.append(
            {
                "sliceId": sid,
                "kind": "slice",
                "role": str(s.get("role") or "worker"),
                "tier": str(s.get("tier") or "L2"),
                "deps": filtered_deps,
                "writes": list(s.get("writes") or []),
                "reads": list(s.get("reads") or []),
                "locks": list(s.get("locks") or []),
                "termuxOnly": bool(s.get("termuxOnly")),
                "overlayBlobId": overlay_blob_id,
                "envelope": env_box,
            }
        )

    wid = wave_id or f"wave_{int(time.time())}"
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/plan-init",
        headers,
        {
            "waveId": wid,
            "mode": "mesh",
            "baseSha256": base_sha,
            "slices": wire_slices,
        },
        timeout=20,
    )
    if st >= 400 or not isinstance(resp, dict) or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp}

    _update_guard_mesh_signals(
        ws,
        mesh_active={"waveId": wid, "sliceCount": len(wire_slices), "baseSha256": base_sha},
        mesh_signal=f"MESH_ACTIVE|wave={wid}|slices={len(wire_slices)}",
    )
    return {
        "ok": True,
        "waveId": wid,
        "baseSha256": base_sha,
        "sliceCount": len(wire_slices),
        "slices": [s["sliceId"] for s in wire_slices],
    }


def claim_mesh_slice(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    worker_id: str = "aistudio-worker",
    slice_id: str = "",
    role: str = "",
    apply_overlay: bool = True,
    is_termux_peer: bool = False,
    admin_key: str = "",
) -> dict[str, Any]:
    """Atomically claim a ready Mode 2 `SLICE_DAG|` slice with disjoint file-write lease in Cloudflare DO."""
    ws = Path(workspace).resolve()
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/claim",
        headers,
        {
            "workerId": worker_id,
            "kind": "slice",
            "role": role,
            "sliceId": slice_id,
            "isTermuxPeer": bool(is_termux_peer),
            "leaseTtlSec": 240,
        },
        timeout=20,
    )
    if st == 409:
        return {"ok": False, "claimed": False, "status": 409, **(resp if isinstance(resp, dict) else {})}
    if st >= 400 or not isinstance(resp, dict) or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp}
    if not resp.get("claimed") or not isinstance(resp.get("slice"), dict):
        return {"ok": True, "claimed": False, "waveDone": bool(resp.get("waveDone"))}

    s_obj = resp["slice"]
    opened = proto.decrypt_envelope(pair_secret, "mesh:slice_spec", s_obj["envelope"])
    delta_bundle = _unpack_encrypted_overlay(
        relay,
        pair_secret,
        admin_key,
        opened,
        str(s_obj.get("overlayBlobId") or ""),
    )
    applied_info: dict[str, Any] = {"written": [], "deleted": []}
    if apply_overlay and (delta_bundle.get("files") or delta_bundle.get("deleted")):
        applied_info = proto.apply_delta_bundle(ws, delta_bundle, allow_delete=True)

    pre_hashes = _scan_workspace_hashes(ws)
    claim_rec = {
        "sliceId": s_obj["sliceId"],
        "workerId": worker_id,
        "leaseToken": s_obj.get("leaseToken") or "",
        "baseSha256": s_obj.get("baseSha256") or opened.get("baseSha256") or "",
        "writes": s_obj.get("writes") or [],
        "reads": s_obj.get("reads") or [],
        "description": opened.get("description") or "",
        "gate": opened.get("gate") or "",
        "verifyCmd": opened.get("verifyCmd") or "",
        "preWorkHashes": pre_hashes,
        "claimedAtUtc": _utc_now(),
    }
    _active_mesh_claim_path(ws).write_text(json.dumps(claim_rec, indent=2, ensure_ascii=False), encoding="utf-8")
    return {
        "ok": True,
        "claimed": True,
        "sliceId": claim_rec["sliceId"],
        "workerId": worker_id,
        "leaseToken": claim_rec["leaseToken"],
        "baseSha256": claim_rec["baseSha256"],
        "writes": claim_rec["writes"],
        "reads": claim_rec["reads"],
        "description": claim_rec["description"],
        "gate": claim_rec["gate"],
        "verifyCmd": claim_rec["verifyCmd"],
        "overlayApplied": applied_info,
    }


def heartbeat_mesh_lease(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    slice_id: str = "",
    lease_token: str = "",
    ttl_sec: int = 240,
    admin_key: str = "",
) -> dict[str, Any]:
    """Renew an active mesh slice or subagent lease (`<=240s` TTL)."""
    ws = Path(workspace).resolve()
    sid = slice_id
    ltok = lease_token
    if not sid or not ltok:
        for p in (_active_mesh_claim_path(ws), _active_subagent_state_path(ws)):
            if p.is_file():
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                    sid = sid or str(d.get("sliceId") or d.get("jobId") or "")
                    ltok = ltok or str(d.get("leaseToken") or "")
                except Exception:
                    pass
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/heartbeat",
        headers,
        {"sliceId": sid, "leaseToken": ltok, "leaseTtlSec": ttl_sec},
        timeout=15,
    )
    return resp if isinstance(resp, dict) else {"ok": False, "status": st}


def stage_mesh_slice(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    slice_id: str = "",
    worker_id: str = "aistudio-worker",
    lease_token: str = "",
    base_sha256: str = "",
    verdict: str = "SLICE_VERIFIED|PASS",
    changed_files: list[str] | None = None,
    ok: bool = True,
    admin_key: str = "",
) -> dict[str, Any]:
    """Stage a completed Mode 2 slice delta bundle E2E to Cloudflare DO (never pushing directly to GitHub master)."""
    ws = Path(workspace).resolve()
    claim_file = _active_mesh_claim_path(ws)
    active: dict[str, Any] = {}
    if claim_file.is_file():
        try:
            active = json.loads(claim_file.read_text(encoding="utf-8"))
        except Exception:
            active = {}

    sid = slice_id or str(active.get("sliceId") or "")
    if not sid:
        return {"ok": False, "error": "Missing sliceId to stage."}
    ltok = lease_token or str(active.get("leaseToken") or "")
    bsha = base_sha256 or str(active.get("baseSha256") or "")
    if not bsha:
        bsha, _ = resolve_workspace_base_sha256(ws)

    if changed_files is not None:
        delta_bundle = proto.pack_delta_bundle(ws, changed_files, deleted_paths=[])
    else:
        pre_hashes = active.get("preWorkHashes") if isinstance(active.get("preWorkHashes"), dict) else {}
        if pre_hashes:
            cur_hashes = _scan_workspace_hashes(ws)
            c_paths = [rel for rel, h in cur_hashes.items() if pre_hashes.get(rel) != h]
            d_paths = [rel for rel in pre_hashes.keys() if rel not in cur_hashes]
            delta_bundle = proto.pack_delta_bundle(ws, c_paths, deleted_paths=d_paths)
        else:
            _, delta_bundle = compute_unpushed_delta_bundle(ws, scope_files=list(active.get("writes") or []))

    verdict_clamped, line_count = truncate_verdict_lines(verdict, MAX_VERDICT_LINES)
    inline_bundle, overlay_blob_id = _pack_encrypted_overlay(relay, pair_secret, admin_key, delta_bundle)
    stage_payload = {
        "kind": "mesh_slice_staged",
        "sliceId": sid,
        "workerId": worker_id,
        "ok": bool(ok),
        "verdict": verdict_clamped,
        "verdictLines": line_count,
        "baseSha256": bsha,
        "overlayBlobId": overlay_blob_id,
        "deltaBundle": inline_bundle,
        "stagedAtUtc": _utc_now(),
    }
    env_box = proto.encrypt_envelope(pair_secret, "mesh:slice_staged", stage_payload)
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/stage",
        headers,
        {
            "sliceId": sid,
            "workerId": worker_id,
            "leaseToken": ltok,
            "baseSha256": bsha,
            "ok": bool(ok),
            "verdictLines": line_count,
            "overlayBlobId": overlay_blob_id,
            "envelope": env_box,
        },
        timeout=20,
    )
    if st == 409:
        return {"ok": False, "status": 409, **(resp if isinstance(resp, dict) else {})}
    if st >= 400 or not isinstance(resp, dict) or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp}

    if claim_file.is_file():
        try:
            claim_file.unlink()
        except Exception:
            pass
    return {
        "ok": True,
        "sliceId": sid,
        "status": resp.get("status", "staged"),
        "waveDone": bool(resp.get("waveDone")),
        "stagedFiles": [f.get("path") for f in (delta_bundle.get("files") or [])],
        "verdictLines": line_count,
    }


def integrate_mesh_wave(
    relay: str,
    pair_secret: str,
    *,
    workspace: Path = REPO_ROOT,
    expected_base_sha256: str = "",
    slice_ids: list[str] | None = None,
    admin_key: str = "",
) -> dict[str, Any]:
    """Single-Integrator validation & application of staged Mode 2 slice delta bundles in topological order."""
    ws = Path(workspace).resolve()
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, status_resp = proto.http_json(
        "GET",
        f"{proto.validate_https_url(relay)}/v1/mesh/status",
        headers,
        timeout=15,
    )
    if st >= 400 or not isinstance(status_resp, dict) or not status_resp.get("ok"):
        return {"ok": False, "status": st, "error": status_resp}

    wave_base = str(status_resp.get("baseSha256") or "")
    if expected_base_sha256 and wave_base and expected_base_sha256.lower() != wave_base.lower():
        return {
            "ok": False,
            "status": 409,
            "reason": "base_sha_mismatch",
            "expectedBaseSha256": expected_base_sha256,
            "waveBaseSha256": wave_base,
        }

    staged_slices = [
        s
        for s in (status_resp.get("slices") or [])
        if isinstance(s, dict)
        and s.get("kind") == "slice"
        and s.get("status") == "staged"
        and (not slice_ids or s.get("sliceId") in slice_ids)
    ]
    if not staged_slices:
        return {"ok": False, "error": "No staged mesh slices ready for single-Integrator commit."}

    applied_slices: list[str] = []
    written_files: list[str] = []
    verdicts: dict[str, str] = {}

    for s in staged_slices:
        sid = str(s["sliceId"])
        res_obj = s.get("result") or {}
        s_base = str(res_obj.get("baseSha256") or s.get("baseSha256") or "")
        if wave_base and s_base and s_base.lower() != wave_base.lower():
            return {
                "ok": False,
                "status": 409,
                "reason": "base_sha_mismatch",
                "sliceId": sid,
                "expectedBaseSha256": wave_base,
                "sliceBaseSha256": s_base,
            }
        env_box = res_obj.get("envelope")
        if not isinstance(env_box, dict):
            return {"ok": False, "error": f"Staged slice '{sid}' missing v4 E2E envelope."}
        opened = proto.decrypt_envelope(pair_secret, "mesh:slice_staged", env_box)
        delta_bundle = _unpack_encrypted_overlay(
            relay,
            pair_secret,
            admin_key,
            opened,
            str(res_obj.get("overlayBlobId") or ""),
        )
        if delta_bundle.get("files") or delta_bundle.get("deleted"):
            app = proto.apply_delta_bundle(ws, delta_bundle, allow_delete=True)
            for wf in app.get("written") or []:
                if wf not in written_files:
                    written_files.append(wf)
        verdicts[sid] = str(opened.get("verdict") or "")
        applied_slices.append(sid)

    new_base_sha, _ = resolve_workspace_base_sha256(ws)
    int_st, int_resp = proto.http_json(
        "POST",
        f"{proto.validate_https_url(relay)}/v1/mesh/integrate",
        headers,
        {
            "baseSha256": wave_base,
            "sliceIds": applied_slices,
            "nextBaseSha256": new_base_sha,
        },
        timeout=20,
    )
    if int_st >= 400 or not isinstance(int_resp, dict) or not int_resp.get("ok"):
        return {"ok": False, "status": int_st, "error": int_resp}

    wave_done = bool(int_resp.get("waveDone"))
    _update_guard_mesh_signals(
        ws,
        mesh_active=None if wave_done else {"waveId": status_resp.get("waveId"), "baseSha256": new_base_sha},
        mesh_signal=f"MESH_SIGNAL|WAVE_DONE|wave={status_resp.get('waveId')}" if wave_done else "",
    )
    return {
        "ok": True,
        "waveId": status_resp.get("waveId"),
        "integratedSlices": applied_slices,
        "writtenFiles": written_files,
        "verdicts": verdicts,
        "waveDone": wave_done,
        "nextBaseSha256": new_base_sha,
    }


def fetch_mesh_status(
    relay: str,
    pair_secret: str,
    *,
    include_envelopes: bool = False,
    admin_key: str = "",
) -> dict[str, Any]:
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    q = "" if include_envelopes else "?envelopes=0"
    st, resp = proto.http_json("GET", f"{proto.validate_https_url(relay)}/v1/mesh/status{q}", headers, timeout=15)
    if st >= 400 or not isinstance(resp, dict):
        return {"ok": False, "status": st, "error": resp}
    return resp


def clear_mesh_state(relay: str, pair_secret: str, *, workspace: Path = REPO_ROOT, admin_key: str = "") -> dict[str, Any]:
    headers = proto.derive_agent_headers(pair_secret, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json("DELETE", f"{proto.validate_https_url(relay)}/v1/mesh/clear", headers, timeout=15)
    _update_guard_mesh_signals(workspace, subagent_job_pending=None, subagent_done=None, mesh_active=None, mesh_signal="")
    return resp if isinstance(resp, dict) else {"ok": False, "status": st}


def wait_for_mesh(
    relay: str,
    pair_secret: str,
    *,
    max_wait_sec: float = 90.0,
    poll_interval_sec: float = 15.0,
    max_idle_ticks: int = MAX_IDLE_TICKS_HARD_CAP,
    sleep_fn: Callable[[float], None] = time.sleep,
    admin_key: str = "",
) -> dict[str, Any]:
    """Optional bounded waiter clamped to `<=105s` and `<=4` idle ticks (Kill K4), halting immediately on completion."""
    clamped_wait = max(1.0, min(float(MAX_WAIT_SECONDS_HARD_CAP), float(max_wait_sec)))
    clamped_ticks = max(1, min(int(MAX_IDLE_TICKS_HARD_CAP), int(max_idle_ticks)))
    interval = max(0.05, min(30.0, float(poll_interval_sec)))

    t0 = time.monotonic()
    idle_ticks = 0
    last_state_sig = ""

    while True:
        status = fetch_mesh_status(relay, pair_secret, include_envelopes=False, admin_key=admin_key)
        if not status.get("ok"):
            return status
        wave_done = bool(status.get("waveDone"))
        staged_subagents = int(status.get("stagedSubagents") or 0)
        pending_subagents = int(status.get("pendingSubagents") or 0)
        if wave_done or (staged_subagents > 0 and pending_subagents == 0):
            return {
                "ok": True,
                "completed": True,
                "waveDone": wave_done,
                "stagedSubagents": staged_subagents,
                "idleTicks": idle_ticks,
                "elapsedSec": round(time.monotonic() - t0, 3),
                "status": status,
            }

        sig = json.dumps(
            [(s.get("sliceId"), s.get("status"), s.get("claimedBy")) for s in (status.get("slices") or [])],
            sort_keys=True,
        )
        if sig == last_state_sig:
            idle_ticks += 1
        else:
            last_state_sig = sig
            idle_ticks = 1

        elapsed = time.monotonic() - t0
        if idle_ticks >= clamped_ticks or (elapsed + interval) > clamped_wait:
            return {
                "ok": True,
                "completed": False,
                "haltedByKillK4": True,
                "idleTicks": idle_ticks,
                "maxIdleTicks": clamped_ticks,
                "elapsedSec": round(elapsed, 3),
                "maxWaitSec": clamped_wait,
                "userInstruction": 'Clean pause (Kill K4 zero-idle-burn guard): send "." when the secondary account finishes.',
                "status": status,
            }
        sleep_fn(interval)


# ==================== CLI ====================


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="W64 Cloudflare DO Multi-Account Subagent & Cooperative Mesh Engine")
    parser.add_argument("--url", default="")
    parser.add_argument("--pair-secret", default="")
    parser.add_argument("--admin-key", default="")
    parser.add_argument("--workspace", default=str(REPO_ROOT))

    sub = parser.add_subparsers(dest="mesh_action", required=True)

    p_sp = sub.add_parser("subagent-spawn", help="Mode 1: Spawn an on-demand cold-context subagent job w/ E2E diff overlay")
    p_sp.add_argument("--role", default="destroyer", help="Subagent role (destroyer|pole_a|pole_b|verifier|worker)")
    p_sp.add_argument("--prompt", required=True, help="Task instructions for the cold-context subagent")
    p_sp.add_argument("--title", default="")
    p_sp.add_argument("--job-id", default="")
    p_sp.add_argument("--writes", nargs="*", default=[])
    p_sp.add_argument("--reads", nargs="*", default=[])
    p_sp.add_argument("--no-overlay", action="store_true")
    p_sp.add_argument("--termux-only", action="store_true")

    p_wk = sub.add_parser("subagent-work", help="Mode 1: Claim pending subagent job in Account B & apply E2E overlay")
    p_wk.add_argument("--worker-id", default="aistudio-subagent-b")
    p_wk.add_argument("--role", default="")
    p_wk.add_argument("--job-id", default="")
    p_wk.add_argument("--no-apply-overlay", action="store_true")
    p_wk.add_argument("--termux-peer", action="store_true")

    p_cp = sub.add_parser("subagent-complete", help="Mode 1: Submit <=20L E2E verdict from Account B & restore readonly overlay")
    p_cp.add_argument("--job-id", default="")
    p_cp.add_argument("--worker-id", default="aistudio-subagent-b")
    p_cp.add_argument("--verdict", required=True, help="Concise <=20L subagent verdict")
    p_cp.add_argument("--failed", action="store_true")
    p_cp.add_argument("--lease-token", default="")
    p_cp.add_argument("--base-sha", default="")
    p_cp.add_argument("--keep-overlay", action="store_true")

    p_ap = sub.add_parser("subagent-apply", help="Mode 1: Ingest completed subagent verdict (& optional writes) in Account A")
    p_ap.add_argument("--job-id", default="")
    p_ap.add_argument("--no-apply-writes", action="store_true")

    p_pi = sub.add_parser("plan-init", help="Mode 2: Compile Blueprint SLICE_DAG into Cloudflare DO Cooperative Mesh")
    p_pi.add_argument("--blueprint", required=True, help="Path to Blueprint markdown file")
    p_pi.add_argument("--wave-id", default="", help="Optional wave prefix filter (e.g. W64)")
    p_pi.add_argument("--no-overlay", action="store_true")

    p_cl = sub.add_parser("claim", help="Mode 2: Atomically claim a ready mesh slice with disjoint file-write lease")
    p_cl.add_argument("--worker-id", default="aistudio-worker")
    p_cl.add_argument("--slice-id", default="")
    p_cl.add_argument("--role", default="")
    p_cl.add_argument("--no-apply-overlay", action="store_true")
    p_cl.add_argument("--termux-peer", action="store_true")

    p_hb = sub.add_parser("heartbeat", help="Renew active mesh slice or subagent lease (<=240s TTL)")
    p_hb.add_argument("--slice-id", default="")
    p_hb.add_argument("--lease-token", default="")
    p_hb.add_argument("--ttl", type=int, default=240)

    p_st = sub.add_parser("stage", help="Mode 2: Stage completed slice delta bundle E2E to Cloudflare DO")
    p_st.add_argument("--slice-id", default="")
    p_st.add_argument("--worker-id", default="aistudio-worker")
    p_st.add_argument("--lease-token", default="")
    p_st.add_argument("--base-sha", default="")
    p_st.add_argument("--verdict", default="SLICE_VERIFIED|PASS")
    p_st.add_argument("--files", nargs="*", default=None)
    p_st.add_argument("--failed", action="store_true")

    p_in = sub.add_parser("integrate", help="Mode 2: Single-Integrator verify baseSha256 & apply staged slice bundles")
    p_in.add_argument("--base-sha", default="")
    p_in.add_argument("--slices", nargs="*", default=None)

    sub.add_parser("status", help="Inspect active Cloudflare DO mesh & subagent queue state")
    sub.add_parser("clear", help="Clear Cloudflare DO mesh state")

    p_wt = sub.add_parser("wait", help="Optional bounded waiter (clamped <=105s, <=4 idle ticks per Kill K4)")
    p_wt.add_argument("--max-wait", type=float, default=90.0)
    p_wt.add_argument("--interval", type=float, default=15.0)
    p_wt.add_argument("--max-ticks", type=int, default=4)

    args = parser.parse_args(argv)
    auth = fr._try_resolve_remote_auth(args.url, args.pair_secret, args.admin_key)
    if not auth:
        print(json.dumps({"ok": False, "error": "No Cloudflare Hub relay/pairSecret available."}))
        return 2
    relay, secret, admin = auth
    ws = Path(args.workspace).expanduser().resolve()

    if args.mesh_action == "subagent-spawn":
        res = spawn_subagent(
            relay,
            secret,
            workspace=ws,
            role=args.role,
            prompt=args.prompt,
            title=args.title,
            writes=args.writes,
            reads=args.reads,
            job_id=args.job_id,
            include_overlay=not args.no_overlay,
            termux_only=args.termux_only,
            admin_key=admin,
        )
    elif args.mesh_action == "subagent-work":
        res = work_pending_subagent(
            relay,
            secret,
            workspace=ws,
            worker_id=args.worker_id,
            role=args.role,
            job_id=args.job_id,
            apply_overlay=not args.no_apply_overlay,
            is_termux_peer=args.termux_peer,
            admin_key=admin,
        )
    elif args.mesh_action == "subagent-complete":
        res = complete_subagent(
            relay,
            secret,
            workspace=ws,
            job_id=args.job_id,
            worker_id=args.worker_id,
            verdict=args.verdict,
            ok=not args.failed,
            lease_token=args.lease_token,
            base_sha256=args.base_sha,
            restore_overlay_if_readonly=not args.keep_overlay,
            admin_key=admin,
        )
    elif args.mesh_action == "subagent-apply":
        res = apply_subagent_result(
            relay,
            secret,
            workspace=ws,
            job_id=args.job_id,
            apply_writes=not args.no_apply_writes,
            admin_key=admin,
        )
    elif args.mesh_action == "plan-init":
        res = init_mesh_plan(
            relay,
            secret,
            workspace=ws,
            blueprint_path=Path(args.blueprint),
            wave_id=args.wave_id,
            include_overlay=not args.no_overlay,
            admin_key=admin,
        )
    elif args.mesh_action == "claim":
        res = claim_mesh_slice(
            relay,
            secret,
            workspace=ws,
            worker_id=args.worker_id,
            slice_id=args.slice_id,
            role=args.role,
            apply_overlay=not args.no_apply_overlay,
            is_termux_peer=args.termux_peer,
            admin_key=admin,
        )
    elif args.mesh_action == "heartbeat":
        res = heartbeat_mesh_lease(
            relay,
            secret,
            workspace=ws,
            slice_id=args.slice_id,
            lease_token=args.lease_token,
            ttl_sec=args.ttl,
            admin_key=admin,
        )
    elif args.mesh_action == "stage":
        res = stage_mesh_slice(
            relay,
            secret,
            workspace=ws,
            slice_id=args.slice_id,
            worker_id=args.worker_id,
            lease_token=args.lease_token,
            base_sha256=args.base_sha,
            verdict=args.verdict,
            changed_files=args.files,
            ok=not args.failed,
            admin_key=admin,
        )
    elif args.mesh_action == "integrate":
        res = integrate_mesh_wave(
            relay,
            secret,
            workspace=ws,
            expected_base_sha256=args.base_sha,
            slice_ids=args.slices,
            admin_key=admin,
        )
    elif args.mesh_action == "status":
        res = fetch_mesh_status(relay, secret, include_envelopes=False, admin_key=admin)
    elif args.mesh_action == "clear":
        res = clear_mesh_state(relay, secret, workspace=ws, admin_key=admin)
    elif args.mesh_action == "wait":
        res = wait_for_mesh(
            relay,
            secret,
            max_wait_sec=args.max_wait,
            poll_interval_sec=args.interval,
            max_idle_ticks=args.max_ticks,
            admin_key=admin,
        )
    else:
        raise SystemExit(f"Unknown mesh action: {args.mesh_action}")

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
