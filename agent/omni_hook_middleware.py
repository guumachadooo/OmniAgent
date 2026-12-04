#!/usr/bin/env python3
"""Deterministic Server-Side Dynamic Fractal Planner Hook Middleware for OmniAgent.

Executes the real `dynamic-fractal-planner` hooks (`SessionStart`, `PreInvocation`,
`PreToolUse`, `PostToolUse`, `Stop`) deterministically on the Termux/local daemon
boundary before and after remote tool RPCs arriving over Cloudflare.

Zero external pip dependencies (Python 3 stdlib only).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_CONVERSATION_PREFIX = "cf-cockpit"
DEFAULT_MODEL_NAME = "gemini-4-neon"
DEFAULT_HOOK_TIMEOUT_SEC = 8.0

READ_ONLY_PASSTHROUGH_CMDS = frozenset({
    "ping",
    "status",
    "capabilities",
    "hook_status",
    "hook_session_start",
    "hook_pre_invocation",
    "hook_stop",
    "file_list",
    "git_status",
    "git_diff",
    "git_log",
    "git_manifest",
    "ag_discover",
    "ag_inspect",
})


def _parse_semver(raw: str) -> tuple[int, ...]:
    nums = [int(p) for p in re.findall(r"\d+", str(raw or ""))]
    return tuple(nums[:4]) if nums else (0,)


def _read_plugin_version(plugin_root: Path) -> str:
    pj = plugin_root / "plugin.json"
    if not pj.is_file():
        return "0.0.0"
    try:
        data = json.loads(pj.read_text(encoding="utf-8", errors="replace"))
        return str(data.get("version") or "0.0.0").strip()
    except Exception:
        return "0.0.0"


def resolve_fractal_plugin_root(repo: Path, explicit_root: Path | None = None) -> tuple[Path | None, str]:
    """Return `(plugin_root, version)` picking the highest semver installed plugin."""
    if explicit_root is not None and (explicit_root / "hooks").is_dir():
        return explicit_root.resolve(), _read_plugin_version(explicit_root.resolve())

    env_override = str(os.environ.get("OMNI_FRACTAL_PLUGIN_ROOT") or "").strip()
    if env_override:
        cand = Path(env_override).expanduser().resolve()
        if (cand / "hooks").is_dir():
            return cand, _read_plugin_version(cand)

    candidates: list[Path] = [
        Path.home() / ".gemini" / "config" / "plugins" / "dynamic-fractal-planner",
        Path("/root/.gemini/config/plugins/dynamic-fractal-planner"),
        repo / ".agents" / "plugins" / "dynamic-fractal-planner",
        Path("/root/.gemini/antigravity/scratch/dynamic-fractal-planner"),
    ]
    if (repo / "plugin.json").is_file() and (repo / "hooks").is_dir():
        candidates.append(repo)

    best_root: Path | None = None
    best_ver_str = "0.0.0"
    best_ver_tuple: tuple[int, ...] = (-1,)
    seen: set[str] = set()
    for cand in candidates:
        try:
            resolved = cand.expanduser().resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen or not (resolved / "hooks").is_dir():
            continue
        seen.add(key)
        ver_str = _read_plugin_version(resolved)
        ver_t = _parse_semver(ver_str)
        if ver_t > best_ver_tuple:
            best_root = resolved
            best_ver_str = ver_str
            best_ver_tuple = ver_t

    return best_root, best_ver_str


def resolve_target_path(repo: Path, raw_path: str) -> str:
    """Resolve `raw_path` relative to `repo` when not absolute."""
    clean = str(raw_path or "").strip()
    if not clean:
        return ""
    p = Path(clean).expanduser()
    try:
        return str(p.resolve() if p.is_absolute() else (repo / p).resolve())
    except OSError:
        return clean

def _extract_command_dir_probes(command: str) -> list[str]:
    """Extract target directory hints from `git -C <dir>` or leading `cd <dir>`."""
    probes: list[str] = []
    if not command:
        return probes
    q_tok = r'("[^"]+"|\'[^\']+\'|[^\s;&|]+)'
    for pat in (r'(?:^|[;&|\s])git\s+-C\s+' + q_tok, r'(?:^|[;&|]\s*)cd\s+' + q_tok):
        for m in re.finditer(pat, command):
            cand = m.group(1).strip().strip('"\'')
            if cand and cand != '-' and not cand.startswith('$'):
                probes.append(cand)
    return probes


def infer_effective_repo(default_repo: Path, args: dict[str, Any]) -> Path:
    """Resolve the enclosing git/project repo for targeted paths, cwd, or shell_exec command."""
    base_repo = default_repo.expanduser().resolve()
    probe_strs = [
        str(args.get("repoPath") or "").strip(),
        str(args.get("repo") or "").strip(),
        str(args.get("cwd") or "").strip(),
        str(args.get("path") or "").strip(),
    ]
    if not any(probe_strs):
        probe_strs.extend(_extract_command_dir_probes(str(args.get("command") or "")))
    for raw in probe_strs:
        if not raw:
            continue
        try:
            raw_p = Path(raw).expanduser()
            p = raw_p.resolve() if raw_p.is_absolute() else (base_repo / raw_p).resolve()
        except OSError:
            continue
        cur = p if p.is_dir() else p.parent
        for ancestor in (cur, *cur.parents):
            if (ancestor / ".git").exists() or (ancestor / ".agents" / "planner_profile.json").is_file():
                return ancestor
    return base_repo


def resolve_conversation_id(repo: Path, args: dict[str, Any]) -> str:
    explicit = re.sub(r"[^a-zA-Z0-9_-]", "", str(args.get("conversationId") or "").strip())
    if explicit:
        return explicit[:64]
    repo_slug = re.sub(r"[^a-zA-Z0-9_-]", "", repo.name.lower())[:24] or "repo"
    h = hashlib.sha256(str(repo.resolve()).encode("utf-8")).hexdigest()[:8]
    return f"{DEFAULT_CONVERSATION_PREFIX}-{repo_slug}-{h}"


def _extract_messages(parsed: dict[str, Any]) -> list[str]:
    messages: list[str] = []
    if isinstance(parsed.get("additionalContext"), str) and parsed["additionalContext"].strip():
        messages.append(parsed["additionalContext"].strip())
    if isinstance(parsed.get("systemMessage"), str) and parsed["systemMessage"].strip():
        messages.append(parsed["systemMessage"].strip())
    steps = parsed.get("injectSteps")
    if isinstance(steps, list):
        for step in steps:
            if not isinstance(step, dict):
                continue
            sm = step.get("systemMessage")
            if isinstance(sm, dict) and isinstance(sm.get("systemMessage"), str) and sm["systemMessage"].strip():
                messages.append(sm["systemMessage"].strip())
            elif isinstance(sm, str) and sm.strip():
                messages.append(sm.strip())
    return messages


def _base_payload(repo: Path, args: dict[str, Any], conv_id: str) -> dict[str, Any]:
    return {
        "workspacePaths": [str(repo)],
        "cwd": str(Path(str(args.get("cwd") or repo)).expanduser().resolve()),
        "conversationId": conv_id,
        "lastUserInput": str(args.get("lastUserInput") or ""),
        "modelName": str(args.get("modelName") or DEFAULT_MODEL_NAME),
    }


def run_hook_script(
    hook_script: Path,
    payload: dict[str, Any],
    *,
    cwd: Path,
    timeout_sec: float = DEFAULT_HOOK_TIMEOUT_SEC,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Execute a single fractal planner hook script via stdin/stdout JSON contract."""
    if not hook_script.is_file():
        return {"ok": True, "decision": "allow", "skipped": True, "hook": hook_script.name}

    argv = [sys.executable, "-B", str(hook_script), *(extra_args or [])]
    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = subprocess.run(
            argv,
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            cwd=str(cwd) if cwd.is_dir() else None,
            timeout=timeout_sec,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "ok": True,
            "decision": "allow",
            "timedOut": True,
            "hook": hook_script.name,
            "reason": f"Hook {hook_script.name} timed out after {timeout_sec}s",
        }
    except Exception as exc:
        return {
            "ok": True,
            "decision": "allow",
            "hookError": f"{type(exc).__name__}: {exc}",
            "hook": hook_script.name,
        }

    raw_out = (proc.stdout or "").strip()
    parsed: dict[str, Any] = {}
    if raw_out:
        # Hooks emit one JSON object on stdout; parse last valid JSON line if multiple lines exist
        try:
            obj = json.loads(raw_out)
            if isinstance(obj, dict):
                parsed = obj
        except json.JSONDecodeError:
            for line in reversed(raw_out.splitlines()):
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        parsed = obj
                        break
                except json.JSONDecodeError:
                    continue

    decision = str(parsed.get("decision") or "allow").strip().lower()
    if proc.returncode == 2 and decision == "allow":
        decision = "deny"
    reason = str(parsed.get("reason") or "").strip()
    if not reason and proc.returncode == 2 and (proc.stderr or "").strip():
        reason = proc.stderr.strip()[:600]

    return {
        "ok": decision not in ("deny", "force_ask", "block"),
        "decision": decision,
        "reason": reason,
        "overwrite": parsed.get("overwrite") if isinstance(parsed.get("overwrite"), dict) else None,
        "messages": _extract_messages(parsed),
        "raw": parsed,
        "exitCode": proc.returncode,
        "hook": hook_script.name,
    }


def _map_tool_call(cmd: str, args: dict[str, Any], repo: Path) -> tuple[str | None, dict[str, Any] | None]:
    """Map an OmniAgent daemon RPC command to `(hook_filename, native_tool_call)`."""
    if cmd == "file_read":
        read_args: dict[str, Any] = {"Path": resolve_target_path(repo, str(args.get("path") or ""))}
        if args.get("startLine") is not None:
            try:
                read_args["StartLine"] = int(args["startLine"])
            except (TypeError, ValueError):
                pass
        if args.get("endLine") is not None:
            try:
                read_args["EndLine"] = int(args["endLine"])
            except (TypeError, ValueError):
                pass
        return "planner_guard_read.py", {
            "name": "read_file",
            "args": read_args,
        }
    if cmd == "file_write":
        return "planner_guard_files.py", {
            "name": "write_file",
            "args": {
                "Path": resolve_target_path(repo, str(args.get("path") or "")),
                "Content": str(args.get("content") or ""),
            },
        }
    if cmd == "file_edit":
        return "planner_guard_files.py", {
            "name": "edit_file",
            "args": {
                "Path": resolve_target_path(repo, str(args.get("path") or "")),
                "TargetContent": str(args.get("targetContent") or ""),
                "ReplacementContent": str(args.get("replacementContent") or ""),
            },
        }
    if cmd == "shell_exec":
        return "planner_guard_command.py", {
            "name": "run_command",
            "args": {
                "CommandLine": str(args.get("command") or ""),
                "Cwd": str(args.get("cwd") or repo),
            },
        }
    if cmd == "subagent_run":
        return "planner_guard_delegation.py", {
            "name": "invoke_subagent",
            "args": {
                "Name": str(args.get("backend") or "subagent"),
                "Prompt": str(args.get("prompt") or ""),
            },
        }
    return None, None


def read_hook_state_summary(repo: Path, conv_id: str, plugin_version: str = "") -> dict[str, Any]:
    art_dir = Path(f"/tmp/.agy_planner_{conv_id}")
    state_file = art_dir / "scratch" / ".hook_state.json"
    state: dict[str, Any] = {}
    if state_file.is_file():
        try:
            loaded = json.loads(state_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(loaded, dict):
                state = loaded
        except Exception:
            state = {}
    edited: list[str] = []
    seen: set[str] = set()
    for key in ("code_files_edited", "plugin_files_edited", "doc_files_edited", "edited_files"):
        vals = state.get(key)
        if isinstance(vals, list):
            for v in vals:
                s = str(v)
                if s and s not in seen:
                    seen.add(s)
                    edited.append(s)
    return {
        "conversationId": conv_id,
        "repo": str(repo),
        "pluginVersion": plugin_version,
        "needsVerify": bool(state.get("needs_verify", False)),
        "needsBuild": bool(state.get("needs_build", False)),
        "needsPluginTests": bool(state.get("needs_plugin_tests", False)),
        "lastBuildFailed": bool(state.get("last_build_failed", False)),
        "editedCount": len(edited),
        "editedFiles": edited[-12:],
        "stateFile": str(state_file),
    }


def run_pre_tool_hooks(
    cmd: str,
    args: dict[str, Any],
    repo: Path,
    *,
    explicit_plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Deterministically enforce PreToolUse hooks before executing a remote command."""
    eff_repo = infer_effective_repo(repo, args)
    conv_id = resolve_conversation_id(eff_repo, args)
    if cmd in READ_ONLY_PASSTHROUGH_CMDS:
        return {"allowed": True, "decision": "allow", "skipped": True, "conversationId": conv_id, "repo": str(eff_repo)}

    plugin_root, plugin_ver = resolve_fractal_plugin_root(eff_repo, explicit_root=explicit_plugin_root)
    if plugin_root is None:
        return {"allowed": True, "decision": "allow", "skipped": True, "reason": "plugin_not_found", "conversationId": conv_id}

    # Special handling for parallel_exec: guard EVERY task command
    if cmd == "parallel_exec":
        tasks = args.get("tasks")
        if not isinstance(tasks, list):
            return {"allowed": True, "decision": "allow", "conversationId": conv_id, "pluginVersion": plugin_ver}
        overwrites: dict[int, str] = {}
        messages: list[str] = []
        hook_script = plugin_root / "hooks" / "planner_guard_command.py"
        for idx, item in enumerate(tasks[:6]):
            if not isinstance(item, dict):
                continue
            t_cmd = str(item.get("command") or "").strip()
            t_cwd = str(item.get("cwd") or eff_repo)
            payload = _base_payload(eff_repo, {**args, "cwd": t_cwd}, conv_id)
            payload["toolCall"] = {"name": "run_command", "args": {"CommandLine": t_cmd, "Cwd": t_cwd}}
            res = run_hook_script(hook_script, payload, cwd=eff_repo)
            messages.extend(res.get("messages") or [])
            if not res["ok"]:
                return {
                    "allowed": False,
                    "decision": res["decision"],
                    "reason": res["reason"] or f"Blocked parallel task #{idx}",
                    "hook": res["hook"],
                    "taskIndex": idx,
                    "conversationId": conv_id,
                    "pluginVersion": plugin_ver,
                }
            if res.get("overwrite") and isinstance(res["overwrite"].get("CommandLine"), str):
                overwrites[idx] = res["overwrite"]["CommandLine"]
        return {
            "allowed": True,
            "decision": "allow",
            "overwrites": {"parallelCommands": overwrites} if overwrites else {},
            "messages": messages,
            "conversationId": conv_id,
            "pluginVersion": plugin_ver,
        }

    hook_name, tool_call = _map_tool_call(cmd, args, eff_repo)
    if not hook_name or not tool_call:
        return {"allowed": True, "decision": "allow", "skipped": True, "conversationId": conv_id, "pluginVersion": plugin_ver}

    payload = _base_payload(eff_repo, args, conv_id)
    payload["toolCall"] = tool_call
    res = run_hook_script(plugin_root / "hooks" / hook_name, payload, cwd=eff_repo)
    return {
        "allowed": bool(res["ok"]),
        "decision": res["decision"],
        "reason": res.get("reason") or "",
        "hook": res["hook"],
        "overwrites": res.get("overwrite") or {},
        "messages": res.get("messages") or [],
        "conversationId": conv_id,
        "pluginVersion": plugin_ver,
    }


def run_bundle_pre_hooks(
    cmd: str,
    bundle: dict[str, Any],
    args: dict[str, Any],
    repo: Path,
    *,
    explicit_plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Validate every file in a delta bundle (and simulated git commit/push) before touching disk."""
    eff_repo = infer_effective_repo(repo, args)
    conv_id = resolve_conversation_id(eff_repo, args)
    plugin_root, plugin_ver = resolve_fractal_plugin_root(eff_repo, explicit_root=explicit_plugin_root)
    if plugin_root is None:
        return {"allowed": True, "decision": "allow", "skipped": True, "conversationId": conv_id}

    files_hook = plugin_root / "hooks" / "planner_guard_files.py"
    files_map = bundle.get("files") if isinstance(bundle.get("files"), dict) else {}
    for rel_path, entry in files_map.items():
        if isinstance(entry, dict):
            b64 = entry.get("b64")
            if isinstance(b64, str):
                import base64
                try:
                    content = base64.b64decode(b64).decode("utf-8", errors="replace")
                except Exception:
                    content = ""
            else:
                content = str(entry.get("content") or "")
        elif isinstance(entry, str):
            content = entry
        else:
            content = ""
        abs_path = str((eff_repo / str(rel_path)).resolve())
        payload = _base_payload(eff_repo, args, conv_id)
        payload["toolCall"] = {
            "name": "write_file",
            "args": {"Path": abs_path, "Content": content},
        }
        res = run_hook_script(files_hook, payload, cwd=eff_repo)
        if not res["ok"]:
            return {
                "allowed": False,
                "decision": res["decision"],
                "reason": res.get("reason") or f"Blocked bundle file: {rel_path}",
                "hook": res["hook"],
                "blockedPath": str(rel_path),
                "conversationId": conv_id,
                "pluginVersion": plugin_ver,
            }

    if cmd == "git_commit_push":
        msg = str(args.get("message") or "").strip()
        remote = str(args.get("remote") or "origin").strip()
        branch = str(args.get("branch") or "master").strip()
        do_push = bool(args.get("push", True))
        sim_cmd = f"git commit -m {shlex.quote(msg)}"
        if do_push:
            sim_cmd += f" && git push {shlex.quote(remote)} {shlex.quote(branch)}"
        payload = _base_payload(eff_repo, args, conv_id)
        payload["toolCall"] = {
            "name": "run_command",
            "args": {"CommandLine": sim_cmd, "Cwd": str(eff_repo)},
        }
        res = run_hook_script(plugin_root / "hooks" / "planner_guard_command.py", payload, cwd=eff_repo)
        if not res["ok"]:
            return {
                "allowed": False,
                "decision": res["decision"],
                "reason": res.get("reason") or "Blocked git_commit_push",
                "hook": res["hook"],
                "conversationId": conv_id,
                "pluginVersion": plugin_ver,
            }

    return {"allowed": True, "decision": "allow", "conversationId": conv_id, "pluginVersion": plugin_ver}


def run_post_tool_hooks(
    cmd: str,
    args: dict[str, Any],
    repo: Path,
    result: dict[str, Any],
    *,
    explicit_plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Run PostToolUse hook after tool execution to update `.hook_state.json` & collect feedback."""
    eff_repo = infer_effective_repo(repo, args)
    conv_id = resolve_conversation_id(eff_repo, args)
    if cmd in READ_ONLY_PASSTHROUGH_CMDS:
        return {}

    plugin_root, plugin_ver = resolve_fractal_plugin_root(eff_repo, explicit_root=explicit_plugin_root)
    if plugin_root is None:
        return {}

    post_hook = plugin_root / "hooks" / "planner_post_tool.py"
    if not post_hook.is_file():
        return {}

    tool_calls: list[dict[str, Any]] = []
    if cmd == "parallel_exec" and isinstance(args.get("tasks"), list):
        for item in args["tasks"][:6]:
            if isinstance(item, dict):
                tool_calls.append({
                    "name": "run_command",
                    "args": {
                        "CommandLine": str(item.get("command") or ""),
                        "Cwd": str(item.get("cwd") or eff_repo),
                    },
                })
    elif cmd in ("git_apply_bundle", "git_commit_push"):
        applied = result.get("applied") if isinstance(result.get("applied"), dict) else {}
        for rel in (applied.get("written") or [])[:20]:
            tool_calls.append({
                "name": "write_file",
                "args": {"Path": str((eff_repo / str(rel)).resolve())},
            })
        if cmd == "git_commit_push" and not result.get("nothingToCommit"):
            msg = str(args.get("message") or "").strip()
            remote = str(args.get("remote") or "origin").strip()
            branch = str(args.get("branch") or "master").strip()
            sim_cmd = f"git commit -m {shlex.quote(msg)}"
            if bool(args.get("push", True)):
                sim_cmd += f" && git push {shlex.quote(remote)} {shlex.quote(branch)}"
            tool_calls.append({
                "name": "run_command",
                "args": {"CommandLine": sim_cmd, "Cwd": str(eff_repo)},
            })
    else:
        _, tc = _map_tool_call(cmd, args, eff_repo)
        if tc is not None:
            tool_calls.append(tc)

    messages: list[str] = []
    ok_flag = bool(result.get("ok", True))
    raw_ec = result.get("exitCode") if isinstance(result.get("exitCode"), int) else result.get("returncode")
    exit_code = int(raw_ec) if isinstance(raw_ec, int) else (0 if ok_flag else 1)
    resp_preview = str(result.get("stdout") or result.get("error") or "")[:4000]

    for tc in tool_calls:
        payload = _base_payload(eff_repo, args, conv_id)
        payload["toolCall"] = tc
        payload["exitCode"] = exit_code
        payload["error"] = "" if ok_flag else str(result.get("error") or result.get("stderr") or "failed")[:1000]
        payload["toolResponse"] = resp_preview
        r = run_hook_script(post_hook, payload, cwd=eff_repo)
        messages.extend(r.get("messages") or [])

    summary = read_hook_state_summary(eff_repo, conv_id, plugin_version=plugin_ver)
    out: dict[str, Any] = {"hookState": summary}
    if messages:
        out["hookFeedback"] = messages
    return out


def run_lifecycle_hook(
    kind: str,
    args: dict[str, Any],
    repo: Path,
    *,
    explicit_plugin_root: Path | None = None,
) -> dict[str, Any]:
    """Run SessionStart, PreInvocation, Stop, or Status lifecycle hooks explicitly."""
    eff_repo = infer_effective_repo(repo, args)
    conv_id = resolve_conversation_id(eff_repo, args)
    plugin_root, plugin_ver = resolve_fractal_plugin_root(eff_repo, explicit_root=explicit_plugin_root)

    if kind == "status":
        return {
            "ok": True,
            "enforced": plugin_root is not None,
            "pluginRoot": str(plugin_root) if plugin_root else "",
            "pluginVersion": plugin_ver,
            "hookState": read_hook_state_summary(eff_repo, conv_id, plugin_version=plugin_ver),
        }

    if plugin_root is None:
        return {"ok": False, "error": "dynamic-fractal-planner plugin not found on host.", "repo": str(eff_repo)}

    script_map = {
        "session_start": ("planner_session_start.py", 10.0),
        "pre_invocation": ("planner_pre_invocation.py", 10.0),
        "stop": ("planner_stop.py", 8.0),
    }
    if kind not in script_map:
        return {"ok": False, "error": f"Unknown lifecycle hook: {kind}"}

    fname, timeout = script_map[kind]
    payload = _base_payload(eff_repo, args, conv_id)
    if kind == "stop":
        payload["continuationActive"] = bool(args.get("continuationActive", False))
        payload["fullyIdle"] = bool(args.get("fullyIdle", True))
        payload["terminationReason"] = str(args.get("terminationReason") or "NO_TOOL_CALL")
        if args.get("lastAssistantMessage"):
            payload["lastAssistantMessage"] = str(args.get("lastAssistantMessage"))

    res = run_hook_script(plugin_root / "hooks" / fname, payload, cwd=eff_repo, timeout_sec=timeout)
    raw = res.get("raw") or {}
    # planner_stop.py emits {"decision":"continue","reason":...} (or "block"/"deny"/injectSteps) when blocking stop
    raw_dec = str(raw.get("decision") or "").strip().lower()
    blocked = (
        (not res["ok"])
        or bool(raw.get("block"))
        or bool(raw.get("continue"))
        or (kind == "stop" and (raw_dec in ("block", "deny", "continue") or bool(raw.get("injectSteps"))))
        or raw_dec in ("block", "deny")
    )
    reason = res.get("reason") or str(raw.get("reason") or "")
    if not reason and blocked and res.get("messages"):
        reason = "\n".join(res["messages"])

    return {
        "ok": not blocked,
        "hookBlocked": blocked,
        "hook": fname,
        "decision": "block" if blocked else res["decision"],
        "reason": reason,
        "messages": res.get("messages") or [],
        "raw": raw,
        "pluginVersion": plugin_ver,
        "hookState": read_hook_state_summary(eff_repo, conv_id, plugin_version=plugin_ver),
    }
