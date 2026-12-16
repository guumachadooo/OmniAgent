#!/usr/bin/env python3
"""Zero-Accumulation Monolith Ratchet, Partial God-Class Ratchet & Declarative Fitness Rules (DFP v2.30.0, stdlib-only).

Provides:
  - Zero-Accumulation Monolith Ratchet (`check_code_weight_ratchet`, `check_shift_left_monolith_ratchet`):
    hard-fails any new file crossing `fail_lines` (default 2000L) AND hard-fails any `+1L` growth
    on an existing `>2000L` monolith (via `monolith_baseline` and/or git HEAD), while emitting
    actionable split-on-touch hints above `warn_lines` (default 1600L).
  - Aggregated Partial God-Class Ratchet (`scan_partial_classes`, `check_partial_class_ratchet`):
    aggregates LOC, file count (`partials`), and heuristic field count across `partial class|struct|interface`
    files per type name, supporting `observe|warn|fail` modes and `baseline` zero-accumulation caps.
  - Declarative `fitness_rules` Engine (`check_fitness_rules`, `check_shift_left_fitness_rules`):
    evaluates multi-domain (`BL|UI|ARCH|DSP|AI`) architectural/layer-boundary fitness rules
    (`forbid_regex`, `rule_type: "layer_boundary"`, `max_matches_per_file`, `duplicate_capture_regex`)
    with per-file/global zero-accumulation baselines and inline `remediation_hint`/`fix` + `lesson_id` links.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

DEFAULT_IGNORE_PREFIXES = (".agents/", "Libraries/", "node_modules/")
DEFAULT_WALK_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "bin", "obj", "dist", "build",
    "__pycache__", ".venv", "venv", ".idea", ".vs", ".gradle", ".cache",
})
DEFAULT_CODE_EXTS = (
    ".cs", ".py", ".ts", ".tsx", ".js", ".jsx", ".kt", ".java",
    ".rs", ".go", ".c", ".cpp", ".h", ".swift",
)
_PARTIAL_TYPE_RE = re.compile(r"\bpartial\s+(class|struct|interface)\s+([A-Za-z_][A-Za-z0-9_]*)")
_LEADING_ATTRS_RE = re.compile(r"^\s*(?:\[[^\]]*\]\s*)+")


def _norm_rel(path_str: str) -> str:
    s = str(path_str or "").replace("\\", "/").strip()
    while s.startswith("./"):
        s = s[2:]
    return s.lstrip("/")


def _strip_line_comment(line: str) -> str:
    in_str = False
    esc = False
    for i, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_str:
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str and line[i : i + 2] == "//":
            return line[:i]
    return line


def _strip_strings(line: str) -> str:
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', line)


def _rule_matches_path(rule: dict[str, Any], rel: str) -> bool:
    prefs: list[str] = []
    for single_k in ("path_prefix", "source_prefix"):
        if rule.get(single_k):
            prefs.append(_norm_rel(str(rule[single_k])))
    for list_k in ("path_prefixes", "source_prefixes", "from_prefixes"):
        for p in rule.get(list_k) or []:
            ps = _norm_rel(str(p))
            if ps:
                prefs.append(ps)
    if prefs and not any(rel.startswith(p) for p in prefs):
        return False
    preg = str(rule.get("path_regex") or "").strip()
    if preg and not re.search(preg, rel):
        return False
    ex_reg = str(rule.get("exclude_path_regex") or "").strip()
    if ex_reg and re.search(ex_reg, rel):
        return False
    return True


def _resolve_forbid_regex(rule: dict[str, Any]) -> str:
    """Resolve `forbid_regex` directly or synthesize one for `rule_type: 'layer_boundary'`."""
    forbid_pat_s = str(rule.get("forbid_regex") or "").strip()
    if forbid_pat_s:
        return forbid_pat_s
    if str(rule.get("rule_type") or "").strip().lower() != "layer_boundary":
        return ""
    pats = [str(p).strip() for p in (rule.get("forbid_patterns") or []) if str(p).strip()]
    if pats:
        return "|".join(f"(?:{p})" for p in pats)
    ns_items: list[str] = []
    for k in ("forbidden_imports", "forbid_namespaces", "forbidden_namespaces"):
        for item in rule.get(k) or []:
            s = str(item).strip()
            if s:
                ns_items.append(s)
    if not ns_items:
        return ""
    escaped = [
        re.escape(item) if item.endswith(".") else rf"{re.escape(item)}(?:\.|;|\s|$)"
        for item in ns_items
    ]
    return rf"(?:^|\busing\s+|\bimport\s+|\bfrom\s+|\b)(?:{'|'.join(escaped)})"


def _git_head_line_count(repo: Path, rel: str) -> int | None:
    if not (repo / ".git").exists():
        return None
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), "show", f"HEAD:{rel}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode == 0:
            return len(res.stdout.splitlines())
    except Exception:
        pass
    return None


def resolve_code_weight_settings(profile: dict[str, Any]) -> dict[str, Any]:
    cw = profile.get("code_weight_limits") if isinstance(profile.get("code_weight_limits"), dict) else {}
    raw_base = cw.get("monolith_baseline")
    baseline: dict[str, int] = {}
    if isinstance(raw_base, dict):
        for k, v in raw_base.items():
            nk = _norm_rel(str(k))
            try:
                nv = int(v)
            except (TypeError, ValueError):
                continue
            if nk and nv > 0:
                baseline[nk] = nv
    ignore_prefixes = tuple(
        _norm_rel(str(p))
        for p in (cw.get("ignore_path_prefixes") or DEFAULT_IGNORE_PREFIXES)
        if str(p).strip()
    )
    allowed_exts = {
        str(e).lower()
        for e in (cw.get("extensions") or DEFAULT_CODE_EXTS)
        if str(e).strip()
    }
    return {
        "enabled": cw.get("enabled", True) is not False,
        "ratchet_enabled": bool(cw.get("ratchet_enabled", False)),
        "warn_lines": int(cw.get("warn_lines") or 1500),
        "warn_lines_all": int(cw.get("warn_lines_all") or 2000),
        "fail_lines": int(cw.get("fail_lines") or cw.get("warn_lines_all") or 2000),
        "split_target_lines": int(cw.get("split_target_lines") or 1800),
        "monolith_baseline": baseline,
        "ignore_prefixes": ignore_prefixes,
        "allowed_exts": allowed_exts,
    }


def check_code_weight_ratchet(
    repo: Path,
    files: list[str],
    profile: dict[str, Any],
    fails: list[str],
    warns: list[str],
    *,
    scan_all: bool = False,
) -> None:
    """Enforce code_weight_limits: legacy warn-only OR hard-blocking Zero-Accumulation Monolith Ratchet."""
    cw = profile.get("code_weight_limits")
    if not isinstance(cw, dict) or not cw.get("enabled", True):
        return
    cfg = resolve_code_weight_settings(profile)
    if not cfg["enabled"]:
        return

    ratchet = cfg["ratchet_enabled"]
    warn_lines = cfg["warn_lines"]
    warn_lines_all = cfg["warn_lines_all"]
    fail_lines = cfg["fail_lines"]
    split_target = cfg["split_target_lines"]
    baseline = cfg["monolith_baseline"]
    ignore_prefixes = cfg["ignore_prefixes"]
    allowed_exts = cfg["allowed_exts"]

    if not ratchet:
        limit = warn_lines_all if scan_all else warn_lines
        if limit <= 0:
            return
        for rel in files:
            norm = _norm_rel(rel)
            if any(norm.startswith(pref) for pref in ignore_prefixes):
                continue
            if Path(norm).suffix.lower() not in allowed_exts:
                continue
            full = repo / norm
            if not full.is_file():
                continue
            try:
                n_lines = len(full.read_text(encoding="utf-8", errors="ignore").splitlines())
            except Exception:
                continue
            if n_lines > limit:
                warns.append(
                    f"{norm}: {n_lines}L (>{limit}L) — consider splitting into modular/partial files (`code_weight_limits`)."
                )
        return

    for rel in files:
        norm = _norm_rel(rel)
        if any(norm.startswith(pref) for pref in ignore_prefixes):
            continue
        if Path(norm).suffix.lower() not in allowed_exts:
            continue
        full = repo / norm
        if not full.is_file():
            continue
        try:
            n_lines = len(full.read_text(encoding="utf-8", errors="ignore").splitlines())
        except Exception:
            continue

        if fail_lines > 0 and n_lines > fail_lines:
            in_base = norm in baseline
            cap = baseline[norm] if in_base else fail_lines
            head_lines = _git_head_line_count(repo, norm) if not scan_all else None
            if head_lines is not None and head_lines > fail_lines:
                cap = min(cap, head_lines) if in_base else min(fail_lines, head_lines)
            if n_lines > cap:
                delta = n_lines - cap
                kind = "GROWN_MONOLITH" if in_base else "NEW_MONOLITH"
                fails.append(
                    f"MONOLITH_RATCHET|{kind}|{norm}: {n_lines}L > cap {cap}L (+{delta}L) -> "
                    f"FIX: split cohesive helpers/partials out of `{norm}` below {split_target}L before adding lines (ARCH-001)."
                )
            elif not scan_all:
                warns.append(
                    f"MONOLITH_RATCHET|SPLIT_ON_TOUCH|{norm}: {n_lines}L/{cap}L (>{fail_lines}L baseline) -> "
                    f"FIX: extract a focused partial/module toward <{split_target}L while touching this file (ARCH-001)."
                )
        elif not scan_all and warn_lines > 0 and n_lines > warn_lines:
            warns.append(
                f"MONOLITH_RATCHET|NEAR_CAP|{norm}: {n_lines}L (>{warn_lines}L warn, hard cap {fail_lines}L) -> "
                f"FIX: split into modular files before reaching {fail_lines}L (ARCH-001)."
            )


def check_shift_left_monolith_ratchet(
    tool_name: str,
    args: dict[str, Any],
    raw_path: str,
    repo: Path,
    profile: dict[str, Any],
) -> str | None:
    """Block +1L growth on >2,000L monoliths (or new files crossing fail_lines) BEFORE disk write."""
    cw = profile.get("code_weight_limits")
    if not isinstance(cw, dict) or not cw.get("enabled", True) or not cw.get("ratchet_enabled", False):
        return None
    cfg = resolve_code_weight_settings(profile)
    fail_lines = cfg["fail_lines"]
    if fail_lines <= 0:
        return None

    try:
        from planner_state import normalize_rel_path  # noqa: E402

        rel, inside = normalize_rel_path(raw_path, repo)
    except Exception:
        rel, inside = _norm_rel(raw_path), True
    if not inside or not rel:
        return None
    if any(rel.startswith(pref) for pref in cfg["ignore_prefixes"]):
        return None
    if Path(rel).suffix.lower() not in cfg["allowed_exts"]:
        return None

    full = repo / rel
    orig_lines = len(full.read_text(encoding="utf-8", errors="ignore").splitlines()) if full.is_file() else 0

    if tool_name in ("edit_file", "replace_file_content"):
        target = args.get("Target") or args.get("TargetContent") or ""
        replacement = args.get("Replacement") or args.get("ReplacementContent") or ""
        delta = len(replacement.splitlines()) - len(target.splitlines())
        projected = max(0, orig_lines + delta)
    elif tool_name in ("write_file", "write_to_file"):
        content = args.get("Content") or args.get("CodeContent") or ""
        projected = len(content.splitlines())
    else:
        return None

    if projected <= fail_lines:
        return None

    baseline = cfg["monolith_baseline"]
    in_base = rel in baseline
    if in_base:
        cap = min(baseline[rel], orig_lines) if orig_lines > fail_lines else baseline[rel]
    elif orig_lines > fail_lines:
        cap = orig_lines
    else:
        cap = fail_lines

    if projected > cap:
        delta_over = projected - cap
        kind = "GROWN_MONOLITH" if (in_base or orig_lines > fail_lines) else "NEW_MONOLITH"
        return (
            f"MONOLITH_RATCHET|{kind}|`{rel}` projected {projected}L > cap {cap}L (+{delta_over}L) -> "
            f"FIX: split cohesive logic into a new partial/service file (<{cfg['split_target_lines']}L) instead of growing `{rel}` (ARCH-001)."
        )
    return None


def _extract_added_lines_from_edit(tool_name: str, args: dict[str, Any]) -> list[str]:
    if tool_name in ("edit_file", "replace_file_content"):
        target = args.get("Target") or args.get("TargetContent") or ""
        replacement = args.get("Replacement") or args.get("ReplacementContent") or ""
        tgt_counts = Counter(target.splitlines())
        added: list[str] = []
        for ln in replacement.splitlines():
            if tgt_counts.get(ln, 0) > 0:
                tgt_counts[ln] -= 1
            else:
                added.append(ln)
        return added
    content = args.get("Content") or args.get("CodeContent") or ""
    return content.splitlines()


def _strip_comments_and_literals_multiline(lines: list[str]) -> list[str]:
    """Strip `//`, `/* ... */`, and string/char literals line-by-line preserving line count."""
    out: list[str] = []
    in_block = False
    for line in lines:
        buf: list[str] = []
        i = 0
        n = len(line)
        in_str = False
        str_ch = ""
        esc = False
        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""
            if in_block:
                if ch == "*" and nxt == "/":
                    in_block = False
                    i += 2
                    buf.append(" ")
                    continue
                i += 1
                continue
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == str_ch:
                    in_str = False
                i += 1
                continue
            if ch == "/" and nxt == "/":
                break
            if ch == "/" and nxt == "*":
                in_block = True
                i += 2
                continue
            if ch in ('"', "'"):
                in_str = True
                str_ch = ch
                buf.append(" ")
                i += 1
                continue
            buf.append(ch)
            i += 1
        out.append("".join(buf))
    return out


def _is_field_statement(stmt: str) -> bool:
    """Return True if a type-body statement ending in `;` heuristically declares a field."""
    clean = _LEADING_ATTRS_RE.sub("", stmt).strip()
    if not clean or "=>" in clean:
        return False
    low = clean.lower()
    for kw in ("using ", "namespace ", "delegate ", "return ", "throw ", "break", "continue", "partial "):
        if low.startswith(kw):
            return False
    lhs = clean.split("=", 1)[0].strip()
    if not lhs or "(" in lhs or ")" in lhs:
        return False
    return len(lhs.split()) >= 2


def _extract_partial_types_and_fields(lines: list[str]) -> tuple[dict[str, str], dict[str, int]]:
    """Return `(type_kinds, field_counts)` for partial `class|struct|interface` types in `lines`."""
    sanitized = _strip_comments_and_literals_multiline(lines)
    type_kinds: dict[str, str] = {}
    field_counts: dict[str, int] = {}
    pending: list[tuple[str, str]] = []
    stack: list[tuple[str, str, int]] = []
    brace_depth = 0
    stmt_buf: list[str] = []

    for code in sanitized:
        for m in _PARTIAL_TYPE_RE.finditer(code):
            kind, name = m.group(1), m.group(2)
            type_kinds.setdefault(name, kind)
            field_counts.setdefault(name, 0)
            pending.append((kind, name))

        for ch in code:
            if ch == "{":
                brace_depth += 1
                stmt_buf.clear()
                if pending:
                    kind, name = pending.pop(0)
                    stack.append((kind, name, brace_depth))
            elif ch == "}":
                stmt_buf.clear()
                if stack and stack[-1][2] == brace_depth:
                    stack.pop()
                brace_depth = max(0, brace_depth - 1)
            elif ch == ";":
                if stack and brace_depth == stack[-1][2]:
                    stmt = "".join(stmt_buf)
                    if _is_field_statement(stmt):
                        t_name = stack[-1][1]
                        field_counts[t_name] = field_counts.get(t_name, 0) + 1
                stmt_buf.clear()
            else:
                if stack and brace_depth == stack[-1][2]:
                    stmt_buf.append(ch)

    return type_kinds, field_counts


def scan_partial_classes(repo: Path, profile: dict[str, Any]) -> dict[str, Any]:
    """Scan partial types across `repo` and aggregate LOC, file count, and heuristic field count."""
    cw = profile.get("code_weight_limits") if isinstance(profile.get("code_weight_limits"), dict) else {}
    pcr = cw.get("partial_class_ratchet") if isinstance(cw.get("partial_class_ratchet"), dict) else {}
    enabled = bool(pcr.get("enabled", False))
    raw_mode = str(pcr.get("mode") or ("warn" if enabled else "observe")).strip().lower()
    mode = raw_mode if raw_mode in ("observe", "warn", "fail") else "warn"

    max_agg_lines = int(pcr.get("max_aggregate_lines") if pcr.get("max_aggregate_lines") is not None else 2000)
    max_partials = int(pcr.get("max_partials") if pcr.get("max_partials") is not None else 6)
    max_fields = int(pcr.get("max_fields") if pcr.get("max_fields") is not None else 80)

    raw_base = pcr.get("baseline") if isinstance(pcr.get("baseline"), dict) else {}
    baseline: dict[str, Any] = {}
    for k, v in raw_base.items():
        name = str(k or "").strip()
        if not name:
            continue
        if isinstance(v, dict):
            baseline[name] = dict(v)
        else:
            try:
                baseline[name] = int(v)
            except (TypeError, ValueError):
                continue

    raw_exts = pcr.get("code_extensions") or profile.get("code_extensions") or [".cs"]
    exts = {
        (str(e).strip().lower() if str(e).strip().startswith(".") else f".{str(e).strip().lower()}")
        for e in raw_exts
        if str(e).strip()
    } or {".cs"}

    raw_prefixes = pcr.get("code_path_prefixes") or profile.get("code_path_prefixes") or []
    prefixes = tuple(_norm_rel(str(p)) for p in raw_prefixes if str(p).strip())
    ignore_prefixes = tuple(
        _norm_rel(str(p))
        for p in (pcr.get("ignore_path_prefixes") or cw.get("ignore_path_prefixes") or DEFAULT_IGNORE_PREFIXES)
        if str(p).strip()
    )

    agg: dict[str, dict[str, Any]] = {}
    if repo.is_dir():
        for root, dirs, filenames in os.walk(repo):
            dirs[:] = sorted(d for d in dirs if d not in DEFAULT_WALK_SKIP_DIRS)
            rel_root = Path(root).relative_to(repo).as_posix()
            for fn in sorted(filenames):
                rel = _norm_rel(fn if rel_root == "." else f"{rel_root}/{fn}")
                if Path(rel).suffix.lower() not in exts:
                    continue
                if prefixes and not any(rel.startswith(p) for p in prefixes):
                    continue
                if any(rel.startswith(p) for p in ignore_prefixes) and not (prefixes and any(rel.startswith(p) for p in prefixes)):
                    continue
                full = repo / rel
                try:
                    lines = full.read_text(encoding="utf-8", errors="ignore").splitlines()
                except Exception:
                    continue
                type_kinds, field_counts = _extract_partial_types_and_fields(lines)
                if not type_kinds:
                    continue
                n_lines = len(lines)
                for t_name, t_kind in type_kinds.items():
                    rec = agg.setdefault(
                        t_name,
                        {
                            "name": t_name,
                            "kind": t_kind,
                            "lines": 0,
                            "partials": 0,
                            "fields": 0,
                            "files": [],
                        },
                    )
                    if rel not in rec["files"]:
                        rec["files"].append(rel)
                        rec["lines"] += n_lines
                        rec["partials"] += 1
                    rec["fields"] += int(field_counts.get(t_name, 0))

    findings: list[dict[str, Any]] = []
    for t_name in sorted(agg):
        rec = agg[t_name]
        breaches: list[str] = []
        base_lines: int | None = None
        part_cap = max_partials
        field_cap = max_fields

        if t_name in baseline:
            b_entry = baseline[t_name]
            if isinstance(b_entry, dict):
                base_lines = int(b_entry.get("lines") if b_entry.get("lines") is not None else max_agg_lines)
                if b_entry.get("partials") is not None:
                    part_cap = int(b_entry["partials"])
                if b_entry.get("fields") is not None:
                    field_cap = int(b_entry["fields"])
            else:
                base_lines = int(b_entry)
            if rec["lines"] > base_lines:
                breaches.append(f"baseline_lines({rec['lines']}>{base_lines})")
        elif max_agg_lines > 0 and rec["lines"] > max_agg_lines:
            breaches.append(f"aggregate_lines({rec['lines']}>{max_agg_lines})")

        if part_cap > 0 and rec["partials"] > part_cap:
            breaches.append(f"partials({rec['partials']}>{part_cap})")
        if field_cap > 0 and rec["fields"] > field_cap:
            breaches.append(f"fields({rec['fields']}>{field_cap})")

        rec["baseline_lines"] = base_lines
        rec["breaches"] = breaches
        if breaches:
            rec["message"] = (
                f"PARTIAL_RATCHET|{t_name} ({rec['kind']}): {rec['lines']}L across {rec['partials']} partials, "
                f"~{rec['fields']} fields [{', '.join(breaches)}] -> "
                f"FIX: extract cohesive service/helper class instead of growing `{t_name}` partials (ARCH-001)."
            )
            findings.append(rec)

    return {
        "enabled": enabled,
        "mode": mode,
        "thresholds": {
            "max_aggregate_lines": max_agg_lines,
            "max_partials": max_partials,
            "max_fields": max_fields,
        },
        "types": agg,
        "findings": findings,
    }


def check_partial_class_ratchet(
    repo: Path,
    profile: dict[str, Any],
    fails: list[str],
    warns: list[str],
    *,
    emit_observe: bool = False,
) -> None:
    """Enforce aggregated `partial` God-Class ratchet when enabled in `code_weight_limits`."""
    cw = profile.get("code_weight_limits")
    if not isinstance(cw, dict):
        return
    pcr = cw.get("partial_class_ratchet")
    if not isinstance(pcr, dict) or not pcr.get("enabled", False):
        return
    scan = scan_partial_classes(repo, profile)
    mode = scan["mode"]
    if mode == "observe" and not emit_observe:
        return
    sink = fails if mode == "fail" else warns
    for finding in scan["findings"]:
        sink.append(finding["message"])


def _format_fitness_msg(rule: dict[str, Any], detail: str) -> str:
    rid = str(rule.get("id") or "FITNESS-RULE").strip()
    lid = str(rule.get("lesson_id") or "").strip()
    tag = f"FITNESS|{rid}|{lid}" if lid else f"FITNESS|{rid}"
    default_msg = (
        "Layer boundary rule violated."
        if str(rule.get("rule_type") or "").strip().lower() == "layer_boundary"
        else "Architectural fitness rule violated."
    )
    msg = str(rule.get("message") or default_msg).strip()
    hint = str(rule.get("remediation_hint") or rule.get("fix") or "").strip()
    suffix = f" | FIX: {hint}" if hint else ""
    return f"[{tag}] {detail}: {msg}{suffix}"


def _count_regex_matches_in_file(
    path: Path,
    pattern: re.Pattern[str],
    *,
    strip_comments: bool = True,
    strip_q: bool = False,
) -> tuple[int, int]:
    """Return `(match_count, first_line_number)` for `pattern` in `path`."""
    count = 0
    first_ln = 0
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except Exception:
        return 0, 0
    for idx, raw in enumerate(lines, start=1):
        code = _strip_line_comment(raw) if strip_comments else raw
        if not code.strip():
            continue
        target = _strip_strings(code) if strip_q else code
        if pattern.search(target):
            count += 1
            if first_ln == 0:
                first_ln = idx
    return count, first_ln


def check_fitness_rules(
    repo: Path,
    files: list[str],
    profile: dict[str, Any],
    fails: list[str],
    warns: list[str],
    *,
    scan_all: bool = False,
) -> None:
    """Evaluate declarative `profile.fitness_rules` across `files` with zero-accumulation baselines."""
    rules = profile.get("fitness_rules") or []
    if not isinstance(rules, list) or not rules:
        return

    norm_files = [_norm_rel(f) for f in files]
    for rule in rules:
        if not isinstance(rule, dict) or rule.get("enabled", True) is False:
            continue
        sev = str(rule.get("severity") or "fail").strip().lower()
        bucket = warns if sev == "warn" else fails
        strip_comm = bool(rule.get("strip_line_comments", True))
        strip_q = bool(rule.get("strip_strings", False))
        matching_files = [rel for rel in norm_files if _rule_matches_path(rule, rel) and (repo / rel).is_file()]
        if not matching_files:
            continue

        base_per_file: dict[str, int] = {}
        raw_bpf = rule.get("baseline_per_file")
        if isinstance(raw_bpf, dict):
            for k, v in raw_bpf.items():
                try:
                    base_per_file[_norm_rel(str(k))] = int(v)
                except (TypeError, ValueError):
                    pass

        forbid_pat_s = _resolve_forbid_regex(rule)
        if forbid_pat_s:
            pat = re.compile(forbid_pat_s)
            default_cap = int(rule.get("baseline_max_matches") or 0)
            for rel in matching_files:
                cnt, first_ln = _count_regex_matches_in_file(
                    repo / rel, pat, strip_comments=strip_comm, strip_q=strip_q
                )
                cap = base_per_file.get(rel, default_cap)
                if cnt > cap:
                    bucket.append(_format_fitness_msg(rule, f"{rel}:{first_ln} ({cnt} > cap {cap})"))
            continue

        match_pat_s = str(rule.get("match_regex") or "").strip()
        max_per_file = rule.get("max_matches_per_file")
        if match_pat_s and max_per_file is not None:
            pat = re.compile(match_pat_s)
            default_cap = int(max_per_file)
            for rel in matching_files:
                cnt, first_ln = _count_regex_matches_in_file(
                    repo / rel, pat, strip_comments=strip_comm, strip_q=strip_q
                )
                cap = base_per_file.get(rel, default_cap)
                if cnt > cap:
                    bucket.append(_format_fitness_msg(rule, f"{rel}:{first_ln} ({cnt} > max {cap})"))
            continue

        dup_pat_s = str(rule.get("duplicate_capture_regex") or "").strip()
        if dup_pat_s:
            pat = re.compile(dup_pat_s)
            max_occ = int(rule.get("max_occurrences") or 1)
            scope = str(rule.get("scope") or "per_file").strip().lower()
            raw_bpk = rule.get("baseline_per_key")
            base_per_key: dict[str, int] = {}
            if isinstance(raw_bpk, dict):
                for k, v in raw_bpk.items():
                    try:
                        base_per_key[str(k)] = int(v)
                    except (TypeError, ValueError):
                        pass

            if scope == "cross_file":
                occ_map: dict[str, list[str]] = {}
                for rel in matching_files:
                    try:
                        lines = (repo / rel).read_text(encoding="utf-8", errors="ignore").splitlines()
                    except Exception:
                        continue
                    for idx, raw in enumerate(lines, start=1):
                        code = _strip_line_comment(raw) if strip_comm else raw
                        target = _strip_strings(code) if strip_q else code
                        for m in pat.finditer(target):
                            key = m.group(1) if m.groups() else m.group(0)
                            if key:
                                occ_map.setdefault(key, []).append(f"{rel}:{idx}")
                for key, locs in sorted(occ_map.items()):
                    cap = base_per_key.get(key, max_occ)
                    if len(locs) > cap:
                        bucket.append(
                            _format_fitness_msg(rule, f"duplicate `{key}` ({len(locs)} > cap {cap} @ {', '.join(locs[:3])})")
                        )
            else:
                for rel in matching_files:
                    occ_map_f: dict[str, list[int]] = {}
                    try:
                        lines = (repo / rel).read_text(encoding="utf-8", errors="ignore").splitlines()
                    except Exception:
                        continue
                    for idx, raw in enumerate(lines, start=1):
                        code = _strip_line_comment(raw) if strip_comm else raw
                        target = _strip_strings(code) if strip_q else code
                        for m in pat.finditer(target):
                            key = m.group(1) if m.groups() else m.group(0)
                            if key:
                                occ_map_f.setdefault(key, []).append(idx)
                    for key, lns in sorted(occ_map_f.items()):
                        cap = base_per_key.get(f"{rel}:{key}", base_per_key.get(key, max_occ))
                        if len(lns) > cap:
                            bucket.append(
                                _format_fitness_msg(rule, f"{rel}:{lns[0]} duplicate `{key}` ({len(lns)} > cap {cap})")
                            )


def check_shift_left_fitness_rules(
    tool_name: str,
    args: dict[str, Any],
    raw_path: str,
    repo: Path,
    profile: dict[str, Any],
) -> str | None:
    """Shift-left block newly added lines that violate `fail`-severity `forbid_regex` fitness rules."""
    rules = profile.get("fitness_rules") or []
    if not isinstance(rules, list) or not rules:
        return None
    try:
        from planner_state import normalize_rel_path  # noqa: E402

        rel, inside = normalize_rel_path(raw_path, repo)
    except Exception:
        rel, inside = _norm_rel(raw_path), True
    if not inside or not rel:
        return None

    added = _extract_added_lines_from_edit(tool_name, args)
    if not added:
        return None

    for rule in rules:
        if not isinstance(rule, dict) or rule.get("enabled", True) is False:
            continue
        if str(rule.get("severity") or "fail").strip().lower() == "warn":
            continue
        forbid_pat_s = _resolve_forbid_regex(rule)
        if not forbid_pat_s or not _rule_matches_path(rule, rel):
            continue
        pat = re.compile(forbid_pat_s)
        strip_comm = bool(rule.get("strip_line_comments", True))
        strip_q = bool(rule.get("strip_strings", False))
        for raw_ln in added:
            code = _strip_line_comment(raw_ln) if strip_comm else raw_ln
            if not code.strip():
                continue
            target = _strip_strings(code) if strip_q else code
            if pat.search(target):
                return "SHIFT-LEFT " + _format_fitness_msg(rule, f"`{rel}`")
    return None
