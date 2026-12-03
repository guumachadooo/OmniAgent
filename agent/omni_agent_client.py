#!/usr/bin/env python3
"""OmniAgent v4 — AI Studio Full-Agent Controller CLI.

Connects AI Studio to:
  1. Termux / Debian PRoot Full-Agent Daemon (`--channel termux`)
  2. OmniAgent Android Companion App (`--channel android`)
  3. Cavernize Android Live Bridge v3 + Live C# Hot-Execution (`hot-exec`)
  4. Cloudflare Unified Hub v4 Multi-Agent Swarm Bus (`swarm-*`)
  5. Direct GitHub 2-Way Pull Sync (`pull-github`) even when phone daemon is offline!

Zero external pip dependencies (Python 3 stdlib only). Never writes secrets to disk.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(line_buffering=True)
    except Exception:
        pass

AGENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENT_DIR.parents[1] if AGENT_DIR.parent.name == ".agents" else AGENT_DIR.parent
_EMBEDDED_PLUGIN_SCRIPTS = REPO_ROOT / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
_FED_PLUGIN_SCRIPTS = Path(os.environ.get("CAVERN_FEDERATION_ROOT", "/tmp/cavern-federation")) / "fractal" / "scripts"
PLUGIN_SCRIPTS = _EMBEDDED_PLUGIN_SCRIPTS if _EMBEDDED_PLUGIN_SCRIPTS.is_dir() else _FED_PLUGIN_SCRIPTS
for p in (str(AGENT_DIR), str(PLUGIN_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import bridge_auth as bauth
import github_direct as ghdirect
import local_capabilities as lcap
import omni_protocol as proto


def _ship_log(msg: str, t0: float | None = None) -> None:
    prefix = f"[ship +{time.monotonic() - t0:.1f}s]" if t0 is not None else "[ship]"
    print(f"{prefix} {msg}", file=sys.stderr, flush=True)


def _resolve_auth(args: argparse.Namespace, *, allow_knock: bool = False) -> tuple[str, str, str]:
    conn = bauth.resolve_connection(
        cli_url=getattr(args, "url", "") or "",
        cli_pair_secret=getattr(args, "pair_secret", "") or "",
        cli_admin_key=getattr(args, "admin_key", "") or "",
    )
    relay = conn["relayUrl"]
    secret = conn["pairSecret"]
    admin = conn["adminKey"]
    if relay and not secret and allow_knock and conn.get("knockId"):
        kr = bauth.request_smart_knock(
            relay,
            conn["knockId"],
            requested_scope="workspace",
            tier=2,
            duration_seconds=3600,
            reason="OmniAgent workspace auto-connect",
            admin_key=admin,
            persist_vault=True,
        )
        secret = str((kr.get("grant") or {}).get("pairSecret") or "").strip()
        if secret:
            secret = proto.normalize_pair_secret_hex(secret)
    if not relay or not secret:
        hint = (
            "Run `python3 -B .agents/scripts/omni_agent.py connect` (Smart Knock) "
            "or set CAVERN_BRIDGE_PAIR_SECRET in AI Studio Secrets."
        )
        raise SystemExit(f"ERROR: Missing relay URL or pairing secret. {hint}")
    return relay, secret, admin


def cmd_connect(args: argparse.Namespace) -> int:
    if args.clear_vault:
        removed = bauth.clear_vault()
        print(json.dumps({"ok": True, "vaultCleared": removed}, indent=2))
        return 0

    if args.set_profile:
        prof = bauth.save_public_profile(
            relay_url=args.url or None,
            knock_id=args.knock_id or None,
        )
        print(json.dumps({"ok": True, "profile": prof}, indent=2, ensure_ascii=False))
        return 0

    if args.save_session or args.save_pair:
        saved = bauth.save_vault(
            relay_url=args.url or None,
            pair_secret=args.save_pair or None,
            session_token=args.save_session or None,
            session_ttl_seconds=args.duration,
            session_tier=args.tier,
            admin_key=args.admin_key or None,
        )
        if args.save_pair and saved.get("knockId"):
            # Sync ONLY the non-secret double-hashed knockId to the public profile if requested
            if args.sync_public_profile:
                bauth.save_public_profile(relay_url=saved.get("relayUrl"), knock_id=saved["knockId"])
        print(
            json.dumps(
                {
                    "ok": True,
                    "vaultPath": str(bauth.LOCAL_VAULT_PATH.relative_to(REPO_ROOT)),
                    "relayUrl": saved.get("relayUrl", ""),
                    "hasPairSecret": bool(saved.get("pairSecret")),
                    "hasSessionToken": bool(saved.get("sessionToken")),
                    "publicKnockId": saved.get("knockId", ""),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    conn = bauth.resolve_connection(
        cli_url=args.url or "",
        cli_pair_secret=args.pair_secret or "",
        cli_code=args.code or "",
        cli_admin_key=args.admin_key or "",
        cli_knock_id=args.knock_id or "",
    )

    if args.status_only:
        summary = {
            "ok": bool(conn["relayUrl"]),
            "relayUrl": conn["relayUrl"],
            "relaySource": conn["relaySource"],
            "hasPairSecret": bool(conn["pairSecret"]),
            "pairSource": conn["pairSource"],
            "hasActiveSessionToken": bool(conn["sessionToken"]),
            "sessionSource": conn["sessionSource"],
            "sessionRemainingSec": conn["sessionRemainingSec"],
            "hasPublicKnockId": bool(conn["knockId"]),
            "knockIdPreview": (conn["knockId"][:12] + "...") if conn["knockId"] else "",
            "device": conn["device"],
        }
        # Probe relay health + agent channels if paired
        if conn["relayUrl"]:
            st_h, h_resp = proto.http_json("GET", f"{conn['relayUrl']}/health", {"User-Agent": proto.USER_AGENT}, timeout=10)
            summary["relayHealth"] = h_resp if st_h == 200 else {"ok": False, "http": st_h}
        if conn["relayUrl"] and conn["pairSecret"]:
            headers = proto.derive_agent_headers(conn["pairSecret"], channel="termux", admin_key=conn["adminKey"])
            st_a, a_resp = proto.http_json("GET", f"{conn['relayUrl']}/v1/agent/status?all=1", headers, timeout=12)
            if st_a == 200 and a_resp.get("ok"):
                summary["channels"] = {
                    k: {
                        "online": bool(v.get("online")),
                        "standbyReachable": bool(v.get("standbyReachable")),
                        "ageSeconds": v.get("ageSeconds"),
                        "lastSeenUtc": v.get("lastSeenUtc"),
                        "device": v.get("device", ""),
                        "mode": v.get("securityMode", ""),
                        "fgsMode": v.get("fgsMode", ""),
                        "batteryUnrestricted": v.get("batteryUnrestricted"),
                    }
                    for k, v in (a_resp.get("channels") or {}).items()
                }
        caps = lcap.inspect_capabilities()
        summary["localCapabilities"] = {
            "presentVars": [v["name"] for v in caps["presentVars"]],
            "missingExpectedVars": [m["name"] for m in caps["missingExpectedVars"]],
            "alert": caps["alert"],
            "routing": {
                k: v for k, v in caps["routing"].items() if k in ("githubPush", "githubCiInspect", "cloudflareWorkerDeploy", "omniAgentAuth")
            },
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    if not conn["relayUrl"]:
        raise SystemExit("ERROR: No relayUrl found in CLI, Env, Vault, or .agents/bridge_profile.json.")

    if not args.force_knock and (conn["pairSecret"] or conn["sessionToken"]):
        print(
            json.dumps(
                {
                    "ok": True,
                    "mode": "pair_auto" if conn["pairSecret"] else "session_vault",
                    "relayUrl": conn["relayUrl"],
                    "source": conn["pairSource"] if conn["pairSecret"] else conn["sessionSource"],
                    "sessionRemainingSec": conn["sessionRemainingSec"],
                    "message": "Already connected via zero-paste credentials (no knock needed).",
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    if not conn["knockId"]:
        raise SystemExit(
            "ERROR: No pairSecret/sessionToken in vault and no public knockId in .agents/bridge_profile.json yet.\n"
            "Fix once: tap 'Copy Public Knock ID' in Cavernize/OmniAgent -> run `omni_agent.py connect --set-profile --knock-id <id>`, "
            "OR set CAVERN_BRIDGE_PAIR_SECRET once in AI Studio Secrets."
        )

    res = bauth.request_smart_knock(
        conn["relayUrl"],
        conn["knockId"],
        requested_scope=args.scope,
        tier=args.tier,
        duration_seconds=args.duration,
        reason=args.reason,
        requester="AI Studio",
        timeout_sec=args.timeout,
        admin_key=conn["adminKey"],
        persist_vault=True,
    )
    safe_out = {k: v for k, v in res.items() if k != "grant"}
    print(json.dumps(safe_out, indent=2, ensure_ascii=False))
    return 0


def wake_linux_daemon(
    relay_url: str,
    pair_secret_hex: str,
    admin_key: str = "",
    *,
    wait_sec: float = 15.0,
    poll_interval: float = 1.5,
) -> dict[str, Any]:
    """Wake sleeping Termux/Debian PRoot daemon via OmniAgent Android `launch_termux_daemon` (single-shot, bounded wait)."""
    if _is_channel_online(relay_url, pair_secret_hex, "termux", admin_key):
        return {"ok": True, "alreadyOnline": True, "woke": False, "channel": "termux"}
    if not _is_channel_online(relay_url, pair_secret_hex, "android", admin_key):
        return {"ok": False, "alreadyOnline": False, "woke": False, "error": "android channel is offline; cannot dispatch launch_termux_daemon"}

    dispatch = send_agent_command(
        relay_url,
        pair_secret_hex,
        "launch_termux_daemon",
        {},
        channel="android",
        admin_key=admin_key,
        timeout_sec=25,
        auto_wake=False,
    )
    if not dispatch.get("ok"):
        return {
            "ok": False,
            "alreadyOnline": False,
            "woke": False,
            "dispatch": dispatch,
            "error": str(dispatch.get("error") or dispatch.get("message") or "launch_termux_daemon failed"),
        }

    deadline = time.time() + max(1.0, float(wait_sec))
    while time.time() < deadline:
        if _is_channel_online(relay_url, pair_secret_hex, "termux", admin_key):
            return {"ok": True, "alreadyOnline": False, "woke": True, "channel": "termux", "dispatch": dispatch}
        time.sleep(min(max(0.2, poll_interval), max(0.05, deadline - time.time())))
    online = _is_channel_online(relay_url, pair_secret_hex, "termux", admin_key)
    return {
        "ok": online,
        "alreadyOnline": False,
        "woke": online,
        "channel": "termux",
        "dispatch": dispatch,
        "error": "" if online else f"Dispatched launch_termux_daemon, but termux did not heartbeat within {wait_sec:.0f}s",
    }


def enqueue_agent_command(
    relay_url: str,
    pair_secret_hex: str,
    cmd: str,
    args_obj: dict[str, Any] | None = None,
    channel: str = "termux",
    admin_key: str = "",
) -> str:
    """Queue an encrypted command on Cloudflare Hub v6 without waiting for result (fire-and-forget)."""
    headers = proto.derive_agent_headers(pair_secret_hex, channel=channel, admin_key=admin_key)
    req_id = f"r_{int(time.time())}_{secrets.token_hex(6)}"
    payload = {"cmd": cmd, "args": args_obj or {}, "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    envelope = proto.encrypt_envelope(pair_secret_hex, f"cmd:{req_id}", payload)
    st, resp = proto.http_json(
        "POST",
        f"{relay_url}/v1/agent/cmd",
        headers,
        {"requestId": req_id, "envelope": envelope},
        timeout=30,
    )
    if st >= 400 or not resp.get("ok"):
        raise RuntimeError(f"Failed queueing agent command '{cmd}' on channel '{channel}' (HTTP {st}): {resp}")
    return req_id


def send_agent_command(
    relay_url: str,
    pair_secret_hex: str,
    cmd: str,
    args_obj: dict[str, Any] | None = None,
    channel: str = "termux",
    admin_key: str = "",
    timeout_sec: int = 120,
    auto_wake: bool = True,
) -> dict[str, Any]:
    # Single-shot auto-wake if a Linux/Termux command is invoked while Termux is sleeping and Android is online
    if auto_wake and channel in ("termux", "debian"):
        if not _is_channel_online(relay_url, pair_secret_hex, channel, admin_key):
            if _is_channel_online(relay_url, pair_secret_hex, "android", admin_key):
                print(
                    f"[omni-agent] Channel '{channel}' is asleep — auto-waking Linux/PRoot via android launch_termux_daemon...",
                    file=sys.stderr,
                    flush=True,
                )
                wake_linux_daemon(relay_url, pair_secret_hex, admin_key=admin_key, wait_sec=15.0)

    headers = proto.derive_agent_headers(pair_secret_hex, channel=channel, admin_key=admin_key)
    req_id = enqueue_agent_command(
        relay_url,
        pair_secret_hex,
        cmd,
        args_obj=args_obj,
        channel=channel,
        admin_key=admin_key,
    )

    deadline = time.time() + max(5, timeout_sec)
    # Cloudflare Hub v6 uses SQLite Durable Objects (<50ms strong consistency, zero KV negative cache);
    # use fast adaptive polling backoff so Termux RPCs complete in ~0.6-1.5s instead of 3-5s+.
    poll_delays = (0.35, 0.45, 0.65, 0.9, 1.25, 1.6)
    attempt = 0
    while time.time() < deadline:
        delay = poll_delays[min(attempt, len(poll_delays) - 1)]
        time.sleep(min(delay, max(0.05, deadline - time.time())))
        attempt += 1
        try:
            st_r, res_r = proto.http_json(
                "GET",
                f"{relay_url}/v1/agent/result?requestId={urllib.parse.quote(req_id)}",
                headers,
                timeout=20,
            )
        except (TimeoutError, OSError):
            continue
        if st_r == 200 and res_r.get("ok") and res_r.get("ready"):
            raw_res = res_r["result"]
            return proto.decrypt_envelope(pair_secret_hex, f"res:{req_id}", raw_res["envelope"])
    raise TimeoutError(f"Timed out waiting {timeout_sec}s for channel '{channel}' to answer '{cmd}'.")


def pick_channel(relay_url: str, pair_secret_hex: str, preferred: str, admin_key: str = "") -> str:
    if preferred and preferred != "auto":
        return preferred
    headers = proto.derive_agent_headers(pair_secret_hex, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json("GET", f"{relay_url}/v1/agent/status?all=1", headers, timeout=15)
    if st == 200 and resp.get("ok"):
        chans = resp.get("channels") or {}
        for c in ("termux", "debian", "android", "cavernize"):
            if (chans.get(c) or {}).get("online"):
                return c
    return "termux"


def pick_cavernize_channel(relay_url: str, pair_secret_hex: str, preferred: str = "auto", admin_key: str = "") -> str:
    """Select best live transport for Cavernize commands: online 'android' IPC -> direct 'cavernize' channel."""
    if preferred in ("android", "cavernize"):
        return preferred
    try:
        headers = proto.derive_agent_headers(pair_secret_hex, channel="termux", admin_key=admin_key)
        st, resp = proto.http_json("GET", f"{relay_url}/v1/agent/status?all=1", headers, timeout=10)
        if st == 200 and resp.get("ok"):
            chans = resp.get("channels") or {}
            if (chans.get("android") or {}).get("online"):
                return "android"
            if (chans.get("cavernize") or {}).get("online"):
                return "cavernize"
    except Exception:
        pass
    return "android"


def _push_workspace_impl(
    args: argparse.Namespace,
    *,
    precomputed_diff: dict[str, Any] | None = None,
    progress_cb: Callable[[str], None] | None = None,
    emit_json: bool = True,
) -> tuple[int, dict[str, Any]]:
    repo_root = Path(args.workspace or REPO_ROOT).resolve()
    explicit_files: list[str] = list(args.files or [])
    deleted_files: list[str] = list(args.delete or [])

    via = getattr(args, "via", "auto") or "auto"
    local_gh_token = lcap.get_secret("GITHUB_TOKEN", aliases=("GH_TOKEN",))
    use_direct_github = (
        via == "github"
        or (via == "auto" and bool(local_gh_token) and bool(args.commit) and not args.no_push)
    )
    if use_direct_github:
        owner_repo = (getattr(args, "owner_repo", "") or "guumachadooo/Cavern").strip()
        if progress_cb:
            progress_cb(f"pushing {owner_repo}@{args.branch} via local GITHUB_TOKEN...")
        else:
            print(
                f"Pushing directly to GitHub ({owner_repo}@{args.branch}) via local GITHUB_TOKEN...",
                file=sys.stderr,
                flush=True,
            )
        try:
            res = ghdirect.push_workspace_direct(
                repo_root,
                args.commit,
                owner_repo=owner_repo,
                branch=args.branch,
                token=local_gh_token,
                explicit_files=explicit_files or None,
                explicit_deletes=deleted_files or None,
                sync_deletes=bool(args.sync_deletes),
                precomputed_diff=precomputed_diff,
                progress_cb=progress_cb,
                enforce_guard=not bool(getattr(args, "force_bypass_reason", "")),
                force_bypass_reason=str(getattr(args, "force_bypass_reason", "") or ""),
            )
            # Refresh local Flight Recorder / live-sync watcher baseline immediately so pushed files aren't re-mirrored.
            try:
                import flight_recorder as fr
                fr.save_local_baseline(fr.DEFAULT_LOCAL_DIR, repo_root)
            except Exception:
                pass
            # Keep Antigravity / Termux repo on phone synced via bounded-timeout single batched RPC (never hangs).
            if not getattr(args, "no_sync_termux", False) and (int(res.get("changedCount") or 0) > 0 or int(res.get("deletedCount") or 0) > 0):
                try:
                    import repo_federation as rfed
                    t_timeout = int(getattr(args, "termux_timeout", 18))
                    termux_repo_path = args.repo or "/root/.gemini/antigravity/scratch/Cavern"
                    res["termuxSync"] = rfed.sync_termux_repos_batch(
                        [
                            {
                                "alias": owner_repo.split("/")[-1].lower(),
                                "termuxPath": termux_repo_path,
                                "branch": args.branch,
                                "remote": args.remote,
                                "reconcileMirror": True,
                            }
                        ],
                        timeout_sec=t_timeout,
                        url_arg=getattr(args, "url", "") or "",
                        pair_secret_arg=getattr(args, "pair_secret", "") or "",
                        admin_key_arg=getattr(args, "admin_key", "") or "",
                        progress_cb=progress_cb,
                    )
                except Exception as exc:
                    res["termuxSync"] = {"attempted": True, "ok": False, "error": str(exc)}
            if emit_json:
                print(json.dumps(res, indent=2, ensure_ascii=False), flush=True)
            return (0 if res.get("ok") else 1), res
        except RuntimeError as exc:
            if via == "github" or "HTTP 403" not in str(exc):
                raise
            print(
                f"WARN: Local GITHUB_TOKEN lacks repository Contents:Write permission ({exc}). "
                "Falling back automatically to OmniAgent phone git push...",
                file=sys.stderr,
                flush=True,
            )

    if (
        via == "auto"
        and (repo_root / ".git").exists()
        and not local_gh_token
        and any(os.environ.get(k, "").strip() for k in ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID"))
    ):
        msg = "Local Antigravity host has native .git repo; run `git commit && git push` directly (or pass `--via phone` to force relay push)."
        print(f"INFO: {msg}", file=sys.stderr, flush=True)
        out = {"ok": False, "host": "antigravity", "routing": "native_git", "message": msg}
        if emit_json:
            print(json.dumps(out, indent=2), flush=True)
        return 1, out

    relay, secret, admin = _resolve_auth(args, allow_knock=True)
    channel = pick_channel(relay, secret, args.channel, admin)

    if not explicit_files:
        # Ask phone repo for its exact manifest so we only transmit changed/added/deleted files!
        print(f"Fetching remote manifest from channel '{channel}'...", file=sys.stderr, flush=True)
        m_res = send_agent_command(relay, secret, "git_manifest", {"repo": args.repo or ""}, channel=channel, admin_key=admin, timeout_sec=90)
        if not m_res.get("ok"):
            if emit_json:
                print(json.dumps(m_res, indent=2), flush=True)
            return 1, m_res
        if m_res.get("manifestBlobId"):
            remote_manifest = proto.download_encrypted_blob(relay, secret, m_res["manifestBlobId"], admin_key=admin).get("manifest", {})
        else:
            remote_manifest = m_res.get("manifest") or {}
        local_manifest = proto.build_workspace_manifest(repo_root)
        for rel, meta in local_manifest.items():
            rem = remote_manifest.get(rel)
            if not rem or rem.get("sha256") != meta["sha256"]:
                explicit_files.append(rel)
        if args.commit:
            try:
                import flight_recorder as fr
                cp = fr.read_local_tier(fr.DEFAULT_LOCAL_DIR) or {}
                for rel in (cp.get("fileHashes") or {}).keys():
                    if rel in local_manifest and rel not in explicit_files:
                        explicit_files.append(rel)
                if args.sync_deletes:
                    for rel in (cp.get("deletedFiles") or []):
                        if rel not in local_manifest and rel not in deleted_files:
                            deleted_files.append(rel)
            except Exception:
                pass
        if args.sync_deletes:
            for rel in remote_manifest:
                if rel not in local_manifest and rel not in deleted_files:
                    deleted_files.append(rel)

    if not explicit_files and not deleted_files:
        out = {"ok": True, "changedCount": 0, "deletedCount": 0, "message": "Workspace already 100% identical to remote repo (0 changed files)."}
        if emit_json:
            print(json.dumps(out, indent=2), flush=True)
        return 0, out

    bundle = proto.pack_delta_bundle(repo_root, explicit_files, deleted_files)
    print(f"Packing delta bundle: {len(bundle['files'])} modified/added, {len(bundle['deleted'])} deleted...", file=sys.stderr, flush=True)
    blob = proto.upload_encrypted_blob(relay, secret, bundle, admin_key=admin)
    print(f"Uploaded encrypted blob {blob['blobId']} ({blob['bytes']} bytes, {blob['totalChunks']} chunk(s)).", file=sys.stderr, flush=True)

    target_cmd = "github_push_bundle" if channel == "android" else ("git_commit_push" if args.commit else "git_apply_bundle")
    res = send_agent_command(
        relay,
        secret,
        target_cmd,
        {
            "repo": args.repo or "",
            "blobId": blob["blobId"],
            "message": args.commit or "",
            "branch": args.branch,
            "remote": args.remote,
            "push": not args.no_push,
            "pullFirst": bool(args.pull_first),
            "allowDelete": bool(deleted_files),
        },
        channel=channel,
        admin_key=admin,
        timeout_sec=180,
    )
    if res.get("ok") and args.commit:
        try:
            import flight_recorder as fr
            fr.save_local_baseline(fr.DEFAULT_LOCAL_DIR, repo_root)
        except Exception:
            pass
    if emit_json:
        print(json.dumps(res, indent=2, ensure_ascii=False), flush=True)
    return (0 if res.get("ok") else 1), res


def cmd_push_workspace(args: argparse.Namespace) -> int:
    rc, _ = _push_workspace_impl(args, emit_json=True)
    return rc


def cmd_pull_workspace(args: argparse.Namespace) -> int:
    repo_root = Path(args.workspace or REPO_ROOT).resolve()
    sync_deletes = bool(getattr(args, "sync_deletes", False) or getattr(args, "mirror", False))
    dry_run = bool(getattr(args, "dry_run", False))
    from_gh = (getattr(args, "from_github", "") or "").strip()
    if getattr(args, "mirror", False) and not from_gh:
        from_gh = "guumachadooo/Cavern"

    if from_gh:
        # Direct authenticated GitHub API 1:1 pull/mirror (ZERO phone/Termux dependency!)
        res = ghdirect.pull_workspace_from_github(
            repo_root,
            owner_repo=from_gh,
            branch=args.branch,
            files=list(args.files or []) or None,
            sync_deletes=sync_deletes,
            dry_run=dry_run,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    relay, secret, admin = _resolve_auth(args, allow_knock=True)
    channel = pick_channel(relay, secret, args.channel, admin)
    m_res = send_agent_command(relay, secret, "git_manifest", {"repo": args.repo or ""}, channel=channel, admin_key=admin, timeout_sec=90)
    if not m_res.get("ok"):
        print(json.dumps(m_res, indent=2))
        return 1
    remote_manifest = (
        proto.download_encrypted_blob(relay, secret, m_res["manifestBlobId"], admin_key=admin).get("manifest", {})
        if m_res.get("manifestBlobId")
        else (m_res.get("manifest") or {})
    )
    local_manifest = proto.build_workspace_manifest(repo_root)
    to_fetch: list[str] = list(args.files or [])
    if not to_fetch:
        for rel, rmeta in remote_manifest.items():
            lmeta = local_manifest.get(rel)
            if not lmeta or lmeta.get("sha256") != rmeta.get("sha256"):
                to_fetch.append(rel)
    to_delete: list[str] = []
    if sync_deletes and not args.files:
        to_delete = sorted(rel for rel in local_manifest.keys() if rel not in remote_manifest)

    if dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "dryRun": True,
                    "source": f"channel:{channel}",
                    "head": m_res.get("head"),
                    "wouldUpdate": to_fetch,
                    "wouldDelete": to_delete,
                },
                indent=2,
            )
        )
        return 0

    if not to_fetch and not to_delete:
        print(json.dumps({"ok": True, "message": "AI Studio workspace already in sync with phone repo (0 files)."}, indent=2))
        return 0

    applied = {"written": [], "deleted": []}
    if to_fetch:
        exp_res = send_agent_command(relay, secret, "file_export_bundle", {"repo": args.repo or "", "paths": to_fetch}, channel=channel, admin_key=admin, timeout_sec=120)
        if not exp_res.get("ok"):
            print(json.dumps(exp_res, indent=2))
            return 1
        bundle = proto.download_encrypted_blob(relay, secret, exp_res["blobId"], admin_key=admin)
        applied = proto.apply_delta_bundle(repo_root, bundle, allow_delete=sync_deletes)
    if sync_deletes and to_delete:
        for rel in to_delete:
            clean, full = ghdirect._safe_resolve_under_root(repo_root, rel)
            if full.is_file() and not full.is_symlink():
                full.unlink()
                ghdirect._prune_empty_parents(repo_root, full.parent)
                applied["deleted"].append(clean)
    print(json.dumps({"ok": True, "source": f"channel:{channel}", "head": m_res.get("head"), "applied": applied}, indent=2))
    return 0


def cmd_vault(args: argparse.Namespace) -> int:
    action = args.vault_action
    relay_arg = (args.url or "").strip()
    admin_arg = (args.admin_key or "").strip()
    if action == "push":
        res = lcap.push_cloudflare_vault(
            relay_url=relay_arg,
            account_id=(args.account_id or "").strip(),
            worker_name=(args.worker_name or "").strip(),
            admin_key=admin_arg,
            set_worker_auth_secret=not bool(args.no_set_secret),
        )
    elif action == "pull":
        res = lcap.pull_cloudflare_vault(
            relay_url=relay_arg,
            admin_key=admin_arg,
        )
    elif action == "status":
        res = lcap.get_cloudflare_vault_status(
            relay_url=relay_arg,
            admin_key=admin_arg,
        )
    elif action == "delete":
        res = lcap.delete_cloudflare_vault(
            relay_url=relay_arg,
            admin_key=admin_arg,
        )
    else:
        res = {"ok": False, "error": f"Unknown vault action: {action}"}

    if not bool(getattr(args, "quiet", False)):
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def build_cavernize_cmd_payload(
    name: str,
    args_raw: str | dict[str, Any] = "{}",
    tier: int = 2,
    timeout_sec: int = 120,
) -> dict[str, Any]:
    """Build payload matching OmniAgentForegroundService.cs (`cmd`, JSON object `args`, int `tier`)."""
    if isinstance(args_raw, dict):
        parsed_args = args_raw
    else:
        raw_text = (args_raw or "{}").strip() or "{}"
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            raise ValueError("cavernize-cmd --args must be a JSON object (e.g. '{\"command\":\"...\"}').")
        parsed_args = parsed
    return {
        "cmd": name,
        "args": parsed_args,
        "tier": int(tier),
        "timeoutSec": min(150, max(15, int(timeout_sec) - 10)),
    }


def build_cavernize_watchdog_payload(
    timeout_sec: int = 6,
    reset_baseline: bool = False,
) -> dict[str, Any]:
    """Build payload for OmniAgentForegroundService `cavernize_watchdog` command."""
    return {
        "timeoutSec": max(2, min(15, int(timeout_sec))),
        "resetBaseline": bool(reset_baseline),
    }


def probe_cavernize_watchdog(
    relay: str,
    secret: str,
    admin: str = "",
    *,
    timeout_sec: int = 6,
    reset_baseline: bool = False,
) -> dict[str, Any]:
    """Run external Cavernize PID/heartbeat/ANR watchdog via OmniAgent Android.

    Uses native `cavernize_watchdog` when OmniAgent advertises it in channel
    capabilities, and falls back seamlessly to an externally bounded
    `cavernize_cmd ping` on older OmniAgent APKs.
    """
    clamped = max(2, min(15, int(timeout_sec)))
    payload = build_cavernize_watchdog_payload(clamped, reset_baseline=reset_baseline)

    # Fast capability check (~100ms) avoids wasting a round-trip on OmniAgent APKs prior to Q2
    supports_native_watchdog = True
    try:
        headers = proto.derive_agent_headers(secret, channel="termux", admin_key=admin)
        st, st_resp = proto.http_json("GET", f"{relay}/v1/agent/status?all=1", headers, timeout=6)
        if st == 200 and isinstance(st_resp, dict) and st_resp.get("ok"):
            ach = (st_resp.get("channels") or {}).get("android") or {}
            caps = ach.get("capabilities")
            if isinstance(caps, list) and caps:
                supports_native_watchdog = "cavernize_watchdog" in caps
    except Exception:
        pass

    res: dict[str, Any] = {}
    if supports_native_watchdog:
        t0 = time.monotonic()
        try:
            res = send_agent_command(
                relay,
                secret,
                "cavernize_watchdog",
                payload,
                channel="android",
                admin_key=admin,
                timeout_sec=max(18, clamped + 12),
                auto_wake=False,
            )
        except Exception as exc:
            return {
                "ok": False,
                "state": "WATCHDOG_TRANSPORT_ERROR",
                "alive": False,
                "pid": 0,
                "sessionId": "",
                "pidRestarted": False,
                "elapsedMs": int((time.monotonic() - t0) * 1000),
                "detail": f"{type(exc).__name__}: {exc}",
                "mode": "external_omniagent",
            }

        if res.get("state") in ("ALIVE", "UNRESPONSIVE_ANR", "PID_RESTARTED_CRASH", "NOT_INSTALLED", "SIGNATURE_MISMATCH"):
            out = dict(res)
            out["mode"] = "external_omniagent"
            return out

    err_txt = str(res.get("error") or res.get("body") or "")
    # Seamless fallback when phone runs OmniAgent APK prior to native `cavernize_watchdog`
    if (not supports_native_watchdog) or "unknown command" in err_txt.lower() or "not supported" in err_txt.lower() or not res.get("state"):
        t1 = time.monotonic()
        try:
            ping_res = send_agent_command(
                relay,
                secret,
                "cavernize_cmd",
                {"cmd": "ping", "args": {}, "tier": 0, "timeoutSec": clamped},
                channel="android",
                admin_key=admin,
                timeout_sec=max(16, clamped + 10),
                auto_wake=False,
            )
        except Exception as exc2:
            return {
                "ok": False,
                "state": "UNRESPONSIVE_ANR",
                "alive": False,
                "pid": 0,
                "sessionId": "",
                "pidRestarted": False,
                "elapsedMs": int((time.monotonic() - t1) * 1000),
                "detail": f"External ping timeout/error: {type(exc2).__name__}: {exc2}",
                "mode": "external_timed_ping_fallback",
            }
        body = str(ping_res.get("body") or "")
        pj: dict[str, Any] = {}
        if body.strip().startswith("{"):
            try:
                pj = json.loads(body)
            except Exception:
                pj = {}
        alive = bool(ping_res.get("ok")) and (pj.get("status") == "online" or bool(pj.get("sessionId")))
        return {
            "ok": alive,
            "state": "ALIVE" if alive else "UNRESPONSIVE_ANR",
            "alive": alive,
            "pid": int(pj.get("pid") or 0),
            "prevPid": 0,
            "sessionId": str(pj.get("sessionId") or ""),
            "prevSessionId": "",
            "pidRestarted": False,
            "consecutiveTimeouts": 0 if alive else 1,
            "pidChanges": 0,
            "uiHostAttached": bool(pj.get("uiHostAttached")),
            "appVersion": str(pj.get("appVersion") or ""),
            "elapsedMs": int(ping_res.get("elapsedMs") or ((time.monotonic() - t1) * 1000)),
            "detail": (
                f"Cavernize alive via external timed ping (sid={pj.get('sessionId', '')})"
                if alive
                else (str(ping_res.get("error") or body[:240] or f"Cavernize did not reply within {clamped}s"))
            ),
            "mode": "external_timed_ping_fallback",
        }
    return dict(res)


def _is_channel_online(relay: str, secret: str, channel: str, admin: str = "") -> bool:
    try:
        headers = proto.derive_agent_headers(secret, channel="termux", admin_key=admin)
        st, resp = proto.http_json("GET", f"{relay}/v1/agent/status?all=1", headers, timeout=10)
        if st == 200 and resp.get("ok"):
            ch = (resp.get("channels") or {}).get(channel) or {}
            return bool(ch.get("online"))
    except Exception:
        pass
    return False


def cmd_hot_exec(args: argparse.Namespace) -> int:
    import hot_probe_compiler as hpc

    relay, secret, admin = _resolve_auth(args, allow_knock=True)
    if args.file:
        src = Path(args.file).read_text(encoding="utf-8")
    elif args.code:
        src = args.code
    else:
        raise SystemExit("ERROR: Provide --file or --code for hot-exec.")

    # Default include_android=False to avoid CavernizeAndroid.TypeCheck assembly mismatch at runtime;
    # hot probes inspect CavernizeAndroid/Mono.Android via reflection unless --with-android-refs is explicit.
    include_android = bool(getattr(args, "with_android_refs", False)) and not bool(getattr(args, "no_android_refs", False))
    print(f"Compiling C# hot-probe with local .NET Roslyn (include_android={include_android})...", file=sys.stderr)
    comp = hpc.compile_hot_probe(src, probe_name=args.name, include_android=include_android)
    if not comp.get("ok"):
        print(json.dumps(comp, indent=2))
        return 1
    print(f"Compiled {comp['assemblyName']} ({comp['sizeBytes']} bytes) in {comp['elapsedMs']}ms.", file=sys.stderr)

    req_id = f"hot_{int(time.time())}_{secrets.token_hex(5)}"
    hot_args = hpc.build_signed_hot_exec_args(
        comp["dllBytes"],
        secret,
        req_id,
        entry_type=args.entry_type or "",
        args_json=args.args_json or "{}",
        timeout_sec=args.timeout,
    )

    if args.compile_only:
        out = {k: v for k, v in hot_args.items() if k != "dllBase64"}
        out["sizeBytes"] = comp["sizeBytes"]
        out["compileElapsedMs"] = comp["elapsedMs"]
        out["includeAndroid"] = include_android
        print(json.dumps(out, indent=2))
        return 0

    via = getattr(args, "via", "auto")
    code = (args.code_session or os.environ.get("CAVERN_SESSION_CODE") or "").strip()
    target_cav_chan = ""
    if via in ("android", "cavernize"):
        target_cav_chan = via
    elif via == "auto" and not code:
        if _is_channel_online(relay, secret, "android", admin):
            target_cav_chan = "android"
        elif _is_channel_online(relay, secret, "cavernize", admin):
            target_cav_chan = "cavernize"
    if target_cav_chan:
        res = send_agent_command(
            relay,
            secret,
            "cavernize_cmd",
            build_cavernize_cmd_payload("hot_exec", hot_args, tier=2, timeout_sec=max(90, args.timeout + 30)),
            channel=target_cav_chan,
            admin_key=admin,
            timeout_sec=max(90, args.timeout + 30),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    import live_bridge_client as lbc

    if not code:
        # Wake Cavernize Live Bridge v3 automatically if no active session code passed
        wake_res = lbc.wake_and_get_session(
            relay,
            secret,
            tier=2,
            duration_seconds=1800,
            reason=f"Live C# hot_exec ({args.name})",
            admin_key=admin,
            wait_seconds=120,
        )
        code = wake_res["sessionCode"]

    res = lbc.send_command_and_wait(
        relay,
        code,
        "hot_exec",
        args_obj=hot_args,
        admin_key=admin,
        timeout_seconds=args.timeout + 30,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def cmd_swarm(args: argparse.Namespace) -> int:
    relay, secret, admin = _resolve_auth(args, allow_knock=True)
    headers = proto.derive_agent_headers(secret, channel="termux", admin_key=admin)
    act = args.swarm_action
    if act == "enqueue":
        st, resp = proto.http_json(
            "POST",
            f"{relay}/v1/swarm/enqueue",
            headers,
            {
                "role": args.role,
                "title": args.title,
                "createdBy": args.worker_id,
                "instructions": args.instructions,
            },
        )
    elif act == "list":
        q = f"?status={urllib.parse.quote(args.status)}" if args.status else ""
        st, resp = proto.http_json("GET", f"{relay}/v1/swarm/list{q}", headers)
    elif act == "claim":
        st, resp = proto.http_json(
            "POST",
            f"{relay}/v1/swarm/claim",
            headers,
            {"workerId": args.worker_id, "role": args.role, "taskId": args.task_id},
        )
    elif act == "complete":
        st, resp = proto.http_json(
            "POST",
            f"{relay}/v1/swarm/complete",
            headers,
            {"taskId": args.task_id, "workerId": args.worker_id, "ok": not args.failed, "summary": args.summary},
        )
    elif act == "task":
        st, resp = proto.http_json("GET", f"{relay}/v1/swarm/task?taskId={urllib.parse.quote(args.task_id)}", headers)
    elif act == "clear":
        q = "?doneOnly=1" if args.done_only else ""
        st, resp = proto.http_json("DELETE", f"{relay}/v1/swarm/clear{q}", headers)
    else:
        raise SystemExit(f"Unknown swarm action: {act}")
    print(json.dumps(resp, indent=2, ensure_ascii=False))
    return 0 if st < 400 and resp.get("ok") else 1


def _needs_apk_ci(paths: list[str]) -> bool:
    code_prefixes = ("Cavern/", "Cavern.Format/", "CavernSamples/", ".github/workflows/BuildAndroid.yml")
    code_exts = (".cs", ".csproj", ".c", ".cpp", ".h", ".xml", ".axml", ".ttf", ".so")
    for p in paths:
        norm = p.replace("\\", "/")
        if norm == ".github/workflows/BuildAndroid.yml":
            return True
        if norm.startswith(code_prefixes) and norm.lower().endswith(code_exts):
            return True
    return False


def cmd_ship(args: argparse.Namespace) -> int:
    """Fast 1-shot ship pipeline (<30s): parallel diff+budget -> scoped verify -> parallel blob push -> parallel fleet push -> batched bounded Termux sync + Flight Recorder close."""
    import subprocess as sp

    t0 = time.monotonic()
    ws = Path(args.workspace or REPO_ROOT).resolve()
    owner_repo = args.owner_repo or "guumachadooo/Cavern"
    branch = args.branch or "master"
    termux_timeout = int(getattr(args, "termux_timeout", 18))
    full_verify = bool(getattr(args, "full_verify", False))
    timings_ms: dict[str, int] = {}

    def _progress(msg: str) -> None:
        _ship_log(msg, t0)

    # Stage 1: Run GitHub diff + file_budget_guard concurrently (~1.0-1.5s)
    _progress(f"diffing workspace against {owner_repo}@{branch}" + (" + file_budget..." if not args.no_verify else "..."))
    t_s1 = time.monotonic()
    budget_res = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_diff = pool.submit(
            ghdirect.diff_workspace_against_github,
            ws,
            owner_repo=owner_repo,
            branch=branch,
            sync_deletes=bool(args.sync_deletes),
        )
        f_budget = (
            pool.submit(
                sp.run,
                [sys.executable, "-B", str(ws / ".agents/scripts/file_budget_guard.py"), "--check", "--warn", "850", "--fail", "920"],
                cwd=str(ws),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if not args.no_verify
            else None
        )
        diff = f_diff.result()
        if f_budget is not None:
            budget_res = f_budget.result()
    timings_ms["diffAndBudget"] = int((time.monotonic() - t_s1) * 1000)

    if budget_res is not None and budget_res.returncode != 0:
        print(
            json.dumps(
                {"ok": False, "stage": "file_budget", "stdout": budget_res.stdout[-1500:], "stderr": budget_res.stderr[-1500:]},
                indent=2,
            ),
            flush=True,
        )
        return budget_res.returncode

    changed = list(diff["changed"])
    deleted = list(diff["deleted"])
    touched = changed + deleted
    _progress(f"diff ready ({len(changed)} modified/added, {len(deleted)} deleted) in {timings_ms['diffAndBudget']}ms")

    force_bypass_reason = str(getattr(args, "force_bypass_reason", "") or "").strip()

    # Stage 2a: Real-time AI Studio File Guard & Secret Quarantine check (<50ms)
    if not force_bypass_reason:
        try:
            dfp_scripts = ws / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
            if not dfp_scripts.is_dir():
                dfp_scripts = REPO_ROOT / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
            if dfp_scripts.is_dir():
                if str(dfp_scripts) not in sys.path:
                    sys.path.insert(0, str(dfp_scripts))
                import aistudio_guard_core  # noqa: E402

                guard_res = aistudio_guard_core.evaluate_file_guards(
                    ws,
                    changed,
                    deleted_files=deleted,
                    update_state=True,
                    sync_do=False,
                )
                if not guard_res.get("ok") or guard_res.get("quarantine_auto_mirror"):
                    _progress(f"DFP Guard Gate BLOCKED ship ({guard_res.get('status', 'FAIL')})")
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "stage": "guard_gate",
                                "status": guard_res.get("status", "FAIL"),
                                "quarantine_auto_mirror": bool(guard_res.get("quarantine_auto_mirror")),
                                "fails": guard_res.get("fails") or [],
                                "warns": guard_res.get("warns") or [],
                            },
                            indent=2,
                        ),
                        flush=True,
                    )
                    return 1
        except Exception:
            pass

    # Stage 2b (W66.3): Non-bypassable automatic postflight gate (unless explicit --force-bypass-reason)
    pf_res: dict[str, Any] | None = None
    postflight_ran_ok = False
    if not force_bypass_reason:
        t_pf = time.monotonic()
        try:
            dfp_scripts = ws / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
            if not dfp_scripts.is_dir():
                dfp_scripts = REPO_ROOT / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
            if dfp_scripts.is_dir():
                if str(dfp_scripts) not in sys.path:
                    sys.path.insert(0, str(dfp_scripts))
                import inspect  # noqa: E402
                import hookless_compat  # noqa: E402

                _progress("running automatic postflight gate...")
                pf_kwargs: dict[str, Any] = {
                    "do_sync": False,
                    "run_build": False,
                    "run_plugin_tests_flag": False,
                    "clear_snapshot": False,
                }
                try:
                    sig_params = inspect.signature(hookless_compat.run_postflight).parameters
                    if "clear_verify_flags" in sig_params or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
                    ):
                        pf_kwargs["clear_verify_flags"] = False
                except (TypeError, ValueError):
                    pass
                pf_res = hookless_compat.run_postflight(ws, **pf_kwargs)
                timings_ms["autoPostflight"] = int((time.monotonic() - t_pf) * 1000)
                if not pf_res.get("ok"):
                    _progress(f"automatic postflight BLOCKED ship ({pf_res.get('status', 'FAIL')}) in {timings_ms['autoPostflight']}ms")
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "stage": "postflight",
                                "status": pf_res.get("status", "FAIL"),
                                "fails": pf_res.get("fails") or [],
                                "warns": pf_res.get("warns") or [],
                                "hint": "Fix postflight failures above or pass --force-bypass-reason \"<why>\".",
                            },
                            indent=2,
                        ),
                        flush=True,
                    )
                    return 1
                postflight_ran_ok = True
                _progress(f"automatic postflight PASS in {timings_ms['autoPostflight']}ms")
        except Exception as exc_pf:
            _progress(f"automatic postflight error ({exc_pf})")
            print(
                json.dumps(
                    {
                        "ok": False,
                        "stage": "postflight",
                        "error": f"Automatic postflight raised {type(exc_pf).__name__}: {exc_pf}",
                    },
                    indent=2,
                ),
                flush=True,
            )
            return 1

    # Stage 2: Scoped verify_universal (--files <changed> takes ~0.5s non-plugin / ~6s plugin vs 43s for --all!)
    if not args.no_verify:
        t_v = time.monotonic()
        vu_script = ws / ".agents/plugins/dynamic-fractal-planner/scripts/verify_universal.py"
        if full_verify or len(changed) > 120:
            vu_cmd = [sys.executable, "-B", str(vu_script), "--all"]
            vu_mode = "all"
        else:
            vu_cmd = [sys.executable, "-B", str(vu_script), "--files", *changed]
            vu_mode = f"scoped({len(changed)})"
        _progress(f"running verify_universal ({vu_mode})...")
        vr = sp.run(vu_cmd, cwd=str(ws), capture_output=True, text=True, timeout=180, check=False)
        timings_ms["verifyUniversal"] = int((time.monotonic() - t_v) * 1000)
        if vr.returncode != 0:
            _progress(f"verify_universal FAILED in {timings_ms['verifyUniversal']}ms")
            print(
                json.dumps(
                    {"ok": False, "stage": "verify_universal", "stdout": vr.stdout[-1500:], "stderr": vr.stderr[-1500:]},
                    indent=2,
                ),
                flush=True,
            )
            return vr.returncode
        _progress(f"verify_universal PASS ({vu_mode}) in {timings_ms['verifyUniversal']}ms")

    if postflight_ran_ok or not args.no_verify:
        try:
            dfp_scripts = ws / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
            if not dfp_scripts.is_dir():
                dfp_scripts = REPO_ROOT / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
            if dfp_scripts.is_dir():
                if str(dfp_scripts) not in sys.path:
                    sys.path.insert(0, str(dfp_scripts))
                import aistudio_guard_core  # noqa: E402

                aistudio_guard_core.clear_guard_verification_flags(
                    ws,
                    cleared_verify=True,
                    cleared_build=bool((pf_res or {}).get("built")),
                    reset_turn_counts=True,
                    env=os.environ,
                    sync_do=False,
                )
        except Exception:
            pass

    commit_msg = args.commit.strip()
    if args.auto_skip_ci and "[skip ci]" not in commit_msg.lower() and not _needs_apk_ci(touched):
        commit_msg = f"{commit_msg} [skip ci]"

    # Stage 3: Push primary repo directly reusing precomputed_diff (defer Termux sync to single batched RPC in Stage 5!)
    t_p1 = time.monotonic()
    push_ns = argparse.Namespace(
        workspace=str(ws),
        commit=commit_msg,
        via=args.via,
        owner_repo=owner_repo,
        branch=branch,
        remote="origin",
        no_push=False,
        no_sync_termux=True,
        pull_first=False,
        sync_deletes=bool(args.sync_deletes),
        files=None,
        delete=None,
        url=args.url,
        pair_secret=args.pair_secret,
        admin_key=args.admin_key,
        channel=args.channel,
        repo=args.repo,
        timeout=args.timeout,
        termux_timeout=termux_timeout,
        force_bypass_reason=force_bypass_reason,
    )
    rc, push_res = _push_workspace_impl(push_ns, precomputed_diff=diff, progress_cb=_progress, emit_json=False)
    timings_ms["primaryPush"] = int((time.monotonic() - t_p1) * 1000)
    if rc != 0:
        print(json.dumps(push_res, indent=2, ensure_ascii=False), flush=True)
        return rc

    # Stage 4: Keep dynamic-fractal-planner synchronized across fractal + omniagent IN PARALLEL (still deferring Termux sync!)
    plugin_touched = any(p.replace("\\", "/").startswith(".agents/plugins/dynamic-fractal-planner/") for p in touched)
    plugin_sync_res: dict[str, Any] | None = None
    fleet_pushed_aliases: list[str] = []
    manifest: dict[str, Any] = {}
    try:
        import repo_federation as rfed

        manifest = rfed.load_manifest(ws)
        cav_ver = rfed._read_plugin_version(ws / ".agents" / "plugins" / "dynamic-fractal-planner")
        mroot = rfed.get_mount_root(manifest)
        frac_ver = rfed._read_plugin_version(rfed.get_repo_path("fractal", ws, manifest, mroot))
        if plugin_touched or (cav_ver and frac_ver and rfed._semver_tuple(cav_ver) > rfed._semver_tuple(frac_ver)):
            t_fl = time.monotonic()
            plugin_sync_res = rfed.auto_sync_plugin_fleet(
                ws,
                force=plugin_touched,
                no_sync_termux=True,
                progress_cb=_progress,
            )
            timings_ms["pluginFleetPush"] = int((time.monotonic() - t_fl) * 1000)
            fleet_pushed_aliases = list(plugin_sync_res.get("pushedAliases") or [])
    except Exception as exc:
        plugin_sync_res = {"ok": False, "error": str(exc)}

    # Stage 5: Finalize Termux batched pull + Flight Recorder close IN PARALLEL (hard-bounded timeout so ship never hangs!)
    t_fin = time.monotonic()
    primary_changed = int(push_res.get("changedCount") or 0) > 0 or int(push_res.get("deletedCount") or 0) > 0
    termux_entries: list[dict[str, Any]] = []
    if not bool(args.no_sync_termux):
        repos_cfg = manifest.get("repos") or {}
        if primary_changed:
            cav_spec = repos_cfg.get("cavern") or {}
            termux_entries.append(
                {
                    "alias": "cavern",
                    "termuxPath": args.repo or str(cav_spec.get("termuxPath") or "/root/.gemini/antigravity/scratch/Cavern"),
                    "branch": branch,
                    "remote": "origin",
                    "reconcileMirror": True,
                }
            )
        for alias in fleet_pushed_aliases:
            sp_cfg = repos_cfg.get(alias) or {}
            if sp_cfg.get("termuxPath"):
                termux_entries.append(
                    {
                        "alias": alias,
                        "termuxPath": str(sp_cfg["termuxPath"]),
                        "branch": str(sp_cfg.get("branch") or "main"),
                        "remote": "origin",
                        "reconcileMirror": False,
                        "globalPluginPath": str(sp_cfg.get("termuxGlobalPluginPath") or ""),
                    }
                )

    def _run_termux_batch() -> dict[str, Any]:
        if not termux_entries:
            return {"attempted": False, "ok": True, "reason": "no_sync_needed"}
        import repo_federation as rfed
        return rfed.sync_termux_repos_batch(
            termux_entries,
            timeout_sec=termux_timeout,
            url_arg=args.url or "",
            pair_secret_arg=args.pair_secret or "",
            admin_key_arg=args.admin_key or "",
            progress_cb=_progress,
        )

    def _run_fr_close() -> dict[str, Any]:
        if args.no_close_fr:
            return {"skipped": True}
        try:
            import flight_recorder as fr

            head_sha = str(push_res.get("head") or "")
            # Write Tier 1 local immediately (<15ms) + flush Cloud synchronously (~0.3s) + spawn background Termux flush so ship never stalls!
            res_loc = fr.close_session(
                workspace=ws,
                local_dir=fr.DEFAULT_LOCAL_DIR,
                commit=head_sha,
                note=commit_msg,
                next_step=args.next_step or "",
                use_remote=False,
            )
            cp = res_loc.get("checkpoint") or {}
            cloud_res: dict[str, Any] = {"skipped": True}
            auth = fr._try_resolve_remote_auth(args.url or "", args.pair_secret or "", args.admin_key or "")
            if auth:
                relay_u, sec_h, adm_k = auth
                try:
                    cloud_res = fr.write_cloud_tier(relay_u, sec_h, cp, None, admin_key=adm_k)
                    sem_cp = fr.extract_semantic_record(cp)
                    fr.write_cloud_tier(
                        relay_u,
                        sec_h,
                        sem_cp,
                        None,
                        admin_key=adm_k,
                        task_id=fr.CLOUD_SEMANTIC_TASK_ID,
                        env_ctx=fr.CLOUD_SEMANTIC_CTX,
                    )
                except Exception as exc_c:
                    cloud_res = {"ok": False, "error": str(exc_c)}
            bg_res = fr._spawn_background_remote_flush(
                fr.DEFAULT_LOCAL_DIR,
                apply_live_mirror=False,
                clear_mirror_state=True,
                url_arg=args.url or "",
                pair_secret_arg=args.pair_secret or "",
                admin_key_arg=args.admin_key or "",
            )
            return {
                "ok": True,
                "seq": cp.get("seq"),
                "status": cp.get("status"),
                "cloudOk": bool(cloud_res.get("ok")),
                "termuxBg": bg_res,
            }
        except Exception as exc_fr:
            return {"ok": False, "error": str(exc_fr)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_termux = pool.submit(_run_termux_batch)
        f_fr = pool.submit(_run_fr_close)
        termux_sync_res = f_termux.result()
        fr_close_res = f_fr.result()
    timings_ms["finalize"] = int((time.monotonic() - t_fin) * 1000)
    timings_ms["total"] = int((time.monotonic() - t0) * 1000)

    # Refresh gitless turn snapshot post-ship so next turn starts cleanly from shipped HEAD
    try:
        dfp_scripts = ws / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
        if dfp_scripts.is_dir():
            if str(dfp_scripts) not in sys.path:
                sys.path.insert(0, str(dfp_scripts))
            import hookless_compat  # noqa: E402

            hookless_compat.capture_turn_snapshot(ws, keep_snapshot=False)
    except Exception:
        pass

    final_out = dict(push_res)
    final_out["termuxSync"] = termux_sync_res
    if plugin_sync_res is not None:
        final_out["pluginFleetAutoSync"] = plugin_sync_res
    if not args.no_close_fr:
        final_out["flightRecorderClose"] = fr_close_res
    final_out["shipTimingsMs"] = timings_ms

    _progress(f"DONE in {timings_ms['total'] / 1000:.1f}s (head={final_out.get('head', '?')}, termux={termux_sync_res.get('mode', termux_sync_res.get('reason', '?'))})")
    print(json.dumps(final_out, indent=2, ensure_ascii=False), flush=True)
    fleet_ok = True if plugin_sync_res is None else bool(plugin_sync_res.get("ok", True))
    return 0 if (final_out.get("ok") and fleet_ok) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="OmniAgent v4 Full-Agent CLI (Antigravity 2 Controller).")
    parser.add_argument("--url", default="", help="Cloudflare Unified Hub v4 URL (or env CAVERN_RELAY_URL)")
    parser.add_argument("--pair-secret", default="", help="64-hex pairing key (or env CAVERN_BRIDGE_PAIR_SECRET)")
    parser.add_argument("--admin-key", default="", help="Optional Worker X-Admin-Key")
    parser.add_argument("--channel", default="auto", help="Target channel: auto|termux|android|debian")
    parser.add_argument("--repo", default="", help="Override remote git repo path")
    parser.add_argument("--timeout", type=int, default=120)

    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("status", help="Check online status of all agent channels (termux, android, debian)")
    sub.add_parser("ping", help="Ping target agent channel and print detected tools/environment")
    p_wl = sub.add_parser("wake-linux", help="Wake sleeping Termux/Debian PRoot daemon via OmniAgent Android `launch_termux_daemon`")
    p_wl.add_argument("--wait", type=float, default=15.0, help="Seconds to wait for termux channel heartbeat (default 15s)")

    p_cmd = sub.add_parser("cmd", help="Send any arbitrary OmniAgent command + JSON args")
    p_cmd.add_argument("name")
    p_cmd.add_argument("--args", default="{}")

    p_sh = sub.add_parser("shell", help="Run shell command on phone Termux or Debian PRoot")
    p_sh.add_argument("command")
    p_sh.add_argument("--debian", action="store_true", help="Execute inside Debian PRoot")
    p_sh.add_argument("--cwd", default="")

    sub.add_parser("capabilities", help="Inspect local AI Studio capabilities, secret presence & missing expected env alerts")

    p_ci = sub.add_parser("ci-status", help="Inspect latest GitHub Actions CI runs directly via local GITHUB_TOKEN")
    p_ci.add_argument("--owner-repo", default="guumachadooo/Cavern")
    p_ci.add_argument("--workflow", default="BuildAndroid.yml")
    p_ci.add_argument("--limit", type=int, default=5)

    p_sp = sub.add_parser("sync-parity", help="Verify exact 1:1 AI Studio <-> GitHub workspace parity (and optionally clean build/cache artifacts)")
    p_sp.add_argument("--workspace", default=str(REPO_ROOT))
    p_sp.add_argument("--owner-repo", default="guumachadooo/Cavern")
    p_sp.add_argument("--branch", default="master")
    p_sp.add_argument("--clean", action="store_true", help="Remove ephemeral caches (__pycache__, bin/, obj/, .metrics.jsonl, .model_modes.json, legacy vault) before checking parity")

    p_push = sub.add_parser("push-workspace", help="Diff AI Studio workspace -> direct GitHub API push (local-first) or phone git commit & push")
    p_push.add_argument("--workspace", default=str(REPO_ROOT))
    p_push.add_argument("--commit", default="", help="Commit message (if omitted, only applies files on phone without commit/push)")
    p_push.add_argument("--via", choices=("auto", "github", "phone"), default="auto", help="auto prefers local GITHUB_TOKEN direct push + Termux git_pull sync")
    p_push.add_argument("--owner-repo", default="guumachadooo/Cavern")
    p_push.add_argument("--branch", default="master")
    p_push.add_argument("--remote", default="origin")
    p_push.add_argument("--no-push", action="store_true")
    p_push.add_argument("--no-sync-termux", action="store_true", help="Skip automatic git_pull on phone Termux after direct GitHub push")
    p_push.add_argument("--pull-first", action="store_true")
    p_push.add_argument("--sync-deletes", action="store_true")
    p_push.add_argument("--files", nargs="*")
    p_push.add_argument("--delete", nargs="*")
    p_push.add_argument("--force-bypass-reason", default="", help="Auditable escape hatch reason if bypassing DFP Guard Gate")

    p_pull = sub.add_parser("pull-workspace", help="1:1 exact mirror pull from GitHub (zero phone dep) or phone repo into AI Studio workspace")
    p_pull.add_argument("--workspace", default=str(REPO_ROOT))
    p_pull.add_argument("--from-github", default="", help="Pull directly from GitHub owner/repo (e.g. guumachadooo/Cavern)")
    p_pull.add_argument("--branch", default="master")
    p_pull.add_argument("--sync-deletes", action="store_true", help="Delete local orphan files that no longer exist on target branch")
    p_pull.add_argument("--mirror", action="store_true", help="Shorthand for exact 1:1 GitHub mirror (--from-github guumachadooo/Cavern --sync-deletes)")
    p_pull.add_argument("--dry-run", action="store_true", help="Preview updates & orphan deletions without writing to disk")
    p_pull.add_argument("--files", nargs="*")

    p_vt = sub.add_parser("vault", help="Unified Single-Key Cloudflare Encrypted Secret Vault (unlock all tokens with ONLY CLOUDFLARE_API_TOKEN)")
    p_vt.add_argument("vault_action", choices=("push", "pull", "status", "delete"))
    p_vt.add_argument("--account-id", default="", help="Optional Cloudflare Account ID (auto-detected if omitted)")
    p_vt.add_argument("--worker-name", default="", help="Optional Cloudflare Worker name (auto-detected if omitted)")
    p_vt.add_argument("--no-set-secret", action="store_true", help="Skip updating VAULT_AUTH_HASH Worker secret during push")
    p_vt.add_argument("--quiet", action="store_true", help="Suppress JSON output (for silent boot hydration)")

    p_apk = sub.add_parser("install-apk", help="Download & install APK on phone via ADB/Shizuku/Android installer")
    p_apk.add_argument("--apk-url", required=True)
    p_apk.add_argument("--dest", default="/sdcard/Download/Cavernize-Android.apk")
    p_apk.add_argument("--method", default="auto", choices=("auto", "adb", "shizuku", "open"))

    p_lc = sub.add_parser("logcat", help="Tail live Android logcat via ADB/Shizuku")
    p_lc.add_argument("--lines", type=int, default=120)
    p_lc.add_argument("--filter", default="Cavernize")

    sub.add_parser("ag-discover", help="Discover local Antigravity Debian brain/conversations/scratch structure")

    p_ags = sub.add_parser("ag-sync", help="Write compact token-diet session mirror into Antigravity Debian")
    p_ags.add_argument("--title", required=True)
    p_ags.add_argument("--summary", required=True)
    p_ags.add_argument("--commit", default="")
    p_ags.add_argument("--next", default="")
    p_ags.add_argument("--session-id", default="")
    p_ags.add_argument("--files", nargs="*", default=[])

    p_hot = sub.add_parser("hot-exec", help="Compile C# probe locally & run LIVE in Cavernize RAM (zero APK rebuild!)")
    p_hot.add_argument("--file", default="")
    p_hot.add_argument("--code", default="")
    p_hot.add_argument("--name", default="HotProbe")
    p_hot.add_argument("--entry-type", default="")
    p_hot.add_argument("--args-json", default="{}")
    p_hot.add_argument("--code-session", default="", help="Optional existing Live Bridge CAV-... code")
    p_hot.add_argument("--via", choices=("auto", "android", "cavernize", "bridge"), default="auto", help="Transport: auto prefers online android IPC, then direct cavernize channel")
    p_hot.add_argument("--with-android-refs", action="store_true", help="Opt-in Android TypeCheck refs (default False; use reflection on device)")
    p_hot.add_argument("--no-android-refs", action="store_true", help="Compat flag (already default)")
    p_hot.add_argument("--compile-only", action="store_true")

    p_sw = sub.add_parser("swarm", help="Zero-API-cost Multi-Agent Swarm Task Bus (/v1/swarm/*)")
    p_sw.add_argument("swarm_action", choices=("enqueue", "list", "claim", "complete", "task", "clear"))
    p_sw.add_argument("--role", default="worker")
    p_sw.add_argument("--title", default="Task")
    p_sw.add_argument("--instructions", default="")
    p_sw.add_argument("--worker-id", default="aistudio-architect")
    p_sw.add_argument("--task-id", default="")
    p_sw.add_argument("--summary", default="")
    p_sw.add_argument("--status", default="")
    p_sw.add_argument("--failed", action="store_true")
    p_sw.add_argument("--done-only", action="store_true")

    p_conn = sub.add_parser("connect", help="OmniConnect v5 zero-paste auto-connect, vault & Smart Knock manager")
    p_conn.add_argument("--status-only", action="store_true", help="Inspect active auto-connect sources & relay health without knocking")
    p_conn.add_argument("--force-knock", action="store_true", help="Force a fresh P-256 ECDH Smart Knock even if credentials exist")
    p_conn.add_argument("--scope", default="workspace", choices=("session", "workspace"), help="Requested Smart Knock scope")
    p_conn.add_argument("--tier", type=int, default=2, choices=(0, 1, 2))
    p_conn.add_argument("--duration", type=int, default=3600)
    p_conn.add_argument("--reason", default="AI Studio auto-connect")
    p_conn.add_argument("--code", default="", help="Optional active Live Bridge session token")
    p_conn.add_argument("--knock-id", default="", help="Public 64-hex double-hashed Knock ID")
    p_conn.add_argument("--set-profile", action="store_true", help="Update public non-secret .agents/bridge_profile.json")
    p_conn.add_argument("--save-session", default="", help="Cache an active ephemeral CAV-... session token in local gitignored vault")
    p_conn.add_argument("--save-pair", default="", help="Cache pair secret in local gitignored vault (0600, never synced to Git)")
    p_conn.add_argument("--sync-public-profile", action="store_true", help="Also write derived public knockId (non-secret) into .agents/bridge_profile.json")
    p_conn.add_argument("--clear-vault", action="store_true", help="Wipe local gitignored .agents/.bridge_vault.json")

    p_cf = sub.add_parser("deploy-worker", help="Deploy Cloudflare Unified Hub Worker v6 (via local CF API token OR E2E via OmniAgent phone)")
    p_cf.add_argument("--file", default=str(REPO_ROOT / ".agents" / "docs" / "cloudflare_live_relay_worker.js"))
    p_cf.add_argument("--worker-name", default="")
    p_cf.add_argument("--no-do", action="store_true", help="Deploy without attaching SQLite Durable Object HUB_DO")
    p_cf.add_argument("--via", choices=("auto", "direct", "phone"), default="auto")

    p_cav = sub.add_parser("cavernize-cmd", help="Forward any Cavernize Live Bridge command via OmniAgent local signature-verified IPC")
    p_cav.add_argument("--name", required=True, help="Cavernize Live Bridge command (ping, quick_check, ultra_check, acoustic_audit, ui_tree, screenshot_ui, hot_exec, log_tail, etc.)")
    p_cav.add_argument("--args", default="{}", help="JSON object of arguments")
    p_cav.add_argument("--tier", type=int, default=2, choices=(0, 1, 2))

    p_wd = sub.add_parser("cavernize-watchdog", help="Run Q2 external OmniAgent PID/heartbeat/ANR timeout watchdog on Cavernize")
    p_wd.add_argument("--probe-timeout", type=int, default=6, help="External IPC ANR timeout seconds (2..15)")
    p_wd.add_argument("--reset-baseline", action="store_true", help="Reset OmniAgent stored PID/session baseline")

    sub.add_parser("recordings-list", help="List saved W64 floating diagnostic flight recordings from Cavernize")

    p_rpull = sub.add_parser("recording-pull", help="Pull a named W64 bug recording (manifest, summary, optional file & lossless audio blob)")
    p_rpull.add_argument("target", nargs="?", default="latest", help="Recording ID, partial name, or 'latest'")
    p_rpull.add_argument("--out-dir", default="/tmp/cavern_recordings", help="Local directory to write pulled bundle files")
    p_rpull.add_argument("--audio", action="store_true", help="Also upload and download captured post-DSP audio (FLAC/WAV) via Cloudflare /v1/blob/*")
    p_rpull.add_argument("--include-input-audio", action="store_true", help="Also fetch captured duplex input audio if present")
    p_rpull.add_argument("--file", dest="include_file", default="", help="Optional confined text file inside bundle (e.g. timeline.jsonl, logcat_slice.txt)")
    p_rpull.add_argument("--keep-blob", action="store_true", help="Do not delete temporary Cloudflare audio blob after download")

    p_cp = sub.add_parser("checkpoint", help="Anti-Cancellation 3-tier Session Flight Recorder (forwards to flight_recorder.py)")
    p_cp.add_argument("fr_args", nargs=argparse.REMAINDER, help="Arguments passed directly to flight_recorder.py (init|save|pin|resume|restore|status|close)")

    p_rsm = sub.add_parser("resume", help="1-shot zero-waste parallel session resume packet (forwards to flight_recorder.py resume)")
    p_rsm.add_argument("fr_args", nargs=argparse.REMAINDER, help="Flags forwarded to flight_recorder.py resume (--auto-restore|--compact|--json|--skip-github)")

    p_pin = sub.add_parser("pin", help="Zero-friction semantic breadcrumb write (forwards to flight_recorder.py pin)")
    p_pin.add_argument("fr_args", nargs=argparse.REMAINDER, help="Flags forwarded to flight_recorder.py pin (-b|--goal|--done|--pending|--next)")

    p_ship = sub.add_parser("ship", help="Fast 1-shot pipeline (<30s): parallel diff+budget -> scoped verify -> parallel push -> batched Termux sync + FR close")
    p_ship.add_argument("--commit", required=True, help="Commit message")
    p_ship.add_argument("--next", dest="next_step", default="", help="Next step saved to Flight Recorder & Antigravity handoff")
    p_ship.add_argument("--workspace", default=str(REPO_ROOT))
    p_ship.add_argument("--owner-repo", default="guumachadooo/Cavern")
    p_ship.add_argument("--branch", default="master")
    p_ship.add_argument("--via", choices=("auto", "github", "phone"), default="auto")
    p_ship.add_argument("--sync-deletes", action="store_true")
    p_ship.add_argument("--auto-skip-ci", action="store_true", help="Automatically append [skip ci] if no Android C#/C++/BuildAndroid.yml files changed")
    p_ship.add_argument("--no-verify", action="store_true")
    p_ship.add_argument("--full-verify", action="store_true", help="Run full-repo verify_universal --all instead of fast scoped --files check")
    p_ship.add_argument("--no-sync-termux", action="store_true")
    p_ship.add_argument("--termux-timeout", type=int, default=18, help="Max seconds to wait for batched Termux pull (0=fire-and-forget async, default=18)")
    p_ship.add_argument("--no-close-fr", action="store_true")
    p_ship.add_argument("--force-bypass-reason", default="", help="Auditable escape hatch reason required to bypass DFP Guard Gate and Stage 2b postflight")

    p_rep = sub.add_parser("repos", help="3-Repo Federation manager (status|hydrate|diff|push|sync-mirrors across Cavern, OmniAgent & Fractal)")
    p_rep.add_argument("fed_args", nargs=argparse.REMAINDER, help="Arguments passed to repo_federation.py")

    p_tr = sub.add_parser("transcript", help="W65 E2E AI Studio Tampermonkey transcript & X-Ray manager (xray|list|pull|tail|sync|delete|setup)")
    p_tr.add_argument("tr_args", nargs=argparse.REMAINDER, help="Arguments passed to antigravity_chat_sync.py")

    p_mesh = sub.add_parser("mesh", help="W64 Cloudflare DO Multi-Account Subagent & Cooperative Mesh Engine (subagent-spawn|subagent-work|subagent-complete|subagent-apply|plan-init|claim|heartbeat|stage|integrate|status|wait|clear)")
    p_mesh.add_argument("mesh_args", nargs=argparse.REMAINDER, help="Arguments passed to mesh_coordinator.py")

    p_hunt = sub.add_parser("hunt", help="Live Adversarial Bug-Hunter & Chaos Fuzzer against running Cavernize app (Q1-Q4 gates + --mode watch)")
    p_hunt.add_argument("--mode", choices=("quick", "standard", "deep", "watch"), default="standard")
    p_hunt.add_argument("--vectors", default="")
    p_hunt.add_argument("--no-mutate", action="store_true")
    p_hunt.add_argument("--strict-mode", action="store_true")
    p_hunt.add_argument("--golden-dir", default="")
    p_hunt.add_argument("--update-goldens", action="store_true")
    p_hunt.add_argument("--q2-p95-ms", type=float, default=12.0)
    p_hunt.add_argument("--q2-touch-ms", type=float, default=50.0)
    p_hunt.add_argument("--soak-cycles", type=int, default=16)
    p_hunt.add_argument("--contracts-file", default="")
    p_hunt.add_argument("--gate", action="store_true")
    p_hunt.add_argument("--duration", type=int, default=60)
    p_hunt.add_argument("--interval", type=float, default=3.0)
    p_hunt.add_argument("--out-md", default="/tmp/cavern_bug_hunt_latest.md")
    p_hunt.add_argument("--out-json", default="/tmp/cavern_bug_hunt_latest.json")
    p_hunt.add_argument("--quiet", action="store_true")

    args = parser.parse_args()

    if args.action == "cavernize-watchdog":
        relay, secret, admin = _resolve_auth(args, allow_knock=True)
        res = probe_cavernize_watchdog(
            relay,
            secret,
            admin,
            timeout_sec=args.probe_timeout,
            reset_baseline=args.reset_baseline,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.action == "hunt":
        import cavern_bug_hunter as bh
        forwarded_h: list[str] = ["--mode", args.mode, "--duration", str(args.duration), "--interval", str(args.interval), "--timeout", str(args.timeout)]
        if args.url:
            forwarded_h += ["--url", args.url]
        if args.pair_secret:
            forwarded_h += ["--pair-secret", args.pair_secret]
        if args.admin_key:
            forwarded_h += ["--admin-key", args.admin_key]
        if args.vectors:
            forwarded_h += ["--vectors", args.vectors]
        if args.no_mutate:
            forwarded_h.append("--no-mutate")
        if args.strict_mode:
            forwarded_h.append("--strict-mode")
        if args.golden_dir:
            forwarded_h += ["--golden-dir", args.golden_dir]
        if args.update_goldens:
            forwarded_h.append("--update-goldens")
        forwarded_h += ["--q2-p95-ms", str(args.q2_p95_ms), "--q2-touch-ms", str(args.q2_touch_ms), "--soak-cycles", str(args.soak_cycles)]
        if args.contracts_file:
            forwarded_h += ["--contracts-file", args.contracts_file]
        if args.gate:
            forwarded_h.append("--gate")
        if args.out_md:
            forwarded_h += ["--out-md", args.out_md]
        if args.out_json:
            forwarded_h += ["--out-json", args.out_json]
        if args.quiet:
            forwarded_h.append("--quiet")
        return bh.main(forwarded_h)

    if args.action == "repos":
        import repo_federation as rfed
        return rfed.main(list(args.fed_args or []))

    if args.action == "transcript":
        import antigravity_chat_sync as agcs
        tr_fwd: list[str] = []
        if args.url:
            tr_fwd += ["--url", args.url]
        if args.pair_secret:
            tr_fwd += ["--pair-secret", args.pair_secret]
        if args.admin_key:
            tr_fwd += ["--admin-key", args.admin_key]
        tr_fwd += list(args.tr_args or [])
        return agcs.main(tr_fwd)

    if args.action == "mesh":
        import mesh_coordinator as mcoord
        m_fwd: list[str] = []
        if args.url:
            m_fwd += ["--url", args.url]
        if args.pair_secret:
            m_fwd += ["--pair-secret", args.pair_secret]
        if args.admin_key:
            m_fwd += ["--admin-key", args.admin_key]
        m_fwd += list(args.mesh_args or [])
        return mcoord.main(m_fwd)

    if args.action in ("checkpoint", "resume", "pin"):
        import flight_recorder as fr
        forwarded: list[str] = []
        if args.url:
            forwarded += ["--url", args.url]
        if args.pair_secret:
            forwarded += ["--pair-secret", args.pair_secret]
        if args.admin_key:
            forwarded += ["--admin-key", args.admin_key]
        if args.action in ("resume", "pin"):
            forwarded.append(args.action)
        forwarded += list(args.fr_args or [])
        return fr.main(forwarded)

    if args.action == "capabilities":
        report = lcap.inspect_capabilities()
        try:
            import host_context  # noqa: E402

            hid = str((report.get("hostProfile") or {}).get("hostId") or "local-ide")
            report["baton"] = host_context.detect_baton_state(REPO_ROOT, hid)
            aud = host_context.audit_host_matrix(REPO_ROOT)
            report["hostMatrixCoverage"] = {
                "present": aud.get("present", False),
                "ok": aud.get("ok", True),
                "entries": aud.get("entry_count", 0),
                "unclassifiedCount": len(aud.get("unclassified") or []),
                "staleCount": len(aud.get("stale") or []),
            }
        except Exception:
            pass
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    if args.action == "ci-status":
        res = ghdirect.fetch_ci_runs(owner_repo=args.owner_repo, workflow=args.workflow, limit=args.limit)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.action == "sync-parity":
        res = ghdirect.verify_github_parity(
            Path(args.workspace or REPO_ROOT),
            owner_repo=args.owner_repo,
            branch=args.branch,
            clean=bool(args.clean),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.action == "connect":
        return cmd_connect(args)
    if args.action == "vault":
        return cmd_vault(args)
    if args.action == "pull-workspace":
        return cmd_pull_workspace(args)
    if args.action == "push-workspace":
        return cmd_push_workspace(args)
    if args.action == "ship":
        return cmd_ship(args)
    if args.action == "hot-exec":
        return cmd_hot_exec(args)
    if args.action == "swarm":
        return cmd_swarm(args)

    if args.action == "deploy-worker":
        worker_file = Path(args.file).expanduser().resolve()
        if not worker_file.is_file():
            print(json.dumps({"ok": False, "error": f"Worker file not found: {worker_file}"}))
            return 2
        local_cf_token = lcap.get_secret("CLOUDFLARE_API_TOKEN")
        if args.via == "direct" or (args.via == "auto" and local_cf_token):
            import deploy_worker as cf_deploy
            d_argv = ["--file", str(worker_file)]
            if args.worker_name:
                d_argv += ["--worker-name", args.worker_name]
            if args.no_do:
                d_argv.append("--no-do")
            return cf_deploy.main(d_argv)
        relay, secret, admin = _resolve_auth(args, allow_knock=True)
        script_text = worker_file.read_text(encoding="utf-8")
        blob = proto.upload_encrypted_blob(
            relay,
            secret,
            {"script": script_text, "file": worker_file.name},
            admin_key=admin,
            meta={"kind": "cloudflare_worker_js"},
        )
        res = send_agent_command(
            relay,
            secret,
            "cf_deploy_worker",
            {
                "blobId": blob["blobId"],
                "workerName": args.worker_name,
                "enableDurableObject": not args.no_do,
            },
            channel="android",
            admin_key=admin,
            timeout_sec=max(90, args.timeout),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    relay, secret, admin = _resolve_auth(args, allow_knock=True)
    if args.action == "wake-linux":
        res = wake_linux_daemon(relay, secret, admin_key=admin, wait_sec=float(args.wait))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.action == "status":
        headers = proto.derive_agent_headers(secret, channel="termux", admin_key=admin)
        st, resp = proto.http_json("GET", f"{relay}/v1/agent/status?all=1", headers, timeout=15)
        print(json.dumps(resp, indent=2, ensure_ascii=False))
        return 0 if st == 200 and resp.get("ok") else 1

    if args.action == "cavernize-cmd":
        payload = build_cavernize_cmd_payload(args.name, args.args, args.tier, args.timeout)
        cav_chan = pick_cavernize_channel(relay, secret, args.channel, admin)
        res = send_agent_command(
            relay,
            secret,
            "cavernize_cmd",
            payload,
            channel=cav_chan,
            admin_key=admin,
            timeout_sec=max(60, args.timeout),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.action == "recordings-list":
        payload = build_cavernize_cmd_payload("recordings_list", "{}", 0, args.timeout)
        cav_chan = pick_cavernize_channel(relay, secret, args.channel, admin)
        res = send_agent_command(
            relay,
            secret,
            "cavernize_cmd",
            payload,
            channel=cav_chan,
            admin_key=admin,
            timeout_sec=max(45, args.timeout),
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    if args.action == "recording-pull":
        req_args: dict[str, Any] = {
            "id": args.target,
            "includeSummary": True,
            "uploadAudioBlob": bool(args.audio),
            "includeInputAudio": bool(args.include_input_audio),
        }
        if args.include_file:
            req_args["includeFile"] = args.include_file
        payload = build_cavernize_cmd_payload("recording_get", json.dumps(req_args), 0, max(90, args.timeout))
        cav_chan = pick_cavernize_channel(relay, secret, args.channel, admin)
        res = send_agent_command(
            relay,
            secret,
            "cavernize_cmd",
            payload,
            channel=cav_chan,
            admin_key=admin,
            timeout_sec=max(120, args.timeout),
        )
        if not res.get("ok"):
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 1
        raw_out = res.get("output") or res.get("body") or ""
        try:
            rec_data = json.loads(raw_out) if isinstance(raw_out, str) else raw_out
        except Exception:
            print(json.dumps({"ok": False, "error": "Malformed recording_get response", "raw": str(raw_out)[:400]}, indent=2))
            return 1
        manifest = rec_data.get("manifest") or {}
        rec_id = str(manifest.get("Id") or manifest.get("id") or "unknown_rec")
        out_root = Path(args.out_dir).expanduser().resolve() / rec_id
        out_root.mkdir(parents=True, exist_ok=True)
        saved_files: list[str] = []
        manifest_path = out_root / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
        saved_files.append(str(manifest_path))
        if rec_data.get("summary"):
            sum_path = out_root / "summary.txt"
            sum_path.write_text(str(rec_data["summary"]), encoding="utf-8")
            saved_files.append(str(sum_path))
        if rec_data.get("requestedFile") and rec_data.get("fileContent") is not None:
            safe_leaf = Path(str(rec_data["requestedFile"])).name
            f_path = out_root / safe_leaf
            f_path.write_text(str(rec_data["fileContent"]), encoding="utf-8")
            saved_files.append(str(f_path))

        def _fetch_raw_b64_blob(blob_info: Any) -> dict[str, Any] | None:
            if not isinstance(blob_info, dict) or not blob_info.get("ok") or not blob_info.get("blobId"):
                return blob_info if isinstance(blob_info, dict) else None
            bid = str(blob_info["blobId"])
            total = int(blob_info.get("totalChunks") or 0)
            fname = Path(str(blob_info.get("fileName") or "audio_output.bin")).name
            expected_raw_sha = str(blob_info.get("sha256Raw") or "")
            headers = proto.derive_agent_headers(secret, channel="termux", admin_key=admin)
            base_url = proto.validate_https_url(relay)
            dest_file = out_root / fname
            hasher = hashlib.sha256()
            total_written = 0
            with dest_file.open("wb") as fh:
                for idx in range(total):
                    st, ch_resp = proto.http_json(
                        "GET",
                        f"{base_url}/v1/blob/chunk?blobId={urllib.parse.quote(bid)}&index={idx}",
                        headers,
                        timeout=45,
                    )
                    if st >= 400 or not ch_resp.get("ok"):
                        raise RuntimeError(f"Audio blob chunk {idx} fetch failed (HTTP {st}): {ch_resp}")
                    raw_chunk = base64.b64decode(ch_resp["data"])
                    fh.write(raw_chunk)
                    hasher.update(raw_chunk)
                    total_written += len(raw_chunk)
            actual_sha = hasher.hexdigest()
            if expected_raw_sha and actual_sha != expected_raw_sha:
                raise ValueError(f"Audio SHA-256 mismatch for {fname}: {actual_sha} != {expected_raw_sha}")
            if not args.keep_blob:
                try:
                    proto.http_json("DELETE", f"{base_url}/v1/blob/delete?blobId={urllib.parse.quote(bid)}", headers, timeout=15)
                except Exception:
                    pass
            saved_files.append(str(dest_file))
            return {"ok": True, "path": str(dest_file), "bytes": total_written, "sha256": actual_sha}

        audio_saved = _fetch_raw_b64_blob(rec_data.get("audioBlob"))
        input_saved = _fetch_raw_b64_blob(rec_data.get("inputAudioBlob"))
        out_summary = {
            "ok": True,
            "recordingId": rec_id,
            "name": manifest.get("Name") or manifest.get("name") or rec_id,
            "outDir": str(out_root),
            "savedFiles": saved_files,
            "audio": audio_saved,
            "inputAudio": input_saved,
            "fileError": rec_data.get("fileError"),
        }
        print(json.dumps(out_summary, indent=2, ensure_ascii=False))
        return 0

    channel = pick_channel(relay, secret, args.channel, admin)
    if args.action == "ping":
        res = send_agent_command(relay, secret, "ping", {"repo": args.repo}, channel=channel, admin_key=admin, timeout_sec=args.timeout)
    elif args.action == "cmd":
        res = send_agent_command(relay, secret, args.name, json.loads(args.args), channel=channel, admin_key=admin, timeout_sec=args.timeout)
    elif args.action == "shell":
        res = send_agent_command(
            relay, secret, "shell_exec",
            {"command": args.command, "debian": args.debian, "cwd": args.cwd or args.repo, "timeoutSec": args.timeout},
            channel=channel, admin_key=admin, timeout_sec=args.timeout + 15,
        )
    elif args.action == "install-apk":
        cmd_name = "install_apk_url" if channel == "android" else "install_apk"
        res = send_agent_command(
            relay, secret, cmd_name,
            {"url": args.apk_url, "dest": args.dest, "method": args.method},
            channel=channel, admin_key=admin, timeout_sec=max(args.timeout, 180),
        )
    elif args.action == "logcat":
        res = send_agent_command(
            relay, secret, "logcat_tail",
            {"lines": args.lines, "filter": args.filter},
            channel=channel, admin_key=admin, timeout_sec=max(120, args.timeout),
        )
        # Fallback to Cavernize own-UID sandbox logcat via OmniAgent Android IPC if ADB/Shizuku is unavailable
        if not res.get("ok") or not str(res.get("output") or "").strip():
            import cavern_bug_hunter as bh
            bridge = bh.LiveCavernBridge(relay, secret, admin, timeout_sec=min(30, args.timeout))
            own_out = bridge.fetch_logcat(lines=int(args.lines or 120), min_level="W" if not args.filter else "V")
            clean_lines = [ln for ln in own_out.splitlines() if ln.strip() and not bh.is_benign_logcat_line(ln)]
            if args.filter and clean_lines:
                import re as _re
                pat = _re.compile(args.filter, _re.IGNORECASE)
                clean_lines = [ln for ln in clean_lines if pat.search(ln)]
            own_out = "\n".join(clean_lines)
            if own_out.strip():
                res = {
                    "ok": True,
                    "cmd": "logcat_tail",
                    "source": "cavernize_ipc_sandbox",
                    "lines": len(clean_lines),
                    "output": own_out,
                }
    elif args.action == "ag-discover":
        res = send_agent_command(relay, secret, "ag_discover", {}, channel=channel, admin_key=admin, timeout_sec=max(120, args.timeout))
    elif args.action == "ag-sync":
        res = send_agent_command(
            relay, secret, "ag_sync_session",
            {
                "sessionId": args.session_id,
                "title": args.title,
                "summary": args.summary,
                "commit": args.commit,
                "next": args.next,
                "files": args.files,
                "repo": args.repo,
            },
            channel=channel, admin_key=admin, timeout_sec=max(120, args.timeout),
        )
    else:
        raise SystemExit(f"Unsupported action: {args.action}")

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("ok") else 1


def _emit_cli_piggyback_if_any() -> None:
    """Append <=5L compact guard/circuit-breaker/subagent alerts to stderr on AI Studio CLI calls."""
    try:
        dfp_scripts = REPO_ROOT / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts"
        if dfp_scripts.is_dir():
            if str(dfp_scripts) not in sys.path:
                sys.path.insert(0, str(dfp_scripts))
            import aistudio_guard_core  # noqa: E402

            lines = aistudio_guard_core.format_cli_piggyback_lines(REPO_ROOT, max_lines=5)
            if lines:
                print("\n".join(lines), file=sys.stderr, flush=True)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        _rc = main()
    finally:
        _emit_cli_piggyback_if_any()
    raise SystemExit(_rc)
