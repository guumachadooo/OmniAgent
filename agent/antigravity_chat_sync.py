#!/usr/bin/env python3
"""Zero-Token AI Studio Transcript Client & Native Antigravity SQLite/FTS5 Sync (W65).

Pure Python 3 stdlib (zero pip dependencies).
Features:
  1. Pulls & decrypts v4 E2E Tampermonkey X-Ray probes (`/v1/transcript/xray`) &
     chat/Thinking transcripts (`/v1/transcript/{list,pull,delete}`) from Cloudflare DO.
  2. Builds compact `<=1024 B` chat-tail digests for `flight_recorder.py resume`.
  3. WAL-safe native Antigravity chat-list sync (`conversation_summaries.db` +
     `conversations_fts` FTS5 + atomic `conversations/<uuid5>.db` wire protobufs +
     `annotations/<uuid5>.pbtxt`) with guaranteed Markdown archive fallback
     (`ai_studio_bridge/chats/<convId>.md`).

Safety invariants (Kill K5):
  - Deterministic UUIDv5 namespace (`cavern-aistudio:<convId>`) — zero collision with native chats.
  - Strict `[AI Studio] ` title prefix guard — refuses to overwrite/delete any non-`[AI Studio]` row.
  - `PRAGMA busy_timeout=5000`, `BEGIN IMMEDIATE`, rolling backup, atomic `.tmp -> os.replace()`,
    and post-write `PRAGMA integrity_check` verification.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AGENT_DIR = Path(__file__).resolve().parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import local_capabilities as lcap
import omni_protocol as proto

AISTUDIO_UUID_NAMESPACE = uuid.UUID("7f3d9a8c-4c1b-5e2a-9b6d-1c8e4a2f0b73")
TITLE_PREFIX = "[AI Studio] "
DEFAULT_WORKSPACE_URI = "file:///root/.gemini/antigravity/scratch/Cavern"
DEFAULT_WORKSPACE_NAME = "Cavern"


# ==================== MINIMAL WIRE-FORMAT PROTOBUF ENCODER (ZERO DEPS) ====================

def _pb_varint(value: int) -> bytes:
    if value < 0:
        value &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _pb_tag(field_num: int, wire_type: int) -> bytes:
    return _pb_varint((field_num << 3) | wire_type)


def _pb_int(field_num: int, value: int) -> bytes:
    return _pb_tag(field_num, 0) + _pb_varint(int(value))


def _pb_bytes(field_num: int, raw: bytes) -> bytes:
    return _pb_tag(field_num, 2) + _pb_varint(len(raw)) + raw


def _pb_str(field_num: int, text: str) -> bytes:
    return _pb_bytes(field_num, str(text or "").encode("utf-8"))


def _pb_timestamp(unix_sec: int, nanos: int = 0) -> bytes:
    parts = [_pb_int(1, max(0, int(unix_sec)))]
    if nanos:
        parts.append(_pb_int(2, max(0, int(nanos))))
    return b"".join(parts)


def deterministic_conv_uuid(conv_id: str) -> str:
    clean = str(conv_id or "").strip()
    if not clean:
        raise ValueError("conv_id cannot be empty.")
    return str(uuid.uuid5(AISTUDIO_UUID_NAMESPACE, f"cavern-aistudio:{clean}"))


def deterministic_traj_uuid(conv_id: str) -> str:
    return str(uuid.uuid5(AISTUDIO_UUID_NAMESPACE, f"cavern-aistudio-traj:{conv_id}"))


def is_gallery_stub_conv_id(conv_id: str) -> bool:
    clean = str(conv_id or "").strip().lower()
    if not clean:
        return True
    if clean in ("ais_unknown", "ais_home", "ais_path_home", "ais_path_apps", "ais_path_prompts", "ais_path_app", "ais_path_library"):
        return True
    if clean.startswith("ais_path_u_") and (
        clean.endswith("_apps") or clean.endswith("_prompts") or clean.endswith("_app") or clean.endswith("_library")
    ):
        # e.g. ais_path_u_2_apps or ais_path_u_3_apps (without an applet UUID suffix)
        parts = clean.split("_")
        if len(parts) == 5 and parts[2] == "u" and parts[3].isdigit():
            return True
    return False


def format_aistudio_title(raw_title: str, conv_id: str) -> str:
    base = str(raw_title or "").strip()
    base = base.replace("\r", " ").replace("\n", " ").strip()
    if base.startswith(TITLE_PREFIX):
        base = base[len(TITLE_PREFIX):].strip()
    for suffix in (" | Google AI Studio", " - Google AI Studio"):
        if base.endswith(suffix):
            base = base[:-len(suffix)].strip()
    if not base or base.lower() in ("google ai studio", "ai studio", "ai studio chat", "build"):
        short_id = conv_id
        if short_id.startswith("ais_path_u_") and "_apps_" in short_id:
            short_id = "ais_" + short_id.split("_apps_", 1)[1]
        base = f"Chat {short_id}"
    return (TITLE_PREFIX + base)[:140]


def _encode_step_metadata(
    unix_sec: int,
    role_code: int,
    turn_uuid: str,
    traj_id: str,
    step_idx: int,
    conv_uuid: str,
) -> bytes:
    ref_msg = (
        _pb_str(1, traj_id)
        + _pb_int(2, step_idx)
        + _pb_int(3, 1)
        + _pb_str(4, conv_uuid)
    )
    return (
        _pb_bytes(1, _pb_timestamp(unix_sec))
        + _pb_int(3, role_code)
        + _pb_str(12, turn_uuid)
        + _pb_bytes(20, ref_msg)
    )


def encode_user_step_protobuf(
    text: str,
    unix_sec: int,
    traj_id: str,
    step_idx: int,
    conv_uuid: str,
) -> tuple[bytes, bytes]:
    """Encode Antigravity native step_type=14 (User Input) metadata & step_payload."""
    turn_uuid = str(uuid.uuid5(AISTUDIO_UUID_NAMESPACE, f"{conv_uuid}:step:{step_idx}"))
    item_uuid = str(uuid.uuid5(AISTUDIO_UUID_NAMESPACE, f"{conv_uuid}:item:{step_idx}"))
    meta_pb = _encode_step_metadata(unix_sec, 4, turn_uuid, traj_id, step_idx, conv_uuid)
    seg_pb = _pb_str(1, text)
    user_input_pb = _pb_str(2, text) + _pb_bytes(3, seg_pb) + _pb_str(19, item_uuid)
    payload_pb = (
        _pb_int(1, 14)
        + _pb_int(4, 3)
        + _pb_bytes(5, meta_pb)
        + _pb_bytes(19, user_input_pb)
    )
    return meta_pb, payload_pb


def encode_planner_step_protobuf(
    response_text: str,
    thinking_text: str,
    unix_sec: int,
    traj_id: str,
    step_idx: int,
    conv_uuid: str,
) -> tuple[bytes, bytes]:
    """Encode Antigravity native step_type=15 (Planner Response) with f1/f8 response + f3 thinking."""
    turn_uuid = str(uuid.uuid5(AISTUDIO_UUID_NAMESPACE, f"{conv_uuid}:step:{step_idx}"))
    bot_id = f"bot-{uuid.uuid5(AISTUDIO_UUID_NAMESPACE, f'{conv_uuid}:bot:{step_idx}')}"
    meta_pb = _encode_step_metadata(unix_sec, 2, turn_uuid, traj_id, step_idx, conv_uuid)
    f20_parts: list[bytes] = []
    if response_text:
        f20_parts.append(_pb_str(1, response_text))
    if thinking_text:
        f20_parts.append(_pb_str(3, thinking_text))
    f20_parts.append(_pb_str(6, bot_id))
    if response_text:
        f20_parts.append(_pb_str(8, response_text))
    f20_parts.append(_pb_int(12, 2))
    planner_pb = b"".join(f20_parts)
    payload_pb = (
        _pb_int(1, 15)
        + _pb_int(4, 3)
        + _pb_bytes(5, meta_pb)
        + _pb_bytes(20, planner_pb)
    )
    return meta_pb, payload_pb


def encode_raw_summary_protobuf(
    title: str,
    step_count: int,
    created_sec: int,
    modified_sec: int,
    last_user_sec: int,
    last_user_idx: int,
    traj_id: str,
    workspace_uri: str = DEFAULT_WORKSPACE_URI,
) -> bytes:
    """Encode Antigravity conversation_summaries.raw_summary protobuf."""
    ws_msg = _pb_str(1, workspace_uri) + _pb_str(2, workspace_uri) + _pb_str(4, "master")
    ann_msg = _pb_str(1, title) + _pb_bytes(7, _pb_timestamp(modified_sec))
    return (
        _pb_str(1, title)
        + _pb_int(2, max(0, step_count))
        + _pb_bytes(3, _pb_timestamp(modified_sec))
        + _pb_str(4, traj_id)
        + _pb_int(5, 1)
        + _pb_bytes(7, _pb_timestamp(created_sec))
        + _pb_bytes(9, ws_msg)
        + _pb_bytes(10, _pb_timestamp(last_user_sec))
        + _pb_bytes(15, ann_msg)
        + _pb_int(16, max(0, last_user_idx))
        + _pb_int(22, 4)
        + _pb_int(28, 1)
    )


# ==================== CLOUDFLARE DO TRANSCRIPT & X-RAY CLIENT ====================

def fetch_xray_report(relay_url: str, pair_secret_hex: str, admin_key: str = "") -> dict[str, Any]:
    base = proto.validate_https_url(relay_url)
    headers = proto.derive_agent_headers(pair_secret_hex, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json("GET", f"{base}/v1/transcript/xray", headers, timeout=20)
    if st == 404:
        return {"ok": False, "notFound": True, "error": resp.get("error") or "No X-Ray uploaded yet."}
    if st >= 400 or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp.get("error") or f"HTTP {st}"}
    xray_rec = resp.get("xray") or {}
    env = xray_rec.get("envelope")
    decrypted = proto.decrypt_envelope(pair_secret_hex, "transcript:xray", env)
    return {
        "ok": True,
        "updatedAtUtc": xray_rec.get("updatedAtUtc"),
        "source": xray_rec.get("source"),
        "sha256": xray_rec.get("sha256"),
        "report": decrypted,
    }


def list_remote_conversations(
    relay_url: str,
    pair_secret_hex: str,
    *,
    limit: int = 20,
    admin_key: str = "",
) -> dict[str, Any]:
    base = proto.validate_https_url(relay_url)
    headers = proto.derive_agent_headers(pair_secret_hex, channel="termux", admin_key=admin_key)
    st, resp = proto.http_json("GET", f"{base}/v1/transcript/list?limit={int(limit)}", headers, timeout=20)
    if st >= 400 or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp.get("error") or f"HTTP {st}", "conversations": []}
    out: list[dict[str, Any]] = []
    for item in resp.get("conversations") or []:
        cid = str(item.get("convId") or "")
        meta: dict[str, Any] = {}
        if isinstance(item.get("metaEnvelope"), dict):
            try:
                meta = proto.decrypt_envelope(pair_secret_hex, f"tr:{cid}:meta", item["metaEnvelope"])
            except Exception as exc:
                meta = {"decryptError": str(exc)}
        out.append({
            "convId": cid,
            "lastSeq": int(item.get("lastSeq") or 0),
            "eventCount": int(item.get("eventCount") or 0),
            "createdAtUtc": item.get("createdAtUtc"),
            "updatedAtUtc": item.get("updatedAtUtc"),
            "title": meta.get("title") or cid,
            "urlPath": meta.get("urlPath") or "",
            "meta": meta,
        })
    return {"ok": True, "total": int(resp.get("total") or len(out)), "conversations": out}


def pull_remote_conversation(
    relay_url: str,
    pair_secret_hex: str,
    conv_id: str,
    *,
    after_seq: int = 0,
    limit: int = 200,
    admin_key: str = "",
) -> dict[str, Any]:
    base = proto.validate_https_url(relay_url)
    headers = proto.derive_agent_headers(pair_secret_hex, channel="termux", admin_key=admin_key)
    q = urllib.parse.urlencode({"convId": conv_id, "afterSeq": int(after_seq), "limit": int(limit)})
    st, resp = proto.http_json("GET", f"{base}/v1/transcript/pull?{q}", headers, timeout=25)
    if st >= 400 or not resp.get("ok"):
        return {"ok": False, "status": st, "error": resp.get("error") or f"HTTP {st}"}
    meta: dict[str, Any] = {}
    if isinstance(resp.get("metaEnvelope"), dict):
        try:
            meta = proto.decrypt_envelope(pair_secret_hex, f"tr:{conv_id}:meta", resp["metaEnvelope"])
        except Exception as exc:
            meta = {"decryptError": str(exc)}
    events: list[dict[str, Any]] = []
    for item in resp.get("events") or []:
        ev_id = str(item.get("eventId") or "")
        env = item.get("envelope")
        if not isinstance(env, dict):
            continue
        dec = proto.decrypt_envelope(pair_secret_hex, f"tr:{conv_id}:{ev_id}", env)
        events.append({
            "seq": int(item.get("seq") or 0),
            "eventId": ev_id,
            "kind": str(item.get("kind") or dec.get("kind") or "turn"),
            "tsMs": int(item.get("tsMs") or dec.get("tsMs") or 0),
            "receivedAtUtc": item.get("receivedAtUtc"),
            "role": str(dec.get("role") or "model"),
            "text": str(dec.get("text") or ""),
            "thinking": str(dec.get("thinking") or ""),
            "tools": dec.get("tools") if isinstance(dec.get("tools"), list) else [],
            "index": int(dec.get("index") or 0),
            "source": str(dec.get("source") or "dom"),
        })
    return {
        "ok": True,
        "convId": conv_id,
        "lastSeq": int(resp.get("lastSeq") or 0),
        "eventCount": int(resp.get("eventCount") or len(events)),
        "createdAtUtc": resp.get("createdAtUtc"),
        "updatedAtUtc": resp.get("updatedAtUtc"),
        "title": meta.get("title") or conv_id,
        "meta": meta,
        "events": events,
    }


def delete_remote_conversation(
    relay_url: str,
    pair_secret_hex: str,
    conv_id: str = "",
    *,
    delete_all: bool = False,
    admin_key: str = "",
) -> dict[str, Any]:
    base = proto.validate_https_url(relay_url)
    headers = proto.derive_agent_headers(pair_secret_hex, channel="termux", admin_key=admin_key)
    q = "all=1" if delete_all else urllib.parse.urlencode({"convId": conv_id})
    st, resp = proto.http_json("DELETE", f"{base}/v1/transcript/delete?{q}", headers, timeout=20)
    return {"ok": st < 400 and bool(resp.get("ok")), "status": st, **resp}


def build_resume_chat_tail(
    relay_url: str,
    pair_secret_hex: str,
    *,
    max_bytes: int = 1024,
    admin_key: str = "",
) -> str:
    """Build compact <=1024 B chat tail summary for `flight_recorder.py resume`."""
    listed = list_remote_conversations(relay_url, pair_secret_hex, limit=6, admin_key=admin_key)
    if not listed.get("ok") or not listed.get("conversations"):
        return ""
    valid_convs = [c for c in listed["conversations"] if not is_gallery_stub_conv_id(str(c.get("convId") or ""))]
    if not valid_convs:
        return ""
    latest = valid_convs[0]
    cid = latest["convId"]
    pulled = pull_remote_conversation(relay_url, pair_secret_hex, cid, limit=6, admin_key=admin_key)
    if not pulled.get("ok") or not pulled.get("events"):
        return ""
    tail_events = pulled["events"][-4:]
    parts = [f"CHAT_TAIL|conv={cid}|title={str(pulled.get('title') or cid)[:48]}|n={pulled['eventCount']}"]
    for ev in tail_events:
        role_tag = "U" if ev["role"] == "user" else "A"
        snippet = (ev["text"] or ev["thinking"] or "").replace("\n", " ").strip()[:160]
        if snippet:
            parts.append(f"{role_tag}:{snippet}")
    joined = " || ".join(parts)
    raw = joined.encode("utf-8")
    if len(raw) > max_bytes:
        joined = raw[: max_bytes - 3].decode("utf-8", errors="ignore") + "..."
    return joined


# ==================== MARKDOWN ARCHIVE RENDERER ====================

def render_transcript_markdown(conv: dict[str, Any]) -> str:
    cid = str(conv.get("convId") or "unknown")
    title = format_aistudio_title(str(conv.get("title") or ""), cid)
    updated = str(conv.get("updatedAtUtc") or datetime.now(timezone.utc).isoformat())
    lines = [
        f"# {title}",
        "",
        f"- **Conversation ID:** `{cid}`",
        f"- **Updated (UTC):** `{updated}`",
        f"- **Events:** `{len(conv.get('events') or [])}`",
        "",
        "---",
        "",
    ]
    for i, ev in enumerate(conv.get("events") or []):
        role_label = "User" if ev.get("role") == "user" else "Assistant"
        lines.append(f"## {i + 1}. {role_label} (`{ev.get('eventId')}`)")
        lines.append("")
        if ev.get("thinking"):
            lines.append("<details><summary>Thinking</summary>")
            lines.append("")
            lines.append(str(ev["thinking"]).strip())
            lines.append("")
            lines.append("</details>")
            lines.append("")
        if ev.get("tools"):
            lines.append(f"_Tools:_ `{', '.join(str(t) for t in ev['tools'])}`")
            lines.append("")
        if ev.get("text"):
            lines.append(str(ev["text"]).strip())
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ==================== WAL-SAFE NATIVE ANTIGRAVITY SQLITE SYNC ====================

def _create_empty_conv_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE `trajectory_meta` (
                `trajectory_id` text,
                `cascade_id` text,
                `trajectory_type` integer,
                `source` integer,
                PRIMARY KEY (`trajectory_id`)
            );
            CREATE TABLE `steps` (
                `idx` integer,
                `step_type` integer NOT NULL DEFAULT 0,
                `status` integer NOT NULL DEFAULT 0,
                `has_subtrajectory` numeric NOT NULL DEFAULT false,
                `metadata` blob,
                `error_details` blob,
                `permissions` blob,
                `task_details` blob,
                `render_info` blob,
                `step_payload` blob,
                `step_format` integer NOT NULL DEFAULT 0,
                PRIMARY KEY (`idx`)
            );
            CREATE TABLE `gen_metadata` (`idx` integer,`data` blob,`size` integer NOT NULL DEFAULT 0,PRIMARY KEY (`idx`));
            CREATE TABLE `executor_metadata` (`idx` integer,`data` blob,PRIMARY KEY (`idx`));
            CREATE TABLE `parent_references` (`idx` integer,`data` blob,PRIMARY KEY (`idx`));
            CREATE TABLE `trajectory_metadata_blob` (`id` text DEFAULT "main",`data` blob,PRIMARY KEY (`id`));
            CREATE TABLE `battle_mode_infos` (`idx` integer,`data` blob,PRIMARY KEY (`idx`));
            """
        )
        conn.commit()
    finally:
        conn.close()


def _parse_iso_to_unix(iso_str: str | None) -> int:
    if not iso_str:
        return int(time.time())
    try:
        s = str(iso_str).replace("Z", "+00:00")
        return int(datetime.fromisoformat(s).timestamp())
    except Exception:
        return int(time.time())


def _iso_utc(unix_sec: int) -> str:
    return datetime.fromtimestamp(unix_sec, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S+00:00")


def sync_conversation_to_antigravity(
    conv: dict[str, Any],
    antigravity_dir: Path,
    *,
    workspace_uri: str = DEFAULT_WORKSPACE_URI,
    workspace_name: str = DEFAULT_WORKSPACE_NAME,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Insert/update ONE `[AI Studio]` conversation safely into Antigravity SQLite + Markdown archive.

    Kill K5 guarantees:
      - Only writes deterministic UUIDv5 rows strictly prefixed `[AI Studio] `.
      - Refuses to modify any existing row whose title does NOT start with `[AI Studio] `.
      - Always writes `ai_studio_bridge/chats/<convId>.md` even if SQLite is missing or schema drifted.
    """
    conv_id = str(conv.get("convId") or "").strip()
    if not conv_id:
        raise ValueError("Conversation missing convId.")
    events = list(conv.get("events") or [])
    title = format_aistudio_title(str(conv.get("title") or ""), conv_id)
    assert title.startswith(TITLE_PREFIX), "Kill K5 violation: title must start with [AI Studio] prefix."

    conv_uuid = deterministic_conv_uuid(conv_id)
    traj_uuid = deterministic_traj_uuid(conv_id)

    ag_root = antigravity_dir.expanduser().resolve()
    md_dir = ag_root / "ai_studio_bridge" / "chats"
    md_path = md_dir / f"{conv_id}.md"
    md_content = render_transcript_markdown(conv)

    result: dict[str, Any] = {
        "ok": True,
        "convId": conv_id,
        "conversationUuid": conv_uuid,
        "title": title,
        "stepCount": len(events),
        "markdownPath": str(md_path),
        "sqliteSynced": False,
        "integrityOk": None,
        "dryRun": dry_run,
    }

    if dry_run:
        return result

    # 1. Always write Markdown fallback archive atomically first
    md_dir.mkdir(parents=True, exist_ok=True)
    tmp_md = md_path.with_suffix(".md.tmp")
    tmp_md.write_text(md_content, encoding="utf-8")
    os.replace(tmp_md, md_path)

    # 2. Check for Antigravity native SQLite summary DB
    summary_db_path = ag_root / "conversation_summaries.db"
    if not summary_db_path.is_file():
        result["sqliteNotice"] = "conversation_summaries.db not present; kept Markdown archive."
        return result

    created_sec = _parse_iso_to_unix(conv.get("createdAtUtc"))
    modified_sec = _parse_iso_to_unix(conv.get("updatedAtUtc"))
    last_user_sec = created_sec
    last_user_idx = -1
    user_texts: list[str] = []
    agent_texts: list[str] = []
    preview = ""

    # 3. Build per-conversation SQLite DB atomically in `.tmp` -> `os.replace`
    convs_dir = ag_root / "conversations"
    convs_dir.mkdir(parents=True, exist_ok=True)
    final_conv_db = convs_dir / f"{conv_uuid}.db"
    tmp_conv_db = convs_dir / f".{conv_uuid}.db.tmp"
    if tmp_conv_db.exists():
        tmp_conv_db.unlink()

    _create_empty_conv_db(tmp_conv_db)
    c_conn = sqlite3.connect(str(tmp_conv_db))
    try:
        c_conn.execute(
            "INSERT INTO trajectory_meta (trajectory_id, cascade_id, trajectory_type, source) VALUES (?, ?, ?, ?)",
            (traj_uuid, conv_uuid, 4, 1),
        )
        for idx, ev in enumerate(events):
            ev_sec = int(ev.get("tsMs", 0) // 1000) if ev.get("tsMs") else modified_sec
            text = str(ev.get("text") or "")
            thinking = str(ev.get("thinking") or "")
            if ev.get("role") == "user":
                meta_pb, pay_pb = encode_user_step_protobuf(text, ev_sec, traj_uuid, idx, conv_uuid)
                c_conn.execute(
                    "INSERT INTO steps (idx, step_type, status, has_subtrajectory, metadata, step_payload, step_format) VALUES (?, 14, 3, 0, ?, ?, 0)",
                    (idx, meta_pb, pay_pb),
                )
                last_user_sec = ev_sec
                last_user_idx = idx
                if text:
                    user_texts.append(text)
                    if not preview:
                        preview = text.replace("\n", " ").strip()[:180]
            else:
                meta_pb, pay_pb = encode_planner_step_protobuf(text, thinking, ev_sec, traj_uuid, idx, conv_uuid)
                c_conn.execute(
                    "INSERT INTO steps (idx, step_type, status, has_subtrajectory, metadata, step_payload, step_format) VALUES (?, 15, 3, 0, ?, ?, 0)",
                    (idx, meta_pb, pay_pb),
                )
                combined_agent = "\n".join(p for p in (thinking, text) if p)
                if combined_agent:
                    agent_texts.append(combined_agent)
                    if not preview:
                        preview = (text or thinking).replace("\n", " ").strip()[:180]
        c_conn.execute(
            "INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)",
            (_pb_str(1, workspace_uri),),
        )
        c_conn.commit()
        chk = c_conn.execute("PRAGMA integrity_check").fetchone()
        if not chk or str(chk[0]).lower() != "ok":
            raise RuntimeError(f"Generated conversation DB failed integrity_check: {chk}")
    finally:
        c_conn.close()
    os.replace(tmp_conv_db, final_conv_db)

    # 4. Write annotation `.pbtxt` atomically
    ann_dir = ag_root / "annotations"
    ann_dir.mkdir(parents=True, exist_ok=True)
    ann_path = ann_dir / f"{conv_uuid}.pbtxt"
    tmp_ann = ann_dir / f".{conv_uuid}.pbtxt.tmp"
    safe_pbtxt_title = title.replace("\\", "\\\\").replace('"', '\\"')
    tmp_ann.write_text(
        f'title:"{safe_pbtxt_title}"\nlast_user_view_time:{{seconds:{modified_sec} nanos:0}}\n',
        encoding="utf-8",
    )
    os.replace(tmp_ann, ann_path)

    # 5. Rolling backup of `conversation_summaries.db` (if none or >12h old)
    bak_path = ag_root / "conversation_summaries.db.bak_aistudio"
    try:
        if (not bak_path.exists()) or (time.time() - bak_path.stat().st_mtime > 12 * 3600):
            shutil.copy2(summary_db_path, bak_path)
    except OSError:
        pass

    # 6. WAL-safe `BEGIN IMMEDIATE` upsert into `conversation_summaries` + `conversations_fts`
    raw_summary_pb = encode_raw_summary_protobuf(
        title=title,
        step_count=len(events),
        created_sec=created_sec,
        modified_sec=modified_sec,
        last_user_sec=last_user_sec,
        last_user_idx=last_user_idx,
        traj_id=traj_uuid,
        workspace_uri=workspace_uri,
    )
    ws_uris_json = json.dumps([workspace_uri])
    mod_iso = _iso_utc(modified_sec)
    user_iso = _iso_utc(last_user_sec)

    conn = sqlite3.connect(str(summary_db_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN IMMEDIATE")

        # Verify expected columns exist (schema-drift guard -> fallback to Markdown only)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(conversation_summaries)").fetchall()}
        required_cols = {"conversation_id", "title", "preview", "step_count", "last_modified_time", "workspace_uris", "status", "app_data_dir", "raw_summary"}
        if not required_cols.issubset(cols):
            conn.execute("ROLLBACK")
            result["sqliteNotice"] = f"Schema drift detected (missing {sorted(required_cols - cols)}); kept Markdown archive."
            return result

        # Kill K5 hard guard: NEVER overwrite a native non-[AI Studio] row
        existing = conn.execute(
            "SELECT title FROM conversation_summaries WHERE conversation_id = ?",
            (conv_uuid,),
        ).fetchone()
        if existing is not None and not str(existing[0] or "").startswith(TITLE_PREFIX):
            conn.execute("ROLLBACK")
            raise RuntimeError(f"Kill K5 safety abort: row {conv_uuid} is a native Antigravity chat!")

        # Inherit project_id from existing Cavern row if available
        proj_row = conn.execute(
            "SELECT project_id FROM conversation_summaries WHERE workspace_uris LIKE ? AND project_id != '' LIMIT 1",
            (f"%{workspace_name}%",),
        ).fetchone()
        project_id = str(proj_row[0]) if proj_row and proj_row[0] else ""

        if existing is None:
            conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, status, source, project_id, agent_name,
                    parent_conversation_id, nesting_depth, battle_id, winning_conversation_id,
                    not_fully_idle, killed, last_user_input_time, last_user_input_step_index,
                    app_data_dir, raw_summary, group_id
                ) VALUES (?, ?, ?, ?, ?, ?, 'CASCADE_RUN_STATUS_IDLE', 'aistudio_mirror', ?, '', '', 0, '', '', 0, 0, ?, ?, 'antigravity', ?, '')
                """,
                (
                    conv_uuid,
                    title,
                    preview,
                    len(events),
                    mod_iso,
                    ws_uris_json,
                    project_id,
                    user_iso,
                    last_user_idx,
                    raw_summary_pb,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE conversation_summaries
                SET title = ?, preview = ?, step_count = ?, last_modified_time = ?,
                    workspace_uris = ?, status = 'CASCADE_RUN_STATUS_IDLE',
                    last_user_input_time = ?, last_user_input_step_index = ?,
                    raw_summary = ?
                WHERE conversation_id = ? AND title LIKE '[AI Studio] %'
                """,
                (
                    title,
                    preview,
                    len(events),
                    mod_iso,
                    ws_uris_json,
                    user_iso,
                    last_user_idx,
                    raw_summary_pb,
                    conv_uuid,
                ),
            )

        # Upsert FTS5 index rows if `conversations_fts` exists
        has_fts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversations_fts'"
        ).fetchone()
        if has_fts:
            conn.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (conv_uuid,))
            conn.execute(
                """
                INSERT INTO conversations_fts (
                    conversation_id, chunk_index, chunk_first_step, chunk_last_step,
                    last_modified_time, step_count, last_step_created_at, archived,
                    user_step_byte_offsets, agent_step_byte_offsets,
                    title, workspace, project, user_body, agent_body
                ) VALUES (?, -1, 0, 0, ?, ?, ?, 0, '', '', ?, ?, ?, '', '')
                """,
                (conv_uuid, modified_sec, len(events), modified_sec, title, workspace_name, workspace_name),
            )
            conn.execute(
                """
                INSERT INTO conversations_fts (
                    conversation_id, chunk_index, chunk_first_step, chunk_last_step,
                    last_modified_time, step_count, last_step_created_at, archived,
                    user_step_byte_offsets, agent_step_byte_offsets,
                    title, workspace, project, user_body, agent_body
                ) VALUES (?, 0, 0, ?, ?, ?, ?, 0, '', '', ?, ?, ?, ?, ?)
                """,
                (
                    conv_uuid,
                    max(0, len(events) - 1),
                    modified_sec,
                    len(events),
                    modified_sec,
                    title,
                    workspace_name,
                    workspace_name,
                    "\n\n".join(user_texts)[:120000],
                    "\n\n".join(agent_texts)[:120000],
                ),
            )

        conn.execute("COMMIT")
        chk2 = conn.execute("PRAGMA integrity_check").fetchone()
        integrity_ok = bool(chk2 and str(chk2[0]).lower() == "ok")
        result["sqliteSynced"] = True
        result["integrityOk"] = integrity_ok
        result["convDbPath"] = str(final_conv_db)
        result["annotationPath"] = str(ann_path)
        if not integrity_ok:
            raise RuntimeError(f"conversation_summaries.db failed integrity_check: {chk2}")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()

    return result


def _try_forward_sync_to_termux_proot(
    relay_url: str,
    pair_secret_hex: str,
    *,
    limit: int = 20,
    admin_key: str = "",
) -> dict[str, Any]:
    """Forward `transcript sync --local-only` to S25U Termux Debian PRoot when local SQLite DB is absent."""
    try:
        import omni_agent_client as oac

        cmd = (
            f"python3 -B .agents/agent/antigravity_chat_sync.py sync "
            f"--antigravity-dir /root/.gemini/antigravity --limit {int(limit)}"
        )
        res = oac.send_agent_command(
            relay_url,
            pair_secret_hex,
            "shell_exec",
            {
                "command": cmd,
                "debian": True,
                "cwd": "/root/.gemini/antigravity/scratch/Cavern",
                "timeoutSec": 45,
            },
            channel="termux",
            admin_key=admin_key,
            timeout_sec=55,
        )
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error") or "termux_shell_failed"}
        raw_out = str(res.get("output") or res.get("stdout") or "").strip()
        start = raw_out.find("{")
        end = raw_out.rfind("}")
        if start >= 0 and end > start:
            parsed = json.loads(raw_out[start : end + 1])
            if isinstance(parsed, dict):
                return {"ok": bool(parsed.get("ok")), "termuxResult": parsed}
        return {"ok": False, "error": "unparseable_termux_output", "raw": raw_out[:300]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def sync_all_from_relay(
    relay_url: str,
    pair_secret_hex: str,
    antigravity_dir: Path,
    *,
    limit: int = 20,
    dry_run: bool = False,
    local_only: bool = False,
    prune_stubs: bool = True,
    admin_key: str = "",
) -> dict[str, Any]:
    listed = list_remote_conversations(relay_url, pair_secret_hex, limit=limit, admin_key=admin_key)
    if not listed.get("ok"):
        return {"ok": False, "error": listed.get("error"), "synced": []}
    synced: list[dict[str, Any]] = []
    pruned_stubs: list[str] = []
    for item in listed.get("conversations") or []:
        cid = str(item.get("convId") or "")
        if is_gallery_stub_conv_id(cid):
            if prune_stubs and not dry_run:
                try:
                    delete_remote_conversation(relay_url, pair_secret_hex, cid, admin_key=admin_key)
                    pruned_stubs.append(cid)
                except Exception:
                    pass
            continue
        pulled = pull_remote_conversation(
            relay_url, pair_secret_hex, cid, limit=500, admin_key=admin_key
        )
        if not pulled.get("ok"):
            synced.append({"ok": False, "convId": cid, "error": pulled.get("error")})
            continue
        res = sync_conversation_to_antigravity(pulled, antigravity_dir, dry_run=dry_run)
        synced.append(res)

    out: dict[str, Any] = {"ok": True, "count": len(synced), "synced": synced}
    if pruned_stubs:
        out["prunedGalleryStubs"] = pruned_stubs

    any_local_sqlite = any(bool(s.get("sqliteSynced")) for s in synced)
    if synced and not any_local_sqlite and not dry_run and not local_only:
        remote_res = _try_forward_sync_to_termux_proot(
            relay_url, pair_secret_hex, limit=limit, admin_key=admin_key
        )
        out["remoteTermuxSqlite"] = {
            "attempted": True,
            "ok": bool(remote_res.get("ok")),
            "error": remote_res.get("error"),
        }
        t_res = remote_res.get("termuxResult")
        if isinstance(t_res, dict) and isinstance(t_res.get("synced"), list):
            by_cid = {str(r.get("convId") or ""): r for r in t_res["synced"] if isinstance(r, dict)}
            for local_item in synced:
                r_match = by_cid.get(str(local_item.get("convId") or ""))
                if r_match and r_match.get("sqliteSynced"):
                    local_item["sqliteSynced"] = True
                    local_item["sqliteHost"] = "antigravity-termux"
                    local_item["integrityOk"] = r_match.get("integrityOk")
                    local_item["convDbPath"] = r_match.get("convDbPath")
                    local_item["annotationPath"] = r_match.get("annotationPath")
                    local_item.pop("sqliteNotice", None)
    return out


# ==================== CLI ====================

def _resolve_relay_creds(args: argparse.Namespace) -> tuple[str, str, str]:
    relay = (getattr(args, "url", "") or lcap.get_secret("CAVERN_RELAY_URL") or "").strip()
    if not relay:
        bp = AGENT_DIR.parent / "bridge_profile.json"
        if bp.is_file():
            try:
                relay = str(json.loads(bp.read_text(encoding="utf-8")).get("relayUrl") or "").strip()
            except Exception:
                relay = ""
    secret = (getattr(args, "pair_secret", "") or lcap.get_secret("CAVERN_BRIDGE_PAIR_SECRET") or "").strip()
    admin = (getattr(args, "admin_key", "") or lcap.get_secret("CAVERNIZE_ADMIN_KEY") or "").strip()
    if not relay or not secret:
        raise RuntimeError("Missing CAVERN_RELAY_URL or CAVERN_BRIDGE_PAIR_SECRET.")
    return relay, secret, admin


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Studio E2E Transcript & Native Antigravity Chat Sync (W65)")
    parser.add_argument("--url", default="")
    parser.add_argument("--pair-secret", default="")
    parser.add_argument("--admin-key", default="")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("xray", help="Fetch & decrypt latest Spike S2 Tampermonkey X-Ray report")
    p_ls = sub.add_parser("list", help="List E2E-mirrored AI Studio conversations")
    p_ls.add_argument("--limit", type=int, default=20)
    p_pull = sub.add_parser("pull", help="Pull & decrypt a single conversation")
    p_pull.add_argument("conv_id")
    p_pull.add_argument("--after-seq", type=int, default=0)
    p_pull.add_argument("--out-md", default="")
    p_tail = sub.add_parser("tail", help="Print compact <=1KB chat tail digest")
    p_tail.add_argument("--max-bytes", type=int, default=1024)
    p_sync = sub.add_parser("sync", help="Sync remote AI Studio chats into Antigravity SQLite + Markdown")
    p_sync.add_argument("--antigravity-dir", default="~/.gemini/antigravity")
    p_sync.add_argument("--limit", type=int, default=20)
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--local-only", action="store_true", help="Do not forward SQLite sync to remote Termux PRoot")
    p_del = sub.add_parser("delete", help="Delete a remote conversation (or --all)")
    p_del.add_argument("conv_id", nargs="?", default="")
    p_del.add_argument("--all", action="store_true")
    sub.add_parser("setup", help="Show safe Tampermonkey installation & configuration guide")

    args = parser.parse_args(argv)
    if args.cmd == "setup":
        relay = (args.url or lcap.get_secret("CAVERN_RELAY_URL") or "").strip()
        if not relay:
            bp = AGENT_DIR.parent / "bridge_profile.json"
            if bp.is_file():
                try:
                    relay = str(json.loads(bp.read_text(encoding="utf-8")).get("relayUrl") or "").strip()
                except Exception:
                    relay = ""
        print(json.dumps({
            "ok": True,
            "userscriptPath": ".agents/agent/aistudio_cloud_mirror.user.js",
            "relayUrl": relay,
            "pairSecretSource": "Use your existing CAVERN_BRIDGE_PAIR_SECRET (64-hex, same key used by OmniAgent; never paste CLOUDFLARE_API_TOKEN into Tampermonkey).",
            "steps": [
                "1. Open Tampermonkey Dashboard -> Utilities / Create New Script -> paste .agents/agent/aistudio_cloud_mirror.user.js and Save.",
                "2. Open https://aistudio.google.com and click the small status dot at bottom-right.",
                "3. Paste Relay URL + CAVERN_BRIDGE_PAIR_SECRET and click 'Save & Test X-Ray'.",
                "4. Once the dot turns green, ask AI Studio or run `omni_agent.py transcript xray` to inspect Spike S2 selectors.",
            ],
        }, indent=2, ensure_ascii=False))
        return 0

    relay, secret, admin = _resolve_relay_creds(args)
    if args.cmd == "xray":
        res = fetch_xray_report(relay, secret, admin_key=admin)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "list":
        res = list_remote_conversations(relay, secret, limit=args.limit, admin_key=admin)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "pull":
        res = pull_remote_conversation(relay, secret, args.conv_id, after_seq=args.after_seq, admin_key=admin)
        if res.get("ok") and args.out_md:
            out_p = Path(args.out_md).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(render_transcript_markdown(res), encoding="utf-8")
            res["savedMarkdown"] = str(out_p)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "tail":
        print(build_resume_chat_tail(relay, secret, max_bytes=args.max_bytes, admin_key=admin))
        return 0
    if args.cmd == "sync":
        res = sync_all_from_relay(
            relay,
            secret,
            Path(args.antigravity_dir),
            limit=args.limit,
            dry_run=bool(args.dry_run),
            local_only=bool(args.local_only),
            admin_key=admin,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    if args.cmd == "delete":
        res = delete_remote_conversation(relay, secret, args.conv_id, delete_all=bool(args.all), admin_key=admin)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
