#!/usr/bin/env python3
"""Workspace Jail & Strict Privacy Boundary Guard (Pure Python stdlib, <2ms).

Enforces fail-closed path containment, command allowlisting, symlink anti-escape,
and delegation confinement when `.agents/sandbox.json` (`enabled: true`) or
`PLANNER_WORKSPACE_JAIL=1|true|yes|strict` is active.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import stat
from pathlib import Path
from typing import Any, Mapping

DEFAULT_ALLOWED_CMDS = frozenset({
    "pytest", "python", "python3", "git", "rg", "ls", "cat", "head", "tail",
    "wc", "grep", "find", "dotnet", "npm", "npx", "node", "cargo", "go",
    "make", "diff",
})

PROTECTED_REL_PREFIXES = (".agents/sandbox.json", ".git/config", ".git/hooks")

FORBIDDEN_ABS_PREFIXES = (
    "/root", "/home", "/tmp", "/var/tmp", "/proc", "/sdcard",
    "/storage", "/data", "/etc", "/dev/shm",
)

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_PLUGIN_RO_SUBDIRS = ("hooks", "scripts", "rules", "skills")
_PLUGIN_FORBIDDEN_NAMES = frozenset({
    ".workspaces.json",
    ".metrics.jsonl",
    ".diagnostics",
    ".model_modes.json",
    ".git",
    ".bypass_gates",
    ".last_good_backup",
    ".last_good_backup.tmp",
    ".hook_state.json",
})

_BANNED_CMDS = frozenset({
    "bash", "sh", "zsh", "dash", "fish", "ash", "ksh",
    "env", "printenv", "ps", "lsof", "ss", "netstat",
    "mount", "umount", "chroot", "proot", "proot-distro",
    "gh", "curl", "wget", "nc", "ncat", "ssh", "scp", "rsync", "socat",
    "ln", "xargs", "sudo", "su", "setpriv",
    "eval", "exec", "source", ".",
})

_BLOCKED_ENV_EXACT = frozenset({
    "BASH_ENV", "ENV", "PATH", "HOME", "TMPDIR", "ZDOTDIR",
    "CDPATH", "IFS", "NODE_OPTIONS", "PERL5OPT",
    "DYLD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES",
})

_WORKFLOW_BANNED_IMPORTS = frozenset({
    "ctypes", "socket", "urllib", "http", "requests",
    "ftplib", "smtplib", "multiprocessing",
})

_ENV_ASSIGN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_ENV_SYNTAX_RE = re.compile(r"\$(?:[A-Za-z_\{]|\()")
_FD_DUP_RE = re.compile(r"^(?:\d+)?(?:>&|&>)\d+$")
_REDIR_OP_RE = re.compile(r"^(?:\d+)?(?:>>?|<)|^&>>?$")
_ANON_VAULT_SEG_RE = re.compile(r"^\.anon_vault(?:$|[_.-].*)")
_ANON_VAULT_CMD_RE = re.compile(r"(?:^|[/\s\"'=])\.anon_vault(?:$|[/\s\"'._-])")

SAFE_JAILED_PY_MODULES = frozenset({
    "unittest", "pytest", "py_compile", "compileall", "doctest",
    "mypy", "ruff", "flake8", "black", "isort",
})


def _norm_prot_rel(path_str: str) -> str:
    s = str(path_str or "").strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/").rstrip("/")


def _default_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "strict": False,
        "env_locked": False,
        "allow_read_plugin_ro": False,
        "allowed_commands": tuple(sorted(DEFAULT_ALLOWED_CMDS)),
        "protected_paths": PROTECTED_REL_PREFIXES,
        "allow_runtime_tmp": False,
        "invalid_config": False,
    }


def load_jail_config(
    repo: Path | None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Load workspace jail configuration dynamically from env and `.agents/sandbox.json`."""
    e = env if env is not None else os.environ
    cfg = _default_config()

    if repo is not None:
        try:
            sandbox_path = Path(repo) / ".agents" / "sandbox.json"
            if os.path.lexists(str(sandbox_path)):
                if os.path.islink(str(sandbox_path)) or not sandbox_path.is_file():
                    cfg["enabled"] = True
                    cfg["strict"] = True
                    cfg["invalid_config"] = True
                else:
                    raw = json.loads(sandbox_path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        cfg["enabled"] = True
                        cfg["strict"] = True
                        cfg["invalid_config"] = True
                    else:
                        enabled = bool(raw.get("enabled", False))
                        strict = bool(raw.get("strict", enabled))
                        allow_ro = bool(raw.get("allow_read_plugin_ro", False))
                        allowed_raw = raw.get("allowed_commands")
                        if isinstance(allowed_raw, list) and allowed_raw:
                            cmds = tuple(dict.fromkeys(
                                str(x).strip() for x in allowed_raw if str(x).strip()
                            ))
                        else:
                            cmds = tuple(sorted(DEFAULT_ALLOWED_CMDS))
                        prot_raw = raw.get("protected_paths")
                        if isinstance(prot_raw, list):
                            extras = [
                                _norm_prot_rel(x)
                                for x in prot_raw if str(x).strip()
                            ]
                            prot = tuple(dict.fromkeys([*PROTECTED_REL_PREFIXES, *[e for e in extras if e]]))
                        else:
                            prot = PROTECTED_REL_PREFIXES
                        cfg.update({
                            "enabled": enabled,
                            "strict": strict,
                            "allow_read_plugin_ro": allow_ro,
                            "allowed_commands": cmds,
                            "protected_paths": prot,
                            "allow_runtime_tmp": bool(raw.get("allow_runtime_tmp", False)),
                        })
        except Exception:
            cfg["enabled"] = True
            cfg["strict"] = True
            cfg["allow_read_plugin_ro"] = False
            cfg["invalid_config"] = True

    env_val = str(e.get("PLANNER_WORKSPACE_JAIL", "") or "").strip().lower()
    if env_val in ("1", "true", "yes", "strict"):
        cfg["enabled"] = True
        cfg["strict"] = True
        cfg["env_locked"] = True

    return cfg


def is_jail_active(
    repo: Path | None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when workspace jail is enabled via `.agents/sandbox.json` or `PLANNER_WORKSPACE_JAIL`."""
    return bool(load_jail_config(repo, env=env).get("enabled", False))


def get_jail_runtime_dir(repo: Path) -> Path:
    """Return and ensure `<repo>/.agents/.jail_runtime` with `0o700` permissions."""
    rt = Path(repo).resolve() / ".agents" / ".jail_runtime"
    rt.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(rt, 0o700)
    except OSError:
        pass
    return rt


def _is_under(path_str: str, base_str: str) -> bool:
    return path_str == base_str or path_str.startswith(base_str + os.sep)


def _has_forbidden_prefix(norm_abs: str, repo_real: str) -> bool:
    if _is_under(norm_abs, repo_real):
        return False
    for pref in FORBIDDEN_ABS_PREFIXES:
        if norm_abs == pref or norm_abs.startswith(pref + "/"):
            return True
    return norm_abs.startswith(("/dev/", "/sys/")) or norm_abs in ("/dev", "/sys")


def _check_plugin_ro(
    cand_abs: str,
    plugin_real: str,
) -> tuple[bool, str, str]:
    if not _is_under(cand_abs, plugin_real):
        return (False, "", "DENY|JAIL:outside_workspace")
    rel = os.path.relpath(cand_abs, plugin_real)
    parts = [p for p in rel.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or parts[0] not in _PLUGIN_RO_SUBDIRS:
        return (False, "", "DENY|JAIL:outside_workspace")
    if any(p in _PLUGIN_FORBIDDEN_NAMES for p in parts):
        return (False, "", "DENY|JAIL:outside_workspace")
    cur = plugin_real
    for p in parts:
        if p == "..":
            return (False, "", "DENY|JAIL:outside_workspace")
        cur = os.path.join(cur, p)
        if os.path.islink(cur):
            return (False, "", "DENY|JAIL:symlink_escape_blocked")
    cand_real = os.path.realpath(cand_abs)
    if not _is_under(cand_real, os.path.join(plugin_real, parts[0])):
        return (False, "", "DENY|JAIL:symlink_escape_blocked")
    return (True, cand_real, "")


def check_global_privacy_guard(
    raw_path: str,
    repo: Path | None,
    mode: str = "read",
) -> tuple[bool, str]:
    """Always-on T0 privacy shield blocking `.anon_vault*` and cross-repo `.workspaces.json` access even when jail is off."""
    raw = str(raw_path or "").strip()
    if not raw:
        return (True, "")
    norm = raw.replace("\\", "/")
    norm_exp = os.path.expanduser(norm).replace("\\", "/")
    allow_vault = os.environ.get("PLANNER_ALLOW_VAULT_ACCESS", "").strip() == "1" and not is_jail_active(repo)

    base_dir = os.path.abspath(str(repo)) if repo is not None else os.path.abspath(os.getcwd())
    try:
        cand_abs = os.path.normpath(norm_exp) if os.path.isabs(norm_exp) else os.path.normpath(os.path.join(base_dir, norm_exp))
        cand_real = os.path.realpath(cand_abs)
    except OSError:
        cand_abs = norm_exp
        cand_real = norm_exp

    for path_probe in (norm, norm_exp, cand_abs.replace("\\", "/"), cand_real.replace("\\", "/")):
        segs = [s for s in path_probe.split("/") if s and s != "."]
        if any(_ANON_VAULT_SEG_RE.match(s) for s in segs):
            if not allow_vault:
                return (False, "DENY|PRIVACY:anon_vault_blocked")

    plugin_real = os.path.realpath(str(PLUGIN_ROOT))
    plugin_ws_reg = os.path.realpath(str(PLUGIN_ROOT / ".workspaces.json"))
    plugin_ws_abs = os.path.normpath(str(PLUGIN_ROOT / ".workspaces.json"))
    is_plugin_ws_reg = (
        cand_abs == plugin_ws_abs
        or cand_real == plugin_ws_reg
        or (
            (norm == ".workspaces.json" or norm.endswith("/.workspaces.json"))
            and (repo is not None and os.path.realpath(str(repo)) == plugin_real)
            and cand_real == plugin_ws_reg
        )
    )
    if is_plugin_ws_reg:
        repo_real = os.path.realpath(str(repo)) if repo is not None else ""
        if repo_real != plugin_real:
            return (False, "DENY|PRIVACY:workspaces_registry_blocked")

    return (True, "")


def check_global_privacy_command(cmd: str, repo: Path | None) -> tuple[bool, str]:
    """Always-on T0 privacy command shield blocking `.anon_vault*` and cross-repo `.workspaces.json` references."""
    raw_cmd = str(cmd or "")
    if not raw_cmd.strip():
        return (True, "")
    allow_vault = os.environ.get("PLANNER_ALLOW_VAULT_ACCESS", "").strip() == "1" and not is_jail_active(repo)
    if _ANON_VAULT_CMD_RE.search(raw_cmd) and not allow_vault:
        return (False, "DENY|PRIVACY:anon_vault_blocked")
    if ".workspaces.json" in raw_cmd:
        plugin_real = os.path.realpath(str(PLUGIN_ROOT))
        repo_real = os.path.realpath(str(repo)) if repo is not None else ""
        if repo_real != plugin_real:
            return (False, "DENY|PRIVACY:workspaces_registry_blocked")
    return (True, "")


def resolve_jailed_path(
    raw_path: str,
    repo: Path,
    mode: str = "read",
    cfg: dict[str, Any] | None = None,
) -> tuple[bool, str, str]:
    """Validate and resolve `raw_path` strictly inside `repo`, blocking symlinks and leaks."""
    c = cfg if cfg is not None else load_jail_config(repo)
    if not c.get("enabled"):
        return (True, raw_path, "")

    raw = str(raw_path or "")
    if not raw.strip():
        return (False, "", "DENY|JAIL:empty_path")
    if "\x00" in raw:
        return (False, "", "DENY|JAIL:null_byte")
    if raw.startswith("~") or "~/" in raw or "/~" in raw or "\\~" in raw:
        return (False, "", "DENY|JAIL:tilde_expansion_blocked")
    if "$HOME" in raw or "$TMPDIR" in raw or "${" in raw or _ENV_SYNTAX_RE.search(raw):
        return (False, "", "DENY|JAIL:env_expansion_blocked")

    repo_real = os.path.realpath(os.path.abspath(str(repo)))
    plugin_real = os.path.realpath(str(PLUGIN_ROOT))
    allow_ro = mode == "read" and bool(c.get("allow_read_plugin_ro"))

    norm_raw = raw.replace("\\", "/")
    if os.path.isabs(norm_raw):
        raw_norm_abs = os.path.normpath(norm_raw)
        if allow_ro and _is_under(raw_norm_abs, plugin_real):
            return _check_plugin_ro(raw_norm_abs, plugin_real)
        if _has_forbidden_prefix(raw_norm_abs, repo_real):
            return (False, "", "DENY|JAIL:outside_workspace")
        if not _is_under(raw_norm_abs, repo_real):
            return (False, "", "DENY|JAIL:outside_workspace")
        rel_part = "." if raw_norm_abs == repo_real else os.path.relpath(norm_raw, repo_real)
        parts = [p for p in rel_part.replace("\\", "/").split("/") if p not in ("", ".")]
    else:
        parts = [p for p in norm_raw.split("/") if p not in ("", ".")]

    # Walk un-normalized components from repo_real so `symlink/..` cannot evade islink.
    cur = repo_real
    for part in parts:
        if part == "..":
            cur = os.path.dirname(cur)
            if not _is_under(cur, repo_real):
                return (False, "", "DENY|JAIL:outside_workspace")
            continue
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return (False, "", "DENY|JAIL:symlink_escape_blocked")

    cand_real = os.path.realpath(cur)
    if not _is_under(cand_real, repo_real):
        if allow_ro:
            return _check_plugin_ro(cand_real, plugin_real)
        return (False, "", "DENY|JAIL:outside_workspace")

    if mode == "write":
        rel = "." if cand_real == repo_real else os.path.relpath(cand_real, repo_real).replace(os.sep, "/")
        prot = c.get("protected_paths") or PROTECTED_REL_PREFIXES
        for p in prot:
            p_norm = _norm_prot_rel(p)
            if p_norm and (rel == p_norm or rel.startswith(p_norm + "/")):
                return (False, "", "DENY|JAIL:tamper_protected_path")

    return (True, cand_real, "")


def _split_shell_segments(raw_cmd: str) -> tuple[bool, list[list[str]], str]:
    """Quote-aware shell segmenter rejecting subshells, heredocs, and substitutions."""
    try:
        shlex.split(raw_cmd)
    except ValueError:
        return (False, [], "DENY|JAIL:unparseable_command")

    segments: list[list[str]] = []
    cur_seg: list[str] = []
    buf: list[str] = []
    has_tok = False
    in_sq = False
    in_dq = False
    escape = False
    i = 0
    n = len(raw_cmd)

    def _flush_tok() -> None:
        nonlocal has_tok
        if has_tok or buf:
            cur_seg.append("".join(buf))
            buf.clear()
            has_tok = False

    def _flush_seg() -> None:
        _flush_tok()
        if cur_seg:
            segments.append(list(cur_seg))
            cur_seg.clear()

    while i < n:
        ch = raw_cmd[i]
        nxt = raw_cmd[i + 1] if i + 1 < n else ""

        if escape:
            buf.append(ch)
            has_tok = True
            escape = False
            i += 1
            continue

        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                buf.append(ch)
            i += 1
            continue

        if in_dq:
            if ch == "\\" and nxt in ('"', "\\", "$", "`", "\n"):
                escape = True
                i += 1
                continue
            if ch == '"':
                in_dq = False
                i += 1
                continue
            if ch == "`" or (ch == "$" and nxt in ("(", "{")):
                return (False, [], "DENY|JAIL:command_substitution_blocked")
            buf.append(ch)
            i += 1
            continue

        # Unquoted context
        if ch == "\\":
            escape = True
            i += 1
            continue
        if ch == "'":
            in_sq = True
            has_tok = True
            i += 1
            continue
        if ch == '"':
            in_dq = True
            has_tok = True
            i += 1
            continue
        if ch == "`":
            return (False, [], "DENY|JAIL:command_substitution_blocked")
        if ch == "$":
            if nxt == "'":
                return (False, [], "DENY|JAIL:ansi_c_quote_blocked")
            if nxt in ("(", "{"):
                return (False, [], "DENY|JAIL:command_substitution_blocked")
        if ch in ("(", ")"):
            return (False, [], "DENY|JAIL:subshell_blocked")
        if ch == "<" and nxt == "(":
            return (False, [], "DENY|JAIL:subshell_blocked")
        if ch == ">" and nxt == "(":
            return (False, [], "DENY|JAIL:subshell_blocked")
        if ch == "<" and nxt == "<":
            return (False, [], "DENY|JAIL:heredoc_blocked")

        if ch in (";", "\n"):
            _flush_seg()
            i += 1
            continue
        if ch == "&" and nxt == "&":
            _flush_seg()
            i += 2
            continue
        if ch == "|" and nxt == "|":
            _flush_seg()
            i += 2
            continue
        if ch == "|":
            _flush_seg()
            i += 1
            continue
        if ch == "&" and nxt == ">":
            _flush_tok()
            if i + 2 < n and raw_cmd[i + 2] == ">":
                cur_seg.append("&>>")
                i += 3
            else:
                cur_seg.append("&>")
                i += 2
            continue
        if ch == "&":
            # Allow `2>&1` / `1>&2` inside buffer if already collecting `2>`
            return (False, [], "DENY|JAIL:background_exec_blocked")

        if ch in (">", "<"):
            # Handle `2>&1` / `1>&2` / `>&1`
            prefix = "".join(buf)
            if (not buf or prefix.isdigit()) and ch == ">" and nxt == "&":
                rest_m = re.match(r"^>&(\d+)", raw_cmd[i:])
                if rest_m:
                    buf.clear()
                    has_tok = False
                    cur_seg.append(prefix + rest_m.group(0))
                    i += len(rest_m.group(0))
                    continue
            if not buf or prefix.isdigit():
                buf.clear()
                has_tok = False
                if ch == ">" and nxt == ">":
                    cur_seg.append(prefix + ">>")
                    i += 2
                else:
                    cur_seg.append(prefix + ch)
                    i += 1
                continue
            _flush_tok()
            if ch == ">" and nxt == ">":
                cur_seg.append(">>")
                i += 2
            else:
                cur_seg.append(ch)
                i += 1
            continue

        if ch in (" ", "\t", "\r"):
            _flush_tok()
            i += 1
            continue

        buf.append(ch)
        has_tok = True
        i += 1

    if in_sq or in_dq or escape:
        return (False, [], "DENY|JAIL:unparseable_command")

    _flush_seg()
    if not segments:
        return (False, [], "DENY|JAIL:empty_command")
    return (True, segments, "")


def _check_segment_path(
    raw_tok: str,
    cur_cwd: str,
    repo_real: str,
    repo: Path,
    mode: str,
    cfg: dict[str, Any],
) -> tuple[bool, str]:
    if cur_cwd != repo_real and not os.path.isabs(raw_tok) and not raw_tok.startswith(("~", "$")):
        rel_cwd = os.path.relpath(cur_cwd, repo_real)
        joined = os.path.join(rel_cwd, raw_tok)
        ok, _, reason = resolve_jailed_path(joined, repo, mode=mode, cfg=cfg)
        return (ok, reason)
    ok, _, reason = resolve_jailed_path(raw_tok, repo, mode=mode, cfg=cfg)
    return (ok, reason)


def _check_exe_flags(
    exe: str,
    args: list[str],
    cur_cwd: str,
    repo_real: str,
    repo: Path,
    cfg: dict[str, Any],
) -> tuple[bool, str]:
    if exe.startswith("python"):
        for idx, tok in enumerate(args):
            if tok == "-" or tok == "-c" or tok.startswith("-c") or tok == "--command":
                return (False, "DENY|JAIL:inline_eval_blocked")
            if re.match(r"^-[A-Za-z]*c", tok):
                return (False, "DENY|JAIL:inline_eval_blocked")
            mod_name = ""
            m_mod = re.match(r"^-[A-Za-z]*m(.*)$", tok)
            if tok == "-m":
                if idx + 1 >= len(args):
                    return (False, "DENY|JAIL:python_module_blocked:")
                mod_name = args[idx + 1]
            elif m_mod:
                if m_mod.group(1):
                    mod_name = m_mod.group(1)
                else:
                    if idx + 1 >= len(args):
                        return (False, "DENY|JAIL:python_module_blocked:")
                    mod_name = args[idx + 1]
            if mod_name:
                if mod_name == "pip":
                    return (False, "DENY|JAIL:pip_blocked")
                if mod_name not in SAFE_JAILED_PY_MODULES:
                    return (False, f"DENY|JAIL:python_module_blocked:{mod_name}")
    elif exe in ("node", "perl", "ruby"):
        for tok in args:
            if tok in ("-e", "--eval", "-", "-pe", "-p") or tok.startswith(("-e=", "--eval=")):
                return (False, "DENY|JAIL:inline_eval_blocked")
    elif exe == "git":
        idx = 0
        while idx < len(args):
            tok = args[idx]
            if tok in ("-c", "--config", "--git-dir", "--work-tree", "--exec-path", "--upload-pack", "--receive-pack"):
                return (False, "DENY|JAIL:git_override_blocked")
            if tok.startswith(("-c", "--config=", "--git-dir=", "--work-tree=", "--exec-path=")) and tok != "-C" and not tok.startswith("-C"):
                return (False, "DENY|JAIL:git_override_blocked")
            if tok == "-C":
                if idx + 1 >= len(args):
                    return (False, "DENY|JAIL:git_override_blocked")
                ok, reason = _check_segment_path(args[idx + 1], cur_cwd, repo_real, repo, "read", cfg)
                if not ok:
                    return (False, reason)
                idx += 2
                continue
            if tok.startswith("-C") and len(tok) > 2:
                ok, reason = _check_segment_path(tok[2:], cur_cwd, repo_real, repo, "read", cfg)
                if not ok:
                    return (False, reason)
            idx += 1
    elif exe == "rg":
        for tok in args:
            if tok in ("--pre", "--pre-glob") or tok.startswith(("--pre=", "--pre-glob=")):
                return (False, "DENY|JAIL:rg_pre_blocked")
    elif exe == "find":
        for tok in args:
            if tok in ("-exec", "-execdir", "-ok", "-okdir"):
                return (False, "DENY|JAIL:find_exec_blocked")
            if tok in ("-L", "-H"):
                return (False, "DENY|JAIL:find_symlink_follow_blocked")
    return (True, "")


def check_jailed_command(
    cmd: str,
    repo: Path,
    cfg: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Validate shell command against workspace jail allowlist, eval flags, and path boundaries."""
    c = cfg if cfg is not None else load_jail_config(repo)
    if not c.get("enabled"):
        return (True, "")

    raw_cmd = str(cmd or "")
    if not raw_cmd.strip():
        return (False, "DENY|JAIL:empty_command")
    if "\x00" in raw_cmd:
        return (False, "DENY|JAIL:null_byte")

    ok_lex, segments, lex_reason = _split_shell_segments(raw_cmd)
    if not ok_lex:
        return (False, lex_reason)

    repo_real = os.path.realpath(os.path.abspath(str(repo)))
    cur_cwd = repo_real
    allowed_cmds = set(c.get("allowed_commands") or DEFAULT_ALLOWED_CMDS)
    path_flag_next = frozenset({"-f", "-C", "--file", "-i", "--input", "-o", "--output"})

    for seg in segments:
        # Strip leading VAR=val prefixes while blocking dangerous env overrides.
        idx = 0
        while idx < len(seg):
            m_env = _ENV_ASSIGN_RE.match(seg[idx])
            if not m_env:
                break
            var_name, var_val = m_env.group(1), m_env.group(2)
            if (
                var_name.startswith(("PYTHON", "LD_", "GIT_"))
                or var_name in _BLOCKED_ENV_EXACT
            ):
                return (False, f"DENY|JAIL:blocked_env_override:{var_name}")
            if var_val and ("/" in var_val or ".." in var_val or "~" in var_val or "$" in var_val):
                ok_v, r_v = _check_segment_path(var_val, cur_cwd, repo_real, repo, "read", c)
                if not ok_v:
                    return (False, r_v)
            idx += 1

        if idx >= len(seg):
            return (False, "DENY|JAIL:empty_command_segment")

        exe_tok = seg[idx]
        if exe_tok.startswith("~") or "$" in exe_tok:
            return (False, "DENY|JAIL:exe_expansion_blocked")
        exe = Path(exe_tok).name
        rest = seg[idx + 1:]

        if exe in _BANNED_CMDS:
            return (False, f"DENY|JAIL:banned_command:{exe}")

        if exe == "cd":
            if len(rest) != 1 or rest[0] == "-":
                return (False, "DENY|JAIL:cd_invalid_args")
            target_cd = rest[0]
            if cur_cwd != repo_real and not os.path.isabs(target_cd) and not target_cd.startswith(("~", "$")):
                joined = os.path.join(os.path.relpath(cur_cwd, repo_real), target_cd)
                ok_cd, resolved_cd, r_cd = resolve_jailed_path(joined, repo, mode="read", cfg=c)
            else:
                ok_cd, resolved_cd, r_cd = resolve_jailed_path(target_cd, repo, mode="read", cfg=c)
            if not ok_cd:
                return (False, r_cd)
            cur_cwd = resolved_cd
            continue

        if exe not in allowed_cmds:
            return (False, f"DENY|JAIL:command_not_allowlisted:{exe}")

        if "/" in exe_tok or ".." in exe_tok:
            ok_e, r_e = _check_segment_path(exe_tok, cur_cwd, repo_real, repo, "read", c)
            if not ok_e:
                return (False, r_e)

        ok_flags, r_flags = _check_exe_flags(exe, rest, cur_cwd, repo_real, repo, c)
        if not ok_flags:
            return (False, r_flags)

        # Scan redirections and path-like arguments.
        arg_i = 0
        expect_path_mode = ""
        while arg_i < len(rest):
            tok = rest[arg_i]
            if _FD_DUP_RE.match(tok):
                arg_i += 1
                continue
            if _REDIR_OP_RE.match(tok):
                if arg_i + 1 >= len(rest):
                    return (False, "DENY|JAIL:unparseable_redirection")
                expect_path_mode = "read" if tok.endswith("<") else "write"
                arg_i += 1
                continue
            if expect_path_mode:
                if tok != "/dev/null":
                    ok_r, r_r = _check_segment_path(tok, cur_cwd, repo_real, repo, expect_path_mode, c)
                    if not ok_r:
                        return (False, r_r)
                expect_path_mode = ""
                arg_i += 1
                continue

            if tok.startswith("~") or "~/" in tok or "/~" in tok:
                return (False, "DENY|JAIL:tilde_expansion_blocked")
            if "$HOME" in tok or "$TMPDIR" in tok or "${" in tok or _ENV_SYNTAX_RE.search(tok):
                return (False, "DENY|JAIL:env_expansion_blocked")

            if tok in path_flag_next and arg_i + 1 < len(rest):
                ok_p, r_p = _check_segment_path(rest[arg_i + 1], cur_cwd, repo_real, repo, "read", c)
                if not ok_p:
                    return (False, r_p)
                arg_i += 2
                continue

            if tok.startswith("-"):
                if "=" in tok:
                    rhs = tok.split("=", 1)[1]
                    if rhs.startswith(("/", "~", "$")) or ".." in rhs:
                        ok_rhs, r_rhs = _check_segment_path(rhs, cur_cwd, repo_real, repo, "read", c)
                        if not ok_rhs:
                            return (False, r_rhs)
                elif "/" in tok or ".." in tok or "~" in tok or "$" in tok:
                    cands: list[str] = []
                    stripped_flag = re.sub(r"^-[A-Za-z0-9]+", "", tok)
                    if stripped_flag:
                        cands.append(stripped_flag)
                    m_sub = re.search(r"(/|\.\.|~|\$)", tok)
                    if m_sub:
                        cands.append(tok[m_sub.start():])
                    if not cands:
                        cands.append(tok)
                    for cand in cands:
                        ok_f, r_f = _check_segment_path(cand, cur_cwd, repo_real, repo, "read", c)
                        if not ok_f:
                            return (False, r_f)
                arg_i += 1
                continue

            if "/" in tok or ".." in tok or tok.startswith("~"):
                ok_t, r_t = _check_segment_path(tok, cur_cwd, repo_real, repo, "read", c)
                if not ok_t:
                    return (False, r_t)

            arg_i += 1

    return (True, "")


def _ast_func_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _ast_func_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _iter_str_literals(node: ast.AST) -> list[str]:
    out: list[str] = []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        out.append(node.value)
    elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        for elt in node.elts:
            out.extend(_iter_str_literals(elt))
    return out


def check_jailed_delegation(
    tool_name: str,
    args: dict[str, Any],
    repo: Path,
    cfg: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Validate subagent/swarm/workflow delegation arguments under workspace jail."""
    c = cfg if cfg is not None else load_jail_config(repo)
    if not c.get("enabled"):
        return (True, "")

    tname = str(tool_name or "").strip()
    a = args if isinstance(args, dict) else {}

    if tname == "invoke_subagent":
        ws = str(a.get("Workspace") or a.get("workspace") or "").strip().lower()
        if ws and ws != "inherit":
            return (False, "DENY|JAIL:subagent_workspace_must_be_inherit")
        return (True, "")

    if tname == "swarm":
        if a.get("fork") is not None and str(a.get("fork") or "").strip():
            return (False, "DENY|JAIL:swarm_fork_blocked")
        ws = str(a.get("workspace") or a.get("Workspace") or "").strip().lower()
        if ws and ws != "inherit":
            return (False, "DENY|JAIL:swarm_workspace_must_be_inherit")
        return (True, "")

    if tname == "run_workflow":
        cwd_val = str(a.get("Cwd") or a.get("cwd") or "").strip()
        if cwd_val:
            ok_c, _, r_c = resolve_jailed_path(cwd_val, repo, mode="read", cfg=c)
            if not ok_c:
                return (False, r_c)

        sp_val = str(a.get("ScriptPath") or a.get("script_path") or "").strip()
        script_src = str(a.get("Script") or a.get("script") or "")
        if sp_val:
            ok_s, resolved_sp, r_s = resolve_jailed_path(sp_val, repo, mode="read", cfg=c)
            if not ok_s:
                return (False, r_s)
            if not script_src:
                try:
                    script_src = Path(resolved_sp).read_text(encoding="utf-8")
                except OSError:
                    return (False, "DENY|JAIL:workflow_script_unreadable")

        if script_src.strip():
            try:
                tree = ast.parse(script_src)
            except SyntaxError:
                return (False, "DENY|JAIL:workflow_syntax_error")

            guarded_bare = frozenset({"open", "Path", "listdir", "scandir", "walk", "system", "rmtree", "copy", "copytree", "move"})
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        if top in _WORKFLOW_BANNED_IMPORTS:
                            return (False, f"DENY|JAIL:workflow_banned_import:{top}")
                elif isinstance(node, ast.ImportFrom):
                    top = str(node.module or "").split(".")[0]
                    if top in _WORKFLOW_BANNED_IMPORTS:
                        return (False, f"DENY|JAIL:workflow_banned_import:{top}")
                elif isinstance(node, ast.Call):
                    fname = _ast_func_name(node.func)
                    if fname == "agent":
                        for kw in node.keywords:
                            if kw.arg == "workspace":
                                if not (isinstance(kw.value, ast.Constant) and str(kw.value.value).strip().lower() == "inherit"):
                                    return (False, "DENY|JAIL:workflow_agent_workspace_must_be_inherit")
                    is_guarded = (
                        fname in guarded_bare
                        or fname in ("os.listdir", "os.scandir", "os.walk", "os.system")
                        or fname.startswith(("subprocess.", "shutil.", "pathlib.Path"))
                    )
                    if is_guarded:
                        literals: list[str] = []
                        for arg_n in node.args:
                            literals.extend(_iter_str_literals(arg_n))
                        for kw in node.keywords:
                            literals.extend(_iter_str_literals(kw.value))
                        for lit in literals:
                            if lit.startswith(("/", "~")) or ".." in lit or "$" in lit:
                                ok_l, _, r_l = resolve_jailed_path(lit, repo, mode="read", cfg=c)
                                if not ok_l:
                                    return (False, r_l)

    return (True, "")


def init_jail_config(
    repo: Path,
    strict: bool = True,
    allow_read_plugin_ro: bool = False,
) -> Path:
    """Initialize `.agents/sandbox.json`, `.agents/.jail_runtime` (0o700), and `.git/info/exclude`."""
    repo_res = Path(repo).resolve()
    agents_dir = repo_res / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    sandbox_path = agents_dir / "sandbox.json"
    payload = {
        "schema": 1,
        "enabled": True,
        "strict": bool(strict),
        "allow_read_plugin_ro": bool(allow_read_plugin_ro),
        "max_command_mode": "allowlist",
    }
    sandbox_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    get_jail_runtime_dir(repo_res)

    git_dir = repo_res / ".git"
    if git_dir.exists():
        exclude_path = git_dir / "info" / "exclude"
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_path.read_text(encoding="utf-8", errors="ignore") if exclude_path.is_file() else ""
        lines = [ln.strip() for ln in existing.splitlines()]
        to_add = [p for p in (".agents/sandbox.json", ".agents/.jail_runtime/") if p not in lines]
        if to_add:
            prefix = existing.rstrip("\n") + "\n" if existing.strip() else ""
            exclude_path.write_text(prefix + "\n".join(to_add) + "\n", encoding="utf-8")

    return sandbox_path


def verify_jail_invariants(repo: Path) -> dict[str, Any]:
    """Verify `.agents/sandbox.json`, `.jail_runtime` permissions, git exclude, and no symlinks in `.agents/`."""
    repo_res = Path(repo).resolve()
    agents_dir = repo_res / ".agents"
    sandbox_path = agents_dir / "sandbox.json"
    rt_dir = agents_dir / ".jail_runtime"
    issues: list[str] = []

    if os.path.islink(str(sandbox_path)) or not sandbox_path.is_file():
        issues.append("missing_or_symlink_sandbox_json")
    else:
        try:
            data = json.loads(sandbox_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
                issues.append("invalid_sandbox_json_schema")
        except Exception:
            issues.append("unparseable_sandbox_json")

    if os.path.islink(str(rt_dir)) or not rt_dir.is_dir():
        issues.append("missing_or_symlink_jail_runtime")
    else:
        try:
            mode = stat.S_IMODE(rt_dir.stat().st_mode)
            if mode & 0o077 != 0:
                issues.append(f"insecure_jail_runtime_mode:{oct(mode)}")
        except OSError:
            issues.append("unstatable_jail_runtime")

    if (repo_res / ".git").exists():
        exclude_path = repo_res / ".git" / "info" / "exclude"
        if not exclude_path.is_file():
            issues.append("missing_git_info_exclude")
        else:
            lines = {ln.strip() for ln in exclude_path.read_text(encoding="utf-8", errors="ignore").splitlines()}
            for req in (".agents/sandbox.json", ".agents/.jail_runtime/"):
                if req not in lines:
                    issues.append(f"missing_git_exclude:{req}")

    if agents_dir.is_dir():
        for root_str, dirnames, filenames in os.walk(str(agents_dir), followlinks=False):
            for name in [*dirnames, *filenames]:
                full = os.path.join(root_str, name)
                if os.path.islink(full):
                    issues.append(f"symlink_in_agents:{os.path.relpath(full, str(repo_res))}")

    return {
        "ok": len(issues) == 0,
        "issues": issues,
        "sandbox_path": str(sandbox_path),
        "runtime_dir": str(rt_dir),
    }
