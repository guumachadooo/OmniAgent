#!/usr/bin/env python3
"""Zero-Quota Background Live Antigravity Mirror & Flight Recorder Watcher.

Runs silently alongside `.agents/preview/server.mjs` inside the AI Studio container
with ZERO extra LLM tool calls and ZERO extra quota consumption.

How it works:
  1. Lightweight stat-only workspace scan every ~1.5s (<8 ms across ~940 files using
     an in-memory `(mtime_ns, size) -> sha256` cache).
  2. Debounces bursts of parallel AI file edits (1.5s settle window) into ONE transfer.
  3. On ANY detected file edit/creation/deletion vs baseline:
       - Tier 1 Local (`/tmp/cavern-flight-recorder/`): <10 ms snapshot + diary update.
       - Tier 3 Cloudflare Hub v6 SQLite DO (`fr_latest`): E2E-encrypted delta bundle
         (so switching to a brand-new AI Studio account recovers all edits in 1 command).
       - Tier 2 Phone Antigravity LIVE Mirror: in ONE atomic Termux RPC, writes edited
         files directly into `/root/.gemini/antigravity/scratch/Cavern` (with SHA-256
         manual-edit conflict protection!) AND updates `flight_recorder/` +
         `ai_studio_bridge/LATEST_HANDOFF.md` + `knowledge/ai_studio_latest_sync.md`.
  4. Fresh-account safety invariant: NEVER pushes an empty diff on startup, so booting
     a fresh container with older GitHub files can NEVER clobber a prior account's newer
     remote checkpoint or live-mirrored phone edits.

Pure Python 3 stdlib (zero pip dependencies). Never logs or writes secrets.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Mapping

AGENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENT_DIR.parents[1] if AGENT_DIR.parent.name == ".agents" else AGENT_DIR.parent
DFP_SCRIPTS_DIR = REPO_ROOT / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
for _p in (str(AGENT_DIR), str(DFP_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import aistudio_guard_core  # noqa: E402
import flight_recorder as fr  # noqa: E402
import omni_protocol as proto  # noqa: E402

DEFAULT_POLL_SEC = 1.5
DEFAULT_DEBOUNCE_SEC = 1.5
MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_SYMBOL_INDEX_PATH = Path("/tmp/.dfp_symbol_index.json")
SYMBOL_INDEX_EXTS = frozenset({".py", ".cs", ".mjs", ".js", ".ts", ".tsx", ".c", ".cpp", ".h"})
SYMBOL_INDEX_MIN_LINES = 400
SYMBOL_INDEX_MAX_FILES = 120


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def scan_workspace_fast(
    workspace: Path,
    stat_cache: dict[str, tuple[int, int, str]],
) -> dict[str, dict[str, Any]]:
    """Fast stat-cached workspace manifest (only hashes files whose (mtime_ns, size) changed)."""
    root = workspace.resolve()
    manifest: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in proto.SKIP_SYNC_DIRS)
        dpath = Path(dirpath)
        for fname in sorted(filenames):
            if fname in proto.SKIP_SYNC_FILES:
                continue
            full = dpath / fname
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            if not proto.should_include_workspace_path(rel):
                continue
            try:
                st = full.stat()
            except OSError:
                continue
            if not os.path.isfile(full) or st.st_size > MAX_FILE_BYTES:
                continue
            seen.add(rel)
            cached = stat_cache.get(rel)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                sha = cached[2]
            else:
                try:
                    sha = hashlib.sha256(full.read_bytes()).hexdigest()
                except OSError:
                    continue
                stat_cache[rel] = (st.st_mtime_ns, st.st_size, sha)
            manifest[rel] = {"sha256": sha, "size": st.st_size}

    for stale in list(stat_cache.keys()):
        if stale not in seen:
            stat_cache.pop(stale, None)
    return manifest


def compute_diff_fingerprint(
    changed: list[str],
    deleted: list[str],
    current_manifest: dict[str, dict[str, Any]],
) -> str:
    if not changed and not deleted:
        return ""
    h = hashlib.sha256()
    for rel in sorted(changed):
        sha = str((current_manifest.get(rel) or {}).get("sha256") or "")
        h.update(f"M:{rel}:{sha}\n".encode("utf-8"))
    for rel in sorted(deleted):
        h.update(f"D:{rel}\n".encode("utf-8"))
    return h.hexdigest()


def _git_blob_sha1(raw: bytes) -> str:
    return hashlib.sha1(f"blob {len(raw)}\x00".encode("ascii") + raw).hexdigest()


def _quick_stat_signature(workspace: Path) -> dict[str, tuple[int, int]]:
    """Ultra-fast stat-only signature (no file reads) used to detect container hydration quiescence."""
    root = workspace.resolve()
    sig: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in proto.SKIP_SYNC_DIRS)
        dpath = Path(dirpath)
        for fname in sorted(filenames):
            if fname in proto.SKIP_SYNC_FILES:
                continue
            full = dpath / fname
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            if not proto.should_include_workspace_path(rel):
                continue
            try:
                st = full.stat()
            except OSError:
                continue
            sig[rel] = (st.st_mtime_ns, st.st_size)
    return sig


def _update_guard_status_safe(
    workspace: Path,
    updates: dict[str, Any],
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Update `/tmp/.dfp_guard_status.json` via flock-protected `update_guard_status` when available."""
    updater = getattr(aistudio_guard_core, "update_guard_status", None)
    if callable(updater):
        try:
            updater(workspace, updates, env=env)
            return
        except TypeError:
            def _apply(gs: dict[str, Any]) -> dict[str, Any]:
                gs.update(updates)
                return gs

            updater(workspace, _apply, env=env)
            return
    gs_path = aistudio_guard_core.resolve_guard_status_path(workspace, env=env)
    gs = aistudio_guard_core.read_guard_status(workspace, env=env)
    gs.update(updates)
    _atomic_write_json(gs_path, gs)


def _extract_symbols_for_file(full: Path, text: str, *, max_symbols: int = 24) -> list[str]:
    """Extract compact symbols using repo_map or planner_state fallback."""
    import repo_map  # noqa: E402

    fn = getattr(repo_map, "extract_file_symbols", None)
    if callable(fn):
        return list(fn(full, max_symbols=max_symbols))
    fn_map = getattr(repo_map, "extract_symbol_map", None)
    if callable(fn_map):
        return list(fn_map(text.splitlines(), full.suffix, max_entries=max_symbols))
    from planner_state import extract_symbol_map  # noqa: E402

    return list(extract_symbol_map(text.splitlines(), full.suffix, max_entries=max_symbols))


def _refresh_turn_snapshot_incremental(
    ws: Path,
    hookless_compat: Any,
    *,
    changed_files: list[str] | None,
    deleted_files: list[str] | None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Incrementally patch `snapshot.json` for settled changed/deleted files (<5ms)."""
    state_dir = hookless_compat._state_dir_for(ws, env=env)
    snap_file = state_dir / "snapshot.json"
    if not snap_file.is_file():
        return None
    try:
        snap_doc = json.loads(snap_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    files = snap_doc.get("files")
    if not isinstance(files, dict):
        return None

    blobs_dir = state_dir / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)
    for raw_del in deleted_files or []:
        rel = str(raw_del).replace("\\", "/").lstrip("/")
        if rel:
            files.pop(rel, None)

    for raw_chg in changed_files or []:
        rel = str(raw_chg).replace("\\", "/").lstrip("/")
        if not rel:
            continue
        full = ws / rel
        if not hookless_compat._is_snapshot_candidate(rel, Path(rel).name) or not full.is_file() or full.is_symlink():
            files.pop(rel, None)
            continue
        try:
            st = full.stat()
            track_text = st.st_size <= hookless_compat.MAX_SNAPSHOT_TEXT_BYTES
            sha = hookless_compat._hash_and_cache_blob(full, blobs_dir, write_blob=bool(track_text))
            files[rel] = {
                "size": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
                "sha256": sha,
                "track_text": bool(track_text),
            }
        except OSError:
            continue

    snap_doc["captured_at_utc"] = _utc_now()
    tmp_snap = snap_file.with_name(f".snapshot.tmp.{os.getpid()}")
    tmp_snap.write_text(json.dumps(snap_doc, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp_snap, snap_file)
    return {
        "seeded": True,
        "reused": False,
        "refreshed": True,
        "filesIndexed": len(files),
        "snapshotFile": str(snap_file),
    }


def _compute_symbol_entry(ws: Path, rel: str) -> dict[str, Any] | None:
    ext = Path(rel).suffix.lower()
    if ext not in SYMBOL_INDEX_EXTS:
        return None
    full = ws / rel
    if not full.is_file():
        return None
    try:
        st = full.stat()
        if st.st_size < 8000 or st.st_size > 512 * 1024:
            return None
        text = full.read_text(encoding="utf-8", errors="ignore")
        n_lines = len(text.splitlines())
        if n_lines < SYMBOL_INDEX_MIN_LINES:
            return None
        syms = _extract_symbols_for_file(full, text, max_symbols=24)
        return {"lines": n_lines, "symbols": syms}
    except OSError:
        return None


def seed_auto_preflight_and_symbols(
    workspace: Path,
    *,
    symbol_index_path: Path | None = None,
    env: Mapping[str, str] | None = None,
    refresh: bool = False,
    changed_files: list[str] | None = None,
    deleted_files: list[str] | None = None,
) -> dict[str, Any]:
    """Auto-seed or incrementally refresh gitless turn snapshot + `/tmp/.dfp_symbol_index.json` (W66.3)."""
    ws = Path(workspace).resolve()
    idx_path = (
        Path(symbol_index_path).resolve()
        if symbol_index_path is not None
        else Path(str((env or os.environ).get("DFP_SYMBOL_INDEX_PATH") or DEFAULT_SYMBOL_INDEX_PATH))
    )
    snap_info: dict[str, Any] = {"seeded": False}
    try:
        import hookless_compat  # noqa: E402

        inc_snap = None
        if refresh and (changed_files is not None or deleted_files is not None):
            inc_snap = _refresh_turn_snapshot_incremental(
                ws,
                hookless_compat,
                changed_files=changed_files,
                deleted_files=deleted_files,
                env=env,
            )
        if inc_snap is not None:
            snap_info = inc_snap
        else:
            snap_res = hookless_compat.capture_turn_snapshot(ws, keep_snapshot=not refresh, env=env)
            snap_info = {
                "seeded": True,
                "reused": bool(snap_res.get("reused")),
                "refreshed": bool(refresh),
                "filesIndexed": int(snap_res.get("files_indexed") or 0),
                "snapshotFile": str(snap_res.get("snapshot_file") or ""),
            }
    except Exception as exc:
        snap_info = {"seeded": False, "error": str(exc)[:160]}

    symbols_map: dict[str, dict[str, Any]] = {}
    try:
        used_incremental_idx = False
        if refresh and idx_path.is_file() and (changed_files is not None or deleted_files is not None):
            try:
                existing_doc = json.loads(idx_path.read_text(encoding="utf-8"))
                existing_files = existing_doc.get("files") if isinstance(existing_doc, dict) else None
                if isinstance(existing_files, dict):
                    symbols_map = dict(existing_files)
                    for raw_del in deleted_files or []:
                        rel = str(raw_del).replace("\\", "/").lstrip("/")
                        if rel:
                            symbols_map.pop(rel, None)
                    for raw_chg in changed_files or []:
                        rel = str(raw_chg).replace("\\", "/").lstrip("/")
                        if not rel:
                            continue
                        entry = _compute_symbol_entry(ws, rel)
                        if entry is None:
                            symbols_map.pop(rel, None)
                        elif rel in symbols_map or len(symbols_map) < SYMBOL_INDEX_MAX_FILES:
                            symbols_map[rel] = entry
                    used_incremental_idx = True
            except Exception:
                symbols_map = {}

        if not used_incremental_idx:
            for dirpath, dirnames, filenames in os.walk(ws):
                dirnames[:] = sorted(d for d in dirnames if d not in proto.SKIP_SYNC_DIRS)
                dpath = Path(dirpath)
                for fname in sorted(filenames):
                    if len(symbols_map) >= SYMBOL_INDEX_MAX_FILES:
                        break
                    rel = (dpath / fname).relative_to(ws).as_posix()
                    entry = _compute_symbol_entry(ws, rel)
                    if entry is not None:
                        symbols_map[rel] = entry
                if len(symbols_map) >= SYMBOL_INDEX_MAX_FILES:
                    break

        _atomic_write_json(
            idx_path,
            {
                "schema": 1,
                "workspace": str(ws),
                "updatedUtc": _utc_now(),
                "fileCount": len(symbols_map),
                "files": symbols_map,
            },
        )
    except Exception:
        pass

    try:
        _update_guard_status_safe(
            ws,
            {
                "auto_preflight_seeded": bool(snap_info.get("seeded")),
                "symbol_index_files": len(symbols_map),
                "symbol_index_path": str(idx_path),
            },
            env=env,
        )
    except Exception:
        pass

    return {
        "ok": True,
        "snapshot": snap_info,
        "symbolIndexPath": str(idx_path),
        "symbolIndexFiles": len(symbols_map),
    }


class LiveSyncWatcher:
    def __init__(
        self,
        workspace: Path,
        local_dir: Path,
        *,
        poll_sec: float = DEFAULT_POLL_SEC,
        debounce_sec: float = DEFAULT_DEBOUNCE_SEC,
        startup_settle_sec: float = 0.0,
        use_remote: bool = True,
        apply_live_mirror: bool = True,
        enable_github_head_filter: bool = True,
        enable_remote_rollback_guard: bool = True,
    ) -> None:
        self.workspace = workspace.resolve()
        self.local_dir = local_dir.resolve()
        self.poll_sec = max(0.3, float(poll_sec))
        self.debounce_sec = max(0.0, float(debounce_sec))
        self.startup_settle_sec = max(0.0, float(startup_settle_sec))
        self.use_remote = use_remote
        self.apply_live_mirror = apply_live_mirror
        self.enable_github_head_filter = enable_github_head_filter
        self.enable_remote_rollback_guard = enable_remote_rollback_guard

        self.running = True
        self.stat_cache: dict[str, tuple[int, int, str]] = {}
        self.baseline: dict[str, dict[str, Any]] = {}
        self.baseline_mtime_ns: int = 0
        self.last_synced_fingerprint: str = ""
        self.pending_fingerprint: str = ""
        self.pending_since: float = 0.0
        self.started_utc = _utc_now()
        self.sync_count = 0
        self.last_sync_utc = ""
        self.last_result: dict[str, Any] = {}
        self.mirrored_files: list[str] = []
        self.skipped_conflicts: list[str] = []
        self._gh_tree_cache: dict[str, str] | None = None
        self._gh_tree_fetched_at: float = 0.0
        self._remote_guard_cleared: bool = False

        self.pid_path = self.local_dir / "watcher.pid"
        self.status_path = self.local_dir / "watcher_status.json"

    def _wait_for_workspace_quiescence(self, max_wait_sec: float = 12.0) -> None:
        """Wait for 2 identical stat scans separated by startup_settle_sec so container hydration finishes before baseline."""
        if self.startup_settle_sec <= 0.0:
            return
        deadline = time.monotonic() + max_wait_sec
        prev_sig = _quick_stat_signature(self.workspace)
        while self.running and time.monotonic() < deadline:
            time.sleep(min(self.startup_settle_sec, max(0.1, deadline - time.monotonic())))
            cur_sig = _quick_stat_signature(self.workspace)
            if cur_sig == prev_sig:
                return
            prev_sig = cur_sig

    def _get_github_head_blobs(self) -> dict[str, str] | None:
        if not self.enable_github_head_filter or not self.use_remote:
            return None
        now = time.monotonic()
        if self._gh_tree_cache is not None and (now - self._gh_tree_fetched_at) < 60.0:
            return self._gh_tree_cache
        try:
            import github_direct as ghdirect
            import local_capabilities as lcap

            tok = lcap.get_secret("GITHUB_TOKEN", aliases=("GH_TOKEN",))
            if not tok:
                return None
            head_sha, tree = ghdirect.fetch_remote_tree("guumachadooo/Cavern", "master", tok)
            if isinstance(tree, dict) and tree:
                self._gh_tree_cache = tree
                self._gh_tree_fetched_at = now
                try:
                    aistudio_guard_core.save_github_head_blobs_cache(self.workspace, tree, head_sha=str(head_sha or ""))
                except Exception:
                    pass
                return tree
        except Exception:
            pass
        return self._gh_tree_cache

    def _filter_github_head_hydration(
        self,
        changed: list[str],
        deleted: list[str],
        current: dict[str, dict[str, Any]],
    ) -> tuple[list[str], list[str], int]:
        """Exclude files whose content matches GitHub HEAD (container hydration artifacts, NOT user edits)."""
        if not changed or not self.enable_github_head_filter:
            return changed, deleted, 0
        gh_blobs = self._get_github_head_blobs()
        if not gh_blobs:
            return changed, deleted, 0

        kept: list[str] = []
        filtered_count = 0
        for rel in changed:
            gh_sha = gh_blobs.get(rel)
            if gh_sha:
                full = self.workspace / rel
                try:
                    if full.is_file() and _git_blob_sha1(full.read_bytes()) == gh_sha:
                        # Hydration artifact identical to GitHub HEAD -> adopt silently into baseline
                        if rel in current:
                            self.baseline[rel] = current[rel]
                        filtered_count += 1
                        continue
                except OSError:
                    pass
            kept.append(rel)

        if filtered_count > 0:
            try:
                bp = self._baseline_path()
                if bp.is_file():
                    payload = {
                        "schema": fr.SCHEMA_VERSION,
                        "workspace": str(self.workspace),
                        "capturedUtc": _utc_now(),
                        "fileCount": len(self.baseline),
                        "manifest": self.baseline,
                    }
                    _atomic_write_json(bp, payload)
                    self.baseline_mtime_ns = bp.stat().st_mtime_ns
            except OSError:
                pass
        return kept, deleted, filtered_count

    def _is_remote_rollback_protected(self) -> tuple[bool, str]:
        """Before first remote push in a fresh container, ensure we NEVER clobber an active un-restored remote snapshot."""
        if not self.enable_remote_rollback_guard or not self.use_remote or self._remote_guard_cleared:
            return False, ""
        # If local latest.json already exists, this container already has local session state or restored cleanly.
        if fr.read_local_tier(self.local_dir) is not None:
            self._remote_guard_cleared = True
            return False, ""
        auth = fr._try_resolve_remote_auth()
        if not auth:
            self._remote_guard_cleared = True
            return False, ""
        relay, secret, admin = auth
        try:
            remote_cp, _, _ = fr.read_cloud_tier(relay, secret, admin_key=admin, timeout=4)
            if (
                remote_cp
                and remote_cp.get("status") == "active"
                and remote_cp.get("hasBundle")
                and (remote_cp.get("fileHashes") or remote_cp.get("deletedFiles"))
            ):
                rb = fr.detect_workspace_rollback(
                    self.workspace,
                    remote_cp.get("fileHashes") or {},
                    remote_cp.get("deletedFiles") or [],
                )
                if rb.get("rollbackDetected"):
                    return True, f"Remote active session {remote_cp.get('sessionId')}#{remote_cp.get('seq')} has un-restored edits"
        except Exception:
            pass
        self._remote_guard_cleared = True
        return False, ""

    def _baseline_path(self) -> Path:
        return self.local_dir / "baseline_manifest.json"

    def ensure_baseline(self) -> None:
        bp = self._baseline_path()
        if bp.is_file():
            try:
                st = bp.stat()
                if st.st_mtime_ns != self.baseline_mtime_ns:
                    loaded = fr.load_local_baseline(self.local_dir)
                    if loaded:
                        self.baseline = loaded
                        self.baseline_mtime_ns = st.st_mtime_ns
                        # Baseline refreshed (e.g. after push/init/close) -> reset dedup state
                        self.last_synced_fingerprint = ""
                        self.pending_fingerprint = ""
                        return
            except OSError:
                pass
        if not self.baseline:
            fr.save_local_baseline(self.local_dir, self.workspace)
            self.baseline = fr.load_local_baseline(self.local_dir)
            try:
                self.baseline_mtime_ns = bp.stat().st_mtime_ns
            except OSError:
                self.baseline_mtime_ns = 0

    def write_status(self, *, running: bool = True, note: str = "") -> None:
        payload = {
            "ok": True,
            "pid": os.getpid(),
            "running": running,
            "workspace": str(self.workspace),
            "startedUtc": self.started_utc,
            "lastScanUtc": _utc_now(),
            "lastSyncUtc": self.last_sync_utc,
            "syncCount": self.sync_count,
            "mirroredCount": len(self.mirrored_files),
            "mirroredFiles": self.mirrored_files[:40],
            "skippedConflicts": self.skipped_conflicts[:20],
            "lastResult": self.last_result,
            "note": note,
        }
        try:
            _atomic_write_json(self.status_path, payload)
        except OSError:
            pass

    def sync_once(self, *, force_immediate: bool = False) -> dict[str, Any]:
        """Run one stat scan and sync if changed files settled past debounce window."""
        self.ensure_baseline()
        current = scan_workspace_fast(self.workspace, self.stat_cache)
        changed, deleted = fr.compute_manifest_diff(self.baseline, current)
        fp = compute_diff_fingerprint(changed, deleted, current)

        # Fresh-account safety invariant: NEVER push an empty diff over remote state!
        if not fp:
            self.pending_fingerprint = ""
            self.pending_since = 0.0
            self.mirrored_files = []
            self.write_status(running=self.running, note="clean")
            return {"ok": True, "synced": False, "reason": "clean", "changed": [], "deleted": []}

        if fp == self.last_synced_fingerprint:
            self.write_status(running=self.running, note="up_to_date")
            return {"ok": True, "synced": False, "reason": "already_synced", "changed": changed, "deleted": deleted}

        now = time.time()
        if not force_immediate and self.debounce_sec > 0.0:
            if fp != self.pending_fingerprint:
                self.pending_fingerprint = fp
                self.pending_since = now
                self.write_status(running=self.running, note=f"debouncing:{len(changed)}m/{len(deleted)}d")
                return {"ok": True, "synced": False, "reason": "debouncing", "changed": changed, "deleted": deleted}
            if now - self.pending_since < self.debounce_sec:
                return {"ok": True, "synced": False, "reason": "debouncing", "changed": changed, "deleted": deleted}

        # Settled! Filter GitHub-HEAD hydration artifacts before pushing remotely
        changed, deleted, filtered_cnt = self._filter_github_head_hydration(changed, deleted, current)
        if not changed and not deleted:
            self.last_synced_fingerprint = ""
            self.pending_fingerprint = ""
            self.pending_since = 0.0
            self.write_status(running=self.running, note=f"hydration_filtered:{filtered_cnt}")
            return {"ok": True, "synced": False, "reason": "hydration_filtered", "filtered": filtered_cnt, "changed": [], "deleted": []}

        # W63.2 Real-Time Guard Evaluation & Secret Quarantine BEFORE any remote auto_mirror push
        guard_res = aistudio_guard_core.evaluate_file_guards(
            self.workspace,
            changed,
            deleted_files=deleted,
            update_state=True,
            sync_do=self.use_remote,
        )
        # W66.3 Shadow postflight EXTRA_REQUESTS status in /tmp/.dfp_guard_status.json (flock protected)
        try:
            from planner_state import get_pending_extra_requests, load_project_profile  # noqa: E402

            prof = load_project_profile(self.workspace)
            _, pending_extra = get_pending_extra_requests(self.workspace, prof)
            _update_guard_status_safe(
                self.workspace,
                {
                    "shadow_extra_pending": len(pending_extra),
                    "auto_postflight_shadow": "PASS" if (guard_res.get("ok") and not pending_extra) else "FAIL",
                },
            )
        except Exception:
            pass
        if guard_res.get("quarantine_auto_mirror"):
            self.last_result = {
                "quarantined": True,
                "secretMirrored": False,
                "guardStatus": guard_res.get("status", "FAIL"),
                "fails": list(guard_res.get("fails") or [])[:5],
            }
            self.write_status(running=self.running, note="quarantined_secret")
            return {
                "ok": False,
                "synced": False,
                "quarantined": True,
                "secret_mirrored": False,
                "reason": "secret_quarantined",
                "changed": changed,
                "deleted": deleted,
                "guard": guard_res,
            }

        # Fresh-container safety guard: NEVER overwrite an active remote checkpoint with un-restored rollback edits!
        protected, protect_reason = self._is_remote_rollback_protected()
        if protected:
            self.write_status(running=self.running, note="paused_remote_rollback_protected")
            return {
                "ok": True,
                "synced": False,
                "reason": "remote_rollback_protected",
                "detail": protect_reason,
                "changed": changed,
                "deleted": deleted,
            }

        # Settled & verified! Pack and push to Tier 1 + Tier 3 (fr_latest ONLY, never fr_semantic) + Tier 2 (Phone Antigravity live mirror)
        prev = fr.read_local_tier(self.local_dir)
        active_session = prev.get("sessionId") if (prev and prev.get("status") == "active") else ""
        summary_note = (
            prev.get("summary")
            if (prev and prev.get("status") == "active" and prev.get("summary") and not fr.is_auto_mirror_summary(prev.get("summary")))
            else f"Auto live-mirror ({len(changed)} modified/added, {len(deleted)} deleted)"
        )
        res = fr.save_checkpoint(
            workspace=self.workspace,
            local_dir=self.local_dir,
            session_id=active_session or f"live_{time.strftime('%Y%m%d', time.gmtime())}",
            phase=(prev.get("phase") if (prev and prev.get("status") == "active" and prev.get("phase")) else "live-auto-mirror"),
            summary=summary_note,
            files=changed,
            deleted=deleted,
            auto_diff=False,
            apply_live_mirror=self.apply_live_mirror,
            source="auto_mirror",
            use_remote=self.use_remote,
            background=False,
        )

        self.last_synced_fingerprint = fp
        self.pending_fingerprint = ""
        self.pending_since = 0.0
        self.sync_count += 1
        self.last_sync_utc = _utc_now()
        self.mirrored_files = list(changed)

        tiers = res.get("tiers") or {}
        t2 = tiers.get("termux") or {}
        lm = t2.get("liveMirror") or {}
        self.skipped_conflicts = list(lm.get("skippedConflicts") or [])
        self.last_result = {
            "localOk": bool((tiers.get("local") or {}).get("ok")),
            "cloudOk": bool((tiers.get("cloud") or {}).get("ok")),
            "termuxOk": bool(t2.get("ok")),
            "agHandoff": bool(t2.get("agHandoff")),
            "writtenOnPhone": len(lm.get("written") or []),
            "alreadySyncedOnPhone": int(lm.get("alreadySynced") or 0),
            "skippedConflicts": self.skipped_conflicts,
            "guardStatus": guard_res.get("status", "PASS"),
            "secretMirrored": False,
            "termuxError": str(t2.get("error") or "")[:200],
            "cloudError": str((tiers.get("cloud") or {}).get("error") or "")[:200],
        }
        self.write_status(running=self.running, note="synced")
        # Refresh advisory symbol index & turn snapshot incrementally (<50ms) so neither goes stale post-boot
        try:
            seed_auto_preflight_and_symbols(
                self.workspace,
                refresh=True,
                changed_files=changed,
                deleted_files=deleted,
            )
        except Exception:
            pass
        return {
            "ok": True,
            "synced": True,
            "secret_mirrored": False,
            "changed": changed,
            "deleted": deleted,
            "guard": guard_res,
            "result": self.last_result,
        }

    def acquire_pid_lock(self) -> bool:
        self.local_dir.mkdir(parents=True, exist_ok=True)
        if self.pid_path.is_file():
            try:
                old_pid = int(self.pid_path.read_text(encoding="utf-8").strip())
                if old_pid != os.getpid() and _is_pid_alive(old_pid):
                    return False
            except Exception:
                pass
        self.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        return True

    def release_pid_lock(self) -> None:
        try:
            if self.pid_path.is_file():
                cur = int(self.pid_path.read_text(encoding="utf-8").strip())
                if cur == os.getpid():
                    self.pid_path.unlink()
        except Exception:
            pass
        self.write_status(running=False, note="stopped")

    def run_forever(self) -> int:
        if not self.acquire_pid_lock():
            return 0
        self._wait_for_workspace_quiescence()
        self.ensure_baseline()
        # W66.3 Auto-seed turn snapshot + advisory symbol index on daemon boot (0 LLM quota)
        seed_auto_preflight_and_symbols(self.workspace)
        # Prime stat cache once without triggering remote push on clean startup
        scan_workspace_fast(self.workspace, self.stat_cache)
        self.write_status(running=True, note="watching")
        try:
            while self.running:
                try:
                    self.sync_once(force_immediate=False)
                except Exception as exc:
                    self.last_result = {"error": str(exc)[:300]}
                    self.write_status(running=True, note=f"error:{type(exc).__name__}")
                # Sleep in short slices so SIGTERM exits cleanly <200ms
                slept = 0.0
                while self.running and slept < self.poll_sec:
                    step = min(0.25, self.poll_sec - slept)
                    time.sleep(step)
                    slept += step
        finally:
            self.release_pid_lock()
        return 0


def read_watcher_status(local_dir: Path) -> dict[str, Any]:
    status_path = local_dir / "watcher_status.json"
    pid_path = local_dir / "watcher.pid"
    pid = 0
    if pid_path.is_file():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except Exception:
            pid = 0
    alive = _is_pid_alive(pid)
    data: dict[str, Any] = {}
    if status_path.is_file():
        try:
            parsed = json.loads(status_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
    data["pid"] = pid
    data["running"] = bool(alive)
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Zero-Quota Live Antigravity Mirror & Flight Recorder Watcher.")
    parser.add_argument("--workspace", default=str(REPO_ROOT))
    parser.add_argument("--local-dir", default=str(fr.DEFAULT_LOCAL_DIR))
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_SEC)
    parser.add_argument("--debounce", type=float, default=DEFAULT_DEBOUNCE_SEC)
    parser.add_argument("--no-remote", action="store_true")
    parser.add_argument("--no-mirror", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--daemon", action="store_true", help="Run continuously watching workspace edits")
    mode.add_argument("--once", action="store_true", help="Run one immediate scan+sync pass and exit")
    mode.add_argument("--status", action="store_true", help="Print live watcher status JSON")
    mode.add_argument("--reset-baseline", action="store_true", help="Snapshot current workspace as clean baseline")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).expanduser().resolve()
    local_dir = Path(args.local_dir).expanduser().resolve()

    if args.status:
        print(json.dumps(read_watcher_status(local_dir), indent=2, ensure_ascii=False))
        return 0

    if args.reset_baseline:
        base = fr.save_local_baseline(local_dir, workspace)
        print(json.dumps({"ok": True, "fileCount": base["fileCount"], "capturedUtc": base["capturedUtc"]}, indent=2))
        return 0

    watcher = LiveSyncWatcher(
        workspace=workspace,
        local_dir=local_dir,
        poll_sec=args.poll,
        debounce_sec=args.debounce,
        startup_settle_sec=1.5 if args.daemon else 0.0,
        use_remote=not args.no_remote,
        apply_live_mirror=not args.no_mirror,
    )

    if args.once:
        res = watcher.sync_once(force_immediate=True)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    def _stop(_sig: int, _frame: Any) -> None:
        watcher.running = False

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    return watcher.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
