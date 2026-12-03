#!/usr/bin/env python3
"""Universal Hookless Multi-Host Workflow Compatibility Layer (DFP v2.26.0, stdlib-only).

Brings deterministic Antigravity hook parity (`SessionStart` + `PreInvocation` +
`PreToolUse` + `PostToolUse` + `Stop` + Adversarial QA Gate) to hookless, gitless,
single-agent environments (e.g. `ai-studio-cloud`, `ci-runner`, `local-ide`) via two
compact turn-bracket commands:

  1. `plan_tool.py preflight --prompt "<goal>"`
     - Detects host & honest capability profile (`has_native_hooks`, `has_subagents`,
       `execution_mode`).
     - Captures a fast (`<=150ms`) out-of-workspace gitless turn snapshot
       (`/tmp/.dfp_turn_state/<ws_sha12>/`) with content-addressed text blobs (`0` repo files).
     - Runs complexity triage, blueprint match & format recommendation, pending
       `EXTRA_REQUESTS.md` check, and `<=4` domain-scoped `BUILD_LESSONS.md` traps.

  2. `plan_tool.py postflight [--prompt "..."] [--summary "..."] [--next "..."]`
     - Computes exact 3-way turn delta (`created`, `modified`, `deleted`) and exact
       `difflib` added-line hunks `(line_no, text)` without requiring `.git`.
     - Runs deterministic T0/T1 static checks (`verify_universal.run_static_checks` with
       `added_lines_override`), Blueprint-First & strict `>=85/100` blueprint lint gate,
       frozen regression contracts (`qa_gate`), optional project `co_evolve.py --check`,
       meta-governance (`gov-audit`), token-tax budget (`token-audit`), pending
       `EXTRA_REQUESTS.md` hard gate, and auto-triggered plugin tests.
     - Emits an honest single-thread Cold-Pass Adversarial Diff Critique packet
       (`ADVERSARIAL_SELF_REVIEW|`), self-evolution scope (`EVOLVE_SCOPE|`), and
       host-adapted ship command (`SHIP_CMD|`).
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

SCRIPTS_DIR = Path(__file__).resolve().parent
HOOKS_DIR = SCRIPTS_DIR.parent / "hooks"
for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import aistudio_guard_core  # noqa: E402
import blueprint_engine  # noqa: E402
import blueprint_hub  # noqa: E402
import coherence_engine  # noqa: E402
import complexity_triage  # noqa: E402
import host_context  # noqa: E402
import meta_governance  # noqa: E402
import qa_gate  # noqa: E402
import repo_map  # noqa: E402
import self_evolve  # noqa: E402
import token_governor  # noqa: E402
import verify_universal  # noqa: E402
from planner_state import (  # noqa: E402
    get_pending_extra_requests,
    load_project_profile_with_warnings,
    resolve_plugin_root,
)
from schema_migrations import resolve_adversarial_qa_config, resolve_blueprint_config  # noqa: E402

MAX_SNAPSHOT_TEXT_BYTES = 512 * 1024
SNAPSHOT_SKIP_DIRS = frozenset(verify_universal.SKIP_DISCOVERY_DIRS) | frozenset({
    ".aistudio",
    ".playwright-cli",
    ".pytest_cache",
    ".mypy_cache",
    ".tox",
    ".ruff_cache",
})
SNAPSHOT_TEXT_EXTS = frozenset({
    ".py", ".cs", ".csproj", ".c", ".cpp", ".h", ".hpp",
    ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".kt", ".kts", ".java", ".go", ".rs", ".rb", ".php", ".swift",
    ".json", ".xml", ".yml", ".yaml", ".toml", ".ini", ".cfg",
    ".sh", ".bash", ".zsh", ".ps1", ".md", ".txt", ".rules", ".sql",
    ".html", ".css", ".scss",
})
CODE_EXTS_FOR_BP_GATE = frozenset({
    ".py", ".cs", ".csproj", ".c", ".cpp", ".h", ".hpp",
    ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".kt", ".kts", ".java", ".go", ".rs", ".rb", ".php", ".swift", ".sh",
})


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _state_dir_for(repo: Path, env: Mapping[str, str] | None = None) -> Path:
    e = env if env is not None else os.environ
    override = str(e.get("DFP_TURN_STATE_DIR") or "").strip()
    ws_hash = hashlib.sha256(str(repo.resolve()).encode("utf-8")).hexdigest()[:12]
    if override:
        return Path(override).expanduser().resolve() / ws_hash
    return Path(tempfile.gettempdir()) / ".dfp_turn_state" / ws_hash


def _is_snapshot_candidate(rel_posix: str, filename: str) -> bool:
    low = filename.lower()
    if low.endswith((".pyc", ".pyo")) or low.endswith(verify_universal.BINARY_EXTS):
        return False
    if low in ("dockerfile", "makefile", "justfile", ".gitignore", ".env.example"):
        return True
    ext = Path(low).suffix
    return ext in SNAPSHOT_TEXT_EXTS


def _scan_workspace_entries(repo: Path) -> dict[str, dict[str, Any]]:
    """Fast stat-first scan of workspace text/code/config/doc files."""
    entries: dict[str, dict[str, Any]] = {}
    root_path = repo.resolve()
    for cur_root, dirs, filenames in os.walk(root_path, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in SNAPSHOT_SKIP_DIRS)
        rel_dir = "" if Path(cur_root) == root_path else Path(cur_root).relative_to(root_path).as_posix()
        for fn in sorted(filenames):
            rel = fn if not rel_dir else f"{rel_dir}/{fn}"
            if not _is_snapshot_candidate(rel, fn):
                continue
            full = Path(cur_root) / fn
            try:
                if full.is_symlink() or not full.is_file():
                    continue
                st = full.stat()
            except OSError:
                continue
            entries[rel] = {
                "size": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
                "track_text": st.st_size <= MAX_SNAPSHOT_TEXT_BYTES,
            }
    return entries


def _hash_and_cache_blob(full: Path, blobs_dir: Path, *, write_blob: bool) -> str:
    data = full.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if write_blob and len(data) <= MAX_SNAPSHOT_TEXT_BYTES:
        blob_path = blobs_dir / f"{digest[:16]}.bin"
        if not blob_path.is_file():
            try:
                blob_path.write_bytes(data)
            except OSError:
                pass
    return digest


def capture_turn_snapshot(
    repo: Path,
    *,
    prompt: str = "",
    tier: int = 0,
    domains: list[str] | None = None,
    host_info: dict[str, Any] | None = None,
    recommended_format: str = "none",
    skip_blueprint: bool = False,
    keep_snapshot: bool = False,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Capture an out-of-workspace baseline snapshot & turn metadata (`<=150ms` typical)."""
    t0 = time.monotonic()
    repo_root = Path(repo).resolve()
    state_dir = _state_dir_for(repo_root, env=env)
    blobs_dir = state_dir / "blobs"
    snap_file = state_dir / "snapshot.json"
    meta_file = state_dir / "turn_meta.json"
    state_dir.mkdir(parents=True, exist_ok=True)
    blobs_dir.mkdir(parents=True, exist_ok=True)

    has_git = (repo_root / ".git").exists()
    reused = False
    file_count = 0

    if keep_snapshot and snap_file.is_file():
        try:
            old_snap = json.loads(snap_file.read_text(encoding="utf-8"))
            file_count = len(old_snap.get("files") or {})
            reused = True
        except Exception:
            reused = False

    if not reused:
        prev_files: dict[str, dict[str, Any]] = {}
        if snap_file.is_file():
            try:
                prev_raw = json.loads(snap_file.read_text(encoding="utf-8"))
                if isinstance(prev_raw.get("files"), dict):
                    prev_files = prev_raw["files"]
            except Exception:
                prev_files = {}

        scanned = _scan_workspace_entries(repo_root)
        manifest: dict[str, dict[str, Any]] = {}
        for rel, meta in scanned.items():
            prev = prev_files.get(rel)
            if (
                prev
                and prev.get("size") == meta["size"]
                and prev.get("mtime_ns") == meta["mtime_ns"]
                and prev.get("sha256")
            ):
                sha = str(prev["sha256"])
                if meta["track_text"] and not (blobs_dir / f"{sha[:16]}.bin").is_file():
                    sha = _hash_and_cache_blob(repo_root / rel, blobs_dir, write_blob=True)
            else:
                try:
                    sha = _hash_and_cache_blob(repo_root / rel, blobs_dir, write_blob=bool(meta["track_text"]))
                except OSError:
                    continue
            manifest[rel] = {
                "size": meta["size"],
                "mtime_ns": meta["mtime_ns"],
                "sha256": sha,
                "track_text": bool(meta["track_text"]),
            }
        file_count = len(manifest)
        snap_payload = {
            "version": 1,
            "captured_at_utc": _utc_now(),
            "repo": str(repo_root),
            "has_git": has_git,
            "files": manifest,
        }
        tmp_snap = snap_file.with_name(f".snapshot.tmp.{os.getpid()}")
        tmp_snap.write_text(json.dumps(snap_payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_snap, snap_file)

    turn_meta = {
        "version": 1,
        "updated_at_utc": _utc_now(),
        "prompt": str(prompt or "").strip(),
        "tier": int(tier),
        "domains": list(domains or []),
        "host_id": str((host_info or {}).get("host_id") or ""),
        "execution_mode": str((host_info or {}).get("execution_mode") or ""),
        "recommended_format": str(recommended_format or "none"),
        "skip_blueprint": bool(skip_blueprint),
    }
    tmp_meta = meta_file.with_name(f".turn_meta.tmp.{os.getpid()}")
    tmp_meta.write_text(json.dumps(turn_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_meta, meta_file)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "state_dir": str(state_dir),
        "snapshot_file": str(snap_file),
        "files_indexed": file_count,
        "reused": reused,
        "elapsed_ms": elapsed_ms,
    }


def _load_turn_meta(repo: Path, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    meta_file = _state_dir_for(repo, env=env) / "turn_meta.json"
    if not meta_file.is_file():
        return {}
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _compute_difflib_added_lines(old_lines: list[str], new_lines: list[str]) -> tuple[list[tuple[int, str]], int]:
    added: list[tuple[int, str]] = []
    removed_count = 0
    sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("insert", "replace"):
            for idx in range(j1, j2):
                added.append((idx + 1, new_lines[idx]))
        if tag in ("delete", "replace"):
            removed_count += max(0, i2 - i1)
    return added, removed_count


def _compute_git_turn_diff(repo: Path) -> dict[str, Any]:
    t0 = time.monotonic()
    res = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "-uall"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            if len(line) < 4:
                continue
            code = line[:2]
            path_part = line[3:].strip()
            if " -> " in path_part:
                path_part = path_part.split(" -> ", 1)[1].strip()
            rel = path_part.strip('"').replace("\\", "/")
            if not rel:
                continue
            if code == "??" or "A" in code:
                created.append(rel)
            elif "D" in code and not (repo / rel).exists():
                deleted.append(rel)
            else:
                modified.append(rel)

    created = sorted(set(created))
    modified = sorted(set(modified) - set(created))
    deleted = sorted(set(deleted))
    changed_files = sorted(set(created + modified))
    added_lines: dict[str, list[tuple[int, str]]] = {}
    file_stats: dict[str, dict[str, int]] = {}
    for rel in changed_files:
        al = verify_universal.get_added_lines(repo, rel)
        added_lines[rel] = al
        file_stats[rel] = {"added": len(al), "removed": 0}
    return {
        "snapshot_present": True,
        "diff_source": "git",
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "changed_files": changed_files,
        "all_touched": sorted(set(changed_files + deleted)),
        "added_lines": added_lines,
        "file_stats": file_stats,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def compute_turn_diff(
    repo: Path,
    *,
    env: Mapping[str, str] | None = None,
    prefer_snapshot: bool = False,
) -> dict[str, Any]:
    """Compute exact 3-way turn delta & added-line hunks via git, gitless turn snapshot, or GitHub-HEAD SHA cache."""
    repo_root = Path(repo).resolve()
    if (repo_root / ".git").exists() and not prefer_snapshot:
        return _compute_git_turn_diff(repo_root)

    t0 = time.monotonic()
    state_dir = _state_dir_for(repo_root, env=env)
    snap_file = state_dir / "snapshot.json"
    blobs_dir = state_dir / "blobs"
    if not snap_file.is_file():
        gh_diff = aistudio_guard_core.compute_github_head_diff(repo_root, env=env)
        if gh_diff is not None:
            return gh_diff
        return {
            "snapshot_present": False,
            "diff_source": "fallback_no_snapshot",
            "created": [],
            "modified": [],
            "deleted": [],
            "changed_files": [],
            "all_touched": [],
            "added_lines": {},
            "file_stats": {},
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    try:
        snap_data = json.loads(snap_file.read_text(encoding="utf-8"))
        baseline: dict[str, dict[str, Any]] = snap_data.get("files") if isinstance(snap_data.get("files"), dict) else {}
    except Exception:
        gh_diff = aistudio_guard_core.compute_github_head_diff(repo_root, env=env)
        if gh_diff is not None:
            return gh_diff
        return {
            "snapshot_present": False,
            "diff_source": "fallback_corrupt_snapshot",
            "created": [],
            "modified": [],
            "deleted": [],
            "changed_files": [],
            "all_touched": [],
            "added_lines": {},
            "file_stats": {},
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    current = _scan_workspace_entries(repo_root)
    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    added_lines: dict[str, list[tuple[int, str]]] = {}
    file_stats: dict[str, dict[str, int]] = {}

    for rel in sorted(baseline.keys() - current.keys()):
        deleted.append(rel)

    for rel in sorted(current.keys() - baseline.keys()):
        created.append(rel)
        full = repo_root / rel
        if current[rel]["track_text"] and full.is_file():
            new_lines = full.read_text(encoding="utf-8", errors="ignore").splitlines()
            added_lines[rel] = [(i, ln) for i, ln in enumerate(new_lines, start=1)]
            file_stats[rel] = {"added": len(new_lines), "removed": 0}
        else:
            added_lines[rel] = []
            file_stats[rel] = {"added": 0, "removed": 0}

    for rel in sorted(current.keys() & baseline.keys()):
        cur_m = current[rel]
        base_m = baseline[rel]
        if cur_m["size"] == base_m.get("size") and cur_m["mtime_ns"] == base_m.get("mtime_ns"):
            continue
        full = repo_root / rel
        try:
            new_bytes = full.read_bytes()
        except OSError:
            continue
        new_sha = hashlib.sha256(new_bytes).hexdigest()
        old_sha = str(base_m.get("sha256") or "")
        if new_sha == old_sha:
            continue
        modified.append(rel)
        if cur_m["track_text"]:
            new_lines = new_bytes.decode("utf-8", errors="ignore").splitlines()
            blob_path = blobs_dir / f"{old_sha[:16]}.bin"
            if old_sha and blob_path.is_file():
                old_lines = blob_path.read_bytes().decode("utf-8", errors="ignore").splitlines()
                al, rem_cnt = _compute_difflib_added_lines(old_lines, new_lines)
                added_lines[rel] = al
                file_stats[rel] = {"added": len(al), "removed": rem_cnt}
            else:
                added_lines[rel] = [(i, ln) for i, ln in enumerate(new_lines, start=1)]
                file_stats[rel] = {"added": len(new_lines), "removed": 0}
        else:
            added_lines[rel] = []
            file_stats[rel] = {"added": 0, "removed": 0}

    changed_files = sorted(set(created + modified))
    return {
        "snapshot_present": True,
        "diff_source": "turn_snapshot",
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "changed_files": changed_files,
        "all_touched": sorted(set(changed_files + deleted)),
        "added_lines": added_lines,
        "file_stats": file_stats,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def _extract_domain_lessons(repo: Path, domains: list[str], max_items: int = 4) -> list[str]:
    """Read up to `max_items` compact lesson titles from `.agents/docs/BUILD_LESSONS.md`."""
    lessons_path = repo / ".agents" / "docs" / "BUILD_LESSONS.md"
    if not lessons_path.is_file():
        return []
    text = lessons_path.read_text(encoding="utf-8", errors="ignore")
    dom_tokens = {d.lower() for d in domains if d}

    # Prefer structured `### <ID>: <Title>` headings when present.
    headings: list[str] = []
    for raw in text.splitlines():
        ln = raw.strip()
        if ln.startswith("### "):
            title = ln[4:].strip()
            if len(title) >= 8:
                headings.append(title[:130] + ("..." if len(title) > 130 else ""))
    if headings:
        matched_h = [h for h in headings if dom_tokens and any(tok in h.lower() for tok in dom_tokens)]
        picked = matched_h[:max_items]
        for h in headings:
            if len(picked) >= max_items:
                break
            if h not in picked:
                picked.append(h)
        return picked[:max_items]

    # Fallback for flat bullet-list BUILD_LESSONS.md formats.
    matched: list[str] = []
    fallback: list[str] = []
    for raw in text.splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#") or ln.startswith(">"):
            continue
        if not (ln.startswith("- ") or ln.startswith("* ") or re.match(r"^\d+\.\s", ln) or "|" in ln):
            continue
        clean = re.sub(r"^[-*\d.\s]+", "", ln).strip()
        if len(clean) < 12 or re.match(r"^`(?:Category|Codes|Keywords|Status|Severity)`:", clean):
            continue
        snippet = clean[:130] + ("..." if len(clean) > 130 else "")
        low = clean.lower()
        if dom_tokens and any(tok in low for tok in dom_tokens):
            matched.append(snippet)
        elif len(fallback) < max_items:
            fallback.append(snippet)
        if len(matched) >= max_items:
            break
    return (matched or fallback)[:max_items]


def _extract_prompt_large_files_map(repo_root: Path, prompt: str, profile: dict[str, Any]) -> list[str]:
    """Emit compact [LARGE_FILES_MAP] hints when prompt references large/monolith files (>=400L)."""
    if not prompt:
        return []
    candidates: list[str] = []
    cw = profile.get("code_weight_limits")
    if isinstance(cw, dict) and isinstance(cw.get("monolith_baseline"), dict):
        for rel in cw["monolith_baseline"]:
            if Path(rel).name.lower() in prompt.lower() or rel.lower() in prompt.lower():
                candidates.append(str(rel))
    for m in re.finditer(r"([A-Za-z0-9_./-]+\.(?:py|cs|c|cpp|mjs|js|ts|tsx))", prompt):
        tok = m.group(1).strip().lstrip("./")
        if (repo_root / tok).is_file() and tok not in candidates:
            candidates.append(tok)
    lines: list[str] = []
    for rel in candidates[:2]:
        full = repo_root / rel
        if not full.is_file():
            continue
        try:
            text = full.read_text(encoding="utf-8", errors="ignore")
            total_lines = len(text.splitlines())
            if total_lines < 400:
                continue
            syms = repo_map.extract_file_symbols(full, max_symbols=10)
            lines.append(
                f"[LARGE_FILES_MAP] {rel} ({total_lines}L): {', '.join(syms[:8])} -> use `plan_tool.py map {rel}` or `plan_tool.py read {rel} --symbol <Name>`"
            )
        except OSError:
            continue
    return lines


def run_preflight(
    repo: Path,
    *,
    prompt: str = "",
    skip_blueprint: bool = False,
    keep_snapshot: bool = False,
    env: Mapping[str, str] | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """1-shot hookless pre-edit rail: host + snapshot + triage + blueprint match + lessons (`<=22L`)."""
    t0 = time.monotonic()
    repo_root = Path(repo).resolve()
    prof = profile if isinstance(profile, dict) else load_project_profile_with_warnings(repo_root)[0]
    host = host_context.detect_host(repo_root, env=env)
    caps = host["capabilities"]

    clean_prompt = str(prompt or "").strip()
    triage = complexity_triage.analyze_prompt(clean_prompt, repo_root) if clean_prompt else {
        "tier": 0,
        "tier_name": "T0-Direct",
        "domains": ["software"],
        "is_read_only": True,
        "recommended_format": "none",
        "blueprint_opt_out": False,
    }
    tier = int(triage.get("tier") or 0)
    domains = list(triage.get("domains") or []) or ["software"]
    bp_opt_out = bool(skip_blueprint or triage.get("blueprint_opt_out"))
    bp_cls = blueprint_engine.classify_blueprint_request(clean_prompt or "maintenance", profile=prof, repo_root=repo_root)
    rec_fmt = "none" if (tier == 0 or bp_opt_out) else str(bp_cls.get("recommended_format") or "compact")

    snap = capture_turn_snapshot(
        repo_root,
        prompt=clean_prompt,
        tier=tier,
        domains=domains,
        host_info=host,
        recommended_format=rec_fmt,
        skip_blueprint=bp_opt_out,
        keep_snapshot=keep_snapshot,
        env=env,
    )

    matches_data = blueprint_hub.match_blueprints(clean_prompt, repo_root, profile=prof) if clean_prompt else {"matches": []}
    top_matches = list(matches_data.get("matches") or [])[:2]
    extra_rel, pending_extra = get_pending_extra_requests(repo_root, prof)
    lessons = _extract_domain_lessons(repo_root, domains, max_items=3)

    # Persistent AI Studio hook state & session_injected_keys dedup (W63.1)
    ai_state = aistudio_guard_core.load_aistudio_state(repo_root, env=env)
    ai_state["turn_count"] = int(ai_state.get("turn_count") or 0) + 1
    injected = set(ai_state.get("session_injected_keys") or [])
    dom_key = f"lessons:{','.join(sorted(domains[:3]))}"
    already_injected_lessons = dom_key in injected
    injected.add(dom_key)
    injected.add("adapt_header")
    ai_state["session_injected_keys"] = sorted(injected)
    aistudio_guard_core.save_aistudio_state(repo_root, ai_state, env=env, sync_do=False)

    if caps["has_native_hooks"] and caps["has_subagents"]:
        adapt_line = "ADAPT|hooks=native|subagents=native|rail=optional_parity"
    else:
        adapt_line = "ADAPT|hooks=hookless_2rail(preflight->edit->postflight)|subagents=unavailable->inline_cold_pass_critique"

    bp_required = bool(tier >= 1 and not bp_opt_out and resolve_blueprint_config(prof).get("require_by_default", True))
    if top_matches:
        tm = top_matches[0]
        bp_line = f"BLUEPRINT|required={int(bp_required)}|rec_fmt={rec_fmt}|match={tm['id']}({tm.get('overlap_ratio', 0):.2f},{tm.get('status', '?')})->amend_before_new"
    else:
        bp_line = f"BLUEPRINT|required={int(bp_required)}|rec_fmt={rec_fmt}|door={bp_cls.get('door_type', '2-way')}|match=none"

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    lines = [
        f"PREFLIGHT|OK|host={host['host_id']}|mode={host['execution_mode']}|git={int(caps['has_git'])}|snap_files={snap['files_indexed']}|turn={ai_state['turn_count']}|ms={elapsed_ms}",
        f"TRIAGE|tier=T{tier}({triage.get('tier_name', '')})|domains={','.join(domains[:4])}|read_only={int(bool(triage.get('is_read_only')))}",
        bp_line,
    ]
    if not already_injected_lessons:
        lines.append(adapt_line)
    if pending_extra:
        lines.append(f"EXTRA_REQUESTS|PENDING={len(pending_extra)}|{extra_rel}|first={pending_extra[0][:80]}")
    if not already_injected_lessons:
        for idx, lsn in enumerate(lessons, 1):
            lines.append(f"LESSON_{idx}|{lsn}")
    large_map_lines = _extract_prompt_large_files_map(repo_root, clean_prompt, prof)
    lines.extend(large_map_lines)
    lines.extend(aistudio_guard_core.format_cli_piggyback_lines(repo_root, env=env, max_lines=3))
    lines.append(
        "NEXT|1.Author/lint BP_*.md (>=85/100) if required -> 2.Edit -> 3.Run `plan_tool.py postflight` -> 4.Ship"
    )

    return {
        "ok": True,
        "elapsed_ms": elapsed_ms,
        "host": host,
        "snapshot": snap,
        "turn_count": ai_state["turn_count"],
        "deduped_lessons": already_injected_lessons,
        "triage": {
            "tier": tier,
            "tier_name": triage.get("tier_name", ""),
            "domains": domains,
            "is_read_only": bool(triage.get("is_read_only")),
        },
        "blueprint": {
            "required": bp_required,
            "recommended_format": rec_fmt,
            "door_type": bp_cls.get("door_type", "2-way"),
            "top_matches": top_matches,
        },
        "pending_extra_requests": pending_extra,
        "lessons": lessons,
        "large_files_map": large_map_lines,
        "lines": lines,
    }


def _is_code_file(rel: str) -> bool:
    norm = rel.replace("\\", "/").lstrip("./")
    if norm.startswith(".agents/docs/"):
        return False
    return Path(norm).suffix.lower() in CODE_EXTS_FOR_BP_GATE


def _check_blueprint_first_gate(
    repo: Path,
    changed_files: list[str],
    *,
    prompt: str,
    tier: int,
    skip_blueprint: bool,
    profile: dict[str, Any],
    fails: list[str],
    warns: list[str],
) -> dict[str, Any]:
    """Post-edit hookless equivalent of PreToolUse Blueprint-First gate + strict lint."""
    bp_cfg = resolve_blueprint_config(profile)
    min_score = int(bp_cfg.get("min_score") or 85)
    touched_bps = [
        f for f in changed_files
        if f.lower().endswith(".md") and (Path(f).name.startswith("BP_") or "/blueprints/" in f.replace("\\", "/"))
    ]
    linted: list[dict[str, Any]] = []
    for bp_rel in touched_bps:
        bp_path = repo / bp_rel
        if not bp_path.is_file():
            continue
        res = blueprint_engine.lint_blueprint(bp_path, strict=True, profile=profile)
        linted.append({"path": bp_rel, "score": res.get("score", 0), "passed": bool(res.get("passed"))})
        if not res.get("passed") or int(res.get("score") or 0) < min_score:
            top_iss = "; ".join(list(res.get("issues") or [])[:3])
            fails.append(f"BLUEPRINT_LINT|`{bp_rel}` failed strict lint ({res.get('score', 0)}/100 < {min_score}): {top_iss}")

    code_files = [f for f in changed_files if _is_code_file(f)]
    gate_checked = False
    if (
        not skip_blueprint
        and bp_cfg.get("require_by_default", True)
        and code_files
        and (tier >= 2 or (tier >= 1 and len(code_files) >= 2))
    ):
        gate_checked = True
        has_valid_bp = bool(touched_bps)
        if not has_valid_bp and prompt:
            matches = blueprint_hub.match_blueprints(prompt, repo, profile=profile).get("matches") or []
            if matches:
                has_valid_bp = True
        if not has_valid_bp:
            # Also allow any non-DONE blueprint modified or explicitly active in blueprints dir if prompt was omitted
            active_bps = [
                it for it in blueprint_engine.list_blueprints(repo, profile=profile, strict=False, include_details=False)
                if not str(it.get("status") or "").upper().startswith(("DONE", "ARCHIVED", "SUPERSEDED"))
            ]
            if not active_bps:
                fails.append(
                    f"BLUEPRINT_FIRST|T{tier} code change ({len(code_files)} file(s)) without active/matched SOTA blueprint "
                    "(author & lint BP_*.md >=85/100 or pass --skip-blueprint if explicitly opted out)."
                )
            elif prompt:
                warns.append(
                    f"BLUEPRINT_FIRST|No blueprint matched turn prompt directly ({len(active_bps)} active BP(s) exist); verify blueprint coverage."
                )
    return {"checked": gate_checked, "touched_blueprints": linted, "code_files": len(code_files)}


def _run_optional_project_co_evolve(repo: Path, fails: list[str]) -> dict[str, Any]:
    script = repo / ".agents" / "scripts" / "co_evolve.py"
    if not script.is_file():
        return {"ran": False, "ok": True, "summary": "SKIP|not_present"}
    try:
        res = subprocess.run(
            [sys.executable, "-B", str(script), "--check"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        out = (res.stdout or res.stderr or "").strip().splitlines()
        head = out[0] if out else f"rc={res.returncode}"
        if res.returncode != 0:
            fails.append(f"CO_EVOLVE|{head}")
            return {"ran": True, "ok": False, "summary": head}
        return {"ran": True, "ok": True, "summary": head}
    except Exception as exc:
        fails.append(f"CO_EVOLVE|error={exc}")
        return {"ran": True, "ok": False, "summary": f"error={exc}"}


def _build_adversarial_self_review(
    diff: dict[str, Any],
    host: dict[str, Any],
    profile: dict[str, Any],
) -> list[str]:
    qa_cfg = resolve_adversarial_qa_config(profile)
    stats = diff.get("file_stats") or {}
    hunk_parts: list[str] = []
    for rel in (diff.get("changed_files") or [])[:6]:
        st = stats.get(rel) or {}
        hunk_parts.append(f"{rel}(+{st.get('added', 0)}/-{st.get('removed', 0)})")
    if len(diff.get("changed_files") or []) > 6:
        hunk_parts.append(f"+{len(diff['changed_files']) - 6}_more")
    mode_tag = "single_thread_cold_pass" if not host["capabilities"]["has_subagents"] else "subagent_or_inline"
    return [
        f"ADVERSARIAL_SELF_REVIEW|mode={mode_tag}|targets={','.join(hunk_parts) or 'none'}|gate=CRIT<={qa_cfg['max_critical']},HIGH<={qa_cfg['max_high']},GEOM<={qa_cfg['max_geom']},CONTRACTS_FAIL<={qa_cfg['max_contracts_failed']}",
        "  CHECK_1|Boundary/Null/Edge: inspect every added hunk for unguarded None/empty/missing-file/timeout paths.",
        "  CHECK_2|State/Rollback: verify missing-snapshot, restart, or partial-failure paths cannot silently PASS.",
        "  CHECK_3|1-Bug=1-Test: ensure every newly fixed bug has a deterministic test or frozen regression contract.",
    ]


def _build_ship_command(repo: Path, host: dict[str, Any], next_act: str) -> str:
    safe_next = (next_act or "continue next wave").replace('"', "'")
    if host["is_cloud"] and (repo / ".agents" / "scripts" / "omni_agent.py").is_file():
        return (
            f'python3 -B .agents/scripts/omni_agent.py ship --commit "<summary>" '
            f'--sync-deletes --auto-skip-ci --next "{safe_next}"'
        )
    if host["capabilities"]["has_git"]:
        return 'git add -A && git commit -m "<summary>" && git push'
    return 'python3 -B .agents/plugins/dynamic-fractal-planner/scripts/plan_tool.py closeout --summary "<summary>" --next "' + safe_next + '"'


def _load_real_prior_texts(
    repo_root: Path,
    diff: Mapping[str, Any],
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Load real prior baseline file contents for modified files (never synthesize from current lines)."""
    prior_texts: dict[str, str] = {}
    created_set = set(diff.get("created") or [])
    changed_files = list(diff.get("changed_files") or [])
    diff_source = str(diff.get("diff_source") or "")

    snap_files: dict[str, Any] = {}
    blobs_dir: Path | None = None
    if diff_source == "turn_snapshot":
        state_dir = _state_dir_for(repo_root, env=env)
        snap_file = state_dir / "snapshot.json"
        blobs_dir = state_dir / "blobs"
        if snap_file.is_file():
            try:
                snap_data = json.loads(snap_file.read_text(encoding="utf-8"))
                if isinstance(snap_data.get("files"), dict):
                    snap_files = snap_data["files"]
            except Exception:
                snap_files = {}

    for rel in changed_files:
        if rel in created_set:
            continue
        prior_txt: str | None = None
        if diff_source == "turn_snapshot":
            old_sha = str((snap_files.get(rel) or {}).get("sha256") or "")
            if old_sha and blobs_dir is not None:
                blob_path = blobs_dir / f"{old_sha[:16]}.bin"
                if blob_path.is_file():
                    try:
                        raw_b = blob_path.read_bytes()
                        if len(raw_b) <= aistudio_guard_core.MAX_TEXT_GUARD_BYTES:
                            prior_txt = raw_b.decode("utf-8", errors="ignore")
                    except OSError:
                        prior_txt = None
            if prior_txt is None:
                prior_txt = aistudio_guard_core.load_undo_baseline_text(repo_root, rel, env=env)
        elif diff_source == "git":
            try:
                res = subprocess.run(
                    ["git", "-C", str(repo_root), "show", f"HEAD:{rel}"],
                    capture_output=True,
                    text=True,
                    errors="ignore",
                    timeout=5,
                    check=False,
                )
                if res.returncode == 0:
                    prior_txt = res.stdout
            except Exception:
                prior_txt = None
            if prior_txt is None:
                prior_txt = aistudio_guard_core.load_undo_baseline_text(repo_root, rel, env=env)
        else:
            prior_txt = aistudio_guard_core.load_undo_baseline_text(repo_root, rel, env=env)

        if prior_txt is not None:
            prior_texts[rel] = prior_txt

    return prior_texts


def run_postflight(
    repo: Path,
    *,
    prompt: str = "",
    summary: str = "",
    next_act: str = "",
    roadmap: str = "",
    wave: str = "",
    skip_blueprint: bool = False,
    do_sync: bool = True,
    run_build: bool = False,
    run_plugin_tests_flag: bool = True,
    clear_snapshot: bool = False,
    clear_verify_flags: bool = True,
    prefer_snapshot: bool = False,
    env: Mapping[str, str] | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """1-shot hookless post-edit rail: diff + sync + static + BP + QA + co_evolve + gov + token + review + ship."""
    t0 = time.monotonic()
    repo_root = Path(repo).resolve()
    prof, prof_warns = load_project_profile_with_warnings(repo_root) if profile is None else (profile, [])
    host = host_context.detect_host(repo_root, env=env)
    caps = host["capabilities"]
    meta = _load_turn_meta(repo_root, env=env)

    eff_prompt = str(prompt or meta.get("prompt") or "").strip()
    eff_skip_bp = bool(skip_blueprint or meta.get("skip_blueprint"))
    if prompt:
        triage = complexity_triage.analyze_prompt(eff_prompt, repo_root)
        eff_tier = int(triage.get("tier") or 0)
        eff_skip_bp = bool(eff_skip_bp or triage.get("blueprint_opt_out"))
    else:
        eff_tier = int(meta.get("tier") or 0)

    synced: list[str] = []
    if do_sync:
        try:
            cs = coherence_engine.sync_coherence(repo_root, docs=True, hub=True, local_only=True)
            synced.extend(cs.get("touched") or [])
        except Exception:
            pass
        try:
            hs = blueprint_hub.sync_plans_hub(repo_root, profile=prof)
            if hs.get("changed"):
                synced.append(str(hs.get("rel_path") or ".agents/docs/PLANS_HUB.md"))
        except Exception:
            pass

    diff = compute_turn_diff(repo_root, env=env, prefer_snapshot=prefer_snapshot)
    changed_files = list(diff["changed_files"])
    warns: list[str] = list(prof_warns)
    fails: list[str] = []

    if not diff["snapshot_present"] and not caps["has_git"]:
        warns.append(
            "SNAPSHOT_MISSING|No preflight baseline found on gitless host; running fallback static checks (run `plan_tool.py preflight` before editing)."
        )
        audited_files, v_fails, v_warns = verify_universal.run_static_checks(
            repo_root,
            prof,
            changed=None,
            scan_all=False,
            host_id=host["host_id"],
        )
    else:
        audited_files, v_fails, v_warns = verify_universal.run_static_checks(
            repo_root,
            prof,
            changed=changed_files,
            scan_all=False,
            host_id=host["host_id"],
            added_lines_override=diff["added_lines"],
        )
    fails.extend(v_fails)
    warns.extend(v_warns)

    # W63.1 / W66.x Real-time File Guard parity evaluation (load real prior baseline text)
    prior_texts_for_guard = _load_real_prior_texts(repo_root, diff, env=env)

    guard_res = aistudio_guard_core.evaluate_file_guards(
        repo_root,
        changed_files,
        deleted_files=diff["deleted"],
        prior_texts=prior_texts_for_guard,
        env=env,
        profile=prof,
        update_state=True,
        sync_do=False,
    )
    for gf in guard_res.get("fails") or []:
        if gf not in fails:
            fails.append(f"FILE_GUARD|{gf}")
    for gw in guard_res.get("warns") or []:
        if gw not in warns:
            warns.append(f"FILE_GUARD|{gw}")

    bp_gate = _check_blueprint_first_gate(
        repo_root,
        changed_files,
        prompt=eff_prompt,
        tier=eff_tier,
        skip_blueprint=eff_skip_bp,
        profile=prof,
        fails=fails,
        warns=warns,
    )

    extra_rel, pending_extra = get_pending_extra_requests(repo_root, prof)
    if pending_extra:
        fails.append(f"EXTRA_REQUESTS|`{extra_rel}` has {len(pending_extra)} pending item(s) — resolve before shipping.")

    co_evo = _run_optional_project_co_evolve(repo_root, fails)
    gov = meta_governance.run_gov_audit(repo_root, profile=prof)
    tok = token_governor.run_token_audit(repo_root, profile=prof, include_hooks=False)
    for f in gov.get("fails") or []:
        if f not in fails:
            fails.append(f)
    for f in tok.get("fails") or []:
        if f not in fails:
            fails.append(f)

    built = False
    if run_build and not fails:
        built = verify_universal.run_build_rules(
            repo_root,
            changed_files,
            prof,
            False,
            fails,
            build_requested=True,
        )

    plugin_tests_ran = False
    plugin_root = resolve_plugin_root()
    if (
        run_plugin_tests_flag
        and not fails
        and os.environ.get("PLANNER_RUNNING_PLUGIN_TESTS") != "1"
        and verify_universal.should_run_plugin_tests(repo_root, plugin_root, changed_files, False)
    ):
        with contextlib.redirect_stdout(io.StringIO()):
            plugin_tests_ran = verify_universal.run_plugin_tests(plugin_root, fails, fast=True)

    if not fails and clear_verify_flags:
        aistudio_guard_core.clear_guard_verification_flags(
            repo_root,
            cleared_verify=True,
            cleared_build=built,
            cleared_plugin_tests=plugin_tests_ran,
            reset_turn_counts=True,
            env=env,
            sync_do=False,
        )

    evolve_info = self_evolve.classify_improvement(eff_prompt or summary or "workspace edit", files=changed_files)

    handoff_written = False
    if (summary or next_act) and not fails:
        import plan_tool  # noqa: E402

        ns = argparse.Namespace(
            summary=summary,
            next=next_act,
            roadmap=roadmap,
            wave=wave,
            archive=[],
            compound_note="",
            clear=False,
        )
        with contextlib.redirect_stdout(io.StringIO()):
            plan_tool.cmd_handoff(ns, repo_root)
        handoff_written = True

    if clear_snapshot and not fails:
        snap_file = _state_dir_for(repo_root, env=env) / "snapshot.json"
        if snap_file.is_file():
            try:
                snap_file.unlink()
            except OSError:
                pass

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    status = "PASS" if not fails else f"FAIL({len(fails)})"
    ship_cmd = _build_ship_command(repo_root, host, next_act)
    review_lines = _build_adversarial_self_review(diff, host, prof)

    receipt = [
        f"POSTFLIGHT|{status}|host={host['host_id']}|diff={diff['diff_source']}(+{len(diff['created'])}/~{len(diff['modified'])}/-{len(diff['deleted'])})|audited={len(audited_files)}|sync={len(synced)}|ms={elapsed_ms}",
        f"GATES|co_evolve={co_evo['summary']}|plugin_tests={'PASS' if plugin_tests_ran else 'SKIP'}|build={'PASS' if built else 'SKIP'}|handoff={'YES' if handoff_written else 'SKIP'}",
        gov["summary"],
        tok["summary"],
        f"EVOLVE_SCOPE|{evolve_info['scope']}|confidence={evolve_info['confidence']}",
        *review_lines,
        f"SHIP_CMD|{ship_cmd}",
    ]
    if warns:
        receipt.extend(f"  [WARN] {w}" for w in warns[:6])
    if fails:
        receipt.extend(f"  [FAIL] {f}" for f in fails[:10])

    return {
        "ok": not fails,
        "status": status,
        "elapsed_ms": elapsed_ms,
        "host": host,
        "diff": {
            "snapshot_present": diff["snapshot_present"],
            "diff_source": diff["diff_source"],
            "created": diff["created"],
            "modified": diff["modified"],
            "deleted": diff["deleted"],
            "changed_files": changed_files,
            "file_stats": diff["file_stats"],
            "elapsed_ms": diff["elapsed_ms"],
        },
        "audited_files": len(audited_files),
        "synced": synced,
        "blueprint_gate": bp_gate,
        "guard": guard_res,
        "co_evolve": co_evo,
        "gov_summary": gov["summary"],
        "token_summary": tok["summary"],
        "evolve_scope": evolve_info["scope"],
        "plugin_tests_ran": plugin_tests_ran,
        "built": built,
        "handoff_written": handoff_written,
        "ship_cmd": ship_cmd,
        "fails": fails,
        "warns": warns,
        "receipt_lines": receipt,
    }


def _stamp_auto_postflight_status(
    repo: Path,
    *,
    mode: str,
    ok: bool,
    status: str,
    fails: list[str],
    elapsed_ms: float,
    env: Mapping[str, str] | None = None,
) -> None:
    """Persist latest auto-postflight result into `/tmp/.dfp_guard_status.json` for dashboard & CLI piggyback."""
    try:
        def _updater(gs: dict[str, Any]) -> dict[str, Any]:
            gs["auto_postflight_wired"] = True
            gs["last_auto_postflight_utc"] = _utc_now()
            gs["last_auto_postflight_mode"] = mode
            gs["last_auto_postflight_status"] = status
            gs["last_auto_postflight_ok"] = bool(ok)
            gs["last_auto_postflight_ms"] = elapsed_ms
            gs["last_auto_postflight_fails"] = list(fails[:6])
            if not ok:
                gs["ok"] = False
                gs["status"] = status
                existing_fails = list(gs.get("fails") or [])
                for f in fails[:6]:
                    if f not in existing_fails:
                        existing_fails.append(f)
                gs["fails"] = existing_fails
            elif int(gs.get("violation_count") or 0) == 0:
                gs["ok"] = True
                gs["status"] = "PASS"
                gs["fails"] = []
            else:
                v_msgs = {str(v.get("message") or "") for v in (gs.get("violations") or []) if isinstance(v, dict)}
                gs["fails"] = [f for f in (gs.get("fails") or []) if f in v_msgs or str(f).startswith("FILE_GUARD|")]
            return gs

        aistudio_guard_core.update_guard_status(repo, _updater, env=env)
    except Exception:
        pass


def run_auto_gate(
    repo: Path,
    *,
    mode: str = "lint",
    env: Mapping[str, str] | None = None,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zero-opt-in automatic postflight gate invoked by `package.json` `build`/`lint` (`compile_applet`/`lint_applet`)."""
    t0 = time.monotonic()
    eff_mode = "build" if str(mode or "").strip().lower() == "build" else "lint"
    e = env if env is not None else os.environ
    repo_root = Path(repo).resolve()

    if (
        str(e.get("DFP_SKIP_AUTO_POSTFLIGHT") or "") == "1"
        or str(e.get("DFP_IN_AUTO_GATE") or "") == "1"
        or str(e.get("PLANNER_RUNNING_PLUGIN_TESTS") or "") == "1"
    ):
        return {
            "ok": True,
            "skipped": True,
            "mode": eff_mode,
            "status": "SKIP",
            "fails": [],
            "warns": [],
            "receipt_lines": [f"AUTO_POSTFLIGHT|SKIP|mode={eff_mode}|reason=env_guard"],
        }

    prof = profile if isinstance(profile, dict) else load_project_profile_with_warnings(repo_root)[0]
    if eff_mode == "build":
        diff = compute_turn_diff(repo_root, env=e)
        changed_files = list(diff["changed_files"])
        prior_texts = _load_real_prior_texts(repo_root, diff, env=e)
        guard_res = aistudio_guard_core.evaluate_file_guards(
            repo_root,
            changed_files,
            deleted_files=diff["deleted"],
            prior_texts=prior_texts,
            env=e,
            profile=prof,
            update_state=True,
            sync_do=False,
        )
        fails: list[str] = [f"FILE_GUARD|{f}" for f in (guard_res.get("fails") or [])]
        extra_rel, pending_extra = get_pending_extra_requests(repo_root, prof)
        if pending_extra:
            fails.append(f"EXTRA_REQUESTS|`{extra_rel}` has {len(pending_extra)} pending item(s).")
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
        ok = len(fails) == 0
        status = "PASS" if ok else f"FAIL({len(fails)})"
        _stamp_auto_postflight_status(repo_root, mode="build", ok=ok, status=status, fails=fails, elapsed_ms=elapsed_ms, env=e)
        lines = [
            f"AUTO_POSTFLIGHT|mode=build|{status}|diff={diff['diff_source']}(+{len(diff['created'])}/~{len(diff['modified'])}/-{len(diff['deleted'])})|ms={elapsed_ms}",
            *[f"  [FAIL] {f}" for f in fails[:6]],
        ]
        return {
            "ok": ok,
            "skipped": False,
            "mode": "build",
            "status": status,
            "elapsed_ms": elapsed_ms,
            "fails": fails,
            "warns": [],
            "guard": guard_res,
            "receipt_lines": lines,
        }

    # mode == "lint": full read-only/idempotent postflight (no workspace mutation, no heavy plugin test re-run)
    res = run_postflight(
        repo_root,
        do_sync=False,
        run_build=False,
        run_plugin_tests_flag=False,
        clear_snapshot=False,
        env=e,
        profile=prof,
    )
    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    _stamp_auto_postflight_status(
        repo_root,
        mode="lint",
        ok=bool(res["ok"]),
        status=str(res["status"]),
        fails=list(res.get("fails") or []),
        elapsed_ms=elapsed_ms,
        env=e,
    )
    lines = [
        f"AUTO_POSTFLIGHT|mode=lint|{res['status']}|ms={elapsed_ms}",
        *list(res.get("receipt_lines") or []),
    ]
    return {**res, "skipped": False, "mode": "lint", "receipt_lines": lines}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Universal Hookless Multi-Host Workflow Compatibility Layer (DFP v2.28.0).")
    parser.add_argument("--workspace", default=None, help="Workspace root override.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pre = sub.add_parser("preflight", help="Capture turn snapshot + host/triage/blueprint/lessons pre-edit rail.")
    p_pre.add_argument("--prompt", default="", help="Current turn goal/request.")
    p_pre.add_argument("--skip-blueprint", action="store_true")
    p_pre.add_argument("--keep-snapshot", action="store_true", help="Reuse existing snapshot if present.")
    p_pre.add_argument("--json", action="store_true")

    p_post = sub.add_parser("postflight", help="Run exact turn-diff verification, QA, co-evolve, critique & ship rail.")
    p_post.add_argument("--prompt", default="")
    p_post.add_argument("--summary", default="")
    p_post.add_argument("--next", default="")
    p_post.add_argument("--roadmap", default="")
    p_post.add_argument("--wave", default="")
    p_post.add_argument("--skip-blueprint", action="store_true")
    p_post.add_argument("--no-sync", action="store_true")
    p_post.add_argument("--run-build", action="store_true")
    p_post.add_argument("--no-plugin-tests", action="store_true")
    p_post.add_argument("--clear-snapshot", action="store_true")
    p_post.add_argument("--prefer-snapshot", action="store_true")
    p_post.add_argument("--auto-gate", choices=["build", "lint"], default="", help="Fast automatic gate mode for build/lint scripts.")
    p_post.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    ws = Path(args.workspace).expanduser().resolve() if args.workspace else Path.cwd().resolve()

    if args.cmd == "preflight":
        res = run_preflight(
            ws,
            prompt=args.prompt,
            skip_blueprint=bool(args.skip_blueprint),
            keep_snapshot=bool(args.keep_snapshot),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else "\n".join(res["lines"]))
        return 0

    if args.cmd == "postflight":
        if getattr(args, "auto_gate", ""):
            res = run_auto_gate(ws, mode=str(args.auto_gate))
            print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else "\n".join(res["receipt_lines"]))
            return 0 if res["ok"] else 1
        res = run_postflight(
            ws,
            prompt=args.prompt,
            summary=args.summary,
            next_act=args.next,
            roadmap=args.roadmap,
            wave=args.wave,
            skip_blueprint=bool(args.skip_blueprint),
            do_sync=not bool(args.no_sync),
            run_build=bool(args.run_build),
            run_plugin_tests_flag=not bool(args.no_plugin_tests),
            clear_snapshot=bool(args.clear_snapshot),
            prefer_snapshot=bool(args.prefer_snapshot),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else "\n".join(res["receipt_lines"]))
        return 0 if res["ok"] else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
