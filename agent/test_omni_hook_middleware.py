#!/usr/bin/env python3
"""Unit tests for deterministic server-side Dynamic Fractal Planner hook middleware."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import omni_hook_middleware as hm
import omni_agent_daemon as daemon_mod


PLUGIN_CANDIDATE = Path("/root/.gemini/antigravity/scratch/dynamic-fractal-planner")


def _make_temp_repo(tmp_dir: str) -> Path:
    repo = Path(tmp_dir) / "sample_repo"
    (repo / ".agents").mkdir(parents=True, exist_ok=True)
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    profile = {
        "schema_version": 5,
        "plugin_version": "2.28.3",
        "project_name": "SampleTestRepo",
        "code_extensions": [".py", ".cs"],
        "build_extensions": [".cs"],
        "verify_command": "dotnet build",
        "file_guards": [],
        "command_guards": [
            {
                "id": "block-force-push",
                "match_regex": r"git\s+push\b",
                "forbid_args_regex": r"--force",
                "reason": "DENY|force-push is forbidden by policy.",
            }
        ],
        "diff_rules": [],
    }
    (repo / ".agents" / "planner_profile.json").write_text(json.dumps(profile), encoding="utf-8")
    return repo


class OmniHookMiddlewareTests(unittest.TestCase):
    def test_plugin_discovery_finds_real_plugin(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        root, ver = hm.resolve_fractal_plugin_root(PLUGIN_CANDIDATE)
        self.assertIsNotNone(root)
        self.assertTrue((root / "hooks" / "planner_guard_files.py").is_file())
        self.assertRegex(ver, r"^\d+\.\d+\.\d+")

    def test_pre_tool_blocks_secret_or_merge_conflict_before_disk_write(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        with tempfile.TemporaryDirectory() as td:
            repo = _make_temp_repo(td)
            d = daemon_mod.OmniAgentDaemon(
                relay_url="https://example.workers.dev",
                pair_secret_hex="0123456789abcdef" * 4,
                repo_path=repo,
                security_mode="trusted",
            )
            target = repo / "app.py"
            res = d.handle_command({
                "cmd": "file_write",
                "args": {
                    "path": str(target),
                    "content": "<<<<<<< HEAD\nx = 1\n=======\nx = 2\n>>>>>>> main\n",
                    "conversationId": "test-hook-block-1",
                },
            })
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("hookBlocked"))
            self.assertEqual(res.get("hook"), "planner_guard_files.py")
            self.assertFalse(target.exists(), "Blocked file_write must NEVER write to disk")

    def test_pre_tool_blocks_declarative_command_guard(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        with tempfile.TemporaryDirectory() as td:
            repo = _make_temp_repo(td)
            d = daemon_mod.OmniAgentDaemon(
                relay_url="https://example.workers.dev",
                pair_secret_hex="0123456789abcdef" * 4,
                repo_path=repo,
                security_mode="trusted",
            )
            marker = repo / "should_not_exist.txt"
            res = d.handle_command({
                "cmd": "shell_exec",
                "args": {
                    "command": f"git push --force origin main && touch {marker}",
                    "cwd": str(repo),
                    "conversationId": "test-hook-cmd-1",
                },
            })
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("hookBlocked"))
            self.assertEqual(res.get("hook"), "planner_guard_command.py")
            self.assertFalse(marker.exists(), "Blocked shell_exec must NEVER execute")

    def test_file_edit_sets_needs_verify_and_blocks_stop_gate(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        with tempfile.TemporaryDirectory() as td:
            repo = _make_temp_repo(td)
            target = repo / "mod.py"
            target.write_text("VALUE = 1\n", encoding="utf-8")
            d = daemon_mod.OmniAgentDaemon(
                relay_url="https://example.workers.dev",
                pair_secret_hex="0123456789abcdef" * 4,
                repo_path=repo,
                security_mode="trusted",
            )
            conv_id = "test-hook-edit-1"
            res = d.handle_command({
                "cmd": "file_edit",
                "args": {
                    "path": str(target),
                    "targetContent": "VALUE = 1",
                    "replacementContent": "VALUE = 2",
                    "conversationId": conv_id,
                },
            })
            self.assertTrue(res["ok"], res)
            self.assertEqual(target.read_text(encoding="utf-8"), "VALUE = 2\n")
            self.assertTrue(res.get("hookState", {}).get("needsVerify"))

            # hook_status must reflect needsVerify=True
            st = d.handle_command({"cmd": "hook_status", "args": {"conversationId": conv_id}})
            self.assertTrue(st["ok"])
            self.assertTrue(st["enforced"])
            self.assertTrue(st["hookState"]["needsVerify"])

            # hook_stop must deterministically fire when unverified edits exist
            self.assertGreaterEqual(st["hookState"]["editedCount"], 1)
            self.assertIn("mod.py", st["hookState"]["editedFiles"])
            # Editing compiled .cs code sets needs_build=True -> planner_stop.py MUST emit decision=continue & block stop!
            cs_target = repo / "Engine.cs"
            cs_target.write_text("class Engine { int X = 1; }\n", encoding="utf-8")
            cs_conv = "test-hook-stop-block-cs"
            cs_edit = d.handle_command({
                "cmd": "file_edit",
                "args": {
                    "path": str(cs_target),
                    "targetContent": "int X = 1;",
                    "replacementContent": "int X = 2;",
                    "conversationId": cs_conv,
                },
            })
            self.assertTrue(cs_edit["ok"], cs_edit)
            self.assertTrue(cs_edit.get("hookState", {}).get("needsBuild"))
            stop_res = d.handle_command({"cmd": "hook_stop", "args": {"conversationId": cs_conv}})
            self.assertEqual(stop_res.get("hook"), "planner_stop.py")
            self.assertEqual(stop_res.get("raw", {}).get("decision"), "continue")
            self.assertFalse(stop_res.get("ok"), f"Expected stop block on needsBuild, got: {stop_res}")
            self.assertTrue(stop_res.get("hookBlocked"), f"Expected hookBlocked=True, got: {stop_res}")

            # Non-unique targetContent must fail cleanly
            target.write_text("x = 1\nx = 1\n", encoding="utf-8")
            dup = d.handle_command({
                "cmd": "file_edit",
                "args": {
                    "path": str(target),
                    "targetContent": "x = 1",
                    "replacementContent": "x = 2",
                    "conversationId": conv_id,
                },
            })
            self.assertFalse(dup["ok"])
            self.assertIn("matched 2 times", dup.get("error", ""))

    def test_git_apply_bundle_blocks_bad_file_atomically(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        with tempfile.TemporaryDirectory() as td:
            repo = _make_temp_repo(td)
            d = daemon_mod.OmniAgentDaemon(
                relay_url="https://example.workers.dev",
                pair_secret_hex="0123456789abcdef" * 4,
                repo_path=repo,
                security_mode="trusted",
            )
            bundle = {
                "files": {
                    "good.py": {"content": "ok = True\n"},
                    "bad.py": {"content": "<<<<<<< HEAD\na=1\n=======\na=2\n>>>>>>> main\n"},
                },
                "deleted": [],
            }
            res = d.handle_command({
                "cmd": "git_apply_bundle",
                "args": {"bundle": bundle, "conversationId": "test-bundle-1"},
            })
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("hookBlocked"))
            self.assertEqual(res.get("blockedPath"), "bad.py")
            self.assertFalse((repo / "good.py").exists(), "Bundle abort must be atomic before writing good.py")
            self.assertFalse((repo / "bad.py").exists())

    def test_file_read_slice_passes_guard_and_returns_exact_lines(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        with tempfile.TemporaryDirectory() as td:
            repo = _make_temp_repo(td)
            big = repo / "big_module.py"
            big.write_text("\n".join(f"LINE_{i} = {i}" for i in range(1, 521)) + "\n", encoding="utf-8")
            d = daemon_mod.OmniAgentDaemon(
                relay_url="https://example.workers.dev",
                pair_secret_hex="0123456789abcdef" * 4,
                repo_path=repo,
                security_mode="trusted",
            )
            conv_id = "test-hook-read-slice-1"
            # Full unsliced read of >400L code file should be blocked by read-budget guard
            full_res = d.handle_command({"cmd": "file_read", "args": {"path": str(big), "conversationId": conv_id}})
            self.assertFalse(full_res["ok"])
            self.assertTrue(full_res.get("hookBlocked"))
            self.assertEqual(full_res.get("hook"), "planner_guard_read.py")
            # Sliced read with startLine/endLine must pass guard AND return exact lines
            slice_res = d.handle_command({
                "cmd": "file_read",
                "args": {"path": "big_module.py", "startLine": 10, "endLine": 12, "conversationId": conv_id},
            })
            self.assertTrue(slice_res["ok"], slice_res)
            self.assertEqual(slice_res.get("totalLines"), 520)
            self.assertEqual(slice_res.get("startLine"), 10)
            self.assertEqual(slice_res.get("endLine"), 12)
            self.assertEqual(slice_res.get("content"), "LINE_10 = 10\nLINE_11 = 11\nLINE_12 = 12")

    def test_relative_path_resolves_against_repo_path_not_cwd(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        with tempfile.TemporaryDirectory() as td:
            repo_a = _make_temp_repo(td + "/a")
            repo_b = _make_temp_repo(td + "/b")
            d = daemon_mod.OmniAgentDaemon(
                relay_url="https://example.workers.dev",
                pair_secret_hex="0123456789abcdef" * 4,
                repo_path=repo_a,
                security_mode="trusted",
            )
            w = d.handle_command({
                "cmd": "file_write",
                "args": {"repoPath": str(repo_b), "path": "pkg/hello.py", "content": "X = 1\n", "conversationId": "test-rel-1"},
            })
            self.assertTrue(w["ok"], w)
            self.assertTrue((repo_b / "pkg" / "hello.py").is_file())
            self.assertFalse((repo_a / "pkg" / "hello.py").exists())
            e = d.handle_command({
                "cmd": "file_edit",
                "args": {
                    "repoPath": str(repo_b),
                    "path": "pkg/hello.py",
                    "targetContent": "X = 1",
                    "replacementContent": "X = 42",
                    "conversationId": "test-rel-1",
                },
            })
            self.assertTrue(e["ok"], e)
            self.assertEqual((repo_b / "pkg" / "hello.py").read_text(encoding="utf-8"), "X = 42\n")

    def test_infer_effective_repo_detects_git_c_and_cd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo_a = _make_temp_repo(td + "/a")
            repo_b = _make_temp_repo(td + "/b")
            eff1 = hm.infer_effective_repo(repo_a, {"command": f"git -C {repo_b} status -sb"})
            self.assertEqual(eff1, repo_b.resolve())
            eff2 = hm.infer_effective_repo(repo_a, {"command": f"cd {repo_b} && ls"})
            self.assertEqual(eff2, repo_b.resolve())
            # Explicit cwd must take precedence over command hints
            eff3 = hm.infer_effective_repo(repo_a, {"cwd": str(repo_a), "command": f"git -C {repo_b} status"})
            self.assertEqual(eff3, repo_a.resolve())

    def test_post_tool_forwards_camel_case_exit_code(self) -> None:
        if not PLUGIN_CANDIDATE.is_dir():
            self.skipTest("dynamic-fractal-planner not present on host")
        with tempfile.TemporaryDirectory() as td:
            repo = _make_temp_repo(td)
            conv_id = "test-hook-ec-1"
            hm.run_post_tool_hooks(
                "shell_exec",
                {"command": "pytest -q", "cwd": str(repo), "conversationId": conv_id},
                repo,
                {"ok": False, "exitCode": 2, "stderr": "1 failed"},
            )
            state_path = Path(f"/tmp/.agy_planner_{conv_id}/scratch/.hook_state.json")
            self.assertTrue(state_path.is_file())
            st = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(int(st.get("same_cmd_fails") or 0), 1)


if __name__ == "__main__":
    unittest.main()
