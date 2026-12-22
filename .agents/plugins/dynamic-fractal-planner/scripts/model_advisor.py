#!/usr/bin/env python3
"""Deterministic, zero-network Cache-Aware Gemini Helium/Neon Model Advisor & Phase Gate.

Uses measured KV-cache TTL asymmetry (Neon 30-60m vs Helium 90-120s vs Orchestrator 8.6x switch tax)
plus HANDOFF.md + active Blueprint (`SLICE|`/`SLICE_DAG|`/`STUB|`) state to recommend the lowest-quota,
lowest-bug standalone model per workflow phase (`planning` | `exec_neon` | `exec_helium` | `qa`).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_HEAVY_LOCKS = frozenset({
    "proot_build",
    "heavy_tests",
    "manifest",
    "device_ipc",
    "assembly_api",
    "verify_all",
})

_USER_OVERRIDE_TOKENS = (
    "continua mesmo assim",
    "mesmo assim",
    "ignora modelo",
    "ignore model",
    "force model",
    "skip model gate",
    "pode usar esse modelo",
    "use current model",
)

_CONTINUE_RE = re.compile(
    r"(?:^|\b)(?:continua|continue|retom[ae]|segue|pr[oó]xima\s+wave|proxima\s+wave|next\s+wave|executa\s+(?:a\s+)?w\d+|run\s+w\d+)(?:\b|$)",
    re.IGNORECASE,
)

_QA_PROMPT_RE = re.compile(
    r"(?:\bqa\s+destroyer\b|\bcold[\s-]ctx\b|\bcold[\s-]context\b|\badversarial\s+qa\b|\bplane[\s-]?2\b|\bmeta[\s-]audit\b|\bred[\s-]team\b|\bqa\s+frio\b)",
    re.IGNORECASE,
)

_PLAN_AND_EXEC_RE = re.compile(
    r"(?:\be\s+(?:edita|implementa|aplica|executa|faz\s+as\s+altera)|\band\s+(?:edit|implement|apply|execute)\b)",
    re.IGNORECASE,
)


def classify_model(raw_model: str) -> dict[str, str]:
    """Classify a raw Antigravity model string into family, effort, and cache profile."""
    ml = (raw_model or "").strip().lower()
    if not ml or ml == "auto":
        return {"raw": raw_model or "", "family": "unknown", "effort": "", "ttl": "unknown"}

    effort = ""
    if "xhigh" in ml or "extra" in ml:
        effort = "xhigh"
    elif "high" in ml:
        effort = "high"
    elif "medium" in ml or re.search(r"(?:^|[-_\s])med(?:$|[-_\s])", ml):
        effort = "medium"
    elif "low" in ml:
        effort = "low"

    if "orchestrator" in ml:
        return {"raw": raw_model, "family": "orchestrator", "effort": effort, "ttl": "switch-8.6x"}
    if "neon" in ml:
        return {"raw": raw_model, "family": "neon", "effort": effort, "ttl": "30-60m"}
    if "carbon" in ml:
        return {"raw": raw_model, "family": "carbon", "effort": effort, "ttl": "3-5m"}
    if "helium" in ml:
        return {"raw": raw_model, "family": "helium", "effort": effort, "ttl": "90-120s"}
    if "hydrogen" in ml:
        return {"raw": raw_model, "family": "hydrogen", "effort": effort, "ttl": "4-10m"}
    return {"raw": raw_model, "family": "other", "effort": effort, "ttl": "unknown"}


def read_handoff_meta(repo: Path) -> dict[str, str]:
    """Read compact routing headers (`ROADMAP|`, `WAVE|`, `NEXT_MODEL|`, `NEXT_PHASE|`) from HANDOFF.md."""
    handoff = repo / ".agents" / "docs" / "HANDOFF.md"
    out = {"roadmap": "", "wave": "", "next_model": "", "next_phase": "", "next_why": "", "summary": "", "next": ""}
    if not handoff.is_file():
        return out
    try:
        lines = handoff.read_text(encoding="utf-8", errors="ignore").splitlines()[:25]
    except Exception:
        return out
    for ln in lines:
        s = ln.strip()
        if s.startswith("ROADMAP|"):
            out["roadmap"] = s[8:].strip()
        elif s.startswith("WAVE|"):
            out["wave"] = s[5:].strip()
        elif s.startswith("NEXT_PHASE|"):
            out["next_phase"] = s[11:].strip().lower()
        elif s.startswith("NEXT_MODEL|"):
            parts = [p.strip() for p in s[11:].split("|") if p.strip()]
            if parts:
                out["next_model"] = parts[0]
            for tok in parts[1:]:
                if tok.startswith("phase=") and not out["next_phase"]:
                    out["next_phase"] = tok[6:].strip().lower()
                elif tok.startswith("why="):
                    out["next_why"] = tok[4:].strip()
        elif s.startswith("summary|"):
            out["summary"] = s[8:].strip()
        elif s.startswith("next|"):
            out["next"] = s[5:].strip()
    return out


def _resolve_roadmap_path(repo: Path, roadmap_ref: str, profile: dict[str, Any] | None = None) -> Path | None:
    if roadmap_ref:
        p = Path(roadmap_ref)
        if not p.is_absolute():
            p = repo / p
        if p.is_file():
            return p
    bp_dir_rel = str(((profile or {}).get("blueprint") or {}).get("dir") or ".agents/docs/blueprints")
    bp_dir = repo / bp_dir_rel
    if not bp_dir.is_dir():
        return None
    for cand in sorted(bp_dir.glob("BP_*.md")):
        try:
            head = cand.read_text(encoding="utf-8", errors="ignore")[:1200]
            if "status=ACTIVE" in head:
                return cand
        except Exception:
            continue
    return None


def inspect_wave_state(
    repo: Path,
    roadmap_ref: str = "",
    wave_id: str = "",
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect active blueprint wave status (`ready_slice` | `stub` | `missing` | `done`), tier, and locks."""
    res: dict[str, Any] = {
        "bp_path": "",
        "bp_id": "",
        "wave": wave_id or "",
        "wave_kind": "none",
        "slice_tier": "",
        "locks": [],
        "has_heavy_locks": False,
        "slice_count": 0,
    }
    bp_path = _resolve_roadmap_path(repo, roadmap_ref, profile=profile)
    if bp_path is None or not bp_path.is_file():
        return res
    res["bp_path"] = str(bp_path)
    res["bp_id"] = bp_path.stem

    try:
        text = bp_path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return res

    target_wave = (wave_id or "").strip()
    if not target_wave:
        m_h1 = re.search(r"\bh1_wave=([A-Za-z0-9_-]+)", text)
        if m_h1:
            target_wave = m_h1.group(1).strip()
    res["wave"] = target_wave

    slices: dict[str, dict[str, Any]] = {}
    dags: dict[str, dict[str, str]] = {}
    stubs: set[str] = set()
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("SLICE|"):
            parts = s.split("|")
            wid = parts[1].strip() if len(parts) > 1 else ""
            if wid:
                scope = parts[2].strip() if len(parts) > 2 else ""
                slices[wid.upper()] = {"id": wid, "done": bool(re.search(r"\[DONE(?:\b|\s|\|)", scope, re.I))}
        elif s.startswith("SLICE_DAG|"):
            parts = s.split("|")
            wid = parts[1].strip() if len(parts) > 1 else ""
            if wid:
                kv: dict[str, str] = {}
                for tok in parts[2:]:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        kv[k.strip().lower()] = v.strip()
                dags[wid.upper()] = kv
        elif s.startswith("STUB|"):
            parts = s.split("|")
            wid = parts[1].strip() if len(parts) > 1 else ""
            if wid:
                stubs.add(wid.upper())

    res["slice_count"] = len(slices)
    if not target_wave:
        return res
    tw_up = target_wave.upper()
    if tw_up in stubs and tw_up not in slices:
        res["wave_kind"] = "stub"
        return res
    if tw_up in slices:
        if slices[tw_up]["done"]:
            res["wave_kind"] = "done"
        else:
            res["wave_kind"] = "ready_slice"
        dag_kv = dags.get(tw_up) or {}
        res["slice_tier"] = (dag_kv.get("tier") or "L2").upper()
        raw_locks = dag_kv.get("locks") or ""
        locks = [x.strip().lower() for x in raw_locks.split(",") if x.strip() and x.strip().lower() != "none"]
        res["locks"] = locks
        res["has_heavy_locks"] = any(lk in _HEAVY_LOCKS for lk in locks)
        return res
    res["wave_kind"] = "missing"
    return res


def _is_proot_host(repo: Path, host_id: str = "") -> bool:
    hid = (host_id or "").strip().lower()
    if hid:
        return "termux" in hid
    try:
        import host_context  # noqa: E402

        return "termux" in str(host_context.detect_host(repo).get("host_id") or "").lower()
    except Exception:
        return False


def infer_next_handoff_model(
    repo: Path,
    roadmap: str = "",
    wave: str = "",
    *,
    next_phase: str = "",
    next_model: str = "",
    profile: dict[str, Any] | None = None,
    host_id: str = "",
) -> dict[str, Any]:
    """Compute canonical `NEXT_MODEL|` recommendation for a fresh chat from roadmap + wave state."""
    ws = inspect_wave_state(repo, roadmap_ref=roadmap, wave_id=wave, profile=profile)
    is_proot = _is_proot_host(repo, host_id=host_id)
    phase = (next_phase or "").strip().lower()
    rec = (next_model or "").strip()
    why = ""

    if not phase:
        wk = ws["wave_kind"]
        if wk in ("stub", "missing"):
            phase = "planning"
            why = f"{ws['wave'] or 'next'} is {wk} (needs H1 Blueprint expansion)"
        elif wk == "ready_slice":
            stier = ws["slice_tier"] or "L2"
            if stier == "L3" or ws["has_heavy_locks"] or (is_proot and stier in ("L2", "L3") and "proot_build" in ws["locks"]):
                phase = "exec_neon"
                why = f"{ws['wave']} {stier}+heavy/PRoot (30-60m cache + flash subagents)"
            else:
                phase = "exec_helium"
                why = f"{ws['wave']} {stier} fast burst (90-120s cache)"
        else:
            phase = "exec_helium"
            why = "routine burst in fresh chat"

    if not rec:
        if phase == "planning":
            rec = "Gemini Neon (High)"
            why = why or "deep planning (30-60m cache, [L3] ready)"
        elif phase == "qa":
            rec = "Gemini Neon (High)"
            why = why or "cold-ctx QA Destroyer ([L3] planner turn)"
        elif phase == "exec_neon":
            rec = "Gemini Neon (Medium)"
            why = why or "L3/PRoot exec (30-60m cache + flash subagents)"
        else:
            rec = "Gemini Helium (High)"
            why = why or "fast uninterrupted burst (90-120s cache)"

    return {
        "phase": phase,
        "recommended_model": rec,
        "fresh_chat": True,
        "why": why[:90],
        "wave_state": ws,
    }


def advise_model(
    repo: Path,
    profile: dict[str, Any] | None = None,
    *,
    current_model: str = "",
    prompt: str = "",
    triage: dict[str, Any] | None = None,
    host_id: str = "",
) -> dict[str, Any]:
    """Return deterministic phase + model advice, gate action, and post-plan fresh-chat policy."""
    tri = triage or {}
    cur = classify_model(current_model)
    ho = read_handoff_meta(repo)
    ws = inspect_wave_state(repo, roadmap_ref=ho["roadmap"], wave_id=ho["wave"], profile=profile)
    is_proot = _is_proot_host(repo, host_id=host_id)
    p_low = (prompt or "").strip().lower()
    tier = int(tri.get("tier") or 0)
    user_override = any(tok in p_low for tok in _USER_OVERRIDE_TOKENS)
    is_continue = bool(_CONTINUE_RE.search(p_low))
    is_qa = bool(_QA_PROMPT_RE.search(p_low))
    is_plan_prompt = bool(tri.get("blueprint_intent")) or p_low.startswith("/plan")
    is_plan_and_exec = bool(_PLAN_AND_EXEC_RE.search(p_low))

    phase = "general"
    rec = ""
    why = ""
    post_plan_fresh_chat = False

    if is_qa or (is_continue and ho["next_phase"] == "qa"):
        phase = "qa"
        rec = "Gemini Neon (High)"
        why = "cold-ctx QA/Destroyer needs Neon High ([L3], 30-60m cache)"
    elif (
        is_plan_prompt
        or (is_continue and ho["next_phase"] == "planning")
        or (is_continue and ws["wave_kind"] == "stub")
        or (
            bool(tri.get("blueprint_required_by_policy"))
            and not bool(tri.get("blueprint_opt_out"))
            and tier >= 2
            and ws["wave_kind"] != "ready_slice"
            and not is_continue
        )
    ):
        phase = "planning"
        rec = "Gemini Neon (High)" if (tier >= 3 or ws["wave_kind"] == "stub" or str(tri.get("recommended_blueprint_format") or "") == "full") else "Gemini Neon (Medium)"
        why = "planning/blueprint needs Neon (30-60m cache, 0 switch tax)"
        post_plan_fresh_chat = (not is_plan_and_exec) and (cur["family"] != "unknown" or is_continue or p_low.startswith("/plan"))
    elif is_continue and ho["next_phase"] in ("exec_neon", "exec_helium"):
        phase = ho["next_phase"]
        rec = ho["next_model"] or ("Gemini Neon (Medium)" if phase == "exec_neon" else "Gemini Helium (High)")
        why = ho["next_why"] or ("L3/PRoot exec (30-60m cache)" if phase == "exec_neon" else "L1-2 fast burst (90-120s cache)")
    elif (is_continue or tier >= 2) and ws["wave_kind"] == "ready_slice":
        stier = ws["slice_tier"] or "L2"
        if stier == "L3" or ws["has_heavy_locks"] or (is_proot and "proot_build" in ws["locks"]):
            phase = "exec_neon"
            rec = "Gemini Neon (Medium)"
            why = f"{ws['wave']} {stier}+PRoot (30-60m cache + flash subagents)"
        else:
            phase = "exec_helium"
            rec = "Gemini Helium (High)"
            why = f"{ws['wave']} {stier} fast burst (90-120s cache)"
    elif tier >= 3:
        phase = "exec_neon"
        rec = "Gemini Neon (Medium)"
        why = "T3 complex/PRoot work (30-60m cache + flash subagents)"
    elif tier in (1, 2):
        phase = "exec_helium"
        rec = "Gemini Helium (High)"
        why = "T1-2 burst in fresh chat (90-120s cache)"

    # Determine gate_action based on current model vs recommended phase
    gate_action = "ok"
    fam = cur["family"]
    eff = cur["effort"]
    if not user_override and fam != "unknown":
        if phase in ("planning", "qa"):
            if fam in ("helium", "hydrogen", "orchestrator"):
                gate_action = "switch_first"
        elif fam == "orchestrator":
            gate_action = "advise_switch"
            why = f"Orchestrator incurs 8.6x switch tax -> use standalone {rec}"
        elif fam == "hydrogen":
            gate_action = "advise_switch"
            why = f"Hydrogen is legacy -> switch to standalone {rec}"
        elif phase == "exec_neon" and fam == "helium":
            gate_action = "advise_switch"
            why = f"Helium 90-120s cache expires on L3/PRoot builds -> prefer {rec}"
        elif phase == "exec_helium" and fam == "neon" and eff in ("high", "xhigh"):
            gate_action = "advise_switch"
            why = f"Standalone {rec} in fresh chat saves ~2-3x quota on fast bursts"

    next_exec = infer_next_handoff_model(
        repo,
        roadmap=ho["roadmap"],
        wave=ho["wave"],
        profile=profile,
        host_id=host_id,
    )
    return {
        "phase": phase,
        "current": cur,
        "recommended_model": rec,
        "gate_action": gate_action,
        "user_override": user_override,
        "post_plan_fresh_chat": post_plan_fresh_chat,
        "next_exec_model": next_exec["recommended_model"],
        "next_exec_phase": next_exec["phase"],
        "why": why,
        "handoff": ho,
        "wave_state": ws,
    }


def format_session_start_advisor(advice: dict[str, Any]) -> str:
    """Compact <=150c SessionStart line emitted ONLY when current model mismatches or Orchestrator/Hydrogen."""
    act = str(advice.get("gate_action") or "ok")
    rec = str(advice.get("recommended_model") or "")
    if act == "ok" or not rec:
        return ""
    cur_raw = str((advice.get("current") or {}).get("raw") or "unknown")
    phase = str(advice.get("phase") or "general")
    why = str(advice.get("why") or "")[:72]
    tag = "SWITCH_FIRST" if act == "switch_first" else "ADVISE"
    return f"MODEL_ADVISOR|{tag}|phase={phase}|cur={cur_raw}|rec={rec}|why={why}"


def format_pre_invocation_cues(advice: dict[str, Any], *, plan_cli: str = "plan_tool.py") -> list[str]:
    """Emit concise PreInvocation gate/advisor lines respecting hook char budgets."""
    out: list[str] = []
    act = str(advice.get("gate_action") or "ok")
    rec = str(advice.get("recommended_model") or "")
    phase = str(advice.get("phase") or "general")
    cur_raw = str((advice.get("current") or {}).get("raw") or "unknown")
    why = str(advice.get("why") or "")[:72]

    if act == "switch_first" and rec:
        out.append(
            f"[MODEL_PHASE_GATE|SWITCH_FIRST|phase={phase}|cur={cur_raw}|rec={rec}] "
            f"STOP before planning/edits -> ask user to switch to `{rec}` standalone ({why}) unless forced."
        )
    elif act == "advise_switch" and rec:
        out.append(
            f"[MODEL_ADVISOR|phase={phase}|cur={cur_raw}|rec={rec}] {why}."
        )

    if advice.get("post_plan_fresh_chat") and act != "switch_first":
        nxt_m = str(advice.get("next_exec_model") or "Gemini Neon (Medium)")
        out.append(
            f"[PLAN_THEN_FRESH_CHAT] Save BP+`plan_tool.py handoff` (`NEXT_MODEL|`), STOP (!exec here), tell user: open NEW chat on `{nxt_m}`."
        )
    return out
