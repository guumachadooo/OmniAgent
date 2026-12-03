#!/usr/bin/env python3
"""AI Studio Container Shell Shims — Zero-Opt-In PreToolUse & PostToolUse Parity (DFP v2.28.0, W66.1).

Installs lightweight (`<2ms` fast-path) marker-tagged POSIX wrappers in `/usr/local/bin/`
for `{cat, sleep, ps, python3, git, gh}` strictly on root `ai-studio-cloud` containers
(verified via `host_context.detect_host` + `/app/control-plane-api` + `euid==0`).

Design invariants:
  1. Zero impact on `antigravity-termux`, `ci-runner`, `local-ide`, or non-root hosts
     (`install_shims` cleanly returns `skipped=True` and writes nothing).
  2. Zero impact on container daemons (`server.mjs`, `live_sync_watcher.py`, `nginx`):
     the POSIX wrapper checks `DFP_SHIM_ACTIVE`, `DFP_BYPASS_SHIMS`, `$PWD` prefix, and
     grandparent `/proc/<gppid>/cmdline` containing `control-plane-api` before ever
     invoking Python — non-agent processes `exec` the real binary immediately.
  3. Reuses `planner_guard_command.py` (`check_raw_cat_log`, `check_polling_command`,
     `check_extra_requests_before_ship`, `check_declarative_command_guards`,
     `_inject_plugin_tests_fast`) and `aistudio_guard_core.py` (`same_cmd_fails`,
     Circuit Breaker, `<=3L` stderr alert piggyback).
  4. 100% reversible via `--uninstall` (removes ONLY files containing `# DFP_AISTUDIO_SHIM_V1`).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Mapping

SCRIPTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS_DIR.parent
HOOKS_DIR = PLUGIN_ROOT / "hooks"
for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import aistudio_guard_core  # noqa: E402
import host_context  # noqa: E402
import planner_guard_command as pgc  # noqa: E402
from planner_state import load_project_profile  # noqa: E402

SHIM_MARKER = "# DFP_AISTUDIO_SHIM_V1"
SHIM_COMMANDS: tuple[str, ...] = ("cat", "sleep", "ps", "python3", "git", "gh")
DEFAULT_SHIM_DIR = Path("/usr/local/bin")
DEFAULT_CONTROL_PLANE_DIR = Path("/app/control-plane-api")
LONG_SLEEP_DENY_SECS = 15.0

_SELF_EXEMPT_SCRIPTS = frozenset({
    "aistudio_shell_shims.py",
    "plan_tool.py",
    "flight_recorder.py",
    "hookless_compat.py",
    "log_digest.py",
})


def _resolve_real_binary(cmd_name: str, shim_dir: Path) -> str | None:
    """Locate the real system binary outside `shim_dir` (never resolving to a DFP shim)."""
    shim_resolved = shim_dir.resolve()
    search_dirs: list[Path] = []
    for raw_dir in os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin").split(os.pathsep):
        if raw_dir:
            p = Path(raw_dir)
            if p not in search_dirs:
                search_dirs.append(p)
    for fallback in (Path("/usr/bin"), Path("/bin"), Path("/usr/sbin"), Path("/sbin")):
        if fallback not in search_dirs:
            search_dirs.append(fallback)

    for d in search_dirs:
        try:
            if d.resolve() == shim_resolved:
                continue
        except OSError:
            pass
        cand = d / cmd_name
        if not cand.is_file() or not os.access(cand, os.X_OK):
            continue
        try:
            head = cand.read_bytes()[:128]
            if SHIM_MARKER.encode("ascii") in head:
                continue
        except OSError:
            continue
        return str(cand)
    return None


def is_aistudio_shim_eligible(
    repo: Path,
    *,
    shim_dir: Path = DEFAULT_SHIM_DIR,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str, str]:
    """Return `(eligible, host_id, reason)` ensuring shims ONLY install on root `ai-studio-cloud`."""
    e = env if env is not None else os.environ
    host = host_context.detect_host(Path(repo).resolve(), env=e)
    host_id = str(host.get("host_id") or "local-ide")

    if str(e.get("DFP_DISABLE_SHELL_SHIMS") or "") == "1":
        return False, host_id, "disabled_by_env"

    if str(e.get("DFP_SHIM_ALLOW_TEST_HOST") or "") == "1":
        return True, host_id, "test_override"

    if host_id != "ai-studio-cloud":
        return False, host_id, f"non_aistudio_host:{host_id}"

    if hasattr(os, "geteuid") and os.geteuid() != 0:
        return False, host_id, "non_root"

    if not DEFAULT_CONTROL_PLANE_DIR.exists():
        return False, host_id, "no_control_plane_api"

    if not shim_dir.is_dir() or not os.access(shim_dir, os.W_OK):
        return False, host_id, f"shim_dir_not_writable:{shim_dir}"

    return True, host_id, "eligible"


def render_shim_script(
    cmd_name: str,
    real_bin: str,
    helper_script: Path,
    workspace: Path,
    python_bin: str,
) -> str:
    """Render minimal `<2ms` POSIX `/bin/sh` wrapper guarding only agent `control-plane-api` commands."""
    q_cmd = shlex.quote(cmd_name)
    q_real = shlex.quote(real_bin)
    q_helper = shlex.quote(str(helper_script.resolve()))
    q_ws = shlex.quote(str(workspace.resolve()))
    q_py = shlex.quote(python_bin)
    ws_str = str(workspace.resolve()).rstrip("/")
    return (
        "#!/bin/sh\n"
        f"{SHIM_MARKER}\n"
        f"REAL={q_real}\n"
        'if [ "${DFP_SHIM_ACTIVE:-0}" = "1" ] || [ "${DFP_BYPASS_SHIMS:-0}" = "1" ]; then\n'
        '  exec "$REAL" "$@"\n'
        "fi\n"
        'case "$PWD" in\n'
        f'  "{ws_str}"|"{ws_str}"/*) ;;\n'
        '  *) exec "$REAL" "$@" ;;\n'
        "esac\n"
        "_dfp_is_agent_parent() {\n"
        '  _p="$PPID"\n'
        "  _d=0\n"
        '  while [ "$_d" -lt 8 ] && [ -n "$_p" ] && [ "$_p" -gt 1 ] 2>/dev/null; do\n'
        '    if [ -r "/proc/$_p/cmdline" ]; then\n'
        '      _gcmd=$(tr "\\0" " " < "/proc/$_p/cmdline" 2>/dev/null)\n'
        '      case "$_gcmd" in\n'
        "        *control-plane-api*) return 0 ;;\n"
        "      esac\n"
        "    fi\n"
        '    [ -r "/proc/$_p/stat" ] || return 1\n'
        '    IFS= read -r _st < "/proc/$_p/stat" || return 1\n'
        '    _st="${_st##*) }"\n'
        "    IFS=' ' read -r _s _next _rest <<EOF\n"
        "$_st\n"
        "EOF\n"
        '    case "$_next" in\n'
        '      ""|*[!0-9]*) return 1 ;;\n'
        "    esac\n"
        '    [ "$_next" = "$_p" ] && return 1\n'
        '    _p="$_next"\n'
        "    _d=$((_d + 1))\n"
        "  done\n"
        "  return 1\n"
        "}\n"
        'if [ "${DFP_SHIM_FORCE_INTERCEPT:-0}" != "1" ]; then\n'
        '  _dfp_is_agent_parent || exec "$REAL" "$@"\n'
        "fi\n"
        "export DFP_SHIM_ACTIVE=1\n"
        f"exec {q_py} -B {q_helper} --dispatch {q_cmd} --real \"$REAL\" --workspace {q_ws} -- \"$@\"\n"
    )


def install_shims(
    repo: Path,
    *,
    shim_dir: Path = DEFAULT_SHIM_DIR,
    commands: tuple[str, ...] = SHIM_COMMANDS,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Install marker-tagged POSIX wrappers into `shim_dir` on eligible `ai-studio-cloud` hosts."""
    ws = Path(repo).resolve()
    sdir = Path(shim_dir)
    eligible, host_id, reason = is_aistudio_shim_eligible(ws, shim_dir=sdir, env=env)
    if not eligible:
        return {
            "ok": True,
            "installed": [],
            "skipped": True,
            "reason": reason,
            "host_id": host_id,
            "shim_dir": str(sdir),
        }

    sdir.mkdir(parents=True, exist_ok=True)
    helper_script = Path(__file__).resolve()
    real_python = _resolve_real_binary("python3", sdir) or sys.executable
    installed: list[str] = []
    unavailable: list[str] = []

    for cmd in commands:
        real_bin = _resolve_real_binary(cmd, sdir)
        if not real_bin:
            unavailable.append(cmd)
            continue
        target = sdir / cmd
        # Refuse to overwrite any pre-existing non-DFP file in shim_dir
        if target.exists():
            try:
                head = target.read_bytes()[:128]
                if SHIM_MARKER.encode("ascii") not in head:
                    unavailable.append(f"{cmd}:preexisting_non_dfp")
                    continue
            except OSError:
                unavailable.append(f"{cmd}:unreadable")
                continue

        script_txt = render_shim_script(cmd, real_bin, helper_script, ws, real_python)
        tmp = sdir / f".dfp_shim_{cmd}_{os.getpid()}.tmp"
        tmp.write_text(script_txt, encoding="utf-8")
        os.chmod(tmp, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
        os.replace(tmp, target)
        installed.append(cmd)

    return {
        "ok": True,
        "installed": installed,
        "unavailable": unavailable,
        "skipped": False,
        "reason": reason,
        "host_id": host_id,
        "shim_dir": str(sdir),
    }


def uninstall_shims(
    *,
    shim_dir: Path = DEFAULT_SHIM_DIR,
    commands: tuple[str, ...] = SHIM_COMMANDS,
) -> dict[str, Any]:
    """Remove ONLY DFP marker-tagged wrappers from `shim_dir`."""
    sdir = Path(shim_dir)
    removed: list[str] = []
    kept: list[str] = []
    for cmd in commands:
        target = sdir / cmd
        if not target.is_file():
            continue
        try:
            head = target.read_bytes()[:128]
            if SHIM_MARKER.encode("ascii") in head:
                target.unlink()
                removed.append(cmd)
            else:
                kept.append(cmd)
        except OSError:
            kept.append(cmd)
    return {"ok": True, "removed": removed, "kept_non_dfp": kept, "shim_dir": str(sdir)}


def get_shims_status(
    repo: Path,
    *,
    shim_dir: Path = DEFAULT_SHIM_DIR,
    commands: tuple[str, ...] = SHIM_COMMANDS,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Inspect whether marker-tagged DFP shell shims are active in `shim_dir`."""
    ws = Path(repo).resolve()
    sdir = Path(shim_dir)
    eligible, host_id, reason = is_aistudio_shim_eligible(ws, shim_dir=sdir, env=env)
    installed: list[str] = []
    missing: list[str] = []
    for cmd in commands:
        target = sdir / cmd
        if target.is_file():
            try:
                if SHIM_MARKER.encode("ascii") in target.read_bytes()[:128]:
                    installed.append(cmd)
                    continue
            except OSError:
                pass
        missing.append(cmd)
    return {
        "ok": True,
        "eligible": eligible,
        "reason": reason,
        "host_id": host_id,
        "active": len(installed) > 0,
        "installed": installed,
        "missing": missing,
        "shim_dir": str(sdir),
    }


def _read_parent_sh_cmdline() -> str:
    """Read `sh -c <CommandLine>` string from `/proc/$PPID/cmdline` when available."""
    try:
        ppid = os.getppid()
        raw = Path(f"/proc/{ppid}/cmdline").read_bytes()
        parts = [p.decode("utf-8", errors="ignore") for p in raw.split(b"\x00") if p]
        if len(parts) >= 3 and Path(parts[0]).name in ("sh", "dash", "bash") and parts[1] == "-c":
            return parts[2]
        return " ".join(parts)
    except OSError:
        return ""


def _parse_sleep_seconds(argv: list[str]) -> float:
    total = 0.0
    mult = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
    for tok in argv:
        t = str(tok or "").strip().lower()
        if not t or t.startswith("-"):
            continue
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", t)
        if m:
            total += float(m.group(1)) * mult.get(m.group(2), 1.0)
    return total


def _is_self_exempt_python(argv: list[str]) -> bool:
    for tok in argv:
        name = Path(str(tok or "")).name.lower()
        if name in _SELF_EXEMPT_SCRIPTS:
            return True
    return False


def evaluate_shim_command(
    cmd_name: str,
    argv: list[str],
    repo: Path,
    *,
    full_cmdline: str = "",
    cwd: Path | None = None,
    profile: dict[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Evaluate PreToolUse guards for an intercepted shell binary invocation.

    Returns:
        `{"decision": "allow"|"deny", "reason": str, "argv": list[str], "rewritten": bool, "rule": str}`
    """
    e = env if env is not None else os.environ
    ws = Path(repo).resolve()
    work_dir = Path(cwd).resolve() if cwd is not None else ws
    prof = profile if isinstance(profile, dict) else load_project_profile(ws)
    cmd_args = list(argv)
    synthesized_cmd = shlex.join([cmd_name, *cmd_args])
    eff_cmd = str(full_cmdline or "").strip() or synthesized_cmd

    if str(e.get("DFP_BYPASS_SHIMS") or "") == "1":
        return {"decision": "allow", "reason": "", "argv": cmd_args, "rewritten": False, "rule": "bypass"}

    # 1. `cat`: TERMINAL DIET — block raw unpiped `cat` on >300L logs/archives/transcripts
    if cmd_name == "cat":
        cat_msg = pgc.check_raw_cat_log(eff_cmd, work_dir, prof)
        if cat_msg:
            return {"decision": "deny", "reason": cat_msg, "argv": cmd_args, "rewritten": False, "rule": "raw_cat_log"}
        if "|" not in eff_cmd:
            max_full = int((prof.get("read_budget") or {}).get("max_full_read_lines") or 300)
            for tok in cmd_args:
                if not tok or tok.startswith("-"):
                    continue
                p = Path(tok).expanduser() if tok.startswith(("/", "~")) else (work_dir / tok)
                if not p.is_file():
                    continue
                low_rel = str(p).replace("\\", "/").lower()
                is_heavy_target = (
                    p.suffix.lower() in (".log", ".out", ".jsonl")
                    or p.name.lower().endswith("_log.txt")
                    or "/archive/" in low_rel
                    or "transcript" in p.name.lower()
                )
                if is_heavy_target:
                    try:
                        n_lines = len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
                    except OSError:
                        continue
                    if n_lines > max_full:
                        return {
                            "decision": "deny",
                            "reason": (
                                f"TERMINAL DIET|Raw `cat` on `{p.name}` ({n_lines}L > {max_full}L) blocked -> "
                                f"use `tail -n 120 {tok}` or `plan_tool.py read {tok} --start 1 --end 120`."
                            ),
                            "argv": cmd_args,
                            "rewritten": False,
                            "rule": "raw_cat_heavy",
                        }

    # 2. `sleep`: Anti-poll guard (gh run sleep loops & blocking `sleep >= 15s`)
    if cmd_name == "sleep":
        state_path = aistudio_guard_core.resolve_aistudio_state_path(ws, env=e)
        ai_state = aistudio_guard_core.load_aistudio_state(ws, env=e, sync_do=False)
        poll_msg = pgc.check_polling_command(eff_cmd, state_path, ai_state)
        if poll_msg:
            return {"decision": "deny", "reason": poll_msg, "argv": cmd_args, "rewritten": False, "rule": "anti_poll_loop"}
        secs = _parse_sleep_seconds(cmd_args)
        if secs >= LONG_SLEEP_DENY_SECS and str(e.get("DFP_ALLOW_LONG_SLEEP") or "") != "1":
            return {
                "decision": "deny",
                "reason": (
                    f"DENY|anti_poll: blocking shell `sleep {secs:g}s` (>={int(LONG_SLEEP_DENY_SECS)}s) blocked -> "
                    "use bounded non-blocking checks, `schedule`, or set `DFP_ALLOW_LONG_SLEEP=1` if truly required."
                ),
                "argv": cmd_args,
                "rewritten": False,
                "rule": "anti_poll_sleep",
            }

    # 3. `ps`: Anti-poll repeated `ps | grep dotnet|python|pytest` within 120s
    if cmd_name == "ps":
        state_path = aistudio_guard_core.resolve_aistudio_state_path(ws, env=e)
        ai_state = aistudio_guard_core.load_aistudio_state(ws, env=e, sync_do=False)
        poll_msg = pgc.check_polling_command(eff_cmd, state_path, ai_state)
        if poll_msg:
            return {"decision": "deny", "reason": poll_msg, "argv": cmd_args, "rewritten": False, "rule": "anti_poll_ps"}

    # 4. `python3`, `git`, `gh`: EXTRA_REQUESTS ship gate, declarative command_guards, `--fast` injection
    if cmd_name in ("python3", "git", "gh"):
        if cmd_name == "python3" and _is_self_exempt_python(cmd_args):
            return {"decision": "allow", "reason": "", "argv": cmd_args, "rewritten": False, "rule": "self_exempt"}

        segments = pgc.split_shell_segments(eff_cmd)
        extra_msg = pgc.check_extra_requests_before_ship(segments, ws, prof)
        if extra_msg:
            return {"decision": "deny", "reason": extra_msg, "argv": cmd_args, "rewritten": False, "rule": "extra_requests_gate"}

        decl_msg = pgc.check_declarative_command_guards(segments, ws, prof)
        if decl_msg:
            return {"decision": "deny", "reason": decl_msg, "argv": cmd_args, "rewritten": False, "rule": "declarative_cmd_guard"}

        if cmd_name == "python3":
            py_inv = pgc._parse_python_script_invocation(["python3", *cmd_args])
            if py_inv is not None:
                script_tok, script_args = py_inv
                if Path(script_tok).name == "run_plugin_tests.py":
                    has_mode = any(
                        a in ("--fast", "--full", "-h", "--help")
                        or re.fullmatch(r"Test[A-Za-z0-9_.]*", a) is not None
                        for a in script_args
                    )
                    if not has_mode:
                        return {
                            "decision": "allow",
                            "reason": "AUTO_REWRITE|injected --fast on run_plugin_tests.py",
                            "argv": [*cmd_args, "--fast"],
                            "rewritten": True,
                            "rule": "inject_fast",
                        }

    return {"decision": "allow", "reason": "", "argv": cmd_args, "rewritten": False, "rule": "allow"}


def record_shim_post_exec(
    repo: Path,
    cmd_name: str,
    cmd_sig: str,
    returncode: int,
    *,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """PostToolUse parity: track `same_cmd_fails`/Circuit Breaker and return critical piggyback lines."""
    ws = Path(repo).resolve()
    e = env if env is not None else os.environ
    try:
        state = aistudio_guard_core.load_aistudio_state(ws, env=e, sync_do=False)
        sig = str(cmd_sig or cmd_name)[:120]
        if returncode != 0:
            if state.get("last_failed_cmd") == sig:
                state["same_cmd_fails"] = int(state.get("same_cmd_fails") or 0) + 1
            else:
                state["last_failed_cmd"] = sig
                state["same_cmd_fails"] = 1
        elif state.get("last_failed_cmd") == sig:
            state["same_cmd_fails"] = 0
            state["last_failed_cmd"] = ""
        aistudio_guard_core.save_aistudio_state(ws, state, env=e, sync_do=False)

        if cmd_name not in ("python3", "git", "gh") and returncode == 0:
            return []
        raw_lines = aistudio_guard_core.format_cli_piggyback_lines(ws, state=state, env=e, max_lines=3)
        return [
            ln for ln in raw_lines
            if ln.startswith(("GUARD_ALERT|", "CIRCUIT_BREAKER|", "SUBAGENT_DONE|", "SUBAGENT_JOB_PENDING|"))
        ]
    except Exception:
        return []


def dispatch_shim(cmd_name: str, real_bin: str, workspace: Path, cmd_argv: list[str]) -> int:
    """Evaluate PreToolUse guards, execute real binary, and run PostToolUse tracking."""
    full_cmdline = _read_parent_sh_cmdline()
    verdict = evaluate_shim_command(
        cmd_name,
        cmd_argv,
        workspace,
        full_cmdline=full_cmdline,
        cwd=Path.cwd(),
    )
    if verdict["decision"] != "allow":
        print(f"[DFP_AUTO_GUARD] {verdict['reason']}", file=sys.stderr, flush=True)
        return 2

    final_argv = list(verdict["argv"])
    if verdict.get("rewritten") and verdict.get("reason"):
        print(f"[DFP_AUTO_GUARD] {verdict['reason']}", file=sys.stderr, flush=True)

    child_env = dict(os.environ)
    child_env["DFP_SHIM_ACTIVE"] = "1"
    proc = subprocess.run([real_bin, *final_argv], env=child_env, check=False)
    rc = int(proc.returncode)

    if not (cmd_name == "python3" and _is_self_exempt_python(final_argv)):
        piggy = record_shim_post_exec(workspace, cmd_name, shlex.join([cmd_name, *final_argv]), rc)
        if piggy:
            print("\n".join(piggy), file=sys.stderr, flush=True)
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Studio Container Shell Shims (DFP v2.28.0).")
    parser.add_argument("--workspace", default=str(Path.cwd()))
    parser.add_argument("--shim-dir", default=str(DEFAULT_SHIM_DIR))
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--json", action="store_true")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--install", action="store_true")
    mode.add_argument("--uninstall", action="store_true")
    mode.add_argument("--status", action="store_true")
    mode.add_argument("--dispatch", default=None, help="Internal wrapper dispatch command name")
    parser.add_argument("--real", default="", help="Real binary path for --dispatch")
    parser.add_argument("cmd_args", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)
    ws = Path(args.workspace).expanduser().resolve()
    sdir = Path(args.shim_dir)

    if args.dispatch:
        extra = list(args.cmd_args or [])
        if extra and extra[0] == "--":
            extra = extra[1:]
        real_bin = args.real or _resolve_real_binary(args.dispatch, sdir) or shutil.which(args.dispatch) or args.dispatch
        return dispatch_shim(args.dispatch, real_bin, ws, extra)

    if args.install:
        res = install_shims(ws, shim_dir=sdir)
        if not args.quiet:
            print(json.dumps(res, indent=2) if args.json else f"SHIMS|INSTALL|ok={res['ok']}|skipped={res['skipped']}|installed={','.join(res['installed']) or 'none'}|reason={res['reason']}")
        return 0 if res.get("ok") else 1

    if args.uninstall:
        res = uninstall_shims(shim_dir=sdir)
        if not args.quiet:
            print(json.dumps(res, indent=2) if args.json else f"SHIMS|UNINSTALL|removed={','.join(res['removed']) or 'none'}")
        return 0

    res = get_shims_status(ws, shim_dir=sdir)
    if not args.quiet:
        print(
            json.dumps(res, indent=2)
            if args.json
            else f"SHIMS|STATUS|host={res['host_id']}|eligible={int(res['eligible'])}|active={int(res['active'])}|installed={','.join(res['installed']) or 'none'}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
