#!/usr/bin/env python3
"""Unit tests for OmniAgent v4 Protocol, Termux/Debian Daemon, Antigravity Bridge & Hot-Probe Compiler."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import bridge_auth as bauth
import deploy_worker
import flight_recorder as fr
import omni_agent_client as oac
import omni_agent_daemon as daemon
import omni_protocol as proto


class OmniAgentProtocolTests(unittest.TestCase):
    KEY = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"

    def test_key_normalization_and_headers(self) -> None:
        self.assertEqual(proto.normalize_pair_secret_hex("CAVPAIR-" + self.KEY.upper()), self.KEY)
        h = proto.derive_agent_headers(self.KEY, channel="termux")
        self.assertEqual(len(h["X-Device-Hash"]), 64)
        self.assertEqual(len(h["X-Agent-Key"]), 64)
        self.assertNotEqual(h["X-Device-Hash"], h["X-Agent-Key"])
        self.assertEqual(h["X-Agent-Channel"], "termux")

    def test_e2e_envelope_roundtrip_and_tamper_reject(self) -> None:
        payload = {"cmd": "git_commit_push", "args": {"message": "feat: test", "big": "x" * 2048}}
        env = proto.encrypt_envelope(self.KEY, "cmd:req123", payload)
        self.assertEqual(env["v"], 4)
        self.assertTrue(env["gz"])
        dec = proto.decrypt_envelope(self.KEY, "cmd:req123", env)
        self.assertEqual(dec, payload)

        with self.assertRaises(ValueError):
            proto.decrypt_envelope(self.KEY, "cmd:wrong_ctx", env)

        tampered = dict(env)
        tampered["ct"] = env["ct"][:-4] + ("AAAA" if not env["ct"].endswith("AAAA") else "BBBB")
        with self.assertRaises(ValueError):
            proto.decrypt_envelope(self.KEY, "cmd:req123", tampered)

    def test_hot_exec_hmac_signature(self) -> None:
        dll = b"MZ" + b"\x00" * 512
        sha1, sig1 = proto.sign_hot_exec(self.KEY, "hot_1", 1700000000, dll)
        sha2, sig2 = proto.sign_hot_exec(self.KEY, "hot_1", 1700000000, dll)
        self.assertEqual((sha1, sig1), (sha2, sig2))
        self.assertEqual(len(sha1), 64)
        self.assertEqual(len(sig1), 64)
        _, sig_other = proto.sign_hot_exec(self.KEY, "hot_2", 1700000000, dll)
        self.assertNotEqual(sig1, sig_other)

    def test_delta_bundle_roundtrip_and_path_traversal_guard(self) -> None:
        with tempfile.TemporaryDirectory() as src_tmp, tempfile.TemporaryDirectory() as dst_tmp:
            src, dst = Path(src_tmp), Path(dst_tmp)
            (src / "dir").mkdir()
            (src / "dir" / "hello.cs").write_text("public class A {}", encoding="utf-8")
            (dst / "old.txt").write_text("remove me", encoding="utf-8")

            bundle = proto.pack_delta_bundle(src, ["dir/hello.cs"], deleted_paths=["old.txt"])
            res = proto.apply_delta_bundle(dst, bundle, allow_delete=True)
            self.assertEqual(res["written"], ["dir/hello.cs"])
            self.assertEqual(res["deleted"], ["old.txt"])
            self.assertEqual((dst / "dir" / "hello.cs").read_text(encoding="utf-8"), "public class A {}")
            self.assertFalse((dst / "old.txt").exists())

            bad_bundle = {
                "format": "omni-delta-v1",
                "files": [{"path": "../escape.txt", "sha256": "", "gz_b64": ""}],
                "deleted": [],
            }
            with self.assertRaises(ValueError):
                proto.apply_delta_bundle(dst, bad_bundle)

    def test_antigravity_discover_and_compact_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ag = root / "antigravity"
            (ag / "brain" / "conv1").mkdir(parents=True)
            (ag / "knowledge").mkdir(parents=True)
            (ag / "conversations").mkdir(parents=True)
            (ag / "conversations" / "test.pb").write_bytes(b"\x08\x01binary")
            repo = root / "Cavern"
            repo.mkdir()

            disc = daemon.discover_antigravity(ag)
            self.assertTrue(disc["found"])
            self.assertIn("brain", disc["entries"])

            sync = daemon.sync_antigravity_session(
                ag,
                repo,
                {
                    "sessionId": "w41_test",
                    "title": "W41 OmniAgent",
                    "summary": "Compact token-diet handoff.",
                    "commit": "abc1234",
                    "files": ["a.cs", "b.py"],
                },
            )
            self.assertTrue(sync["ok"])
            self.assertTrue(Path(sync["sessionFile"]).is_file())
            self.assertTrue(Path(sync["latestFile"]).is_file())
            self.assertTrue(Path(sync["knowledgeMirror"]).is_file())
            # Verify binary .pb file was NEVER modified or touched
            self.assertEqual((ag / "conversations" / "test.pb").read_bytes(), b"\x08\x01binary")

    def test_security_mode_smart_never_nags(self) -> None:
        ok, note = daemon.verify_biometric_if_needed("smart", "git_commit_push")
        self.assertTrue(ok)
        self.assertEqual(note, "smart-hmac")

        ok_t, note_t = daemon.verify_biometric_if_needed("trusted", "shell_exec")
        self.assertTrue(ok_t)
        self.assertEqual(note_t, "trusted")

    def test_daemon_parallel_and_ping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = daemon.OmniAgentDaemon(
                relay_url="https://example.workers.dev",
                pair_secret_hex=self.KEY,
                repo_path=Path(tmp),
                security_mode="smart",
            )
            p = d.handle_command({"cmd": "ping", "args": {}})
            self.assertTrue(p["ok"])
            self.assertEqual(p["agentVersion"], daemon.AGENT_VERSION)

            par = d.handle_command({
                "cmd": "parallel_exec",
                "args": {
                    "tasks": [
                        {"id": "t1", "command": "echo one"},
                        {"id": "t2", "command": "echo two"},
                    ]
                },
            })
            self.assertTrue(par["ok"])
            self.assertEqual(len(par["results"]), 2)

    def test_deploy_worker_multipart_preserves_kv_bindings(self) -> None:
        body, ctype = deploy_worker.build_worker_multipart(
            b"export default { async fetch() { return new Response('ok'); } };",
            main_module="worker.js",
            boundary="TESTBOUNDARY123",
        )
        self.assertEqual(ctype, "multipart/form-data; boundary=TESTBOUNDARY123")
        text = body.decode("utf-8")
        self.assertIn('"main_module":"worker.js"', text)
        self.assertIn('"kv_namespace"', text)
        self.assertIn('"secret_text"', text)
        self.assertIn("Content-Type: application/javascript+module", text)
        self.assertIn("export default", text)

    def test_p256_ecdh_sas_and_knock_grant_roundtrip(self) -> None:
        priv_a, pub_a_bytes = proto.p256_generate_keypair()
        priv_b, pub_b_bytes = proto.p256_generate_keypair()
        pub_a = proto.p256_encode_public_key(pub_a_bytes)
        pub_b = proto.p256_encode_public_key(pub_b_bytes)

        s_ab = proto.p256_ecdh_shared_secret(priv_a, pub_b)
        s_ba = proto.p256_ecdh_shared_secret(priv_b, pub_a)
        self.assertEqual(len(s_ab), 32)
        self.assertEqual(s_ab, s_ba)

        kid = proto.compute_knock_channel_id(self.KEY)
        self.assertEqual(len(kid), 64)
        self.assertNotEqual(kid, proto.compute_device_hash(self.KEY))

        sas1 = proto.compute_knock_sas(kid, "k_test_1", pub_a)
        sas2 = proto.compute_knock_sas(kid, "k_test_1", pub_a)
        sas_diff = proto.compute_knock_sas(kid, "k_test_1", pub_b)
        self.assertEqual(sas1, sas2)
        self.assertRegex(sas1, r"^[A-Z2-9]{3}-[A-Z2-9]{3}$")
        self.assertNotEqual(sas1, sas_diff)

        grant = {"mode": "workspace", "sessionCode": "CAV-TEST-1234", "pairSecret": self.KEY, "tier": 2}
        enc = proto.encrypt_knock_grant(priv_b, pub_a, "k_test_1", grant)
        dec = proto.decrypt_knock_grant(priv_a, pub_b, "k_test_1", enc)
        self.assertEqual(dec, grant)

        with self.assertRaises(ValueError):
            proto.decrypt_knock_grant(priv_a, pub_b, "k_wrong_id", enc)

    def test_bridge_auth_vault_priority_expiry_and_sync_exclusion(self) -> None:
        self.assertFalse(proto.should_include_workspace_path(".agents/.bridge_vault.json"))
        self.assertFalse(proto.should_include_workspace_path(".env.local"))
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            prof_p = t / "bridge_profile.json"
            vault_p = t / ".bridge_vault.json"
            kid = proto.compute_knock_channel_id(self.KEY)
            bauth.save_public_profile(relay_url="https://demo.workers.dev", knock_id=kid, profile_path=prof_p)
            bauth.save_vault(
                relay_url="https://vault.workers.dev",
                session_token="CAV-LIVE-1111-2222-3333",
                session_ttl_seconds=600,
                vault_path=vault_p,
            )
            r = bauth.resolve_connection(profile_path=prof_p, vault_path=vault_p)
            self.assertEqual(r["relayUrl"], "https://vault.workers.dev")
            self.assertEqual(r["relaySource"], "vault")
            self.assertEqual(r["sessionToken"], "CAV-LIVE-1111-2222-3333")
            self.assertEqual(r["knockId"], kid)

            # Force expired session token -> auto-pruned cleanly
            vdata = json.loads(vault_p.read_text(encoding="utf-8"))
            vdata["sessionExpiresUnix"] = 100
            vault_p.write_text(json.dumps(vdata), encoding="utf-8")
            r2 = bauth.resolve_connection(profile_path=prof_p, vault_path=vault_p)
            self.assertEqual(r2["sessionToken"], "")

    def test_deploy_worker_v6_sqlite_do_multipart_and_worker_name_extract(self) -> None:
        body, ctype = deploy_worker.build_worker_multipart(
            b"export class HubCoordinator {} export default { async fetch() { return new Response('ok'); } };",
            main_module="worker.js",
            boundary="TESTV6DO",
            enable_durable_object=True,
            include_sqlite_migration=True,
        )
        self.assertEqual(ctype, "multipart/form-data; boundary=TESTV6DO")
        text = body.decode("utf-8")
        self.assertIn('"durable_object_namespace"', text)
        self.assertIn('"name":"HUB_DO"', text)
        self.assertIn('"class_name":"HubCoordinator"', text)
        self.assertIn('"new_sqlite_classes":["HubCoordinator"]', text)
        self.assertIn('"kv_namespace"', text)
        self.assertIn('"secret_text"', text)
        self.assertEqual(
            deploy_worker.infer_worker_name_from_url("https://cavernize-relay.example.workers.dev"),
            "cavernize-relay",
        )

    def test_live_bridge_session_expired_constant_and_vault_callback(self) -> None:
        import os

        candidates = [
            AGENT_DIR.parent / "plugins" / "dynamic-fractal-planner" / "scripts",
            AGENT_DIR.parent / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts",
            Path(os.environ.get("CAVERN_FEDERATION_ROOT", "/tmp/cavern-federation")) / "fractal" / "scripts",
        ]
        plugin_scripts = next((p for p in candidates if (p / "live_bridge_client.py").is_file()), None)
        if plugin_scripts is None:
            self.skipTest("live_bridge_client.py not mounted locally")
        if str(plugin_scripts) not in sys.path:
            sys.path.insert(0, str(plugin_scripts))
        import live_bridge_client as lbc

        self.assertEqual(lbc.EXIT_SESSION_EXPIRED, 4)
        self.assertTrue(callable(lbc.main))

    def test_aistudio_attachments_excluded_from_workspace_sync(self) -> None:
        self.assertFalse(proto.should_include_workspace_path("public/assets/aistudio/cavern_1_lossless.txt"))
        self.assertFalse(proto.should_include_workspace_path("public/assets/aistudio/sub/img.png"))
        self.assertTrue(proto.should_include_workspace_path("Cavern/Neural/MvsepAntiArtifactPipeline.cs"))

    def test_cavernize_cmd_payload_uses_args_object_and_tier(self) -> None:
        p = oac.build_cavernize_cmd_payload("shell_exec", '{"command":"ls -la"}', tier=2, timeout_sec=90)
        self.assertEqual(p["cmd"], "shell_exec")
        self.assertEqual(p["args"], {"command": "ls -la"})
        self.assertEqual(p["tier"], 2)
        self.assertEqual(p["timeoutSec"], 80)
        self.assertNotIn("argsJson", p)
        self.assertNotIn("maxTier", p)
        with self.assertRaises(ValueError):
            oac.build_cavernize_cmd_payload("ping", '["not-an-object"]', tier=0)

    def test_flight_recorder_auto_diff_rollback_detection_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as ws_tmp, tempfile.TemporaryDirectory() as fr_tmp:
            ws = Path(ws_tmp)
            fr_dir = Path(fr_tmp)
            (ws / "src").mkdir()
            (ws / "src" / "core.cs").write_text("// baseline v1\n", encoding="utf-8")
            (ws / "public" / "assets" / "aistudio").mkdir(parents=True)
            (ws / "public" / "assets" / "aistudio" / "upload.txt").write_text("ignored", encoding="utf-8")

            init_r = fr.init_session(
                workspace=ws,
                local_dir=fr_dir,
                session_id="test_w46",
                wave="W46",
                goal="Test anti-rollback",
                requests=["Keep progress on cancel"],
                use_remote=False,
            )
            self.assertTrue(init_r["ok"])
            self.assertEqual(init_r["checkpoint"]["seq"], 1)

            # Edit existing file + create a new file
            (ws / "src" / "core.cs").write_text("// upgraded v2 FP16 pipeline\n", encoding="utf-8")
            (ws / "src" / "new_stage.cs").write_text("public sealed class NewStage {}\n", encoding="utf-8")

            save_r = fr.save_checkpoint(
                workspace=ws,
                local_dir=fr_dir,
                phase="implementation",
                summary="Implemented 3-stage pipeline",
                findings=["batch=2 rejected 0.466x", "FP16 approved 1.396x"],
                completed=["Baseline captured"],
                pending=["Run CI parity"],
                next_step="Run check_android_cs.py",
                auto_diff=True,
                use_remote=False,
            )
            self.assertTrue(save_r["ok"])
            self.assertEqual(save_r["checkpoint"]["seq"], 2)
            self.assertIn("src/core.cs", save_r["checkpoint"]["fileHashes"])
            self.assertIn("src/new_stage.cs", save_r["checkpoint"]["fileHashes"])
            self.assertNotIn("public/assets/aistudio/upload.txt", save_r["checkpoint"]["fileHashes"])

            # Simulate AI Studio turn cancellation & workspace rollback!
            (ws / "src" / "core.cs").write_text("// baseline v1\n", encoding="utf-8")
            (ws / "src" / "new_stage.cs").unlink()

            rec = fr.recover_session(workspace=ws, local_dir=fr_dir, use_remote=False)
            self.assertTrue(rec["found"])
            self.assertTrue(rec["rollback"]["rollbackDetected"])
            self.assertEqual(len(rec["rollback"]["reverted"]), 1)
            self.assertEqual(rec["rollback"]["reverted"][0]["path"], "src/core.cs")
            self.assertEqual(rec["rollback"]["missing"], ["src/new_stage.cs"])
            self.assertIn("restore", rec["restoreCommand"])

            # Dry-run restore
            dry = fr.restore_session(workspace=ws, local_dir=fr_dir, dry_run=True, use_remote=False)
            self.assertTrue(dry["ok"])
            self.assertEqual(sorted(dry["wouldWrite"]), ["src/core.cs", "src/new_stage.cs"])
            self.assertFalse((ws / "src" / "new_stage.cs").exists())

            # Real restore
            rest = fr.restore_session(workspace=ws, local_dir=fr_dir, use_remote=False)
            self.assertTrue(rest["ok"])
            self.assertEqual((ws / "src" / "core.cs").read_text(encoding="utf-8"), "// upgraded v2 FP16 pipeline\n")
            self.assertEqual((ws / "src" / "new_stage.cs").read_text(encoding="utf-8"), "public sealed class NewStage {}\n")

            # After restore, rollbackDetected must be False
            rec2 = fr.recover_session(workspace=ws, local_dir=fr_dir, use_remote=False)
            self.assertFalse(rec2["rollback"]["rollbackDetected"])

            # Close session after commit/push
            cls = fr.close_session(local_dir=fr_dir, commit="deadbeef", note="Committed", use_remote=False)
            self.assertEqual(cls["checkpoint"]["status"], "closed")
            rec3 = fr.recover_session(workspace=ws, local_dir=fr_dir, use_remote=False)
            self.assertFalse(rec3["rollback"]["rollbackDetected"])

    def test_flight_recorder_multitier_recency_and_bundle_codec(self) -> None:
        cands = {
            "local": {"sessionId": "s1", "seq": 2, "timestampUnix": 1000.0},
            "cloud": {"sessionId": "s1", "seq": 4, "timestampUnix": 1020.0},
            "termux": {"sessionId": "s1", "seq": 3, "timestampUnix": 1010.0},
        }
        tier, cp = fr.pick_freshest_checkpoint(cands)
        self.assertEqual(tier, "cloud")
        self.assertEqual(cp["seq"], 4)

        bundle = {"format": "omni-delta-v1", "files": [], "deleted": []}
        _, b64, sha = fr.encode_bundle_gz_b64(bundle)
        decoded = fr.decode_bundle_gz_b64(b64, expected_sha256=sha)
        self.assertEqual(decoded, bundle)
        with self.assertRaises(ValueError):
            fr.decode_bundle_gz_b64(b64, expected_sha256="0" * 64)

    def test_local_capabilities_priority_and_missing_alert(self) -> None:
        import local_capabilities as lcap
        import github_direct as ghdirect

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = root / "env_manifest.json"
            rt_file = root / "runtime_env.json"
            vault = root / "vault.json"

            manifest.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "ownerRepo": "guumachadooo/Cavern",
                        "defaultBranch": "master",
                        "variables": [
                            {"name": "GITHUB_TOKEN", "aliases": ["GH_TOKEN"], "expectedInAiStudio": True, "capability": "githubDirectPushAndCi"},
                            {"name": "CLOUDFLARE_API_TOKEN", "aliases": [], "expectedInAiStudio": True, "capability": "cloudflareDirectDeploy"},
                            {"name": "CAVERN_BRIDGE_PAIR_SECRET", "aliases": [], "expectedInAiStudio": True, "capability": "omniAgentZeroKnockAuth"},
                            {"name": "CAVERN_RELAY_URL", "aliases": [], "expectedInAiStudio": True, "capability": "omniAgentZeroKnockAuth"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            rt_file.write_text(json.dumps({"GITHUB_TOKEN": "ghp_dummy_test", "CAVERN_RELAY_URL": "https://example.workers.dev"}), encoding="utf-8")
            vault.write_text(json.dumps({"pairSecret": "ab" * 32}), encoding="utf-8")

            report = lcap.inspect_capabilities(
                manifest_path=manifest,
                runtime_file=rt_file,
                vault_path=vault,
                allow_proc_scan=False,
            )
            self.assertEqual(report["presentCount"], 3)
            self.assertEqual(report["missingExpectedCount"], 1)
            self.assertEqual(report["missingExpectedVars"][0]["name"], "CLOUDFLARE_API_TOKEN")
            self.assertIn("CLOUDFLARE_API_TOKEN", report["alert"])
            self.assertEqual(report["routing"]["githubPush"], "local_github_api")
            self.assertEqual(report["routing"]["cloudflareWorkerDeploy"], "phone_omniagent")
            self.assertEqual(report["routing"]["omniAgentAuth"], "local_zero_knock")

            # Ensure ZERO secret values appear anywhere in the serialized report!
            dumped = json.dumps(report)
            self.assertNotIn("ghp_dummy_test", dumped)
            self.assertNotIn("ab" * 32, dumped)

            # Verify standard git blob sha1 for "hello\n" == ce013625030ba8dba906f756967f9e9ca394464a
            self.assertEqual(ghdirect.git_blob_sha1(b"hello\n"), "ce013625030ba8dba906f756967f9e9ca394464a")

    def test_termux_atomic_sync_runner_live_mirror_and_manual_edit_protection(self) -> None:
        import base64
        import gzip
        import os
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src_aistudio"
            repo = root / "phone_repo"
            ag = root / "antigravity"
            fr_dir = ag / "ai_studio_bridge" / "flight_recorder"
            (ag / "knowledge").mkdir(parents=True)
            src.mkdir()
            repo.mkdir()

            # Initialize a real git repo on the "phone" side
            for fname, txt in (("a.cs", "// a v1\n"), ("b.cs", "// b v1\n")):
                (src / fname).write_text(txt, encoding="utf-8")
                (repo / fname).write_text(txt, encoding="utf-8")
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

            # Simulate AI Studio editing a.cs + creating c.cs
            (src / "a.cs").write_text("// a v2 from AI Studio\n", encoding="utf-8")
            (src / "c.cs").write_text("// c new from AI Studio\n", encoding="utf-8")
            bundle1 = proto.pack_delta_bundle(src, ["a.cs", "c.cs"])
            _, b64_1, sha_1 = fr.encode_bundle_gz_b64(bundle1)
            cp1 = {
                "schema": 1,
                "sessionId": "w48_live",
                "seq": 2,
                "status": "active",
                "timestampUnix": 1795450000.0,
                "updatedUtc": "2026-11-23T16:20:00Z",
                "wave": "W48",
                "phase": "live-mirror",
                "summary": "Edited a.cs and c.cs",
                "nextStep": "Continue W48",
                "fileHashes": {e["path"]: e["sha256"] for e in bundle1["files"]},
                "deletedFiles": [],
                "bundleSha256": sha_1,
                "hasBundle": True,
            }
            payload1 = {
                "frDir": str(fr_dir),
                "agDir": str(ag),
                "repoDir": str(repo),
                "checkpoint": cp1,
                "diaryMd": fr.render_diary_markdown(cp1),
                "bundle": bundle1,
                "bundleGzB64": b64_1,
                "applyLiveMirror": True,
                "syncAntigravityHandoff": True,
            }
            env = dict(os.environ)
            env["FR_PAYLOAD_B64"] = base64.b64encode(
                gzip.compress(json.dumps(payload1, separators=(",", ":")).encode("utf-8"))
            ).decode("ascii")
            r1 = subprocess.run(
                [sys.executable, "-B", "-c", fr.build_termux_atomic_sync_script()],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            out1 = json.loads(r1.stdout.strip().splitlines()[-1])
            self.assertTrue(out1["ok"])
            self.assertTrue(out1["agHandoff"])
            self.assertEqual(sorted(out1["liveMirror"]["written"]), ["a.cs", "c.cs"])
            self.assertEqual((repo / "a.cs").read_text(encoding="utf-8"), "// a v2 from AI Studio\n")
            self.assertEqual((repo / "c.cs").read_text(encoding="utf-8"), "// c new from AI Studio\n")
            self.assertTrue((fr_dir / "latest.json").is_file())
            self.assertTrue((fr_dir / "LATEST_DIARY.md").is_file())
            self.assertTrue((fr_dir / "latest_bundle.json.gz.b64").is_file())
            self.assertTrue((ag / "ai_studio_bridge" / "LATEST_HANDOFF.md").is_file())
            self.assertTrue((ag / "knowledge" / "ai_studio_latest_sync.md").is_file())

            # Now user manually edits b.cs on phone in Antigravity!
            (repo / "b.cs").write_text("// USER MANUAL PHONE EDIT\n", encoding="utf-8")
            # AI Studio edits both a.cs (v3) and b.cs (AI v2)
            (src / "a.cs").write_text("// a v3 from AI Studio\n", encoding="utf-8")
            (src / "b.cs").write_text("// b AI version\n", encoding="utf-8")
            bundle2 = proto.pack_delta_bundle(src, ["a.cs", "b.cs"])
            _, b64_2, sha_2 = fr.encode_bundle_gz_b64(bundle2)
            cp2 = dict(cp1, seq=3, bundleSha256=sha_2, fileHashes={e["path"]: e["sha256"] for e in bundle2["files"]})
            payload2 = dict(payload1, checkpoint=cp2, diaryMd=fr.render_diary_markdown(cp2), bundle=bundle2, bundleGzB64=b64_2)
            env["FR_PAYLOAD_B64"] = base64.b64encode(
                gzip.compress(json.dumps(payload2, separators=(",", ":")).encode("utf-8"))
            ).decode("ascii")
            r2 = subprocess.run(
                [sys.executable, "-B", "-c", fr.build_termux_atomic_sync_script()],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            out2 = json.loads(r2.stdout.strip().splitlines()[-1])
            self.assertTrue(out2["ok"])
            self.assertEqual(out2["liveMirror"]["written"], ["a.cs"])
            self.assertEqual(out2["liveMirror"]["skippedConflicts"], ["b.cs"])
            # a.cs updated to v3, while user's manual edit to b.cs stayed 100% untouched!
            self.assertEqual((repo / "a.cs").read_text(encoding="utf-8"), "// a v3 from AI Studio\n")
            self.assertEqual((repo / "b.cs").read_text(encoding="utf-8"), "// USER MANUAL PHONE EDIT\n")

    def test_live_sync_watcher_zero_empty_push_and_close_baseline_refresh(self) -> None:
        import live_sync_watcher as lsw

        with tempfile.TemporaryDirectory() as ws_tmp, tempfile.TemporaryDirectory() as fr_tmp:
            ws = Path(ws_tmp)
            fr_dir = Path(fr_tmp)
            (ws / "Core.cs").write_text("// v1\n", encoding="utf-8")

            watcher = lsw.LiveSyncWatcher(
                workspace=ws,
                local_dir=fr_dir,
                poll_sec=0.5,
                debounce_sec=0.0,
                use_remote=False,
                apply_live_mirror=False,
            )
            # Clean startup must NEVER push (protects prior account's remote checkpoint)
            r0 = watcher.sync_once(force_immediate=True)
            self.assertTrue(r0["ok"])
            self.assertFalse(r0["synced"])
            self.assertEqual(r0["reason"], "clean")

            # Edit file -> watcher syncs immediately
            (ws / "Core.cs").write_text("// v2 live\n", encoding="utf-8")
            r1 = watcher.sync_once(force_immediate=True)
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["synced"])
            self.assertEqual(r1["changed"], ["Core.cs"])
            self.assertTrue((fr_dir / "watcher_status.json").is_file())

            # No new edits -> deduplicated (zero redundant syncs)
            r2 = watcher.sync_once(force_immediate=True)
            self.assertFalse(r2["synced"])
            self.assertEqual(r2["reason"], "already_synced")

            # Close session with workspace -> refreshes baseline & clears pending
            cls = fr.close_session(
                workspace=ws,
                local_dir=fr_dir,
                commit="cafebabe",
                note="Shipped",
                next_step="Start W48",
                use_remote=False,
            )
            self.assertEqual(cls["checkpoint"]["nextStep"], "Start W48")
            self.assertEqual(cls["checkpoint"]["pending"], [])

            # Watcher detects refreshed baseline -> returns clean
            r3 = watcher.sync_once(force_immediate=True)
            self.assertFalse(r3["synced"])
            self.assertEqual(r3["reason"], "clean")

    def test_file_budget_guard_roundtrip_and_ship_skip_ci_detector(self) -> None:
        scripts_dir = Path(__file__).resolve().parents[1] / "scripts"
        if (scripts_dir / "file_budget_guard.py").is_file():
            if str(scripts_dir) not in sys.path:
                sys.path.insert(0, str(scripts_dir))
            import file_budget_guard as fbg

            with tempfile.TemporaryDirectory() as td:
                repo = Path(td)
                (repo / "Legacy" / "Sub").mkdir(parents=True)
                (repo / "Legacy" / "a.txt").write_text("alpha\n", encoding="utf-8")
                (repo / "Legacy" / "Sub" / "b.bin").write_bytes(b"\x00\x01\x02\xff")
                (repo / "Keep.cs").write_text("// keep\n", encoding="utf-8")

                out_arch = repo / "archive" / "legacy.tar.gz"
                packed = fbg.pack_paths(repo, ["Legacy"], out_arch, remove_sources=True)
                self.assertTrue(packed["ok"])
                self.assertEqual(packed["packedFiles"], 2)
                self.assertEqual(packed["removedSources"], 2)
                self.assertFalse((repo / "Legacy" / "a.txt").exists())

                verified = fbg.verify_archive(out_arch)
                self.assertTrue(verified["ok"])
                self.assertEqual(verified["fileCount"], 2)

                restored = fbg.unpack_archive(out_arch, repo)
                self.assertTrue(restored["ok"])
                self.assertEqual((repo / "Legacy" / "a.txt").read_text(encoding="utf-8"), "alpha\n")
                self.assertEqual((repo / "Legacy" / "Sub" / "b.bin").read_bytes(), b"\x00\x01\x02\xff")

        # Smart [skip ci] detector
        self.assertFalse(oac._needs_apk_ci(["README.md", ".agents/docs/HANDOFF.md", ".github/workflows/FastQualityGuard.yml"]))
        self.assertTrue(oac._needs_apk_ci(["Cavern/Spatial/Foo.cs"]))
        self.assertTrue(oac._needs_apk_ci([".github/workflows/BuildAndroid.yml"]))

    def test_repo_federation_detection_extract_and_mirrors(self) -> None:
        import io
        import tarfile
        import repo_federation as rfed

        manifest = rfed.load_manifest()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_cav = root / "ws_cavern"
            (ws_cav / "Cavern").mkdir(parents=True)
            (ws_cav / "Cavern" / "Cavern.csproj").write_text("<Project/>", encoding="utf-8")
            (ws_cav / "CavernSamples" / "CavernizeAndroid").mkdir(parents=True)
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "CavernizeAndroid.csproj").write_text("<Project/>", encoding="utf-8")
            self.assertEqual(rfed.detect_current_repo(ws_cav, manifest), "cavern")

            ws_omni = root / "ws_omni"
            (ws_omni / "OmniAgentAndroid").mkdir(parents=True)
            (ws_omni / "OmniAgentAndroid" / "OmniAgentAndroid.csproj").write_text("<Project/>", encoding="utf-8")
            (ws_omni / "worker").mkdir(parents=True)
            (ws_omni / "worker" / "cloudflare_live_relay_worker.js").write_text("// worker", encoding="utf-8")
            self.assertEqual(rfed.detect_current_repo(ws_omni, manifest), "omniagent")

            ws_frac = root / "ws_fractal"
            (ws_frac / "scripts").mkdir(parents=True)
            (ws_frac / "plugin.json").write_text("{}", encoding="utf-8")
            (ws_frac / "scripts" / "verify_universal.py").write_text("# ok", encoding="utf-8")
            self.assertEqual(rfed.detect_current_repo(ws_frac, manifest), "fractal")

            # Safe tarball extraction (strips GitHub root folder & blocks path traversal)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                info = tarfile.TarInfo("repo-main/agent/hello.py")
                payload = b"print('ok')\n"
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))
            ext_dir = root / "extracted"
            cnt = rfed._safe_extract_github_tarball(buf.getvalue(), ext_dir)
            self.assertEqual(cnt, 1)
            self.assertEqual((ext_dir / "agent" / "hello.py").read_text(encoding="utf-8"), "print('ok')\n")

            bad_buf = io.BytesIO()
            with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
                info = tarfile.TarInfo("repo-main/../../escape.txt")
                info.size = 3
                tf.addfile(info, io.BytesIO(b"bad"))
            with self.assertRaises(ValueError):
                rfed._safe_extract_github_tarball(bad_buf.getvalue(), root / "bad_out")

            # Mirror sync with exclusions (fractal -> cavern)
            mount = root / "mount"
            (mount / "fractal" / "scripts").mkdir(parents=True)
            (mount / "fractal" / "plugin.json").write_text('{"version":"2.10.0"}', encoding="utf-8")
            (mount / "fractal" / "scripts" / "verify_universal.py").write_text("# v2", encoding="utf-8")
            (mount / "fractal" / "package.json").write_text('{"name":"shim"}', encoding="utf-8")
            (mount / "fractal" / "AGENTS.md").write_text("# root only", encoding="utf-8")
            (mount / "omniagent" / "agent").mkdir(parents=True)
            (mount / "omniagent" / "agent" / "x.py").write_text("# x", encoding="utf-8")
            (mount / "omniagent" / "worker").mkdir(parents=True)
            (mount / "omniagent" / "worker" / "cloudflare_live_relay_worker.js").write_text("// w6", encoding="utf-8")

            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "Theme").mkdir(parents=True)
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "Views").mkdir(parents=True)
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "Assets" / "fonts").mkdir(parents=True)
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "Theme" / "OneUiTheme.cs").write_text("// theme", encoding="utf-8")
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "Views" / "OneUiIconView.cs").write_text("// icons", encoding="utf-8")
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "Views" / "OneUiComponents.cs").write_text("// comps", encoding="utf-8")
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "Assets" / "fonts" / "sf_pro_android_ui.ttf").write_bytes(b"FONT")

            res = rfed.sync_mirrors(ws_cav, mirror_name="all", apply=True, mount_root=mount)
            self.assertTrue(res["ok"])
            self.assertTrue((ws_cav / ".agents" / "plugins" / "dynamic-fractal-planner" / "plugin.json").is_file())
            self.assertFalse((ws_cav / ".agents" / "plugins" / "dynamic-fractal-planner" / "package.json").exists())
            self.assertFalse((ws_cav / ".agents" / "plugins" / "dynamic-fractal-planner" / "AGENTS.md").exists())
            self.assertEqual((ws_cav / ".agents" / "agent" / "x.py").read_text(encoding="utf-8"), "# x")
            self.assertEqual((ws_cav / ".agents" / "docs" / "cloudflare_live_relay_worker.js").read_text(encoding="utf-8"), "// w6")
            self.assertEqual((mount / "omniagent" / "OmniAgentAndroid" / "SharedOneUi" / "OneUiTheme.cs").read_text(encoding="utf-8"), "// theme")
            self.assertEqual((mount / "omniagent" / "OmniAgentAndroid" / "Assets" / "fonts" / "sf_pro_android_ui.ttf").read_bytes(), b"FONT")

    def test_local_fs_loopback_server_security_and_browse(self) -> None:
        import urllib.error
        import urllib.parse
        import urllib.request
        import omni_agent_daemon as daemon

        pair_hex = "a1" * 32
        key = daemon.derive_local_fs_key(pair_hex)
        self.assertEqual(len(key), 64)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "sub").mkdir()
            (repo / "hello.txt").write_text("line1\nline2\n", encoding="utf-8")

            srv = daemon.start_local_fs_server(pair_hex, repo, host="127.0.0.1", port=0)
            self.assertIsNotNone(srv)
            assert srv is not None
            port = srv.server_address[1]
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Missing/invalid HMAC key must be rejected with 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/local/health", timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                # 2. Valid key lists allowed repo directory
                q = urllib.parse.urlencode({"path": str(repo)})
                req = urllib.request.Request(f"{base}/local/fs/list?{q}", headers={"X-Omni-Local-Key": key})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                names = [e["name"] for e in data["entries"]]
                self.assertEqual(names[0], "sub")  # folders sorted first
                self.assertIn("hello.txt", names)

                # 3. Valid key reads file preview
                q2 = urllib.parse.urlencode({"path": str(repo / "hello.txt")})
                req2 = urllib.request.Request(f"{base}/local/fs/read?{q2}", headers={"X-Omni-Local-Key": key})
                with urllib.request.urlopen(req2, timeout=5) as resp2:
                    rd = json.loads(resp2.read().decode("utf-8"))
                self.assertTrue(rd["ok"])
                self.assertEqual(rd["lineCount"], 2)
                self.assertIn("line2", rd["content"])

                # 4. Path traversal outside allowed roots must be blocked with 403
                q3 = urllib.parse.urlencode({"path": "/etc/passwd"})
                req3 = urllib.request.Request(f"{base}/local/fs/read?{q3}", headers={"X-Omni-Local-Key": key})
                with self.assertRaises(urllib.error.HTTPError) as ctx3:
                    urllib.request.urlopen(req3, timeout=5)
                self.assertEqual(ctx3.exception.code, 403)

                # 5. /local/triad must return 200 JSON without timeout_sec TypeError even on real git repo
                import subprocess

                cav_repo = repo / "Cavern"
                cav_repo.mkdir()
                (cav_repo / "README.md").write_text("# test\n", encoding="utf-8")
                subprocess.run(["git", "init"], cwd=str(cav_repo), check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "t@local"], cwd=str(cav_repo), check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=str(cav_repo), check=True, capture_output=True)
                subprocess.run(["git", "add", "."], cwd=str(cav_repo), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=str(cav_repo), check=True, capture_output=True)

                triad_res = daemon._inspect_local_triad(cav_repo)
                self.assertTrue(triad_res["ok"])
                cav_entry = next(r for r in triad_res["repos"] if r["alias"] == "cavern")
                self.assertTrue(cav_entry["exists"])
                self.assertTrue(len(cav_entry["head"]) >= 7)

                req_triad = urllib.request.Request(f"{base}/local/triad", headers={"X-Omni-Local-Key": key})
                with urllib.request.urlopen(req_triad, timeout=5) as resp_t:
                    td_json = json.loads(resp_t.read().decode("utf-8"))
                self.assertTrue(td_json["ok"])

                # 6. /local/logs/save must accept authenticated log mirror
                log_body = json.dumps({"fileName": "omniagent_test.log", "content": "[INFO] test log line\n"}).encode("utf-8")
                req_log = urllib.request.Request(
                    f"{base}/local/logs/save",
                    data=log_body,
                    headers={"X-Omni-Local-Key": key, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_log, timeout=5) as resp_l:
                    ld_json = json.loads(resp_l.read().decode("utf-8"))
                self.assertTrue(ld_json["ok"])
                self.assertTrue(Path(ld_json["savedPath"]).is_file())

                # 7. OmniAgentDaemon must expose self.device_hash matching X-Device-Hash
                inst = daemon.OmniAgentDaemon("https://example.workers.dev", pair_hex, repo)
                self.assertEqual(inst.device_hash, inst.headers["X-Device-Hash"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_host_aware_capabilities_antigravity_vs_aistudio_and_local_omni_config(self) -> None:
        import os
        import local_capabilities as lcap
        import repo_federation as rfed

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest = root / "env_manifest.json"
            rt_missing = root / "nonexistent_rt_env.json"
            vault = root / "vault.json"
            omni_cfg = root / "omni_config.json"

            manifest.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "ownerRepo": "guumachadooo/Cavern",
                        "defaultBranch": "master",
                        "variables": [
                            {"name": "GITHUB_TOKEN", "aliases": ["GH_TOKEN"], "expectedInAiStudio": True, "capability": "githubDirectPushAndCi"},
                            {"name": "CLOUDFLARE_API_TOKEN", "aliases": [], "expectedInAiStudio": True, "capability": "cloudflareDirectDeploy"},
                            {"name": "CAVERN_BRIDGE_PAIR_SECRET", "aliases": [], "expectedInAiStudio": True, "capability": "omniAgentZeroKnockAuth"},
                            {"name": "CAVERN_RELAY_URL", "aliases": [], "expectedInAiStudio": True, "capability": "omniAgentZeroKnockAuth"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            omni_cfg.write_text(
                json.dumps({"pair_secret": "cd" * 32, "relay_url": "https://omni-test.workers.dev"}),
                encoding="utf-8",
            )

            ag_rep = lcap.inspect_capabilities(
                manifest_path=manifest,
                runtime_file=rt_missing,
                vault_path=vault,
                allow_proc_scan=False,
                omni_config_path=omni_cfg,
                host_override="antigravity-termux",
            )
            self.assertEqual(ag_rep["hostProfile"]["hostId"], "antigravity-termux")
            self.assertEqual(ag_rep["missingExpectedCount"], 0)
            self.assertEqual(ag_rep["missingExpectedVars"], [])
            self.assertEqual(ag_rep["alert"], "")
            self.assertEqual(ag_rep["routing"]["githubPush"], "native_git")
            self.assertEqual(ag_rep["routing"]["omniAgentAuth"], "local_omni_config")
            self.assertEqual(ag_rep["routing"]["omniAgentScope"], "android_ipc_and_hot_exec_only")
            self.assertIn("GITHUB_TOKEN", ag_rep["aiStudioExpectedVarsMissing"])
            self.assertNotIn("cd" * 32, json.dumps(ag_rep))

            empty_cfg = root / "empty_omni_config.json"
            cloud_rep = lcap.inspect_capabilities(
                manifest_path=manifest,
                runtime_file=rt_missing,
                vault_path=vault,
                allow_proc_scan=False,
                omni_config_path=empty_cfg,
                host_override="ai-studio-cloud",
            )
            self.assertEqual(cloud_rep["hostProfile"]["hostId"], "ai-studio-cloud")
            self.assertEqual(cloud_rep["missingExpectedCount"], 4)
            self.assertIn("GITHUB_TOKEN", cloud_rep["alert"])

            # repo_federation.get_repo_path prefers existing local git termuxPath when mount_root=None
            ws_cav = root / "ws_cavern"
            (ws_cav / "Cavern").mkdir(parents=True)
            (ws_cav / "Cavern" / "Cavern.csproj").write_text("<Project/>", encoding="utf-8")
            (ws_cav / "CavernSamples" / "CavernizeAndroid").mkdir(parents=True)
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "CavernizeAndroid.csproj").write_text("<Project/>", encoding="utf-8")
            local_omni = root / "local_omni_git"
            (local_omni / ".git").mkdir(parents=True)
            fake_manifest = {
                "mountRoot": str(root / "fed_mount"),
                "repos": {
                    "cavern": {"detectFiles": ["Cavern/Cavern.csproj", "CavernSamples/CavernizeAndroid/CavernizeAndroid.csproj"]},
                    "omniagent": {"detectFiles": ["OmniAgentAndroid/OmniAgentAndroid.csproj"], "termuxPath": str(local_omni)},
                },
            }
            prev_fed = os.environ.pop("CAVERN_FEDERATION_ROOT", None)
            try:
                self.assertEqual(rfed.get_repo_path("omniagent", ws_cav, fake_manifest, mount_root=None), local_omni.resolve())
                explicit_mount = root / "explicit_mount"
                self.assertEqual(rfed.get_repo_path("omniagent", ws_cav, fake_manifest, mount_root=explicit_mount), explicit_mount / "omniagent")
            finally:
                if prev_fed is not None:
                    os.environ["CAVERN_FEDERATION_ROOT"] = prev_fed

    def test_daemon_safe_ff_only_pull_quarantine_and_never_rebase(self) -> None:
        import socket
        import subprocess
        import urllib.request
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            remote_cav = root / "remote_cavern.git"
            remote_omni = root / "remote_omni.git"
            subprocess.run(["git", "init", "--bare", str(remote_cav)], check=True, capture_output=True)
            subprocess.run(["git", "init", "--bare", str(remote_omni)], check=True, capture_output=True)

            def _seed_and_clone(remote: Path, local: Path) -> Path:
                seed = root / f"seed_{local.name}"
                subprocess.run(["git", "clone", str(remote), str(seed)], check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "t@local"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=str(seed), check=True, capture_output=True)
                (seed / "README.md").write_text("v1\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "c1"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "push", "origin", "HEAD:master"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "clone", "-b", "master", str(remote), str(local)], check=True, capture_output=True)
                (seed / "README.md").write_text("v2\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "c2"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "push", "origin", "HEAD:master"], cwd=str(seed), check=True, capture_output=True)
                return seed

            cav_local = root / "Cavern"
            omni_local = root / "OmniAgent"
            _seed_and_clone(remote_cav, cav_local)
            _seed_and_clone(remote_omni, omni_local)

            # Dirty Cavern repo must be quarantined and NEVER call `git pull --rebase`
            (cav_local / "dirty.tmp").write_text("unsaved", encoding="utf-8")
            head_before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(cav_local), text=True).strip()
            recorded_cmds: list[list[str]] = []
            orig_run = daemon.run_subprocess

            def _spy_run(cmd, cwd=None, timeout=30):
                recorded_cmds.append(list(cmd))
                return orig_run(cmd, cwd=cwd, timeout=timeout)

            with mock.patch.object(daemon, "run_subprocess", side_effect=_spy_run):
                q_res = daemon._safe_ff_only_pull(cav_local)
            self.assertFalse(q_res["ok"])
            self.assertEqual(q_res["status"], "quarantined_dirty")
            self.assertGreaterEqual(q_res["dirtyCount"], 1)
            head_after = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(cav_local), text=True).strip()
            self.assertEqual(head_before, head_after)
            self.assertFalse(any("--rebase" in c for c in recorded_cmds), f"Unexpected rebase call: {recorded_cmds}")

            # Clean OmniAgent repo must fast-forward via `--ff-only`
            recorded_cmds.clear()
            with mock.patch.object(daemon, "run_subprocess", side_effect=_spy_run):
                p_res = daemon._safe_ff_only_pull(omni_local, remote="origin", branch="master")
            self.assertTrue(p_res["ok"])
            self.assertEqual(p_res["status"], "pulled")
            self.assertEqual(p_res["dirtyCount"], 0)
            self.assertTrue(any(c[:3] == ["git", "pull", "--ff-only"] for c in recorded_cmds))
            self.assertFalse(any("--rebase" in c for c in recorded_cmds))
            self.assertEqual((omni_local / "README.md").read_text(encoding="utf-8"), "v2\n")

            # /local/git/pull_all HTTP endpoint reports mixed triad quarantine + SO_KEEPALIVE enabled
            srv = daemon.start_local_fs_server(self.KEY, cav_local, host="127.0.0.1", port=0)
            self.assertIsNotNone(srv)
            assert srv is not None
            try:
                keepalive = srv.socket.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
                self.assertNotEqual(keepalive, 0)
                key = daemon.derive_local_fs_key(self.KEY)
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                req = urllib.request.Request(
                    f"{base}/local/git/pull_all",
                    data=b"{}",
                    headers={"X-Omni-Local-Key": key, "Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                by_alias = {r["alias"]: r for r in body["results"]}
                self.assertEqual(by_alias["cavern"]["status"], "quarantined_dirty")
                self.assertFalse(by_alias["cavern"]["ok"])
                self.assertEqual(by_alias["omniagent"]["status"], "pulled")
                self.assertTrue(by_alias["omniagent"]["ok"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_daemon_errno_104_connection_reset_detection_and_exponential_backoff(self) -> None:
        import errno
        import urllib.error
        from unittest import mock

        self.assertTrue(daemon._is_connection_reset_error(ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")))
        self.assertTrue(daemon._is_connection_reset_error(OSError(errno.ECONNRESET, "reset")))
        self.assertTrue(daemon._is_connection_reset_error(urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))))
        self.assertTrue(daemon._is_connection_reset_error(RuntimeError("Errno 104 connection reset")))
        self.assertFalse(daemon._is_connection_reset_error(ValueError("unrelated error")))

        with tempfile.TemporaryDirectory() as td:
            d = daemon.OmniAgentDaemon("https://example.workers.dev", self.KEY, Path(td))
            sleeps: list[float] = []
            call_count = 0

            def _fake_http_json(method, url, headers=None, payload=None, timeout=20):
                nonlocal call_count
                call_count += 1
                raise ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")

            def _fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                if len(sleeps) >= 3:
                    d.running = False

            with mock.patch.object(daemon.proto, "http_json", side_effect=_fake_http_json), \
                 mock.patch.object(d, "probe_heartbeat_interval", return_value=9999.0), \
                 mock.patch.object(d, "send_heartbeat", return_value=None), \
                 mock.patch.object(daemon, "start_local_fs_server", return_value=None), \
                 mock.patch.object(daemon.time, "sleep", side_effect=_fake_sleep):
                d.run_forever()

            self.assertEqual(sleeps, [2.0, 4.0, 8.0])
            self.assertGreaterEqual(call_count, 3)

    def test_android_etag_and_user_initiated_job_invariants(self) -> None:
        root_hint = AGENT_DIR.parent.parent if AGENT_DIR.parent.name == ".agents" else AGENT_DIR.parent.parent / "Cavern"
        omni_hint = (AGENT_DIR.parent if AGENT_DIR.parent.name == "OmniAgent" else root_hint.parent / "OmniAgent")

        app_update = root_hint / "CavernSamples" / "CavernizeAndroid" / "Services" / "AppUpdateService.cs"
        if app_update.is_file():
            src = app_update.read_text(encoding="utf-8")
            self.assertIn("IfNoneMatch", src)
            self.assertIn("HttpStatusCode.NotModified", src)
            self.assertIn("CachedApiEntry", src)

        omni_update = omni_hint / "OmniAgentAndroid" / "Services" / "OmniUpdateService.cs"
        if omni_update.is_file():
            src_u = omni_update.read_text(encoding="utf-8")
            self.assertIn("IfNoneMatch", src_u)
            self.assertIn("HttpStatusCode.NotModified", src_u)
            self.assertIn("ETag", src_u)

        watchdog = omni_hint / "OmniAgentAndroid" / "Services" / "OmniWatchdogJobService.cs"
        fgs = omni_hint / "OmniAgentAndroid" / "Services" / "OmniAgentForegroundService.cs"
        if watchdog.is_file() and fgs.is_file():
            src_w = watchdog.read_text(encoding="utf-8")
            src_f = fgs.read_text(encoding="utf-8")
            self.assertIn("SetUserInitiated(true)", src_w)
            self.assertIn("ScheduleUserInitiated", src_w)
            self.assertIn("OmniAgentBinder", src_f)

    def test_wake_linux_daemon_and_single_shot_auto_wake(self) -> None:
        from unittest import mock

        # 1. Already online -> zero launch_termux_daemon dispatches
        with mock.patch.object(oac, "_is_channel_online", return_value=True), \
             mock.patch.object(oac, "send_agent_command") as m_send:
            res = oac.wake_linux_daemon("https://relay.test", self.KEY, wait_sec=2.0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["alreadyOnline"])
        self.assertFalse(res["woke"])
        m_send.assert_not_called()

        # 2. Termux offline + android offline -> clean error, no dispatch
        with mock.patch.object(oac, "_is_channel_online", return_value=False), \
             mock.patch.object(oac, "send_agent_command") as m_send:
            res_off = oac.wake_linux_daemon("https://relay.test", self.KEY, wait_sec=2.0)
        self.assertFalse(res_off["ok"])
        self.assertIn("android channel is offline", res_off["error"])
        m_send.assert_not_called()

        # 3. Termux offline + android online -> dispatches launch_termux_daemon once & succeeds when heartbeat appears
        checks = {"termux": 0}

        def _fake_online(relay, secret, ch, admin=""):
            if ch == "android":
                return True
            if ch == "termux":
                checks["termux"] += 1
                return checks["termux"] >= 2  # offline on initial check, online on first poll
            return False

        with mock.patch.object(oac, "_is_channel_online", side_effect=_fake_online), \
             mock.patch.object(oac, "send_agent_command", return_value={"ok": True, "dispatched": True}) as m_send, \
             mock.patch.object(oac.time, "sleep", return_value=None):
            res_wake = oac.wake_linux_daemon("https://relay.test", self.KEY, wait_sec=3.0, poll_interval=0.2)
        self.assertTrue(res_wake["ok"])
        self.assertTrue(res_wake["woke"])
        self.assertFalse(res_wake["alreadyOnline"])
        m_send.assert_called_once()
        self.assertEqual(m_send.call_args.args[2], "launch_termux_daemon")
        self.assertEqual(m_send.call_args.kwargs["channel"], "android")
        self.assertFalse(m_send.call_args.kwargs["auto_wake"])

    def test_dual_lane_semantic_preservation_and_termux_handoff(self) -> None:
        import base64
        import gzip
        import os
        import subprocess
        import flight_recorder as fr

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            (ws / "demo.txt").write_text("v1\n", encoding="utf-8")
            local_dir = root / "fr_local"
            phone_bridge = root / "phone_bridge"
            phone_fr = phone_bridge / "flight_recorder"
            phone_repo = root / "phone_repo"
            phone_repo.mkdir()
            (phone_repo / "demo.txt").write_text("v1\n", encoding="utf-8")

            fr.init_session(workspace=ws, local_dir=local_dir, session_id="sess_dual_1", goal="Initial goal", use_remote=False)
            pin_res = fr.pin_session(
                workspace=ws,
                local_dir=local_dir,
                goal="Ship Instant Resume",
                completed=["Blueprint 100/100"],
                pending=["Slice R6 tests", "Ship"],
                next_step="Run test_omni_agent.py",
                summary="Slices R1-R5 wired",
                use_remote=False,
                background=False,
            )
            self.assertTrue(pin_res["ok"])
            self.assertTrue((local_dir / "semantic.json").is_file())

            # Simulate an auto_mirror save arriving with generic auto-mirror text
            (ws / "demo.txt").write_text("v2\n", encoding="utf-8")
            auto_res = fr.save_checkpoint(
                workspace=ws,
                local_dir=local_dir,
                summary="Live auto-mirror (1 modified, 0 deleted): demo.txt",
                auto_diff=True,
                source="auto_mirror",
                use_remote=False,
            )
            self.assertTrue(auto_res["ok"])
            cp = auto_res["checkpoint"]
            self.assertEqual(cp["goal"], "Ship Instant Resume")
            self.assertEqual(cp["pending"], ["Slice R6 tests", "Ship"])
            self.assertEqual(cp["nextStep"], "Run test_omni_agent.py")
            self.assertEqual(cp["summary"], "Slices R1-R5 wired")
            self.assertEqual(cp["source"], "auto_mirror")

            # Verify semantic.json was NOT overwritten by auto_mirror
            sem = fr.read_local_semantic(local_dir)
            self.assertIsNotNone(sem)
            self.assertEqual(sem["goal"], "Ship Instant Resume")
            self.assertEqual(sem["nextStep"], "Run test_omni_agent.py")

            # Verify Termux atomic sync runner preserves semantic.json & LATEST_HANDOFF.md across auto_mirror
            script = fr.build_termux_atomic_sync_script()
            phone_ag = root / "phone_ag"
            phone_bridge = phone_ag / "ai_studio_bridge"
            phone_fr = phone_bridge / "flight_recorder"
            manual_payload = {
                "frDir": str(phone_fr),
                "agDir": str(phone_ag),
                "repoDir": str(phone_repo),
                "checkpoint": {**cp, "source": "manual"},
                "semanticCheckpoint": sem,
                "diaryMd": fr.render_diary_markdown(cp),
                "applyLiveMirror": False,
                "syncAntigravityHandoff": True,
            }
            for payload in (
                manual_payload,
                {
                    "frDir": str(phone_fr),
                    "agDir": str(phone_ag),
                    "repoDir": str(phone_repo),
                    "checkpoint": {
                        **cp,
                        "source": "auto_mirror",
                        "summary": "Auto live-mirror (1 modified/added, 0 deleted)",
                        "nextStep": "",
                        "pending": [],
                        "goal": "",
                    },
                    "diaryMd": fr.render_diary_markdown(cp),
                    "applyLiveMirror": False,
                    "syncAntigravityHandoff": True,
                },
            ):
                b64 = base64.b64encode(gzip.compress(json.dumps(payload).encode("utf-8"))).decode("ascii")
                env = dict(os.environ)
                env["FR_PAYLOAD_B64"] = b64
                proc = subprocess.run([sys.executable, "-B", "-c", script], env=env, capture_output=True, text=True, check=True)
                out = json.loads(proc.stdout.strip().splitlines()[-1])
                self.assertTrue(out["ok"])

            handoff_md = (phone_bridge / "LATEST_HANDOFF.md").read_text(encoding="utf-8")
            self.assertIn("Ship Instant Resume", handoff_md)
            self.assertIn("Run test_omni_agent.py", handoff_md)
            self.assertIn("Slices R1-R5 wired", handoff_md)
            phone_latest = json.loads((phone_fr / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(phone_latest["goal"], "Ship Instant Resume")
            self.assertEqual(phone_latest["nextStep"], "Run test_omni_agent.py")

    def test_live_sync_watcher_hydration_filter_and_remote_rollback_guard(self) -> None:
        import hashlib
        from unittest import mock
        import flight_recorder as fr
        import live_sync_watcher as lsw

        # (a) Hydration filter silently adopts files whose content matches GitHub HEAD blob SHA-1
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            (ws / "hydrated.txt").write_text("old-local\n", encoding="utf-8")
            local_dir = root / "fr_local"

            watcher = lsw.LiveSyncWatcher(ws, local_dir, debounce_sec=0.0, use_remote=True, apply_live_mirror=False)
            watcher.ensure_baseline()
            head_bytes = b"exact-github-head-content\n"
            (ws / "hydrated.txt").write_bytes(head_bytes)
            head_blob = lsw._git_blob_sha1(head_bytes)

            with mock.patch.object(watcher, "_get_github_head_blobs", return_value={"hydrated.txt": head_blob}), \
                 mock.patch.object(fr, "save_checkpoint") as m_save:
                res = watcher.sync_once(force_immediate=True)
            self.assertFalse(res["synced"])
            self.assertEqual(res["reason"], "hydration_filtered")
            self.assertEqual(res["filtered"], 1)
            m_save.assert_not_called()

        # (b) Fresh container without local latest.json aborts push when remote active checkpoint shows rollback
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            ws.mkdir()
            (ws / "app.cs").write_text("older-version\n", encoding="utf-8")
            local_dir = root / "fr_fresh"

            watcher = lsw.LiveSyncWatcher(ws, local_dir, debounce_sec=0.0, use_remote=True, apply_live_mirror=False)
            watcher.ensure_baseline()
            (ws / "app.cs").write_text("container-rehydrated-edit\n", encoding="utf-8")

            remote_active_cp = {
                "sessionId": "prev-session-123",
                "seq": 4,
                "status": "active",
                "hasBundle": True,
                "goal": "Important previous work",
                "fileHashes": {
                    "app.cs": hashlib.sha256(b"newer-remote-work\n").hexdigest(),
                },
            }
            with mock.patch.object(watcher, "_get_github_head_blobs", return_value={}), \
                 mock.patch.object(fr, "_try_resolve_remote_auth", return_value=("https://relay.test", self.KEY, "")), \
                 mock.patch.object(fr, "read_cloud_tier", return_value=(remote_active_cp, None, "")), \
                 mock.patch.object(fr, "save_checkpoint") as m_save:
                res = watcher.sync_once(force_immediate=True)
            self.assertFalse(res["synced"])
            self.assertEqual(res["reason"], "remote_rollback_protected")
            status_obj = json.loads((local_dir / "watcher_status.json").read_text(encoding="utf-8"))
            self.assertEqual(status_obj["note"], "paused_remote_rollback_protected")
            m_save.assert_not_called()

    def test_resume_packet_compact_and_auto_restore_in_one_call(self) -> None:
        import flight_recorder as fr

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            docs = ws / ".agents" / "docs"
            docs.mkdir(parents=True)
            (docs / "HANDOFF.md").write_text("# Session Handoff\nHANDOFF|host=ai-studio-cloud\nDONE|init\nNEXT|continue\n", encoding="utf-8")
            (docs / "EXTRA_REQUESTS.md").write_text(
                "# Extra Request Queue\n## Pending Extra Requests\n- REQ|fast-check -> verify instant resume\n## Completed Requests\n",
                encoding="utf-8",
            )
            (ws / "target.txt").write_text("baseline-v1\n", encoding="utf-8")
            local_dir = root / "fr_local"

            fr.init_session(workspace=ws, local_dir=local_dir, session_id="sess_resume_1", goal="Resume Test Goal", use_remote=False)
            fr.pin_session(
                workspace=ws,
                local_dir=local_dir,
                goal="Resume Test Goal",
                pending=["Step A", "Step B"],
                next_step="Finish Step A",
                summary="Edited target.txt",
                use_remote=False,
                background=False,
            )
            (ws / "target.txt").write_text("edited-v2-important\n", encoding="utf-8")
            fr.save_checkpoint(workspace=ws, local_dir=local_dir, summary="Saved target.txt v2", auto_diff=True, use_remote=False)

            # Simulate AI Studio rollback reverting target.txt back to baseline
            (ws / "target.txt").write_text("baseline-v1\n", encoding="utf-8")

            packet = fr.resume_session(
                workspace=ws,
                local_dir=local_dir,
                auto_restore=True,
                use_remote=False,
                skip_github=True,
                skip_termux_diff=True,
            )
            self.assertTrue(packet["ok"])
            self.assertEqual(packet["verdict"], "RESTORED_AND_READY")
            self.assertEqual((ws / "target.txt").read_text(encoding="utf-8"), "edited-v2-important\n")
            self.assertEqual(packet["checkpoint"]["goal"], "Resume Test Goal")
            self.assertEqual(packet["checkpoint"]["pending"], ["Step A", "Step B"])

            rendered = fr.render_resume_packet(packet)
            lines = [ln for ln in rendered.splitlines() if ln.strip()]
            self.assertLessEqual(len(lines), 35)
            self.assertIn("GOAL|Resume Test Goal", rendered)
            self.assertIn("PENDING|Step A ; Step B", rendered)
            self.assertIn("EXTRA_REQ|", rendered)
            self.assertIn("AUTO_RESTORE|", rendered)

    def test_termux_content_addressed_reconcile_ff_pull_preserves_manual_edits(self) -> None:
        import shutil
        import subprocess
        import flight_recorder as fr

        if not shutil.which("git"):
            self.skipTest("git binary not available")

        def _git(cwd: Path, *args: str) -> str:
            r = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True)
            return r.stdout.strip()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "remote.git"
            seed = root / "seed"
            phone = root / "phone"
            state_path = root / "live_mirror_state.json"

            _git(root, "init", "--bare", str(bare))
            _git(root, "clone", str(bare), str(seed))
            _git(seed, "config", "user.email", "test@example.com")
            _git(seed, "config", "user.name", "Test User")
            _git(seed, "checkout", "-b", "master")

            (seed / "tracked.txt").write_text("base-tracked\n", encoding="utf-8")
            (seed / "manual.txt").write_text("base-manual\n", encoding="utf-8")
            _git(seed, "add", ".")
            _git(seed, "commit", "-m", "init")
            _git(seed, "push", "-u", "origin", "master")

            # Clone phone repo at commit 1
            _git(root, "clone", str(bare), str(phone))
            _git(phone, "config", "user.email", "phone@example.com")
            _git(phone, "config", "user.name", "Phone User")

            # Advance remote by 1 commit: modify tracked.txt and add new_remote.txt
            (seed / "tracked.txt").write_text("new-tracked-on-origin\n", encoding="utf-8")
            (seed / "new_remote.txt").write_text("brand-new-on-origin\n", encoding="utf-8")
            _git(seed, "add", ".")
            _git(seed, "commit", "-m", "advance")
            _git(seed, "push", "origin", "master")
            expected_head = _git(seed, "rev-parse", "--short", "HEAD")

            # Simulate stale phone state:
            # (a) tracked.txt already matches origin/master (NOT listed in live_mirror_state.json)
            (phone / "tracked.txt").write_text("new-tracked-on-origin\n", encoding="utf-8")
            # (b) untracked new_remote.txt already matches origin/master
            (phone / "new_remote.txt").write_text("brand-new-on-origin\n", encoding="utf-8")
            # (c) genuine manual edit to manual.txt NOT in origin/master
            (phone / "manual.txt").write_text("my-local-phone-edit\n", encoding="utf-8")
            state_path.write_text(json.dumps({"mirrored": {}}), encoding="utf-8")

            script = fr.build_termux_reconcile_pull_script("origin", "master", state_path=str(state_path))
            proc = subprocess.run([sys.executable, "-B", "-c", script], cwd=str(phone), capture_output=True, text=True, check=True)
            res = json.loads(proc.stdout.strip().splitlines()[-1])

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["mode"], "ff-only")
            self.assertEqual(res["head"], expected_head)
            self.assertIn("tracked.txt", res["reconciled"])
            self.assertIn("new_remote.txt", res["reconciled"])
            self.assertIn("manual.txt", res["preservedManual"])
            self.assertEqual((phone / "manual.txt").read_text(encoding="utf-8"), "my-local-phone-edit\n")
            self.assertEqual((phone / "tracked.txt").read_text(encoding="utf-8"), "new-tracked-on-origin\n")
            self.assertEqual((phone / "new_remote.txt").read_text(encoding="utf-8"), "brand-new-on-origin\n")

    def test_pick_cavernize_channel_auto_fallback(self) -> None:
        orig_http = proto.http_json
        try:
            proto.http_json = lambda *a, **kw: (
                200,
                {
                    "ok": True,
                    "channels": {
                        "android": {"online": False, "standbyReachable": True},
                        "cavernize": {"online": True},
                    },
                },
            )
            self.assertEqual(oac.pick_cavernize_channel("https://example.workers.dev", self.KEY, "auto"), "cavernize")
            self.assertEqual(oac.pick_cavernize_channel("https://example.workers.dev", self.KEY, "android"), "android")

            proto.http_json = lambda *a, **kw: (
                200,
                {
                    "ok": True,
                    "channels": {
                        "android": {"online": True},
                        "cavernize": {"online": True},
                    },
                },
            )
            self.assertEqual(oac.pick_cavernize_channel("https://example.workers.dev", self.KEY, "auto"), "android")
        finally:
            proto.http_json = orig_http

    def test_q2_cavernize_watchdog_native_and_timed_ping_fallback(self) -> None:
        from unittest import mock

        payload = oac.build_cavernize_watchdog_payload(timeout_sec=1, reset_baseline=True)
        self.assertEqual(payload, {"timeoutSec": 2, "resetBaseline": True})

        # 1. Native OmniAgent `cavernize_watchdog` command succeeds directly when advertised
        native_resp = {
            "ok": True,
            "state": "ALIVE",
            "alive": True,
            "pid": 14200,
            "sessionId": "sid-a",
            "elapsedMs": 14,
        }
        st_with_cap = (200, {"ok": True, "channels": {"android": {"capabilities": ["ping", "cavernize_cmd", "cavernize_watchdog"]}}})
        with mock.patch.object(proto, "http_json", return_value=st_with_cap), \
             mock.patch.object(oac, "send_agent_command", return_value=native_resp) as m_send:
            w1 = oac.probe_cavernize_watchdog("https://example.workers.dev", self.KEY, timeout_sec=6)
        self.assertTrue(w1["ok"])
        self.assertEqual(w1["state"], "ALIVE")
        self.assertEqual(w1["pid"], 14200)
        self.assertEqual(w1["mode"], "external_omniagent")
        self.assertEqual(m_send.call_args.args[2], "cavernize_watchdog")

        # 2. Older OmniAgent APK without `cavernize_watchdog` capability skips straight to externally timed `cavernize_cmd ping`
        ping_body = json.dumps({"status": "online", "pid": 14201, "sessionId": "sid-b", "uiHostAttached": True, "appVersion": "2.9.83"})
        st_no_cap = (200, {"ok": True, "channels": {"android": {"capabilities": ["ping", "cavernize_cmd"]}}})
        with mock.patch.object(proto, "http_json", return_value=st_no_cap), \
             mock.patch.object(oac, "send_agent_command", return_value={"ok": True, "elapsedMs": 9, "body": ping_body}) as m_fb:
            w2 = oac.probe_cavernize_watchdog("https://example.workers.dev", self.KEY, timeout_sec=6)
        self.assertTrue(w2["ok"])
        self.assertTrue(w2["alive"])
        self.assertEqual(w2["state"], "ALIVE")
        self.assertEqual(w2["pid"], 14201)
        self.assertEqual(w2["mode"], "external_timed_ping_fallback")
        m_fb.assert_called_once()
        self.assertEqual(m_fb.call_args.args[2], "cavernize_cmd")

        # 3. Fallback timed ping times out -> classified as UNRESPONSIVE_ANR
        with mock.patch.object(proto, "http_json", return_value=st_no_cap), \
             mock.patch.object(oac, "send_agent_command", return_value={"ok": False, "error": "Timeout waiting for android response"}):
            w3 = oac.probe_cavernize_watchdog("https://example.workers.dev", self.KEY, timeout_sec=5)
        self.assertFalse(w3["alive"])
        self.assertEqual(w3["state"], "UNRESPONSIVE_ANR")

    def test_github_direct_parallel_blob_upload_retry_and_precomputed_diff(self) -> None:
        import base64
        import threading
        from unittest import mock
        import github_direct as ghdirect

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            files = [f"f_{i}.txt" for i in range(6)]
            for idx, fn in enumerate(files):
                (root / fn).write_text(f"payload-{idx}\n", encoding="utf-8")

            precomputed = {
                "headSha": "a" * 40,
                "baseTreeSha": "b" * 40,
                "ghBlobs": {"old.txt": ("c" * 40, "100644")},
                "changed": files,
                "deleted": ["old.txt"],
            }
            lock = threading.Lock()
            blob_calls: dict[str, int] = {}
            captured_tree: list[dict] = []

            def _fake_gh_request(method, path, token, body=None, timeout=45):
                if path.endswith("/git/blobs"):
                    raw = base64.b64decode(body["content"]).decode("utf-8").strip()
                    with lock:
                        blob_calls[raw] = blob_calls.get(raw, 0) + 1
                        attempt = blob_calls[raw]
                    # Inject one transient 503 on payload-2 to verify retry
                    if raw == "payload-2" and attempt == 1:
                        return 503, {"message": "Service Unavailable"}
                    return 201, {"sha": f"blob_{raw}"}
                if path.endswith("/git/trees"):
                    captured_tree.extend(body["tree"])
                    return 201, {"sha": "t" * 40}
                if path.endswith("/git/commits"):
                    return 201, {"sha": "d" * 40}
                if "/git/refs/heads/" in path:
                    return 200, {"ref": "refs/heads/master"}
                raise AssertionError(f"Unexpected GH API call: {method} {path}")

            progress_msgs: list[str] = []
            with mock.patch.object(ghdirect, "_gh_request", side_effect=_fake_gh_request), \
                 mock.patch.object(ghdirect, "diff_workspace_against_github", side_effect=AssertionError("Should reuse precomputed_diff")), \
                 mock.patch.object(ghdirect.time, "sleep", return_value=None):
                res = ghdirect.push_workspace_direct(
                    root,
                    "feat: parallel blobs",
                    owner_repo="guumachadooo/Cavern",
                    branch="master",
                    token="ghp_test",
                    precomputed_diff=precomputed,
                    max_blob_workers=4,
                    progress_cb=progress_msgs.append,
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["head"], "dddddddd")
            self.assertEqual(res["changedCount"], 6)
            self.assertEqual(res["deletedCount"], 1)
            self.assertEqual(blob_calls["payload-2"], 2)  # retried once after 503
            # Deterministic tree ordering: changed files in exact order, then delete tombstone
            self.assertEqual([e["path"] for e in captured_tree], files + ["old.txt"])
            self.assertIsNone(captured_tree[-1]["sha"])
            self.assertIn("blobs", res["timingsMs"])
            self.assertGreaterEqual(len(progress_msgs), 2)

    def test_repo_federation_parallel_plugin_fleet_and_batched_termux_sync(self) -> None:
        import shutil
        import subprocess
        import threading
        from unittest import mock
        import repo_federation as rfed

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_cav = root / "ws_cavern"
            mount = root / "mount"
            (ws_cav / "Cavern").mkdir(parents=True)
            (ws_cav / "Cavern" / "Cavern.csproj").write_text("<Project/>", encoding="utf-8")
            (ws_cav / "CavernSamples" / "CavernizeAndroid").mkdir(parents=True)
            (ws_cav / "CavernSamples" / "CavernizeAndroid" / "CavernizeAndroid.csproj").write_text("<Project/>", encoding="utf-8")
            (ws_cav / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts").mkdir(parents=True)
            (ws_cav / ".agents" / "plugins" / "dynamic-fractal-planner" / "plugin.json").write_text('{"version":"2.21.0"}', encoding="utf-8")
            (ws_cav / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts" / "verify_universal.py").write_text("# v2.21", encoding="utf-8")

            (mount / "fractal" / "scripts").mkdir(parents=True)
            (mount / "fractal" / "plugin.json").write_text('{"version":"2.20.0"}', encoding="utf-8")
            (mount / "fractal" / "scripts" / "verify_universal.py").write_text("# v2.20", encoding="utf-8")
            (mount / "omniagent" / ".agents" / "plugins" / "dynamic-fractal-planner" / "scripts").mkdir(parents=True)
            (mount / "omniagent" / ".agents" / "plugins" / "dynamic-fractal-planner" / "plugin.json").write_text('{"version":"2.20.0"}', encoding="utf-8")

            manifest = rfed.load_manifest()
            pushed_calls: list[tuple[str, bool]] = []
            lock = threading.Lock()

            def _fake_push(alias, msg, ws, **kwargs):
                with lock:
                    pushed_calls.append((alias, bool(kwargs.get("no_sync_termux"))))
                return {"ok": True, "head": f"{alias[:4]}1234", "changedCount": 2, "deletedCount": 0}

            with mock.patch.object(rfed, "load_manifest", return_value=manifest), \
                 mock.patch.object(rfed, "push_federated_repo", side_effect=_fake_push):
                fl = rfed.auto_sync_plugin_fleet(ws_cav, force=True, no_sync_termux=True, mount_root=mount)

            self.assertTrue(fl["ok"])
            self.assertEqual(fl["pushedAliases"], ["fractal", "omniagent"])
            self.assertEqual(sorted(a for a, _ in pushed_calls), ["fractal", "omniagent"])
            self.assertTrue(all(no_sync for _, no_sync in pushed_calls))
            # Verify BOTH fractal and omniagent received mirrored plugin.json BEFORE push
            self.assertIn("2.21.0", (mount / "fractal" / "plugin.json").read_text(encoding="utf-8"))
            self.assertIn("2.21.0", (mount / "omniagent" / ".agents" / "plugins" / "dynamic-fractal-planner" / "plugin.json").read_text(encoding="utf-8"))

            # Verify sync_termux_repos_batch: (a) fire-and-forget when timeout_sec=0, (b) graceful async_queued on TimeoutError
            fake_conn = {"relayUrl": "https://relay.test", "pairSecret": self.KEY, "adminKey": ""}
            entries = [{"alias": "cavern", "termuxPath": "/tmp/fake_cavern", "branch": "master", "remote": "origin", "reconcileMirror": True}]
            with mock.patch.object(bauth, "resolve_connection", return_value=fake_conn), \
                 mock.patch.object(oac, "_is_channel_online", return_value=True), \
                 mock.patch.object(oac, "enqueue_agent_command", return_value="req_async_1") as m_enq:
                r_async = rfed.sync_termux_repos_batch(entries, timeout_sec=0)
            self.assertTrue(r_async["ok"])
            self.assertEqual(r_async["mode"], "async_queued")
            self.assertEqual(r_async["requestId"], "req_async_1")
            m_enq.assert_called_once()

            with mock.patch.object(bauth, "resolve_connection", return_value=fake_conn), \
                 mock.patch.object(oac, "_is_channel_online", return_value=True), \
                 mock.patch.object(oac, "send_agent_command", side_effect=TimeoutError("slow phone")):
                r_to = rfed.sync_termux_repos_batch(entries, timeout_sec=5)
            self.assertTrue(r_to["ok"])
            self.assertEqual(r_to["mode"], "async_queued")

            # Verify _build_termux_batch_sync_script executes real pull + global plugin sync cleanly
            if shutil.which("git"):
                bare = root / "frac.git"
                seed = root / "frac_seed"
                phone_frac = root / "phone_frac"
                global_plug = root / "global_plug"
                subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
                subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
                subprocess.run(["git", "config", "user.email", "t@local"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "config", "user.name", "Test"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "checkout", "-b", "main"], cwd=str(seed), check=True, capture_output=True)
                (seed / "plugin.json").write_text('{"version":"2.20.0"}', encoding="utf-8")
                (seed / ".github" / "workflows").mkdir(parents=True)
                (seed / ".github" / "workflows" / "ReleasePlugin.yml").write_text("name: rel\n", encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "v1"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "push", "-u", "origin", "main"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "clone", "-b", "main", str(bare), str(phone_frac)], check=True, capture_output=True)
                (seed / "plugin.json").write_text('{"version":"2.21.0"}', encoding="utf-8")
                subprocess.run(["git", "add", "."], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "v2"], cwd=str(seed), check=True, capture_output=True)
                subprocess.run(["git", "push", "origin", "main"], cwd=str(seed), check=True, capture_output=True)

                script = rfed._build_termux_batch_sync_script([
                    {
                        "alias": "fractal",
                        "termuxPath": str(phone_frac),
                        "branch": "main",
                        "remote": "origin",
                        "reconcileMirror": False,
                        "globalPluginPath": str(global_plug),
                    }
                ])
                proc = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, check=True)
                out = json.loads(proc.stdout.strip().splitlines()[-1])
                self.assertTrue(out["ok"], out)
                self.assertIn("2.21.0", (global_plug / "plugin.json").read_text(encoding="utf-8"))
                self.assertFalse((global_plug / ".github" / "workflows" / "ReleasePlugin.yml").exists())

    def test_cmd_ship_scoped_verify_precomputed_diff_and_batched_termux(self) -> None:
        import argparse
        import io
        import subprocess
        from unittest import mock
        import aistudio_guard_core
        import github_direct as ghdirect
        import hookless_compat
        import repo_federation as rfed

        fake_diff = {
            "headSha": "1" * 40,
            "baseTreeSha": "2" * 40,
            "ghBlobs": {},
            "changed": [".agents/agent/omni_agent_client.py"],
            "deleted": [],
        }
        sp_cmds: list[list[str]] = []

        def _fake_sp_run(cmd, **kwargs):
            sp_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

        def _fake_push_impl(push_ns, *, precomputed_diff=None, progress_cb=None, emit_json=True):
            self.assertIs(precomputed_diff, fake_diff)
            self.assertTrue(push_ns.no_sync_termux)
            if progress_cb:
                progress_cb("mocked push ok")
            return 0, {
                "ok": True,
                "head": "abcd1234",
                "headFull": "abcd1234" + "0" * 32,
                "changedCount": 1,
                "deletedCount": 0,
            }

        ship_args = argparse.Namespace(
            workspace=str(oac.REPO_ROOT),
            commit="perf(ship): test fast ship",
            next_step="Continue W55.1b",
            owner_repo="guumachadooo/Cavern",
            branch="master",
            via="auto",
            sync_deletes=True,
            auto_skip_ci=True,
            no_verify=False,
            full_verify=False,
            no_sync_termux=False,
            termux_timeout=12,
            no_close_fr=True,
            url="",
            pair_secret="",
            admin_key="",
            channel="auto",
            repo="",
            timeout=120,
        )

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        with mock.patch.object(ghdirect, "diff_workspace_against_github", return_value=fake_diff) as m_diff, \
             mock.patch.object(aistudio_guard_core, "evaluate_file_guards", return_value={"ok": True, "status": "PASS", "quarantine_auto_mirror": False}), \
             mock.patch.object(aistudio_guard_core, "clear_guard_verification_flags", return_value={}), \
             mock.patch.object(hookless_compat, "run_postflight", return_value={"ok": True, "status": "PASS", "built": False, "fails": [], "warns": []}), \
             mock.patch.object(subprocess, "run", side_effect=_fake_sp_run), \
             mock.patch.object(oac, "_push_workspace_impl", side_effect=_fake_push_impl), \
             mock.patch.object(rfed, "auto_sync_plugin_fleet", return_value={"ok": True, "pushedAliases": []}), \
             mock.patch.object(rfed, "sync_termux_repos_batch", return_value={"attempted": True, "ok": True, "mode": "batched_sync"}) as m_tsync, \
             mock.patch("sys.stdout", stdout_buf), \
             mock.patch("sys.stderr", stderr_buf):
            rc = oac.cmd_ship(ship_args)

        self.assertEqual(rc, 0)
        m_diff.assert_called_once()
        # Verify verify_universal ran with scoped --files instead of --all!
        vu_calls = [c for c in sp_cmds if any("verify_universal.py" in x for x in c)]
        self.assertEqual(len(vu_calls), 1)
        self.assertIn("--files", vu_calls[0])
        self.assertNotIn("--all", vu_calls[0])
        self.assertIn(".agents/agent/omni_agent_client.py", vu_calls[0])
        # Verify single batched Termux sync with configured timeout
        m_tsync.assert_called_once()
        self.assertEqual(m_tsync.call_args.kwargs["timeout_sec"], 12)
        # Verify progress logs emitted to stderr and timings JSON emitted to stdout
        self.assertIn("[ship +", stderr_buf.getvalue())
        parsed = json.loads(stdout_buf.getvalue())
        self.assertIn("shipTimingsMs", parsed)
        self.assertEqual(parsed["head"], "abcd1234")

    def test_cloudflare_vault_e2e_crypto_and_single_key_auto_hydration(self) -> None:
        import os
        from unittest import mock
        import local_capabilities as lcap

        cf_tok = "cf_live_master_token_1234567890abcd"
        auth_hash = proto.compute_vault_auth_hash(cf_tok)
        enc_key = proto.derive_vault_enc_key_hex(cf_tok)
        self.assertEqual(len(auth_hash), 64)
        self.assertEqual(len(enc_key), 64)
        self.assertNotEqual(auth_hash, enc_key)

        secret_map = {
            "GITHUB_TOKEN": "ghp_secret_abc123",
            "CAVERN_BRIDGE_PAIR_SECRET": "ab" * 32,
            "CAVERN_RELAY_URL": "https://relay.example.workers.dev",
        }
        env = proto.encrypt_vault_secrets(cf_tok, secret_map)
        self.assertNotIn("ghp_secret_abc123", json.dumps(env))
        self.assertEqual(proto.decrypt_vault_secrets(cf_tok, env), secret_map)

        # Wrong token or tampered ciphertext MUST fail HMAC verification
        with self.assertRaises(ValueError):
            proto.decrypt_vault_secrets("cf_wrong_master_token_1234567890abcd", env)
        tampered = dict(env, ct=env["ct"][:-4] + ("AAAA" if not env["ct"].endswith("AAAA") else "BBBB"))
        with self.assertRaises(ValueError):
            proto.decrypt_vault_secrets(cf_tok, tampered)

        # Test single-key auto-hydration from mocked Cloudflare Vault into isolated 0600 runtime_file
        with tempfile.TemporaryDirectory() as td:
            rt_file = Path(td) / "rt_env.json"
            rt_file.write_text(json.dumps({"CLOUDFLARE_API_TOKEN": cf_tok}), encoding="utf-8")

            def _fake_http(method: str, url: str, headers: dict, body_obj=None, timeout: int = 10):
                self.assertEqual(method, "GET")
                self.assertTrue(url.endswith("/v1/vault/get"))
                self.assertEqual(headers.get("X-Vault-Token"), cf_tok)
                return 200, {"ok": True, "updatedAtUtc": "2026-11-28T12:00:00Z", "envelope": env}

            lcap._VAULT_PULL_ATTEMPTED = False
            with mock.patch.object(proto, "http_json", side_effect=_fake_http), \
                 mock.patch.object(lcap, "_resolve_relay_for_vault", return_value=("https://relay.example.workers.dev", "", "relay")), \
                 mock.patch.dict("os.environ", {}, clear=False):
                # Temporarily ensure env vars aren't shadowing isolated test keys
                env_backup = {k: os.environ.pop(k, None) for k in ("GITHUB_TOKEN", "GH_TOKEN", "CAVERN_BRIDGE_PAIR_SECRET", "CAVERN_RELAY_URL", "CLOUDFLARE_API_TOKEN")}
                try:
                    val, src = lcap.resolve_secret_with_source(
                        "GITHUB_TOKEN",
                        runtime_file=rt_file,
                        vault_path=Path(td) / "no_vault.json",
                        allow_proc_scan=False,
                        allow_vault_pull=True,
                    )
                    self.assertEqual(val, "ghp_secret_abc123")
                    self.assertEqual(src, "cloudflare_vault:GITHUB_TOKEN")
                    # Subsequent reads come straight from hydrated runtime_file without extra HTTP calls!
                    pair_val, pair_src = lcap.resolve_secret_with_source(
                        "CAVERN_BRIDGE_PAIR_SECRET",
                        runtime_file=rt_file,
                        vault_path=Path(td) / "no_vault.json",
                        allow_proc_scan=False,
                        allow_vault_pull=True,
                    )
                    self.assertEqual(pair_val, "ab" * 32)
                    self.assertEqual(pair_src, "runtime_file:CAVERN_BRIDGE_PAIR_SECRET")
                finally:
                    lcap._VAULT_PULL_ATTEMPTED = False
                    for k, v in env_backup.items():
                        if v is not None:
                            os.environ[k] = v

    def test_pull_workspace_from_github_mirror_sync_deletes_and_path_traversal_guard(self) -> None:
        import base64
        from unittest import mock
        import github_direct as ghdirect

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "src").mkdir()
            (ws / "src" / "keep.cs").write_text("// same\n", encoding="utf-8")
            (ws / "src" / "stale.cs").write_text("// old version\n", encoding="utf-8")
            (ws / "legacy" / "orphan.cs").mkdir(parents=True)
            (ws / "legacy" / "orphan.cs").rmdir()
            (ws / "legacy" / "orphan.cs").write_text("// deleted on master\n", encoding="utf-8")

            keep_bytes = b"// same\n"
            new_stale_bytes = b"// updated from master\n"
            brand_new_bytes = b"#!/bin/sh\necho hi\n"

            remote_blobs = {
                "src/keep.cs": (ghdirect.git_blob_sha1(keep_bytes), "100644"),
                "src/stale.cs": (ghdirect.git_blob_sha1(new_stale_bytes), "100644"),
                "scripts/new.sh": (ghdirect.git_blob_sha1(brand_new_bytes), "100755"),
            }
            sha_to_bytes = {
                ghdirect.git_blob_sha1(new_stale_bytes): new_stale_bytes,
                ghdirect.git_blob_sha1(brand_new_bytes): brand_new_bytes,
            }

            def _fake_gh_req(method: str, path_or_url: str, token: str, body=None, timeout: int = 45):
                sha = path_or_url.rsplit("/", 1)[-1]
                raw = sha_to_bytes[sha]
                return 200, {"encoding": "base64", "content": base64.b64encode(raw).decode("ascii")}

            with mock.patch.object(ghdirect, "_fetch_remote_head_and_tree", return_value=("deadbeef" * 5, "tree123", remote_blobs)), \
                 mock.patch.object(ghdirect, "_gh_request", side_effect=_fake_gh_req):
                # Dry-run first: detects updates + orphan delete without mutating disk
                dry = ghdirect.pull_workspace_from_github(ws, token="ghp_test", sync_deletes=True, dry_run=True, refresh_baseline=False)
                self.assertTrue(dry["ok"])
                self.assertEqual(sorted(dry["wouldUpdate"]), ["scripts/new.sh", "src/stale.cs"])
                self.assertEqual(dry["wouldDelete"], ["legacy/orphan.cs"])
                self.assertTrue((ws / "legacy" / "orphan.cs").is_file())

                # Real 1:1 mirror: updates stale, writes new executable, deletes orphan & prunes empty dir
                res = ghdirect.pull_workspace_from_github(ws, token="ghp_test", sync_deletes=True, dry_run=False, refresh_baseline=False)
                self.assertTrue(res["ok"])
                self.assertEqual(res["updated"], ["scripts/new.sh", "src/stale.cs"])
                self.assertEqual(res["deleted"], ["legacy/orphan.cs"])
                self.assertEqual(res["alreadySyncedCount"], 1)
                self.assertEqual((ws / "src" / "stale.cs").read_bytes(), new_stale_bytes)
                self.assertEqual((ws / "scripts" / "new.sh").read_bytes(), brand_new_bytes)
                self.assertFalse((ws / "legacy" / "orphan.cs").exists())
                self.assertFalse((ws / "legacy").exists())

            # Path traversal MUST be rejected before any write
            bad_blobs = {"../../escape.txt": (ghdirect.git_blob_sha1(b"pwn"), "100644")}
            with mock.patch.object(ghdirect, "_fetch_remote_head_and_tree", return_value=("deadbeef" * 5, "tree123", bad_blobs)):
                with self.assertRaises(ValueError):
                    ghdirect.pull_workspace_from_github(ws, token="ghp_test", sync_deletes=True, refresh_baseline=False)

    def test_flight_recorder_resume_detects_stale_account_and_auto_mirrors_without_phone(self) -> None:
        from unittest import mock
        import github_direct as ghdirect
        import local_capabilities as lcap

        with tempfile.TemporaryDirectory() as ws_tmp, tempfile.TemporaryDirectory() as fr_tmp:
            ws = Path(ws_tmp)
            fr_dir = Path(fr_tmp)
            fake_rec = {
                "ok": True,
                "found": True,
                "freshestTier": "cloud",
                "tiers": {"cloud": {"sessionId": "s1", "seq": 11, "status": "closed"}},
                "termuxOnline": False,
                "checkpoint": {"sessionId": "s1", "seq": 11, "status": "closed", "commit": "4b6051d3", "nextStep": "Continue"},
                "rollback": {"rollbackDetected": False},
                "termuxDirty": {},
                "errors": {},
            }
            fake_diff = {"changed": ["old_orphan.cs"], "deleted": ["new_master.cs"], "headSha": "4b6051d300000000"}
            fake_mirror = {
                "ok": True,
                "head": "4b6051d3",
                "headFull": "4b6051d300000000",
                "updatedCount": 1,
                "deletedCount": 1,
                "updated": ["new_master.cs"],
                "deleted": ["old_orphan.cs"],
            }
            with mock.patch.object(fr, "recover_session", return_value=fake_rec), \
                 mock.patch.object(lcap, "get_secret", return_value="ghp_test"), \
                 mock.patch.object(lcap, "inspect_capabilities", return_value={"alert": ""}), \
                 mock.patch.object(ghdirect, "diff_workspace_against_github", return_value=fake_diff), \
                 mock.patch.object(ghdirect, "pull_workspace_from_github", return_value=fake_mirror) as m_pull:
                # Without --auto-restore: flags STALE_ACCOUNT_BEHIND_GITHUB even with termuxOnline=False!
                r1 = fr.resume_session(workspace=ws, local_dir=fr_dir, use_remote=True, auto_restore=False)
                self.assertEqual(r1["verdict"], "STALE_ACCOUNT_BEHIND_GITHUB")
                self.assertTrue(r1["staleBehindGithub"])
                self.assertIn("pull-workspace --mirror", r1["action"])
                pkt = fr.render_resume_packet(r1)
                self.assertIn("STALE_WORKSPACE|", pkt)
                m_pull.assert_not_called()

                # With --auto-restore: runs 1:1 GitHub mirror automatically (zero phone dependency!)
                r2 = fr.resume_session(workspace=ws, local_dir=fr_dir, use_remote=True, auto_restore=True)
                self.assertEqual(r2["verdict"], "MIRRORED_FROM_GITHUB")
                self.assertFalse(r2["staleBehindGithub"])
                m_pull.assert_called_once()
                pkt2 = fr.render_resume_packet(r2)
                self.assertIn("AUTO_MIRROR|ok=True|head=4b6051d3|updated=1|deleted_orphans=1", pkt2)

    def test_placeholder_secrets_rejected_and_single_key_env_example(self) -> None:
        import local_capabilities as lcap

        # 1-char placeholders like "T" from AI Studio popups must never poison runtime secret resolution
        self.assertFalse(lcap._is_plausible_secret_value("CAVERN_RELAY_URL", "T"))
        self.assertFalse(lcap._is_plausible_secret_value("CAVERN_RELAY_URL", "http://localhost:8787"))
        self.assertTrue(lcap._is_plausible_secret_value("CAVERN_RELAY_URL", "https://cavern-live-relay.example.workers.dev"))
        self.assertFalse(lcap._is_plausible_secret_value("GITHUB_TOKEN", "T"))
        self.assertFalse(lcap._is_plausible_secret_value("CAVERN_BRIDGE_PAIR_SECRET", "short"))
        self.assertTrue(lcap._is_plausible_secret_value("GITHUB_TOKEN", "ghp_1234567890abcdef"))
        self.assertTrue(lcap._is_plausible_secret_value("CLOUDFLARE_API_TOKEN", "cf_token_1234567890"))

        # .env.example must only prompt for CLOUDFLARE_API_TOKEN (Single-Key Vault)
        p_here = Path(__file__).resolve()
        repo_root = p_here.parents[2] if p_here.parent.parent.name == ".agents" else p_here.parents[1]
        if (repo_root / ".env.example").is_file() and (repo_root / "Cavern" / "Cavern.csproj").is_file():
            env_lines = [
                ln.strip() for ln in (repo_root / ".env.example").read_text(encoding="utf-8").splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            self.assertEqual(env_lines, ["CLOUDFLARE_API_TOKEN="])

    def test_w65_tampermonkey_crypto_interop_and_antigravity_sqlite_sync(self) -> None:
        import shutil
        import sqlite3
        import subprocess
        import antigravity_chat_sync as agcs

        # 1. Bit-for-bit Python <-> Tampermonkey JS v4 E2E crypto interop
        if shutil.which("node"):
            js_code = (
                "const fs=require('fs'),vm=require('vm'),sb={globalThis:{},crypto:globalThis.crypto,"
                "TextEncoder,TextDecoder,URL,Buffer,CompressionStream:globalThis.CompressionStream,"
                "DecompressionStream:globalThis.DecompressionStream,Response:globalThis.Response};"
                "sb.globalThis=sb;vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),sb);"
                "const tm=sb.__CAVERN_TM_EXPORTS__;(async()=>{"
                "const env=await tm.encryptEnvelopeV4(process.argv[2],'tr:ais_test:e1',{role:'model',text:'Oi',thinking:'CoT'});"
                "const pyDec=await tm.decryptEnvelopeV4(process.argv[2],'tr:ais_test:py',JSON.parse(process.argv[3]));"
                "console.log(JSON.stringify({env,pyDec}));})();"
            )
            py_env = proto.encrypt_envelope(self.KEY, "tr:ais_test:py", {"msg": "from-python"})
            proc = subprocess.run(
                ["node", "-e", js_code, str(AGENT_DIR / "aistudio_cloud_mirror.user.js"), self.KEY, json.dumps(py_env)],
                capture_output=True, text=True, check=True, timeout=15,
            )
            res = json.loads(proc.stdout.strip())
            self.assertEqual(res["pyDec"], {"msg": "from-python"})
            dec_in_py = proto.decrypt_envelope(self.KEY, "tr:ais_test:e1", res["env"])
            self.assertEqual(dec_in_py, {"role": "model", "text": "Oi", "thinking": "CoT"})

        # 2. QAS Q4: Sandboxed Antigravity SQLite + FTS5 + Protobuf + Kill K5 native-chat guard
        with tempfile.TemporaryDirectory() as td:
            ag_dir = Path(td) / "antigravity"
            ag_dir.mkdir()
            sum_db = ag_dir / "conversation_summaries.db"
            conn = sqlite3.connect(str(sum_db))
            conn.executescript(
                """
                CREATE TABLE `conversation_summaries` (`conversation_id` text,`title` text NOT NULL DEFAULT "",`preview` text NOT NULL DEFAULT "",`step_count` integer NOT NULL DEFAULT 0,`last_modified_time` datetime NOT NULL,`workspace_uris` text NOT NULL,`status` text NOT NULL DEFAULT "",`source` text NOT NULL DEFAULT "",`project_id` text NOT NULL DEFAULT "",`agent_name` text NOT NULL DEFAULT "",`parent_conversation_id` text NOT NULL DEFAULT "",`nesting_depth` integer NOT NULL DEFAULT 0,`battle_id` text NOT NULL DEFAULT "",`winning_conversation_id` text NOT NULL DEFAULT "",`not_fully_idle` numeric NOT NULL DEFAULT false,`killed` numeric NOT NULL DEFAULT false,`last_user_input_time` datetime NOT NULL,`last_user_input_step_index` integer NOT NULL DEFAULT -1,`app_data_dir` text NOT NULL DEFAULT "",`raw_summary` blob,`group_id` text NOT NULL DEFAULT "",PRIMARY KEY (`conversation_id`));
                CREATE VIRTUAL TABLE conversations_fts USING fts5(conversation_id UNINDEXED,chunk_index UNINDEXED,chunk_first_step UNINDEXED,chunk_last_step UNINDEXED,last_modified_time UNINDEXED,step_count UNINDEXED,last_step_created_at UNINDEXED,archived UNINDEXED,user_step_byte_offsets UNINDEXED,agent_step_byte_offsets UNINDEXED,title,workspace,project,user_body,agent_body,tokenize='unicode61 remove_diacritics 2');
                INSERT INTO conversation_summaries VALUES ('native-uuid-1','Native Antigravity Chat','keep me untouched',10,'2026-11-30 10:00:00+00:00','["file:///root/.gemini/antigravity/scratch/Cavern"]','CASCADE_RUN_STATUS_IDLE','','proj-123','','',0,'','',0,0,'2026-11-30 10:00:00+00:00',9,'antigravity',X'0801','');
                """
            )
            conn.commit()
            native_before = conn.execute("SELECT * FROM conversation_summaries WHERE conversation_id='native-uuid-1'").fetchone()
            conn.close()

            conv = {
                "convId": "ais_w65_demo",
                "title": "Tampermonkey Parity Test",
                "createdAtUtc": "2026-11-30T14:00:00Z",
                "updatedAtUtc": "2026-11-30T14:05:00Z",
                "events": [
                    {"eventId": "t0", "role": "user", "text": "Comecar pelo tampermonkey", "thinking": "", "tsMs": 1796047200000},
                    {"eventId": "t1", "role": "model", "text": "Pronto com E2E v4!", "thinking": "Analisando protobuf f20.f3", "tsMs": 1796047500000},
                ],
            }
            out = agcs.sync_conversation_to_antigravity(conv, ag_dir)
            self.assertTrue(out["ok"] and out["sqliteSynced"] and out["integrityOk"])
            self.assertTrue(out["title"].startswith("[AI Studio] "))
            self.assertTrue(Path(out["markdownPath"]).is_file())
            self.assertIn("Analisando protobuf f20.f3", Path(out["markdownPath"]).read_text(encoding="utf-8"))

            conn = sqlite3.connect(str(sum_db))
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(conn.execute("SELECT * FROM conversation_summaries WHERE conversation_id='native-uuid-1'").fetchone(), native_before)
            fts_hits = conn.execute("SELECT conversation_id, chunk_index FROM conversations_fts WHERE conversations_fts MATCH 'tampermonkey' ORDER BY chunk_index").fetchall()
            self.assertEqual(fts_hits, [(out["conversationUuid"], -1), (out["conversationUuid"], 0)])
            # Kill K5 guard: colliding native title MUST abort without mutating row
            conn.execute("UPDATE conversation_summaries SET title='Native Collision' WHERE conversation_id=?", (out["conversationUuid"],))
            conn.commit()
            conn.close()
            with self.assertRaises(RuntimeError):
                agcs.sync_conversation_to_antigravity(conv, ag_dir)

            c_conn = sqlite3.connect(out["convDbPath"])
            steps = c_conn.execute("SELECT idx, step_type, step_payload FROM steps ORDER BY idx").fetchall()
            c_conn.close()
            self.assertEqual([(s[0], s[1]) for s in steps], [(0, 14), (1, 15)])
            self.assertIn(b"Analisando protobuf f20.f3", steps[1][2])
            self.assertIn(b"Pronto com E2E v4!", steps[1][2])

            self.assertTrue(agcs.is_gallery_stub_conv_id("ais_path_u_2_apps"))
            self.assertTrue(agcs.is_gallery_stub_conv_id("ais_path_u_3_apps"))
            self.assertFalse(agcs.is_gallery_stub_conv_id("ais_path_u_3_apps_69b4acf7_d901_4be8_b1ca_5cb7f47"))
            self.assertEqual(agcs.format_aistudio_title("Cavern | Google AI Studio", "ais_123"), "[AI Studio] Cavern")

    def test_w63_daemon_secret_quarantine_and_non_bypassable_ship_gate(self) -> None:
        from unittest import mock
        import github_direct as ghdirect
        import live_sync_watcher as lsw

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            ws = Path(td)
            (ws / ".agents").mkdir(parents=True)
            (ws / "Cavern").mkdir(parents=True)
            profile = {
                "schema_version": 5,
                "planner_mode": "lean",
                "diff_rules": [
                    {
                        "path_regex": r"^Cavern/.*\.cs$",
                        "forbid_regex": r"\bis\s+not\b",
                        "severity": "fail",
                        "message": "C# 8.0 violation: 'is not' forbidden.",
                    }
                ],
            }
            (ws / ".agents" / "planner_profile.json").write_text(json.dumps(profile), encoding="utf-8")
            env_patch = {
                "AI_STUDIO": "1",
                "DFP_AISTUDIO_STATE_DIR": state_td,
                "DFP_GUARD_STATUS_PATH": str(Path(state_td) / "guard_status.json"),
            }
            with mock.patch.dict("os.environ", env_patch, clear=False):
                watcher = lsw.LiveSyncWatcher(
                    workspace=ws,
                    local_dir=Path(state_td) / "fr",
                    debounce_sec=0.0,
                    use_remote=False,
                    apply_live_mirror=False,
                    enable_github_head_filter=False,
                    enable_remote_rollback_guard=False,
                )
                watcher.ensure_baseline()
                tok = "ghp_" + ("Z" * 36)
                (ws / "Cavern" / "Leak.cs").write_text(
                    f"public class Leak {{ public string S = \"{tok}\"; public bool Bad(object o) => o is not null; }}\n",
                    encoding="utf-8",
                )
                with mock.patch.object(fr, "save_checkpoint") as m_save:
                    sync_res = watcher.sync_once(force_immediate=True)
                self.assertTrue(sync_res.get("quarantined"))
                self.assertFalse(sync_res.get("secret_mirrored", True))
                self.assertEqual(sync_res.get("reason"), "secret_quarantined")
                m_save.assert_not_called()

                precomputed = {
                    "headSha": "a" * 40,
                    "baseTreeSha": "b" * 40,
                    "ghBlobs": {},
                    "changed": ["Cavern/Leak.cs"],
                    "deleted": [],
                }
                with self.assertRaises(RuntimeError) as ctx:
                    ghdirect.push_workspace_direct(
                        ws,
                        "feat: attempt leaky push",
                        token="ghp_test",
                        precomputed_diff=precomputed,
                        enforce_guard=True,
                    )
                self.assertIn("DFP Guard Gate BLOCKED", str(ctx.exception))

    def test_w64_mode1_subagent_e2e_overlay_and_mode2_cooperative_mesh(self) -> None:
        from unittest import mock
        import mesh_coordinator as mcoord

        secret = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
        relay = "https://relay.example.workers.dev"

        # In-memory mock of Worker v7.0 /v1/mesh/* routes
        mesh_state: dict[str, Any] = {
            "waveId": "",
            "mode": "mesh",
            "baseSha256": "",
            "waveDone": False,
            "slices": [],
        }
        raw_http_payloads: list[str] = []

        def _fake_http_json(
            method: str,
            url: str,
            headers: dict[str, str] | None = None,
            body: dict[str, Any] | None = None,
            timeout: int = 15,
        ) -> tuple[int, dict[str, Any]]:
            if body is not None:
                raw_http_payloads.append(json.dumps(body))
            if method == "POST" and url.endswith("/v1/mesh/subagent-spawn"):
                assert body is not None
                job_id = str(body["jobId"])
                rec = {
                    "sliceId": job_id,
                    "kind": "subagent",
                    "role": body.get("role", "destroyer"),
                    "baseSha256": body.get("baseSha256", ""),
                    "writes": body.get("writes") or [],
                    "reads": body.get("reads") or [],
                    "deps": [],
                    "locks": [],
                    "overlayBlobId": body.get("overlayBlobId", ""),
                    "status": "pending",
                    "claimedBy": "",
                    "leaseToken": "",
                    "envelope": body["envelope"],
                    "result": None,
                }
                mesh_state["mode"] = "subagent"
                mesh_state["baseSha256"] = rec["baseSha256"]
                mesh_state["slices"] = [s for s in mesh_state["slices"] if s["sliceId"] != job_id] + [rec]
                return 200, {"ok": True, "jobId": job_id, "status": "pending"}

            if method == "POST" and url.endswith("/v1/mesh/plan-init"):
                assert body is not None
                mesh_state["waveId"] = body["waveId"]
                mesh_state["mode"] = "mesh"
                mesh_state["baseSha256"] = body["baseSha256"]
                mesh_state["waveDone"] = False
                mesh_state["slices"] = [
                    {
                        "sliceId": s["sliceId"],
                        "kind": "slice",
                        "role": s.get("role", "worker"),
                        "deps": s.get("deps") or [],
                        "writes": s.get("writes") or [],
                        "reads": s.get("reads") or [],
                        "locks": s.get("locks") or [],
                        "baseSha256": body["baseSha256"],
                        "overlayBlobId": s.get("overlayBlobId", ""),
                        "status": "pending",
                        "claimedBy": "",
                        "leaseToken": "",
                        "envelope": s["envelope"],
                        "result": None,
                    }
                    for s in body["slices"]
                ]
                return 200, {"ok": True, "waveId": mesh_state["waveId"], "sliceCount": len(mesh_state["slices"])}

            if method == "POST" and url.endswith("/v1/mesh/claim"):
                assert body is not None
                kind_f = body.get("kind", "")
                specific = body.get("sliceId") or body.get("jobId") or ""
                active_writes = [w for s in mesh_state["slices"] if s["status"] == "claimed" for w in s["writes"]]
                for s in mesh_state["slices"]:
                    if specific and s["sliceId"] != specific:
                        continue
                    if s["status"] != "pending":
                        continue
                    if kind_f and s["kind"] != kind_f:
                        continue
                    if any(w in active_writes for w in s["writes"]):
                        return 409, {"ok": False, "claimed": False, "reason": "lease_conflict"}
                    s["status"] = "claimed"
                    s["claimedBy"] = body.get("workerId", "worker")
                    s["leaseToken"] = f"lt_{s['sliceId']}"
                    return 200, {"ok": True, "claimed": True, "slice": s}
                return 200, {"ok": True, "claimed": False, "slice": None}

            if method == "POST" and (url.endswith("/v1/mesh/complete") or url.endswith("/v1/mesh/stage")):
                assert body is not None
                sid = body.get("sliceId") or body.get("jobId")
                for s in mesh_state["slices"]:
                    if s["sliceId"] == sid:
                        if s["baseSha256"] and body.get("baseSha256") != s["baseSha256"]:
                            return 409, {"ok": False, "reason": "base_sha_mismatch"}
                        s["status"] = "staged"
                        s["result"] = {
                            "ok": body.get("ok", True),
                            "workerId": body.get("workerId", ""),
                            "baseSha256": body.get("baseSha256", ""),
                            "verdictLines": body.get("verdictLines", 1),
                            "overlayBlobId": body.get("overlayBlobId", ""),
                            "envelope": body["envelope"],
                        }
                        mesh_state["waveDone"] = all(x["status"] in ("staged", "integrated") for x in mesh_state["slices"])
                        return 200, {"ok": True, "sliceId": sid, "status": "staged", "waveDone": mesh_state["waveDone"]}
                return 404, {"ok": False, "error": "not found"}

            if method == "POST" and url.endswith("/v1/mesh/integrate"):
                assert body is not None
                if mesh_state["baseSha256"] and body.get("baseSha256") != mesh_state["baseSha256"]:
                    return 409, {"ok": False, "reason": "base_sha_mismatch"}
                req_ids = set(body.get("sliceIds") or [])
                integrated = []
                for s in mesh_state["slices"]:
                    if s["status"] == "staged" and (not req_ids or s["sliceId"] in req_ids):
                        s["status"] = "integrated"
                        integrated.append(s["sliceId"])
                if body.get("nextBaseSha256"):
                    mesh_state["baseSha256"] = body["nextBaseSha256"]
                mesh_state["waveDone"] = all(x["status"] in ("staged", "integrated") for x in mesh_state["slices"])
                return 200, {"ok": True, "integratedIds": integrated, "waveDone": mesh_state["waveDone"]}

            if method == "GET" and "/v1/mesh/status" in url:
                pending_subs = sum(1 for s in mesh_state["slices"] if s["kind"] == "subagent" and s["status"] == "pending")
                staged_subs = sum(1 for s in mesh_state["slices"] if s["kind"] == "subagent" and s["status"] == "staged")
                return 200, {
                    "ok": True,
                    "waveId": mesh_state["waveId"],
                    "mode": mesh_state["mode"],
                    "baseSha256": mesh_state["baseSha256"],
                    "waveDone": mesh_state["waveDone"],
                    "pendingSubagents": pending_subs,
                    "stagedSubagents": staged_subs,
                    "slices": mesh_state["slices"],
                }

            return 200, {"ok": True}

        with tempfile.TemporaryDirectory() as td_a, tempfile.TemporaryDirectory() as td_b, tempfile.TemporaryDirectory() as st_dir:
            ws_a = Path(td_a)
            ws_b = Path(td_b)
            for ws in (ws_a, ws_b):
                (ws / "Cavern").mkdir(parents=True)
                (ws / ".agents" / ".flight_recorder").mkdir(parents=True)
                (ws / "Cavern" / "Foo.cs").write_text("public class Foo { public int X = 1; }\n", encoding="utf-8")
                (ws / "Cavern" / "Bar.cs").write_text("public class Bar { public int Y = 2; }\n", encoding="utf-8")
                fr.save_local_baseline(ws / ".agents" / ".flight_recorder", ws)

            # Account A edits Foo.cs locally BEFORE pushing to GitHub master
            unpushed_code = "public class Foo { public int X = 42; // unpushed edit }\n"
            (ws_a / "Cavern" / "Foo.cs").write_text(unpushed_code, encoding="utf-8")

            env_patch = {
                "DFP_AISTUDIO_STATE_DIR": st_dir,
                "DFP_GUARD_STATUS_PATH": str(Path(st_dir) / "guard_status.json"),
                "DFP_DISABLE_DO_HOOK_MIRROR": "1",
            }
            with mock.patch.dict("os.environ", env_patch, clear=False), mock.patch.object(
                proto, "http_json", side_effect=_fake_http_json
            ):
                # 1. Mode 1 On-Demand Cold-Context Subagent: Account A spawns Destroyer job with E2E pre-push overlay
                sp_res = mcoord.spawn_subagent(
                    relay,
                    secret,
                    workspace=ws_a,
                    role="destroyer",
                    prompt="SECRET_DESTROYER_PROMPT: Audit Foo.cs unpushed change.",
                    reads=["Cavern/Foo.cs"],
                    job_id="sub_q3_1",
                )
                self.assertTrue(sp_res["ok"])
                self.assertIn("Cavern/Foo.cs", sp_res["overlayFiles"])
                self.assertIn("PAUSE_AND_SEND_DOT_IN_SECONDARY_ACCOUNT", sp_res["handoffLine"])

                # 2. Account B claims pending subagent job & applies E2E pre-push diff overlay
                wk_res = mcoord.work_pending_subagent(
                    relay,
                    secret,
                    workspace=ws_b,
                    worker_id="account_b",
                )
                self.assertTrue(wk_res["ok"] and wk_res["claimed"])
                self.assertEqual(wk_res["jobId"], "sub_q3_1")
                self.assertEqual((ws_b / "Cavern" / "Foo.cs").read_text(encoding="utf-8"), unpushed_code)

                # 3. Account B posts a 25-line verdict -> clamped to <=20L, and readonly overlay is restored in Account B!
                long_verdict = "\n".join(f"FINDING_{i}|Checked invariant {i}" for i in range(1, 26))
                cp_res = mcoord.complete_subagent(
                    relay,
                    secret,
                    workspace=ws_b,
                    worker_id="account_b",
                    verdict=long_verdict,
                )
                self.assertTrue(cp_res["ok"])
                self.assertLessEqual(cp_res["verdictLines"], 20)
                # Account B readonly workspace restored cleanly back to X = 1
                self.assertIn("X = 1;", (ws_b / "Cavern" / "Foo.cs").read_text(encoding="utf-8"))

                # 4. Account A ingests the <=20L verdict
                ap_res = mcoord.apply_subagent_result(relay, secret, workspace=ws_a, job_id="sub_q3_1")
                self.assertTrue(ap_res["ok"] and ap_res["subagentOk"])
                self.assertEqual(ap_res["verdictLines"], 20)
                self.assertIn("FINDING_1|", ap_res["verdict"])

                # 5. Mode 2 Parallel SLICE_DAG Cooperative Mesh:
                #    Reset Foo.cs in ws_a to clean baseline, init 2 disjoint slices (W64.A on Foo.cs, W64.B on Bar.cs)
                (ws_a / "Cavern" / "Foo.cs").write_text("public class Foo { public int X = 1; }\n", encoding="utf-8")
                pi_res = mcoord.init_mesh_plan(
                    relay,
                    secret,
                    workspace=ws_a,
                    wave_id="W64_MESH",
                    slices_spec=[
                        {
                            "sliceId": "W64.A",
                            "writes": ["Cavern/Foo.cs"],
                            "description": "SECRET_SLICE_A_SPEC",
                        },
                        {
                            "sliceId": "W64.B",
                            "writes": ["Cavern/Bar.cs"],
                            "description": "SECRET_SLICE_B_SPEC",
                        },
                    ],
                )
                self.assertTrue(pi_res["ok"])
                self.assertEqual(pi_res["sliceCount"], 2)

                # Worker B claims W64.A, edits Foo.cs, and stages E2E delta bundle
                cl_a = mcoord.claim_mesh_slice(relay, secret, workspace=ws_b, worker_id="worker_b", slice_id="W64.A")
                self.assertTrue(cl_a["ok"] and cl_a["claimed"])
                (ws_b / "Cavern" / "Foo.cs").write_text("public class Foo { public int X = 999; }\n", encoding="utf-8")
                st_a = mcoord.stage_mesh_slice(
                    relay,
                    secret,
                    workspace=ws_b,
                    worker_id="worker_b",
                    verdict="W64.A|PASS",
                )
                self.assertTrue(st_a["ok"])
                self.assertIn("Cavern/Foo.cs", st_a["stagedFiles"])

                # Single-Integrator Account A integrates staged W64.A into ws_a
                int_res = mcoord.integrate_mesh_wave(relay, secret, workspace=ws_a)
                self.assertTrue(int_res["ok"])
                self.assertEqual(int_res["integratedSlices"], ["W64.A"])
                self.assertIn("X = 999;", (ws_a / "Cavern" / "Foo.cs").read_text(encoding="utf-8"))

                # 6. Kill K4 bounded waiter test: halts after max_idle_ticks <= 4 when W64.B remains unclaimed
                wait_res = mcoord.wait_for_mesh(
                    relay,
                    secret,
                    max_wait_sec=500.0,  # clamped to <=105s
                    poll_interval_sec=0.05,
                    max_idle_ticks=10,  # clamped to <=4
                    sleep_fn=lambda _s: None,
                )
                self.assertTrue(wait_res["ok"])
                self.assertFalse(wait_res["completed"])
                self.assertTrue(wait_res["haltedByKillK4"])
                self.assertEqual(wait_res["idleTicks"], 4)
                self.assertLessEqual(wait_res["maxWaitSec"], 105.0)

                # 7. Kill K3 zero-plaintext check across all wire payloads sent to Cloudflare DO
                all_wire = "\n".join(raw_http_payloads)
                self.assertNotIn("SECRET_DESTROYER_PROMPT", all_wire)
                self.assertNotIn("unpushed edit", all_wire)
                self.assertNotIn("FINDING_1|", all_wire)
                self.assertNotIn("SECRET_SLICE_A_SPEC", all_wire)
                self.assertNotIn("X = 999;", all_wire)

    def test_w65_3_local_transcript_dual_write_mesh_poke_userscript_meta_and_resume_chat_tail(self) -> None:
        import urllib.request
        import flight_recorder as fr

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents" / "agent").mkdir(parents=True)
            (repo / ".agents" / "agent" / "aistudio_cloud_mirror.user.js").write_text(
                "// ==UserScript==\n// @version      1.4.0\n// ==/UserScript==\n",
                encoding="utf-8",
            )
            pair_hex = "ab" * 32
            srv = daemon.start_local_fs_server(pair_hex, repo, host="127.0.0.1", port=0)
            self.assertIsNotNone(srv)
            assert srv is not None
            try:
                port = srv.server_address[1]
                base = f"http://127.0.0.1:{port}"
                key = daemon.derive_local_fs_key(pair_hex)
                headers = {
                    "X-Omni-Local-Key": key,
                    "Content-Type": "application/json",
                    "Origin": "https://aistudio.google.com",
                }

                # 1. /local/userscript/meta returns version 1.4.0 + CORS header for aistudio.google.com
                req_meta = urllib.request.Request(f"{base}/local/userscript/meta", headers=headers)
                with urllib.request.urlopen(req_meta, timeout=5) as resp:
                    self.assertEqual(resp.headers.get("Access-Control-Allow-Origin"), "https://aistudio.google.com")
                    meta_json = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(meta_json["ok"])
                self.assertEqual(meta_json["version"], "1.4.0")

                # 2. /local/transcript/append stores rich thinking + timeline and rejects collapsed thinking downgrade
                conv_id = "ais_test_quota_conv"
                append_1 = {
                    "convId": conv_id,
                    "meta": {"title": "Test Build Chat", "accountSlot": "u0"},
                    "timeline": [
                        {"seq": 1, "tsMs": 1000, "kind": "USER_PROMPT", "label": "Continue W65.3"},
                        {"seq": 2, "tsMs": 1100, "kind": "TOOL_RUN", "label": "Running command: flight_recorder.py"},
                    ],
                    "events": [
                        {
                            "eventId": "dom_turn_0_u",
                            "kind": "turn",
                            "tsMs": 1000,
                            "textChars": 14,
                            "thinkingChars": 0,
                            "replace": True,
                            "payload": {
                                "eventId": "dom_turn_0_u",
                                "role": "user",
                                "kind": "turn",
                                "text": "Continue W65.3",
                                "thinking": "",
                            },
                        },
                        {
                            "eventId": "dom_turn_0_m",
                            "kind": "turn",
                            "tsMs": 1200,
                            "textChars": 45,
                            "thinkingChars": 95,
                            "replace": True,
                            "payload": {
                                "eventId": "dom_turn_0_m",
                                "role": "model",
                                "kind": "turn",
                                "text": "Gemini 4 Argon\nCanceled\nVocê atingiu o limite diário",
                                "thinking": "Detailed mid-turn reasoning before daily quota expired on account u0 (95 chars of live thought).",
                                "tools": ["TOOL_RUN: flight_recorder.py", "TOOL_DONE: flight_recorder.py"],
                                "quotaInterrupted": True,
                            },
                        },
                    ],
                }
                req_app1 = urllib.request.Request(
                    f"{base}/local/transcript/append",
                    data=json.dumps(append_1).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_app1, timeout=5) as resp:
                    r1_json = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(r1_json["ok"])
                self.assertEqual(r1_json["appended"], 2)
                self.assertEqual(r1_json["skippedDowngrades"], 0)

                # Attempt downgrade with shorter collapsed thinking (10 chars < 95 chars) -> must be rejected!
                append_downgrade = {
                    "convId": conv_id,
                    "timeline": [
                        {"seq": 3, "tsMs": 1300, "kind": "TOOL_DONE", "label": "Command completed: flight_recorder.py"},
                    ],
                    "events": [
                        {
                            "eventId": "dom_turn_0_m",
                            "kind": "turn",
                            "tsMs": 1300,
                            "textChars": 45,
                            "thinkingChars": 10,
                            "replace": True,
                            "payload": {
                                "eventId": "dom_turn_0_m",
                                "role": "model",
                                "kind": "turn",
                                "text": "Gemini 4 Argon\nCanceled\nVocê atingiu o limite diário",
                                "thinking": "Collapsed.",
                            },
                        }
                    ],
                }
                req_app2 = urllib.request.Request(
                    f"{base}/local/transcript/append",
                    data=json.dumps(append_downgrade).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_app2, timeout=5) as resp:
                    r2_json = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(r2_json["ok"])
                self.assertEqual(r2_json["skippedDowngrades"], 1)
                self.assertEqual(r2_json["timelineCount"], 3)

                # Pull local transcript and verify 95-char thinking + 3 timeline events were preserved
                req_pull = urllib.request.Request(
                    f"{base}/local/transcript/pull?convId={conv_id}&afterSeq=0",
                    headers=headers,
                )
                with urllib.request.urlopen(req_pull, timeout=5) as resp:
                    pull_json = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(pull_json["ok"])
                model_ev = next(e for e in pull_json["events"] if e["eventId"] == "dom_turn_0_m")
                self.assertIn("Detailed mid-turn reasoning", model_ev["payload"]["thinking"])

                # 3. Verify Flight Recorder _extract_chat_tail_summary & render_resume_packet emit BROWSER_CHAT_TAIL|
                saved_doc = json.loads(
                    (repo / "ai_studio_bridge" / "local_transcripts" / f"{conv_id}.json").read_text(encoding="utf-8")
                )
                chat_tail = fr._extract_chat_tail_summary(
                    conv_id,
                    saved_doc["events"],
                    "termux_local",
                    bool(saved_doc.get("quotaInterrupted")),
                )
                self.assertIsNotNone(chat_tail)
                self.assertTrue(chat_tail["quotaInterrupted"])
                self.assertIn("Continue W65.3", chat_tail["lastUser"])
                self.assertIn("Detailed mid-turn reasoning", chat_tail["lastThoughtTail"])

                fake_resume_report = {
                    "verdict": "CLEAN",
                    "tiersQueried": ["cloud", "local", "termux"],
                    "termuxOnline": True,
                    "githubHead": "1234567890abcdef",
                    "winner": {"tier": "local", "seq": 5, "ts": "2026-04-19T12:00:00Z", "fileCount": 3, "gitHead": "1234567890abcdef", "files": {}},
                    "semantic": {"goal": "W65.3 test", "done": [], "pending": [], "nextStep": "W66"},
                    "driftFiles": [],
                    "missingInWorkspace": [],
                    "browserChatTail": chat_tail,
                }
                rendered_pkt = fr.render_resume_packet(fake_resume_report)
                self.assertIn("BROWSER_CHAT_TAIL|conv=ais_test_quota_conv|src=termux_local|quota_int=1|", rendered_pkt)
                self.assertIn("Continue W65.3", rendered_pkt)

                # 4. Verify /local/mesh/poke & /local/mesh/signals for 2x2 Quad-View & Auto-"." failover
                poke_payload = {
                    "fromSlot": "u0",
                    "targetSlot": "u1",
                    "reason": "QUOTA_FAILOVER",
                    "prompt": ".",
                    "convId": conv_id,
                }
                req_poke = urllib.request.Request(
                    f"{base}/local/mesh/poke",
                    data=json.dumps(poke_payload).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(req_poke, timeout=5) as resp:
                    poke_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(poke_res["ok"])

                req_sig = urllib.request.Request(f"{base}/local/mesh/signals?slot=u1&afterTs=0", headers=headers)
                with urllib.request.urlopen(req_sig, timeout=5) as resp:
                    sig_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(sig_res["ok"])
                self.assertEqual(len(sig_res["signals"]), 1)
                self.assertEqual(sig_res["signals"][0]["reason"], "QUOTA_FAILOVER")
                self.assertEqual(sig_res["signals"][0]["prompt"], ".")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_edge_unframe_extension_crx3_zip_builder_and_loopback_routes(self) -> None:
        import io
        import shutil
        import struct
        import urllib.request
        import zipfile
        import omni_agent_daemon as daemon

        ext_dir = AGENT_DIR / "edge_unframe_ext"
        self.assertTrue((ext_dir / "manifest.json").is_file())
        self.assertTrue((ext_dir / "rules.json").is_file())

        with tempfile.TemporaryDirectory() as td:
            key_path = Path(td) / "test_ext_key.pem"
            pkg = daemon.build_edge_unframe_extension_packages(ext_dir, key_path=key_path)
            self.assertEqual(pkg["version"], "1.0.4")
            self.assertGreater(len(pkg["zipBytes"]), 200)

            # Verify ZIP entries
            with zipfile.ZipFile(io.BytesIO(pkg["zipBytes"]), "r") as zf:
                names = set(zf.namelist())
                self.assertTrue({"manifest.json", "rules.json", "content.js", "popup.html", "popup.js"}.issubset(names))

            # Verify CRX3 binary structure when openssl is present
            if shutil.which("openssl"):
                crx = pkg["crxBytes"]
                self.assertGreater(len(crx), 200)
                self.assertEqual(crx[:4], b"Cr24")
                version, hdr_len = struct.unpack("<II", crx[4:12])
                self.assertEqual(version, 3)
                self.assertGreater(hdr_len, 100)
                # Embedded ZIP starts right after Cr24 header
                embedded_zip = crx[12 + hdr_len :]
                self.assertEqual(embedded_zip[:2], b"PK")
                with zipfile.ZipFile(io.BytesIO(embedded_zip), "r") as zf2:
                    self.assertIn("manifest.json", zf2.namelist())
                ext_id = pkg["extensionId"]
                self.assertEqual(len(ext_id), 32)
                self.assertTrue(all("a" <= ch <= "p" for ch in ext_id))
                self.assertTrue(key_path.is_file())

            # Verify public loopback GET endpoints (/local/edge-ext/*)
            repo_dir = Path(td) / "repo"
            (repo_dir / ".agents" / "agent" / "edge_unframe_ext").mkdir(parents=True)
            for fname in ("manifest.json", "rules.json", "content.js", "popup.html", "popup.js"):
                shutil.copy2(ext_dir / fname, repo_dir / ".agents" / "agent" / "edge_unframe_ext" / fname)

            srv = daemon.start_local_fs_server(self.KEY, repo_dir, host="127.0.0.1", port=0)
            self.assertIsNotNone(srv)
            assert srv is not None
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                with urllib.request.urlopen(f"{base}/local/edge-ext/meta", timeout=5) as resp:
                    meta = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(meta["ok"])
                self.assertEqual(meta["version"], "1.0.4")
                self.assertGreater(meta["zipBytes"], 200)

                with urllib.request.urlopen(f"{base}/local/edge-ext/cavern-aistudio-unframe.zip", timeout=5) as resp_z:
                    zbytes = resp_z.read()
                self.assertEqual(zbytes[:2], b"PK")

                if shutil.which("openssl"):
                    with urllib.request.urlopen(f"{base}/local/edge-ext/cavern-aistudio-unframe.crx", timeout=5) as resp_c:
                        cbytes = resp_c.read()
                    self.assertEqual(cbytes[:4], b"Cr24")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_w66_mesh_init_auto_preflight_and_ship_postflight_gate(self) -> None:
        import argparse
        import io
        from unittest import mock
        import live_sync_watcher as lsw
        import mesh_coordinator as mc
        import omni_agent_client as oac

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            (repo / ".agents" / "scripts").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            # 1. Regression test for mesh_coordinator.init_mesh_plan unpacking parse_blueprint_waves dict
            bp_file = repo / ".agents" / "docs" / "blueprints" / "BP_TEST_MESH.md"
            bp_file.write_text(
                "# BP_TEST_MESH\n"
                "### H1 Atomic Slices\n"
                "SLICE|W99.1|First slice|Pass|`python3 -c pass`\n"
                "SLICE|W99.2|Second slice|Pass|`python3 -c pass`\n"
                "SLICE_DAG|W99.1|deps=none|writes=a.py|reads=none|locks=none|tier=L2\n"
                "SLICE_DAG|W99.2|deps=W99.1|writes=b.py|reads=a.py|locks=none|tier=L2\n",
                encoding="utf-8",
            )
            captured_payload: dict[str, Any] = {}

            def _fake_http_json(method: str, url: str, headers: dict[str, str], payload: dict[str, Any] | None = None, **kwargs: Any) -> tuple[int, dict[str, Any]]:
                captured_payload["url"] = url
                captured_payload["payload"] = payload or {}
                return 200, {"ok": True, "waveId": (payload or {}).get("waveId"), "sliceCount": len((payload or {}).get("slices") or [])}

            with mock.patch.object(mc.proto, "http_json", side_effect=_fake_http_json):
                init_res = mc.init_mesh_plan(
                    "https://relay.example",
                    self.KEY,
                    blueprint_path=bp_file,
                    wave_id="W99",
                    workspace=repo,
                    include_overlay=False,
                )
            self.assertTrue(init_res["ok"], init_res)
            self.assertTrue(captured_payload["url"].endswith("/v1/mesh/plan-init"))
            self.assertEqual(captured_payload["payload"]["waveId"], "W99")
            slice_ids = [s["sliceId"] for s in captured_payload["payload"]["slices"]]
            self.assertEqual(slice_ids, ["W99.1", "W99.2"])

            # 2. live_sync_watcher.seed_auto_preflight_and_symbols seeds turn snapshot + >=400L symbol index
            big_py = repo / "big_engine.py"
            big_py.write_text(
                "\n".join(f"def compute_stage_{i:03d}(val: int) -> int:\n    return val + {i}  # padding_for_size_threshold" for i in range(220)) + "\n",
                encoding="utf-8",
            )
            idx_path = Path(state_td) / "symbol_index.json"
            env = {
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "DFP_AISTUDIO_STATE_DIR": state_td,
                "DFP_TURN_STATE_DIR": state_td,
            }
            seed_res = lsw.seed_auto_preflight_and_symbols(repo, symbol_index_path=idx_path, env=env)
            self.assertTrue(seed_res["ok"], seed_res)
            self.assertTrue(seed_res["snapshot"]["seeded"], seed_res)
            self.assertGreaterEqual(seed_res["symbolIndexFiles"], 1)
            idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
            self.assertIn("big_engine.py", idx_doc["files"])

            # 3. omni_agent_client.cmd_ship Stage 2b blocks push when run_postflight fails (unless --force-bypass-reason)
            fake_budget = mock.MagicMock(returncode=0, stdout="BUDGET_OK", stderr="")
            fake_diff = {"changed": ["big_engine.py"], "deleted": [], "remote_tree": {}, "head_sha": "abc123"}
            fake_pf_fail = {
                "ok": False,
                "status": "FAIL(1)",
                "fails": ["EXTRA_REQUESTS|pending"],
                "warns": [],
            }
            ns = argparse.Namespace(
                workspace=str(repo),
                owner_repo="guumachadooo/Cavern",
                branch="master",
                commit="test ship",
                sync_deletes=False,
                auto_skip_ci=True,
                no_verify=False,
                full_verify=False,
                force_bypass_reason="",
                termux_timeout=5,
                next="next",
                skip_fleet=True,
                skip_termux=True,
            )
            import hookless_compat

            buf = io.StringIO()
            with mock.patch.object(oac.ghdirect, "diff_workspace_against_github", return_value=fake_diff), \
                 mock.patch("subprocess.run", return_value=fake_budget), \
                 mock.patch.object(hookless_compat, "run_postflight", return_value=fake_pf_fail), \
                 mock.patch("sys.stdout", buf):
                rc = oac.cmd_ship(ns)
            self.assertEqual(rc, 1)
            out_obj = json.loads(buf.getvalue())
            self.assertFalse(out_obj["ok"])
            self.assertEqual(out_obj["stage"], "postflight")
            self.assertIn("EXTRA_REQUESTS|pending", out_obj["fails"])

    def test_w66_ship_postflight_non_bypassable_verify_flags_and_watcher_refresh(self) -> None:
        import argparse
        import hashlib
        import inspect
        import io
        import subprocess
        from unittest import mock
        import aistudio_guard_core
        import hookless_compat
        import live_sync_watcher as lsw
        import omni_agent_client as oac
        import repo_federation as rfed

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "scripts").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            big_py = repo / "big_engine.py"
            big_py.write_text(
                "\n".join(
                    f"def compute_stage_{i:03d}(val: int) -> int:\n    return val + {i}  # padding_for_size_threshold"
                    for i in range(220)
                ) + "\n",
                encoding="utf-8",
            )
            idx_path = Path(state_td) / "symbol_index.json"
            guard_path = Path(state_td) / "guard_status.json"
            env_patch = {
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "DFP_AISTUDIO_STATE_DIR": state_td,
                "DFP_GUARD_STATUS_PATH": str(guard_path),
                "DFP_TURN_STATE_DIR": state_td,
                "DFP_SYMBOL_INDEX_PATH": str(idx_path),
            }

            with mock.patch.dict("os.environ", env_patch, clear=False):
                # (a) cmd_ship(no_verify=True) STILL executes run_postflight & blocks on failure
                fake_diff = {"changed": ["big_engine.py"], "deleted": [], "remote_tree": {}, "head_sha": "abc123"}
                fake_pf_fail = {"ok": False, "status": "FAIL(1)", "fails": ["EXTRA_REQUESTS|pending"], "warns": []}
                ns_noverify = argparse.Namespace(
                    workspace=str(repo),
                    owner_repo="guumachadooo/Cavern",
                    branch="master",
                    commit="test ship no-verify",
                    sync_deletes=False,
                    auto_skip_ci=True,
                    no_verify=True,
                    full_verify=False,
                    force_bypass_reason="",
                    no_sync_termux=True,
                    no_close_fr=True,
                    termux_timeout=5,
                    next_step="next",
                    via="auto",
                    url="",
                    pair_secret="",
                    admin_key="",
                    channel="auto",
                    repo="",
                    timeout=30,
                )
                buf_fail = io.StringIO()
                with mock.patch.object(oac.ghdirect, "diff_workspace_against_github", return_value=fake_diff), \
                     mock.patch.object(hookless_compat, "run_postflight", return_value=fake_pf_fail) as m_pf_fail, \
                     mock.patch("sys.stdout", buf_fail):
                    rc_nv = oac.cmd_ship(ns_noverify)
                self.assertEqual(rc_nv, 1)
                m_pf_fail.assert_called_once()
                self.assertEqual(json.loads(buf_fail.getvalue())["stage"], "postflight")

                # force_bypass_reason bypasses run_postflight
                ns_bypass = argparse.Namespace(**vars(ns_noverify))
                ns_bypass.force_bypass_reason = "emergency rollback"
                buf_bypass = io.StringIO()
                with mock.patch.object(oac.ghdirect, "diff_workspace_against_github", return_value=fake_diff), \
                     mock.patch.object(hookless_compat, "run_postflight") as m_pf_skip, \
                     mock.patch.object(
                         oac,
                         "_push_workspace_impl",
                         return_value=(0, {"ok": True, "head": "1234abcd", "changedCount": 1, "deletedCount": 0}),
                     ), \
                     mock.patch.object(rfed, "auto_sync_plugin_fleet", return_value={"ok": True, "pushedAliases": []}), \
                     mock.patch("sys.stdout", buf_bypass):
                    rc_bp = oac.cmd_ship(ns_bypass)
                self.assertEqual(rc_bp, 0)
                m_pf_skip.assert_not_called()

                # (b) Verify flags remain uncleared if Stage 2 (verify_universal.py) fails after Stage 2b
                aistudio_guard_core.evaluate_file_guards(repo, ["big_engine.py"], update_state=True, sync_do=False)
                self.assertTrue(aistudio_guard_core.load_aistudio_state(repo)["needs_verify"])
                self.assertTrue(aistudio_guard_core.read_guard_status(repo)["needs_verify"])

                seen_pf_kwargs: dict[str, Any] = {}

                def _fake_pf_pass(*args: Any, **kwargs: Any) -> dict[str, Any]:
                    seen_pf_kwargs.update(kwargs)
                    return {"ok": True, "status": "PASS", "built": False, "fails": [], "warns": []}

                def _sp_vu_fail(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                    if any("verify_universal.py" in x for x in cmd):
                        return subprocess.CompletedProcess(cmd, 1, stdout="VU_FAIL", stderr="")
                    return subprocess.CompletedProcess(cmd, 0, stdout="OK", stderr="")

                ns_verify = argparse.Namespace(**vars(ns_noverify))
                ns_verify.no_verify = False
                buf_vu_fail = io.StringIO()
                with mock.patch.object(oac.ghdirect, "diff_workspace_against_github", return_value=fake_diff), \
                     mock.patch("subprocess.run", side_effect=_sp_vu_fail), \
                     mock.patch.object(hookless_compat, "run_postflight", side_effect=_fake_pf_pass), \
                     mock.patch("sys.stdout", buf_vu_fail):
                    rc_vu_fail = oac.cmd_ship(ns_verify)
                self.assertEqual(rc_vu_fail, 1)
                self.assertEqual(json.loads(buf_vu_fail.getvalue())["stage"], "verify_universal")
                if "clear_verify_flags" in inspect.signature(hookless_compat.run_postflight).parameters:
                    self.assertIs(seen_pf_kwargs.get("clear_verify_flags"), False)
                self.assertTrue(aistudio_guard_core.load_aistudio_state(repo)["needs_verify"])
                self.assertTrue(aistudio_guard_core.read_guard_status(repo)["needs_verify"])

                # When Stage 2 succeeds, verify flags are cleared
                buf_vu_ok = io.StringIO()
                with mock.patch.object(oac.ghdirect, "diff_workspace_against_github", return_value=fake_diff), \
                     mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["ok"], 0, stdout="OK", stderr="")), \
                     mock.patch.object(hookless_compat, "run_postflight", side_effect=_fake_pf_pass), \
                     mock.patch.object(
                         oac,
                         "_push_workspace_impl",
                         return_value=(0, {"ok": True, "head": "5678efgh", "changedCount": 1, "deletedCount": 0}),
                     ), \
                     mock.patch.object(rfed, "auto_sync_plugin_fleet", return_value={"ok": True, "pushedAliases": []}), \
                     mock.patch("sys.stdout", buf_vu_ok):
                    rc_vu_ok = oac.cmd_ship(ns_verify)
                self.assertEqual(rc_vu_ok, 0)
                self.assertFalse(aistudio_guard_core.load_aistudio_state(repo)["needs_verify"])
                self.assertFalse(aistudio_guard_core.read_guard_status(repo)["needs_verify"])

                # (c) live_sync_watcher.sync_once() refreshes symbol_index + turn snapshot & uses update_guard_status
                seed0 = lsw.seed_auto_preflight_and_symbols(repo)
                self.assertTrue(seed0["ok"])
                snap_file = Path(seed0["snapshot"]["snapshotFile"])
                snap_before = json.loads(snap_file.read_text(encoding="utf-8"))
                sha_before = snap_before["files"]["big_engine.py"]["sha256"]
                idx_before = json.loads(idx_path.read_text(encoding="utf-8"))
                lines_before = idx_before["files"]["big_engine.py"]["lines"]

                watcher = lsw.LiveSyncWatcher(
                    workspace=repo,
                    local_dir=Path(state_td) / "fr",
                    debounce_sec=0.0,
                    use_remote=False,
                    apply_live_mirror=False,
                    enable_github_head_filter=False,
                    enable_remote_rollback_guard=False,
                )
                self.assertFalse(watcher.sync_once(force_immediate=True)["synced"])

                big_py.write_text(
                    big_py.read_text(encoding="utf-8")
                    + "def compute_stage_999_extra(val: int) -> int:\n    return val + 999\n",
                    encoding="utf-8",
                )
                expected_sha = hashlib.sha256(big_py.read_bytes()).hexdigest()
                sync_res = watcher.sync_once(force_immediate=True)
                self.assertTrue(sync_res["synced"], sync_res)

                idx_after = json.loads(idx_path.read_text(encoding="utf-8"))
                self.assertGreater(idx_after["files"]["big_engine.py"]["lines"], lines_before)
                snap_after = json.loads(snap_file.read_text(encoding="utf-8"))
                self.assertNotEqual(snap_after["files"]["big_engine.py"]["sha256"], sha_before)
                self.assertEqual(snap_after["files"]["big_engine.py"]["sha256"], expected_sha)

                big_py.unlink()
                sync_del = watcher.sync_once(force_immediate=True)
                self.assertTrue(sync_del["synced"], sync_del)
                idx_del = json.loads(idx_path.read_text(encoding="utf-8"))
                snap_del = json.loads(snap_file.read_text(encoding="utf-8"))
                self.assertNotIn("big_engine.py", idx_del["files"])
                self.assertNotIn("big_engine.py", snap_del["files"])


if __name__ == "__main__":
    unittest.main(verbosity=2)






