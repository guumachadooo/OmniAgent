#!/usr/bin/env python3
"""AI Studio Hookless Guard Core, GitHub-HEAD Diff Baseline & Persistent DO State Engine (DFP v2.27.0, W63.1).

Provides 100% pure-stdlib automatic parity for hookless/gitless hosts (`ai-studio-cloud`, `ci-runner`, `local-ide`):
  1. GitHub-HEAD SHA-1 Diff Baseline (`compute_github_head_diff`):
     - When `/tmp/.dfp_turn_state/` is wiped by container restart or account switch, diffs workspace
       directly against cached or injected GitHub HEAD blob SHA-1s (`0` `SNAPSHOT_MISSING` warnings).
     - computes exact 3-way `(created, modified, deleted)` and exact `difflib` added-line hunks
       when previous undo/head text is cached, falling back to full-file lines for modified files.
  2. Persistent Local + Cloudflare DO Hook State (`/tmp/.dfp_aistudio_state.json` <-> `fr_hook_state`):
     - Tracks `session_injected_keys` (so `preflight` emits `<=300c` deltas on follow-up turns),
       `carried_ctx`, `file_edit_counts`, `same_cmd_fails`, `needs_verify`, `needs_build`,
       `needs_plugin_tests`, and cross-account Circuit Breaker (`edits>=4` or `fails>=2`).
     - Supports optional E2E-encrypted Cloudflare DO mirror hooks (`push_hook_state_to_do`,
       `pull_hook_state_from_do`) so Account B inherits live edit counts and verification flags.
  3. Automatic `/tmp/.dfp_undo/<ws_sha12>/` Pre-Edit Undo Cache & `<50ms/file` `evaluate_file_guards()`:
     - Evaluates `planner_profile.json` declarative `file_guards`, secret/conflict shield
       (`quarantine_auto_mirror=True` on secret hit), fail-severity `diff_rules`, Zero-Accumulation
       Monolith Ratchet, declarative `fitness_rules`, and Always-Loaded Doc Token Ratchet.
     - Persists `/tmp/.dfp_guard_status.json` for `:3000` preview banner, CLI alert piggyback, and
       non-bypassable `omni_agent.py ship` gate.
"""

from __future__ import annotations

from contextlib import contextmanager
import difflib
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

SCRIPTS_DIR = Path(__file__).resolve().parent
HOOKS_DIR = SCRIPTS_DIR.parent / "hooks"
for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fitness_ratchet  # noqa: E402
import planner_guard_files  # noqa: E402
import token_governor  # noqa: E402
import verify_universal  # noqa: E402
from planner_state import (  # noqa: E402
    eval_conditions,
    is_app_code_path,
    is_doc_verifiable_path,
    is_plugin_path,
    load_project_profile,
    normalize_rel_path,
    scan_secrets_and_conflicts,
)

DEFAULT_GUARD_STATUS_PATH = Path("/tmp/.dfp_guard_status.json")
DEFAULT_AISTUDIO_STATE_PATH = Path("/tmp/.dfp_aistudio_state.json")
DEFAULT_GH_HEAD_CACHE_PATH = Path("/tmp/.dfp_github_head_blobs.json")
CIRCUIT_BREAKER_EDIT_THRESHOLD = 4
CIRCUIT_BREAKER_CMD_FAIL_THRESHOLD = 2
MAX_TEXT_GUARD_BYTES = 512 * 1024


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_blob_sha1(raw: bytes) -> str:
    return hashlib.sha1(f"blob {len(raw)}\x00".encode("ascii") + raw).hexdigest()


def _ws_hash(repo: Path) -> str:
    return hashlib.sha256(str(Path(repo).resolve()).encode("utf-8")).hexdigest()[:12]


def resolve_aistudio_state_path(repo: Path, env: Mapping[str, str] | None = None) -> Path:
    e = env if env is not None else os.environ
    override = str(e.get("DFP_AISTUDIO_STATE_FILE") or e.get("DFP_AISTUDIO_STATE_PATH") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    state_dir = str(e.get("DFP_AISTUDIO_STATE_DIR") or e.get("DFP_TURN_STATE_DIR") or "").strip()
    if state_dir:
        return Path(state_dir).expanduser().resolve() / _ws_hash(repo) / "aistudio_state.json"
    return DEFAULT_AISTUDIO_STATE_PATH


def _state_file_path(repo: Path, env: Mapping[str, str] | None = None) -> Path:
    return resolve_aistudio_state_path(repo, env=env)


def resolve_guard_status_path(repo: Path, env: Mapping[str, str] | None = None) -> Path:
    e = env if env is not None else os.environ
    override = str(e.get("DFP_GUARD_STATUS_FILE") or e.get("DFP_GUARD_STATUS_PATH") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    state_dir = str(e.get("DFP_AISTUDIO_STATE_DIR") or e.get("DFP_TURN_STATE_DIR") or "").strip()
    if state_dir:
        return Path(state_dir).expanduser().resolve() / _ws_hash(repo) / "guard_status.json"
    return DEFAULT_GUARD_STATUS_PATH


def resolve_undo_dir(repo: Path, env: Mapping[str, str] | None = None) -> Path:
    e = env if env is not None else os.environ
    override = str(e.get("DFP_UNDO_DIR") or "").strip()
    if override:
        return Path(override).expanduser().resolve() / _ws_hash(repo)
    state_dir = str(e.get("DFP_AISTUDIO_STATE_DIR") or e.get("DFP_TURN_STATE_DIR") or "").strip()
    if state_dir:
        return Path(state_dir).expanduser().resolve() / _ws_hash(repo) / "undo"
    return Path(tempfile.gettempdir()) / ".dfp_undo" / _ws_hash(repo)


def resolve_gh_head_cache_path(repo: Path, env: Mapping[str, str] | None = None) -> Path:
    e = env if env is not None else os.environ
    override = str(e.get("DFP_GH_HEAD_CACHE_FILE") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    state_dir = str(e.get("DFP_AISTUDIO_STATE_DIR") or e.get("DFP_TURN_STATE_DIR") or "").strip()
    if state_dir:
        return Path(state_dir).expanduser().resolve() / _ws_hash(repo) / "github_head_blobs.json"
    return DEFAULT_GH_HEAD_CACHE_PATH


@contextmanager
def _guard_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an advisory exclusive flock on `lock_path` (graceful no-op when fcntl unavailable)."""
    if fcntl is None:
        yield
        return
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = lock_path.open("a", encoding="utf-8")
    except OSError:
        yield
        return
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except OSError:
            pass
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def default_aistudio_state(repo: Path) -> dict[str, Any]:
    return {
        "schema": 1,
        "workspace": str(Path(repo).resolve()),
        "updated_at_utc": _utc_now(),
        "updated_ts": round(time.time(), 3),
        "turn_count": 0,
        "session_injected_keys": [],
        "carried_ctx": {},
        "file_edit_counts": {},
        "last_edited_sha256": {},
        "code_files_edited": [],
        "doc_files_edited": [],
        "plugin_files_edited": [],
        "needs_verify": False,
        "needs_build": False,
        "needs_plugin_tests": False,
        "last_build_failed": False,
        "same_cmd_fails": 0,
        "last_failed_cmd": "",
        "circuit_breaker_active": False,
        "circuit_breaker_reasons": [],
        "subagent_job_pending": None,
        "mesh_active": None,
    }


def load_aistudio_state(
    repo: Path,
    *,
    env: Mapping[str, str] | None = None,
    sync_do: bool = True,
    do_pull_fn: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Load persistent hook state from `/tmp` or recover seamlessly from Cloudflare DO (`fr_hook_state`)."""
    path = resolve_aistudio_state_path(repo, env=env)
    lock_path = path.with_name(f"{path.name}.lock")
    base = default_aistudio_state(repo)
    local_loaded: dict[str, Any] | None = None
    with _guard_lock(lock_path):
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    local_loaded = raw
            except Exception:
                local_loaded = None

    remote_loaded: dict[str, Any] | None = None
    if sync_do and do_pull_fn is not None:
        try:
            cand = do_pull_fn()
            if isinstance(cand, dict):
                remote_loaded = cand
        except Exception:
            remote_loaded = None
    elif sync_do and local_loaded is None:
        remote_loaded = pull_hook_state_from_do(repo, env=env)

    chosen = local_loaded
    inherited_from_do = False
    if remote_loaded is not None:
        loc_ts = float((local_loaded or {}).get("updated_ts") or 0.0)
        rem_ts = float(remote_loaded.get("updated_ts") or 0.0)
        if local_loaded is None or rem_ts > loc_ts:
            chosen = remote_loaded
            inherited_from_do = True

    if isinstance(chosen, dict):
        for k, v in chosen.items():
            base[k] = v
    base["inherited_from_do"] = inherited_from_do
    if inherited_from_do:
        with _guard_lock(lock_path):
            try:
                _atomic_write_json(path, base)
            except OSError:
                pass
    return base


def save_aistudio_state(
    repo: Path,
    state: dict[str, Any],
    *,
    env: Mapping[str, str] | None = None,
    sync_do: bool = False,
    do_push_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    path = resolve_aistudio_state_path(repo, env=env)
    lock_path = path.with_name(f"{path.name}.lock")
    state["workspace"] = str(Path(repo).resolve())
    state["updated_at_utc"] = _utc_now()
    state["updated_ts"] = round(time.time(), 3)
    _recompute_circuit_breaker(state)
    with _guard_lock(lock_path):
        try:
            _atomic_write_json(path, state)
        except OSError:
            pass
    if sync_do:
        if do_push_fn is not None:
            try:
                do_push_fn(state)
            except Exception:
                pass
        else:
            push_hook_state_to_do(repo, state, env=env)
    return state


def _recompute_circuit_breaker(state: dict[str, Any]) -> None:
    reasons: list[str] = []
    counts = state.get("file_edit_counts")
    if isinstance(counts, dict):
        hot = [f"{k}({v}x)" for k, v in sorted(counts.items()) if int(v or 0) >= CIRCUIT_BREAKER_EDIT_THRESHOLD]
        if hot:
            reasons.append(f"file_churn>={CIRCUIT_BREAKER_EDIT_THRESHOLD}:{','.join(hot[:4])}")
    cmd_fails = int(state.get("same_cmd_fails") or 0)
    if cmd_fails >= CIRCUIT_BREAKER_CMD_FAIL_THRESHOLD:
        last_cmd = str(state.get("last_failed_cmd") or "")[:60]
        reasons.append(f"same_cmd_fails={cmd_fails}:{last_cmd}")
    state["circuit_breaker_active"] = bool(reasons)
    state["circuit_breaker_reasons"] = reasons


def push_hook_state_to_do(
    repo: Path,
    state: dict[str, Any],
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Best-effort E2E-encrypted push of `state` into Cloudflare Hub DO (`fr_semantic` / `hookState`)."""
    e = env if env is not None else os.environ
    if str(e.get("DFP_DISABLE_DO_HOOK_MIRROR") or "") == "1":
        return False
    agent_dir = Path(repo).resolve() / ".agents" / "agent"
    if not (agent_dir / "flight_recorder.py").is_file():
        return False
    try:
        if str(agent_dir) not in sys.path:
            sys.path.insert(0, str(agent_dir))
        import flight_recorder as fr  # noqa: E402
        import omni_protocol as proto  # noqa: E402

        auth = fr._try_resolve_remote_auth()
        if not auth:
            return False
        relay, secret, admin = auth
        compact_state = {
            k: state.get(k)
            for k in (
                "schema",
                "updated_at_utc",
                "updated_ts",
                "turn_count",
                "session_injected_keys",
                "carried_ctx",
                "file_edit_counts",
                "code_files_edited",
                "doc_files_edited",
                "plugin_files_edited",
                "needs_verify",
                "needs_build",
                "needs_plugin_tests",
                "last_build_failed",
                "same_cmd_fails",
                "last_failed_cmd",
                "circuit_breaker_active",
                "circuit_breaker_reasons",
                "subagent_job_pending",
                "mesh_active",
            )
        }
        env_box = proto.encrypt_envelope(secret, "fr:hook_state", {"hookState": compact_state})
        headers = (
            proto.build_headers(admin)
            if hasattr(proto, "build_headers")
            else proto.derive_agent_headers(secret, channel="termux", admin_key=admin)
        )
        st, resp = proto.http_json(
            "POST",
            f"{relay}/v1/flight-recorder/save",
            headers,
            {"lane": "hook_state", "sessionId": "dfp_hook_state", "seq": int(state.get("turn_count") or 1), "envelope": env_box},
            timeout=3,
        )
        return bool(st < 400 and isinstance(resp, dict) and resp.get("ok"))
    except Exception:
        return False


def pull_hook_state_from_do(
    repo: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Best-effort E2E-encrypted pull of `fr_hook_state` from Cloudflare Hub DO."""
    e = env if env is not None else os.environ
    if str(e.get("DFP_DISABLE_DO_HOOK_MIRROR") or "") == "1":
        return None
    agent_dir = Path(repo).resolve() / ".agents" / "agent"
    if not (agent_dir / "flight_recorder.py").is_file():
        return None
    try:
        if str(agent_dir) not in sys.path:
            sys.path.insert(0, str(agent_dir))
        import flight_recorder as fr  # noqa: E402
        import omni_protocol as proto  # noqa: E402

        auth = fr._try_resolve_remote_auth()
        if not auth:
            return None
        relay, secret, admin = auth
        headers = (
            proto.build_headers(admin)
            if hasattr(proto, "build_headers")
            else proto.derive_agent_headers(secret, channel="termux", admin_key=admin)
        )
        st, resp = proto.http_json("GET", f"{relay}/v1/flight-recorder/latest?lane=hook_state", headers, timeout=3)
        if st >= 400 or not isinstance(resp, dict) or not resp.get("ok") or not resp.get("envelope"):
            return None
        opened = proto.decrypt_envelope(secret, "fr:hook_state", resp["envelope"])
        hs = opened.get("hookState") if isinstance(opened, dict) else None
        return hs if isinstance(hs, dict) else None
    except Exception:
        return None


def save_github_head_blobs_cache(
    repo: Path,
    gh_blobs: Mapping[str, Any],
    *,
    head_sha: str = "",
    env: Mapping[str, str] | None = None,
) -> Path:
    """Cache `{rel_posix: git_blob_sha1}` in `/tmp` so gitless `postflight`/`ship` always have a baseline."""
    path = resolve_gh_head_cache_path(repo, env=env)
    norm_blobs: dict[str, str] = {}
    for k, v in dict(gh_blobs).items():
        if isinstance(v, (tuple, list)) and v:
            norm_blobs[str(k)] = str(v[0])
        else:
            norm_blobs[str(k)] = str(v)
    payload = {
        "schema": 1,
        "workspace": str(Path(repo).resolve()),
        "head_sha": str(head_sha or ""),
        "updated_at_utc": _utc_now(),
        "updated_ts": round(time.time(), 3),
        "blobs": norm_blobs,
    }
    try:
        _atomic_write_json(path, payload)
    except OSError:
        pass
    return path


def load_github_head_blobs_cache(
    repo: Path,
    *,
    env: Mapping[str, str] | None = None,
    fetch_live_if_missing: bool = True,
) -> dict[str, str]:
    """Load cached GitHub HEAD blob SHA-1s (`{rel_posix: git_blob_sha1}`), optionally fetching via `github_direct.py`."""
    path = resolve_gh_head_cache_path(repo, env=env)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("blobs"), dict) and raw["blobs"]:
                return {str(k): str(v) for k, v in raw["blobs"].items()}
        except Exception:
            pass

    if not fetch_live_if_missing:
        return {}
    e = env if env is not None else os.environ
    if str(e.get("DFP_DISABLE_LIVE_GH_FETCH") or "") == "1":
        return {}

    agent_dir = Path(repo).resolve() / ".agents" / "agent"
    if not (agent_dir / "github_direct.py").is_file():
        return {}
    try:
        if str(agent_dir) not in sys.path:
            sys.path.insert(0, str(agent_dir))
        import github_direct as ghdirect  # noqa: E402
        import local_capabilities as lcap  # noqa: E402

        tok = lcap.get_secret("GITHUB_TOKEN", aliases=("GH_TOKEN",))
        if not tok:
            return {}
        head_sha, tree = ghdirect.fetch_remote_tree("guumachadooo/Cavern", "master", tok)
        if isinstance(tree, dict) and tree:
            save_github_head_blobs_cache(repo, tree, head_sha=head_sha, env=env)
            return tree
    except Exception:
        pass
    return {}


def snapshot_undo_before_overwrite(
    repo: Path,
    rel_path: str,
    prior_bytes: bytes,
    *,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Save pre-edit file content into `/tmp/.dfp_undo/<ws_sha12>/` (retaining first clean baseline + latest prior)."""
    undo_root = resolve_undo_dir(repo, env=env)
    safe_rel = rel_path.replace("\\", "/").lstrip("/")
    if not safe_rel or ".." in Path(safe_rel).parts:
        return None
    try:
        base_target = undo_root / "baseline" / safe_rel
        latest_target = undo_root / "latest" / safe_rel
        base_target.parent.mkdir(parents=True, exist_ok=True)
        latest_target.parent.mkdir(parents=True, exist_ok=True)
        if not base_target.is_file():
            base_target.write_bytes(prior_bytes)
        latest_target.write_bytes(prior_bytes)
        return base_target
    except OSError:
        return None


def load_undo_baseline_text(
    repo: Path,
    rel_path: str,
    *,
    env: Mapping[str, str] | None = None,
) -> str | None:
    undo_root = resolve_undo_dir(repo, env=env)
    safe_rel = rel_path.replace("\\", "/").lstrip("/")
    for sub in ("baseline", "latest"):
        cand = undo_root / sub / safe_rel
        if cand.is_file():
            try:
                return cand.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
    return None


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


def compute_github_head_diff(
    repo: Path,
    *,
    gh_blobs: Mapping[str, str] | None = None,
    scan_entries: Mapping[str, dict[str, Any]] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Compute exact 3-way workspace delta against GitHub HEAD blob SHA-1s when `/tmp` turn snapshot is absent."""
    t0 = time.monotonic()
    repo_root = Path(repo).resolve()
    blobs = dict(gh_blobs) if gh_blobs is not None else load_github_head_blobs_cache(repo_root, env=env)
    if not blobs:
        return None

    import hookless_compat  # noqa: E402

    current = dict(scan_entries) if scan_entries is not None else hookless_compat._scan_workspace_entries(repo_root)
    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    added_lines: dict[str, list[tuple[int, str]]] = {}
    file_stats: dict[str, dict[str, int]] = {}

    # 1. Deleted files (tracked in GitHub HEAD among snapshot candidate extensions, absent on disk)
    for rel, _sha in sorted(blobs.items()):
        if rel not in current and hookless_compat._is_snapshot_candidate(rel, Path(rel).name):
            if not (repo_root / rel).exists():
                deleted.append(rel)

    # 2. Created files (present on disk, absent in GitHub HEAD)
    for rel in sorted(current.keys() - blobs.keys()):
        created.append(rel)
        full = repo_root / rel
        if current[rel].get("track_text", True) and full.is_file():
            new_lines = full.read_text(encoding="utf-8", errors="ignore").splitlines()
            added_lines[rel] = [(i, ln) for i, ln in enumerate(new_lines, start=1)]
            file_stats[rel] = {"added": len(new_lines), "removed": 0}
        else:
            added_lines[rel] = []
            file_stats[rel] = {"added": 0, "removed": 0}

    # 3. Modified files (git_blob_sha1 != GitHub HEAD blob SHA-1)
    for rel in sorted(current.keys() & blobs.keys()):
        full = repo_root / rel
        try:
            raw = full.read_bytes()
        except OSError:
            continue
        if git_blob_sha1(raw) == blobs[rel]:
            continue
        modified.append(rel)
        if current[rel].get("track_text", True) and len(raw) <= MAX_TEXT_GUARD_BYTES:
            new_lines = raw.decode("utf-8", errors="ignore").splitlines()
            prior_txt = load_undo_baseline_text(repo_root, rel, env=env)
            if prior_txt is not None:
                al, rem_cnt = _compute_difflib_added_lines(prior_txt.splitlines(), new_lines)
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
        "diff_source": "github_head_sha",
        "created": created,
        "modified": modified,
        "deleted": deleted,
        "changed_files": changed_files,
        "all_touched": sorted(set(changed_files + deleted)),
        "added_lines": added_lines,
        "file_stats": file_stats,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def evaluate_single_file_guard(
    repo: Path,
    rel_path: str,
    *,
    profile: dict[str, Any] | None = None,
    prior_text: str | None = None,
    current_text: str | None = None,
    old_text: str | None = None,
    new_text: str | None = None,
) -> dict[str, Any]:
    """Run all `planner_guard_files.py` checks on a single mutated file (`<50ms/file` budget)."""
    t0 = time.monotonic()
    repo_root = Path(repo).resolve()
    prof = profile if isinstance(profile, dict) else load_project_profile(repo_root)
    rel = rel_path.replace("\\", "/").lstrip("/")
    full = repo_root / rel
    violations: list[dict[str, str]] = []
    secret_detected = False
    secret_hits: list[str] = []
    if current_text is None and new_text is not None:
        current_text = new_text
    if prior_text is None and old_text is not None:
        prior_text = old_text

    if current_text is None and not full.is_file():
        return {
            "rel_path": rel,
            "ok": True,
            "secret_detected": False,
            "secret_hits": [],
            "violations": [],
            "fails": [],
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    try:
        if current_text is None:
            raw_bytes = full.read_bytes()
            if len(raw_bytes) > MAX_TEXT_GUARD_BYTES:
                return {
                    "rel_path": rel,
                    "ok": True,
                    "secret_detected": False,
                    "secret_hits": [],
                    "violations": [],
                    "fails": [],
                    "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
                }
            txt = raw_bytes.decode("utf-8", errors="ignore")
        else:
            txt = current_text
    except OSError:
        return {
            "rel_path": rel,
            "ok": True,
            "secret_detected": False,
            "secret_hits": [],
            "violations": [],
            "fails": [],
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }

    # 1. Secret & merge-conflict shield (T0 — triggers auto_mirror quarantine on secret hit!)
    sg = prof.get("secret_guard") or {}
    if sg.get("enabled", True):
        sec_hits = scan_secrets_and_conflicts(txt, rel_path=rel, check_filename=True)
        if sec_hits:
            secret_hits = list(sec_hits)
            secret_detected = any("MERGE CONFLICT" not in h.upper() for h in sec_hits)
            violations.append({
                "rule": "SECRET_CONFLICT_SHIELD",
                "tier": "T0",
                "file": rel,
                "message": "SECRET_SHIELD|SECRET/CONFLICT SHIELD|" + " ; ".join(sec_hits[:3]),
            })

    # 2. Declarative per-project file_guards (e.g. AndroidManifest targetSdkVersion>=35)
    fg_hit = planner_guard_files.check_declarative_file_guards(
        "write_to_file",
        {"CodeContent": txt},
        str(full),
        repo_root,
        prof,
    )
    if fg_hit:
        violations.append({
            "rule": "FILE_GUARD",
            "tier": "T0",
            "file": rel,
            "message": f"FILE_GUARD|`{rel}`: {fg_hit[1]}",
        })

    # 3. Shift-left fail-severity diff_rules (using exact added lines when prior_text is available)
    if prior_text is not None:
        tool_sim = "replace_file_content"
        args_sim = {"TargetContent": prior_text, "ReplacementContent": txt}
    else:
        tool_sim = "write_to_file"
        args_sim = {"CodeContent": txt}

    sl_hit = planner_guard_files.check_shift_left_diff_rules(tool_sim, args_sim, str(full), repo_root, prof)
    if sl_hit:
        violations.append({
            "rule": "SHIFT_LEFT_DIFF_RULE",
            "tier": "T0",
            "file": rel,
            "message": sl_hit,
        })

    # 4. Zero-Accumulation Monolith Ratchet & declarative fitness_rules (checked against on-disk or simulated state)
    cwl = prof.get("code_weight_limits") if isinstance(prof.get("code_weight_limits"), dict) else {}
    if cwl.get("ratchet_enabled"):
        fail_lines = int(cwl.get("fail_lines") or 2000)
        baselines = cwl.get("monolith_baseline") if isinstance(cwl.get("monolith_baseline"), dict) else {}
        n_lines = len(txt.splitlines())
        base_lim = baselines.get(rel)
        if base_lim is not None and n_lines > int(base_lim):
            violations.append({
                "rule": "MONOLITH_RATCHET",
                "tier": "T1",
                "file": rel,
                "message": f"MONOLITH_RATCHET|`{rel}` grew to {n_lines}L (> baseline {base_lim}L).",
            })
        elif base_lim is None and n_lines > fail_lines and is_app_code_path(str(full), repo_root, prof):
            violations.append({
                "rule": "MONOLITH_RATCHET",
                "tier": "T1",
                "file": rel,
                "message": f"MONOLITH_RATCHET|`{rel}` reached {n_lines}L (> {fail_lines}L ceiling).",
            })

    fr_hit = fitness_ratchet.check_shift_left_fitness_rules("write_to_file", {"CodeContent": txt}, str(full), repo_root, prof)
    if fr_hit:
        violations.append({
            "rule": "FITNESS_RULE",
            "tier": "T1",
            "file": rel,
            "message": fr_hit,
        })

    # 5. Zero-Accumulation Always-Loaded Doc Token Ratchet
    tk_hit = token_governor.check_shift_left_doc_token_ratchet("write_to_file", {"CodeContent": txt}, str(full), repo_root, prof)
    if tk_hit:
        violations.append({
            "rule": "TOKEN_DOC_RATCHET",
            "tier": "T1",
            "file": rel,
            "message": tk_hit,
        })

    # 6. Destructive write shrinkage check (>150L shrunk <70% vs prior baseline)
    if prior_text is not None:
        orig_lines = len(prior_text.splitlines())
        new_lines = len(txt.splitlines())
        if orig_lines > 150 and new_lines < int(0.70 * orig_lines) and not planner_guard_files._is_compactable_doc(rel):
            violations.append({
                "rule": "DESTRUCTIVE_WRITE_SHIELD",
                "tier": "T0",
                "file": rel,
                "message": f"DESTRUCTIVE WRITE SHIELD|`{rel}` shrunk {orig_lines}L -> {new_lines}L (<70%).",
            })

    return {
        "rel_path": rel,
        "ok": len(violations) == 0,
        "secret_detected": secret_detected,
        "secret_hits": secret_hits,
        "violations": violations,
        "fails": [v["message"] for v in violations],
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }


def evaluate_file_guards(
    repo: Path,
    changed_files: list[str],
    *,
    deleted_files: list[str] | None = None,
    profile: dict[str, Any] | None = None,
    prior_texts: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    update_state: bool = True,
    write_status_file: bool = True,
    sync_do: bool = False,
    do_push_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Evaluate all mutated files (<50ms/file), update persistent hook state & `/tmp/.dfp_guard_status.json`."""
    t0 = time.monotonic()
    repo_root = Path(repo).resolve()
    prof = profile if isinstance(profile, dict) else load_project_profile(repo_root)
    state = load_aistudio_state(repo_root, env=env)
    priors = dict(prior_texts or {})

    all_violations: list[dict[str, str]] = []
    per_file: list[dict[str, Any]] = []
    quarantine_auto_mirror = False

    counts = state.get("file_edit_counts") if isinstance(state.get("file_edit_counts"), dict) else {}
    last_shas = state.get("last_edited_sha256") if isinstance(state.get("last_edited_sha256"), dict) else {}
    code_edited = set(state.get("code_files_edited") or [])
    doc_edited = set(state.get("doc_files_edited") or [])
    plug_edited = set(state.get("plugin_files_edited") or [])

    for raw_rel in sorted(set(changed_files)):
        rel = raw_rel.replace("\\", "/").lstrip("/")
        if not rel:
            continue
        full = repo_root / rel
        cur_txt: str | None = None
        cur_sha = ""
        if full.is_file():
            try:
                raw_b = full.read_bytes()
                cur_sha = hashlib.sha256(raw_b).hexdigest()
                if len(raw_b) <= MAX_TEXT_GUARD_BYTES:
                    cur_txt = raw_b.decode("utf-8", errors="ignore")
            except OSError:
                pass

        prior_txt = priors.get(rel)
        if prior_txt is None:
            prior_txt = load_undo_baseline_text(repo_root, rel, env=env)

        # Increment edit count only when file content hash actually changed from last recorded edit
        if cur_sha and last_shas.get(rel) != cur_sha:
            if prior_txt is not None:
                snapshot_undo_before_overwrite(repo_root, rel, prior_txt.encode("utf-8"), env=env)
            counts[rel] = int(counts.get(rel) or 0) + 1
            last_shas[rel] = cur_sha

        plug_rel, in_plug = is_plugin_path(str(full))
        if in_plug:
            plug_edited.add(plug_rel)
            state["needs_plugin_tests"] = True
            state["needs_verify"] = True
        elif is_app_code_path(str(full), repo_root, prof):
            code_edited.add(rel)
            state["needs_verify"] = True
            if rel.lower().endswith((".cs", ".csproj", ".c", ".cpp", ".h")):
                state["needs_build"] = True
        elif is_doc_verifiable_path(str(full), repo_root):
            doc_edited.add(rel)
            state["needs_verify"] = True

        f_res = evaluate_single_file_guard(
            repo_root,
            rel,
            profile=prof,
            prior_text=prior_txt,
            current_text=cur_txt,
        )
        per_file.append(f_res)
        if f_res["secret_detected"]:
            quarantine_auto_mirror = True
        all_violations.extend(f_res["violations"])

    state["file_edit_counts"] = counts
    state["last_edited_sha256"] = last_shas
    state["code_files_edited"] = sorted(code_edited)
    state["doc_files_edited"] = sorted(doc_edited)
    state["plugin_files_edited"] = sorted(plug_edited)
    if update_state:
        save_aistudio_state(repo_root, state, env=env, sync_do=sync_do, do_push_fn=do_push_fn)
    else:
        _recompute_circuit_breaker(state)

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    status_str = "PASS" if not all_violations else "FAIL"
    fails_list = [v["message"] for v in all_violations]
    guard_payload = {
        "ok": len(all_violations) == 0,
        "status": status_str,
        "updated_at_utc": _utc_now(),
        "updated_ts": round(time.time(), 3),
        "workspace": str(repo_root),
        "checked_files": len(per_file),
        "changed_files": sorted(set(changed_files)),
        "deleted_files": sorted(set(deleted_files or [])),
        "quarantine_auto_mirror": quarantine_auto_mirror,
        "secret_mirrored": not quarantine_auto_mirror,
        "violation_count": len(all_violations),
        "violations": all_violations,
        "fails": fails_list,
        "needs_verify": bool(state.get("needs_verify")),
        "needs_build": bool(state.get("needs_build")),
        "needs_plugin_tests": bool(state.get("needs_plugin_tests")),
        "circuit_breaker_active": bool(state.get("circuit_breaker_active")),
        "circuit_breaker_reasons": list(state.get("circuit_breaker_reasons") or []),
        "subagent_job_pending": state.get("subagent_job_pending"),
        "mesh_active": state.get("mesh_active"),
        "elapsed_ms": elapsed_ms,
    }
    if write_status_file:
        update_guard_status(repo_root, lambda gs: {**gs, **guard_payload}, env=env)
    return guard_payload


def read_guard_status(repo: Path, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    path = resolve_guard_status_path(repo, env=env)
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {
        "ok": True,
        "status": "PASS",
        "updated_at_utc": _utc_now(),
        "checked_files": 0,
        "changed_files": [],
        "deleted_files": [],
        "quarantine_auto_mirror": False,
        "violation_count": 0,
        "violations": [],
        "needs_verify": False,
        "needs_build": False,
        "needs_plugin_tests": False,
        "circuit_breaker_active": False,
        "circuit_breaker_reasons": [],
    }


def update_guard_status(
    repo: Path,
    updater_fn: Callable[[dict[str, Any]], dict[str, Any] | None],
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-modify-write `guard_status.json` under an exclusive advisory `flock`."""
    gs_path = resolve_guard_status_path(repo, env=env)
    lock_path = gs_path.with_name(f"{gs_path.name}.lock")
    with _guard_lock(lock_path):
        gs = read_guard_status(repo, env=env)
        res = updater_fn(gs)
        updated = res if isinstance(res, dict) else gs
        try:
            _atomic_write_json(gs_path, updated)
        except OSError:
            pass
        return updated


def clear_guard_verification_flags(
    repo: Path,
    *,
    cleared_verify: bool = True,
    cleared_build: bool = False,
    cleared_plugin_tests: bool = False,
    reset_turn_counts: bool = False,
    env: Mapping[str, str] | None = None,
    sync_do: bool = False,
) -> dict[str, Any]:
    """Clear `needs_verify`/`needs_build`/`needs_plugin_tests` after a clean `postflight` or `ship`."""
    state = load_aistudio_state(repo, env=env)
    if cleared_verify:
        state["needs_verify"] = False
    if cleared_build:
        state["needs_build"] = False
        state["last_build_failed"] = False
    if cleared_plugin_tests:
        state["needs_plugin_tests"] = False
    if reset_turn_counts:
        state["file_edit_counts"] = {}
        state["code_files_edited"] = []
        state["doc_files_edited"] = []
        state["plugin_files_edited"] = []
        state["same_cmd_fails"] = 0
        state["last_failed_cmd"] = ""
    save_aistudio_state(repo, state, env=env, sync_do=sync_do)

    gs_path = resolve_guard_status_path(repo, env=env)
    if gs_path.is_file():
        def _clear_gs(gs: dict[str, Any]) -> dict[str, Any]:
            gs["needs_verify"] = bool(state.get("needs_verify"))
            gs["needs_build"] = bool(state.get("needs_build"))
            gs["needs_plugin_tests"] = bool(state.get("needs_plugin_tests"))
            gs["circuit_breaker_active"] = bool(state.get("circuit_breaker_active"))
            gs["circuit_breaker_reasons"] = list(state.get("circuit_breaker_reasons") or [])
            if gs.get("violation_count", 0) == 0:
                gs["ok"] = True
                gs["status"] = "PASS"
            return gs

        update_guard_status(repo, _clear_gs, env=env)
    return state


def format_cli_piggyback_lines(
    repo: Path,
    *,
    state: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    max_lines: int = 5,
) -> list[str]:
    """Return `<=5L` high-priority alert lines (`GUARD_ALERT|`, `CIRCUIT_BREAKER|`, `SUBAGENT_DONE|`, `MESH_SIGNAL|`)."""
    lines: list[str] = []
    gs = read_guard_status(repo, env=env)
    st_obj = state if isinstance(state, dict) else load_aistudio_state(repo, env=env)

    for v in (gs.get("violations") or [])[:2]:
        msg = str(v.get("message") or "").replace("\n", " ").strip()[:160]
        if msg:
            lines.append(f"GUARD_ALERT|status=FAIL|{msg}")

    if st_obj.get("circuit_breaker_active") or gs.get("circuit_breaker_active"):
        reasons = st_obj.get("circuit_breaker_reasons") or gs.get("circuit_breaker_reasons") or []
        lines.append(f"CIRCUIT_BREAKER|STOP_AND_REASSESS|{' ; '.join(str(r) for r in reasons[:2])}")

    sub = st_obj.get("subagent_job_pending") or gs.get("subagent_job_pending")
    if isinstance(sub, dict) and sub.get("status"):
        st = str(sub.get("status")).upper()
        tag = "SUBAGENT_DONE" if st in ("DONE", "COMPLETED", "PASS", "FAIL") else "SUBAGENT_JOB_PENDING"
        lines.append(f"{tag}|id={sub.get('jobId', '?')}|role={sub.get('role', '?')}|status={st}|summary={str(sub.get('summary') or '')[:90]}")

    mesh = st_obj.get("mesh_active") or gs.get("mesh_active")
    if isinstance(mesh, dict) and mesh.get("waveId"):
        lines.append(f"MESH_SIGNAL|wave={mesh.get('waveId')}|status={mesh.get('status', 'ACTIVE')}|done={mesh.get('doneCount', 0)}/{mesh.get('totalCount', 0)}")

    return lines[: max(1, min(5, int(max_lines)))]
