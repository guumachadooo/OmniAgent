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
            stop_res = d.handle_command({"cmd": "hook_stop", "args": {"conversationId": conv_id}})
            self.assertEqual(stop_res.get("hook"), "planner_stop.py")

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


if __name__ == "__main__":
    unittest.main()
