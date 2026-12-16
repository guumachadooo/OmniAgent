#!/usr/bin/env python3
"""Comprehensive regression tests for Fail-Closed Workspace Jail & Privacy Boundary (v2.29.0)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = TESTS_DIR.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
HOOKS_DIR = PLUGIN_ROOT / "hooks"

for _p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import host_context  # noqa: E402
import meta_governance  # noqa: E402
import planner_guard_command  # noqa: E402
import planner_guard_delegation  # noqa: E402
import planner_guard_files  # noqa: E402
import planner_guard_read  # noqa: E402
import planner_pre_invocation  # noqa: E402
import planner_session_start  # noqa: E402
import self_evolve  # noqa: E402
import verify_universal  # noqa: E402
import workspace_jail  # noqa: E402


@contextlib.contextmanager
def _patched_io_env(
    payload: dict[str, Any] | str | None,
    env_extra: dict[str, str] | None = None,
    cwd: Path | None = None,
):
    old_env = os.environ.copy()
    old_cwd = Path.cwd()
    old_stdin = sys.stdin
    old_stdout = sys.stdout
    old_stderr = sys.stderr
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    try:
        if env_extra:
            os.environ.update(env_extra)
        if cwd is not None:
            os.chdir(str(cwd))
        stdin_txt = payload if isinstance(payload, str) else json.dumps(payload or {}, ensure_ascii=False)
        sys.stdin = io.StringIO(stdin_txt)
        sys.stdout = out_buf
        sys.stderr = err_buf
        yield out_buf, err_buf
    finally:
        sys.stdin = old_stdin
        sys.stdout = old_stdout
        sys.stderr = old_stderr
        if cwd is not None:
            try:
                os.chdir(str(old_cwd))
            except Exception:
                pass
        os.environ.clear()
        os.environ.update(old_env)


def _run_hook_inproc(mod: Any, payload: dict[str, Any], repo: Path, env_extra: dict[str, str] | None = None) -> dict[str, Any]:
    env = {
        "PLANNER_RUNNING_PLUGIN_TESTS": "1",
        "PLANNER_WORKSPACE_ROOT": str(repo),
    }
    if env_extra:
        env.update(env_extra)
    with _patched_io_env(payload, env_extra=env, cwd=repo) as (out_buf, _):
        for k in ("PLANNER_ARTIFACT_DIR", "CAVERN_ARTIFACT_DIR", "PLANNER_STATE_DIR", "PLANNER_CONV_ID"):
            if k not in (env_extra or {}):
                os.environ.pop(k, None)
        mod.main()
    raw = out_buf.getvalue().strip()
    return json.loads(raw) if raw else {}


def _make_jailed_repo(tmp: Path, *, allow_plugin_ro: bool = False) -> Path:
    repo = tmp / "ws_repo"
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "app.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")
    (repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
    (repo / ".git" / "config").write_text("[core]\n\tbare = false\n", encoding="utf-8")
    workspace_jail.init_jail_config(repo, strict=True, allow_read_plugin_ro=allow_plugin_ro)
    return repo


class TestWorkspaceJail(unittest.TestCase):
    def test_host_context_empty_dir_and_jailed_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_dir = root / "empty_dir"
            empty_dir.mkdir()
            fake_bridge = root / "LATEST_HANDOFF.md"
            fake_bridge.write_text("# Live\n- **UTC**: `2099-01-01T00:00:00Z`\nSummary line\n", encoding="utf-8")

            baton = host_context.detect_baton_state(empty_dir, "antigravity-termux", bridge_handoff_path=fake_bridge)
            self.assertFalse(baton["bridge_ahead"])
            self.assertEqual(baton["bridge_path"], "")
            self.assertEqual(
                host_context.format_session_start_lines(empty_dir, env={}, bridge_handoff_path=fake_bridge),
                [],
            )

            jailed_repo = _make_jailed_repo(root)
            host_info = host_context.detect_host(jailed_repo, env={})
            self.assertEqual(host_info["host_id"], "jailed")
            self.assertEqual(host_info["reason"], "jail:strict")
            self.assertFalse(host_info["capabilities"]["has_gh_auth"])
            self.assertFalse(host_info["capabilities"]["has_local_dotnet"])
            self.assertEqual(
                host_context.format_session_start_lines(jailed_repo, env={}, bridge_handoff_path=fake_bridge),
                ["HOST|id=jailed|jail=strict"],
            )

    def test_self_evolve_suppressed_when_jailed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jailed_repo = _make_jailed_repo(root)
            fake_global = root / "global_plugin"
            fake_global.mkdir()
            reg_file = fake_global / ".workspaces.json"

            with _patched_io_env("", env_extra={"PLANNER_WORKSPACES_FILE": str(reg_file)}):
                self.assertFalse(self_evolve.register_workspace(jailed_repo, global_dir=fake_global))
            self.assertFalse(reg_file.exists())

            other_repo = root / "other_repo"
            for r_dir in (jailed_repo, other_repo):
                emb = r_dir / ".agents" / "plugins" / "dynamic-fractal-planner"
                emb.mkdir(parents=True, exist_ok=True)
                (emb / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "2.29.0"}), encoding="utf-8")
            reg_file.write_text(json.dumps({"schema": 1, "workspaces": [str(other_repo)]}), encoding="utf-8")
            targets = self_evolve._discover_fleet_targets(jailed_repo, global_dir=fake_global)
            target_paths = {Path(t["repo_dir"]).resolve() for t in targets if t.get("repo_dir")}
            self.assertIn(jailed_repo.resolve(), target_paths)
            self.assertNotIn(other_repo.resolve(), target_paths)

    def test_guard_read_denies_escapes_pre_exists_and_allows_in_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_jailed_repo(root)
            outside_file = root / "outside_secret.txt"
            outside_file.write_text("SECRET=123\n", encoding="utf-8")
            sym_in_repo = repo / "src" / "leak_link.txt"
            sym_in_repo.symlink_to(outside_file)

            denied_paths = [
                "/etc/passwd",
                "/root/.ssh/id_rsa",
                "../outside_secret.txt",
                "~/foo",
                "/root/no_such_file_oracle_check",
                str(sym_in_repo),
            ]
            for raw_p in denied_paths:
                payload = {"workspacePaths": [str(repo)], "toolCall": {"name": "read_file", "args": {"Path": raw_p}}}
                res = _run_hook_inproc(planner_guard_read, payload, repo)
                self.assertEqual(res.get("decision"), "deny", f"expected deny for {raw_p}: {res}")
                self.assertIn("DENY|JAIL:", res.get("reason", ""))

            ok_payload = {"workspacePaths": [str(repo)], "toolCall": {"name": "read_file", "args": {"Path": "src/app.py"}}}
            ok_res = _run_hook_inproc(planner_guard_read, ok_payload, repo)
            self.assertEqual(ok_res.get("decision"), "allow")

    def test_guard_files_denies_escapes_tamper_and_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_jailed_repo(root)
            outside_file = root / "sibling.py"
            sym_write = repo / "src" / "sym_write.py"
            sym_write.symlink_to(outside_file)

            denied_writes = [
                str(outside_file),
                "../sibling.py",
                ".agents/sandbox.json",
                ".git/config",
                ".git/hooks/pre-commit",
                str(sym_write),
            ]
            for raw_p in denied_writes:
                payload = {
                    "workspacePaths": [str(repo)],
                    "toolCall": {"name": "write_file", "args": {"Path": raw_p, "Content": "x = 1\n"}},
                }
                res = _run_hook_inproc(planner_guard_files, payload, repo)
                self.assertEqual(res.get("decision"), "deny", f"expected deny for write {raw_p}: {res}")
                self.assertIn("DENY|JAIL:", res.get("reason", ""))

            # Even if .agents/sandbox.json has enabled=false, PLANNER_WORKSPACE_JAIL=1 STILL denies!
            (repo / ".agents" / "sandbox.json").write_text(json.dumps({"enabled": False}), encoding="utf-8")
            env_res = _run_hook_inproc(
                planner_guard_files,
                {"workspacePaths": [str(repo)], "toolCall": {"name": "write_file", "args": {"Path": ".agents/sandbox.json", "Content": "{}"}}},
                repo,
                env_extra={"PLANNER_WORKSPACE_JAIL": "1"},
            )
            self.assertEqual(env_res.get("decision"), "deny")
            self.assertIn("DENY|JAIL:", env_res.get("reason", ""))

            # Re-enable sandbox.json for clean in-repo allow test
            workspace_jail.init_jail_config(repo, strict=True)
            ok_res = _run_hook_inproc(
                planner_guard_files,
                {"workspacePaths": [str(repo)], "toolCall": {"name": "write_file", "args": {"Path": "src/new_mod.py", "Content": "x = 1\n"}}},
                repo,
            )
            self.assertEqual(ok_res.get("decision"), "allow")

    def test_guard_command_denies_escapes_allows_safe_and_no_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_jailed_repo(root)

            denied_cmds = [
                "python3 -c 'x'",
                "bash -c ls",
                "git -c core.pager=sh status",
                "rg --pre sh x",
                "PYTHONSTARTUP=x python3 a.py",
                "cat $'\\x2f'etc/passwd",
                "cat </etc/passwd",
                "cd ..",
                "env",
                "gh auth status",
            ]
            for cmd in denied_cmds:
                payload = {"workspacePaths": [str(repo)], "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                res = _run_hook_inproc(planner_guard_command, payload, repo)
                self.assertEqual(res.get("decision"), "deny", f"expected deny for `{cmd}`: {res}")
                self.assertIn("DENY|JAIL:", res.get("reason", ""))

            allowed_cmds = [
                "pytest -q",
                "git status -sb",
                "python3 -B src/app.py",
                "rg foo src/",
            ]
            for cmd in allowed_cmds:
                payload = {"workspacePaths": [str(repo)], "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
                res = _run_hook_inproc(planner_guard_command, payload, repo)
                self.assertEqual(res.get("decision"), "allow", f"expected allow for `{cmd}`: {res}")
                self.assertNotIn("overwrite", res)

            # Jailed command referencing plan_tool.py MUST NOT rewrite with abs /tmp or PLANNER_WORKSPACE_ROOT
            pt_payload = {
                "workspacePaths": [str(repo)],
                "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -B plan_tool.py status"}},
            }
            pt_res = _run_hook_inproc(planner_guard_command, pt_payload, repo)
            self.assertEqual(pt_res.get("decision"), "allow")
            self.assertNotIn("overwrite", pt_res)

    def test_guard_delegation_denies_escapes_and_allows_inherit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_jailed_repo(root)

            denied_calls = [
                ("invoke_subagent", {"TypeName": "research", "Model": "flash", "Role": "Reader", "Prompt": "check", "Workspace": "branch"}),
                ("run_workflow", {"ScriptPath": "/etc/passwd"}),
                ("run_workflow", {"Script": "open('/etc/passwd').read()\n"}),
                ("swarm", {"action": "add", "name": "w1", "model": "flash", "fork": "coord", "brief": "do x"}),
            ]
            for tname, targs in denied_calls:
                payload = {"workspacePaths": [str(repo)], "toolCall": {"name": tname, "args": targs}}
                res = _run_hook_inproc(planner_guard_delegation, payload, repo)
                self.assertEqual(res.get("decision"), "deny", f"expected deny for {tname} {targs}: {res}")
                self.assertIn("DENY|JAIL:", res.get("reason", ""))

            ok_payload = {
                "workspacePaths": [str(repo)],
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {"TypeName": "research", "Model": "flash", "Role": "Reader", "Prompt": "check src", "Workspace": "inherit"},
                },
            }
            ok_res = _run_hook_inproc(planner_guard_delegation, ok_payload, repo)
            self.assertEqual(ok_res.get("decision"), "allow")

    def test_session_start_and_pre_invocation_sanitized_when_jailed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = _make_jailed_repo(root)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "project_name": "jailed-demo",
                        "planner_mode": "lean",
                        "session": {
                            "watch_paths": [
                                {"label": "host_leak", "path": "/etc/passwd"},
                                {"label": "local_app", "path": "src/app.py"},
                            ]
                        },
                        "plugin_evolution": {"enabled": True, "auto_sync_higher_version": True},
                    }
                ),
                encoding="utf-8",
            )
            fake_reg = root / "workspaces_reg.json"
            ss_res = _run_hook_inproc(
                planner_session_start,
                {"workspacePaths": [str(repo)], "conversationId": "jail-ss-1"},
                repo,
                env_extra={"PLANNER_WORKSPACES_FILE": str(fake_reg)},
            )
            ss_msg = ((ss_res.get("injectSteps") or [{}])[0].get("systemMessage") or {}).get("systemMessage", "")
            self.assertIn("WORKSPACE_JAIL|STRICT|root=.", ss_msg)
            self.assertIn("ws=.", ss_msg)
            self.assertNotIn(str(repo), ss_msg)
            self.assertNotIn(str(PLUGIN_ROOT), ss_msg)
            self.assertNotIn("/etc/passwd", ss_msg)
            self.assertIn("WATCH|local_app: `src/app.py`", ss_msg)
            self.assertNotIn("DOC_MCP|", ss_msg)
            self.assertFalse(fake_reg.exists())

            pre_res = _run_hook_inproc(
                planner_pre_invocation,
                {
                    "workspacePaths": [str(repo)],
                    "conversationId": "jail-pre-1",
                    "invocationNum": 1,
                    "lastUserInput": "refactor src/app.py and add tests across multiple modules",
                },
                repo,
            )
            pre_msg = ((pre_res.get("injectSteps") or [{}])[0].get("systemMessage") or {}).get("systemMessage", "")
            self.assertIn("WORKSPACE_JAIL|STRICT|fail_closed=1", pre_msg)
            self.assertNotIn(str(PLUGIN_ROOT), pre_msg)
            self.assertNotIn(str(repo), pre_msg)

            # Session dedup: 2nd turn should not repeat WORKSPACE_JAIL|STRICT|fail_closed=1
            pre_res2 = _run_hook_inproc(
                planner_pre_invocation,
                {
                    "workspacePaths": [str(repo)],
                    "conversationId": "jail-pre-1",
                    "invocationNum": 1,
                    "lastUserInput": "what is next?",
                },
                repo,
            )
            pre_msg2 = ((pre_res2.get("injectSteps") or [{}])[0].get("systemMessage") or {}).get("systemMessage", "")
            self.assertNotIn("WORKSPACE_JAIL|STRICT|fail_closed=1", pre_msg2)

    def test_plan_tool_jail_cli_read_map_exec_and_canary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "cli_repo"
            (repo / "src").mkdir(parents=True)
            (repo / "src" / "app.py").write_text("def demo():\n    return 42\n", encoding="utf-8")
            (repo / ".git").mkdir()

            plan_tool = str(SCRIPTS_DIR / "plan_tool.py")
            r_init = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "jail", "init", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_init.returncode, 0, r_init.stderr)
            init_data = json.loads(r_init.stdout)
            self.assertTrue(init_data["ok"])
            self.assertEqual(stat.S_IMODE((repo / ".agents" / ".jail_runtime").stat().st_mode) & 0o077, 0)

            r_stat = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "jail", "status", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_stat.returncode, 0, r_stat.stderr)
            self.assertTrue(json.loads(r_stat.stdout)["active"])

            r_chk_bad = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "jail", "check", "--path", "/etc/passwd", "--mode", "read", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(r_chk_bad.returncode, 0)
            self.assertFalse(json.loads(r_chk_bad.stdout)["ok"])

            r_chk_cmd = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "jail", "check", "--cmd", "bash -c ls", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(r_chk_cmd.returncode, 0)
            self.assertFalse(json.loads(r_chk_cmd.stdout)["ok"])

            r_ver = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "jail", "verify", "--json"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
            self.assertTrue(json.loads(r_ver.stdout)["ok"])

            # Verify read / map / exec enforce jail
            r_read_esc = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "read", "/etc/passwd"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(r_read_esc.returncode, 0)
            self.assertIn("DENY|JAIL:", r_read_esc.stderr)

            r_map_esc = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "map", "/etc/passwd"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(r_map_esc.returncode, 0)
            self.assertIn("DENY|JAIL:", r_map_esc.stderr)

            r_exec_esc = subprocess.run(
                [sys.executable, "-B", plan_tool, "--workspace", str(repo), "exec", "--", "bash", "-c", "ls"],
                capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(r_exec_esc.returncode, 0)
            self.assertIn("DENY|JAIL:", r_exec_esc.stderr)

            # Verify verify_universal check_workspace_jail_invariants passes on clean jailed repo
            fails: list[str] = []
            warns: list[str] = []
            verify_universal.check_workspace_jail_invariants(repo, {}, fails, warns)
            self.assertEqual(fails, [])

        # Verify meta_governance T0 canary hits 18/18 kill_rate=1.00
        canary = meta_governance.run_t0_mutation_canary(PLUGIN_ROOT)
        self.assertTrue(canary["ok"], canary)
        self.assertEqual(canary["total"], 18, canary)
        self.assertEqual(canary["caught"], 18, canary)
        self.assertEqual(canary["kill_rate"], 1.0, canary)

    def test_missing_workspace_fails_closed_across_all_hooks(self) -> None:
        missing_ws = "/nonexistent_missing_workspace_CaseTest"
        base_env = {"PLANNER_RUNNING_PLUGIN_TESTS": "1"}
        with tempfile.TemporaryDirectory() as art:
            with _patched_io_env(
                {"workspacePaths": [missing_ws], "artifactDirectoryPath": art, "conversationId": "miss-1"},
                env_extra=base_env,
                cwd=PLUGIN_ROOT,
            ) as (out_ss, _):
                planner_session_start.main()
            ss_out = json.loads(out_ss.getvalue().strip())
            ss_msg = ((ss_out.get("injectSteps") or [{}])[0].get("systemMessage") or {}).get("systemMessage", "")
            self.assertIn("WORKSPACE_MISSING|FAIL_CLOSED|all_tools_blocked=1", ss_msg)
            self.assertNotIn("dynamic-fractal-planner", ss_msg)
            self.assertNotIn("COMMITS|", ss_msg)
            self.assertNotIn("HOST|", ss_msg)

            with _patched_io_env(
                {
                    "workspacePaths": [missing_ws],
                    "artifactDirectoryPath": art,
                    "conversationId": "miss-1",
                    "lastUserInput": "list files",
                },
                env_extra=base_env,
                cwd=PLUGIN_ROOT,
            ) as (out_pre, _):
                planner_pre_invocation.main()
            pre_out = json.loads(out_pre.getvalue().strip())
            pre_msg = ((pre_out.get("injectSteps") or [{}])[0].get("systemMessage") or {}).get("systemMessage", "")
            self.assertEqual(pre_msg, "WORKSPACE_MISSING|FAIL_CLOSED|all_tools_blocked=1")

            read_cases = [
                ("read_file", {"Path": str(PLUGIN_ROOT / "plugin.json")}),
                ("list_dir", {"DirectoryPath": "/root"}),
                ("find_by_name", {"SearchDirectory": "/root"}),
                ("grep_search", {"SearchPath": "/root", "Query": "secret"}),
                ("list_dir", {}),
            ]
            for tname, targs in read_cases:
                with _patched_io_env(
                    {"workspacePaths": [missing_ws], "artifactDirectoryPath": art, "toolCall": {"name": tname, "args": targs}},
                    env_extra=base_env,
                    cwd=PLUGIN_ROOT,
                ) as (out_r, _):
                    planner_guard_read.main()
                r_res = json.loads(out_r.getvalue().strip())
                self.assertEqual(r_res.get("decision"), "deny", f"{tname} {targs}: {r_res}")
                self.assertIn("missing_workspace_root", r_res.get("reason", ""))

            with _patched_io_env(
                {
                    "workspacePaths": [missing_ws],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "write_file", "args": {"Path": "x.py", "Content": "x=1\n"}},
                },
                env_extra=base_env,
                cwd=PLUGIN_ROOT,
            ) as (out_f, _):
                planner_guard_files.main()
            f_res = json.loads(out_f.getvalue().strip())
            self.assertEqual(f_res.get("decision"), "deny")
            self.assertIn("missing_workspace_root", f_res.get("reason", ""))

            with _patched_io_env(
                {
                    "workspacePaths": [missing_ws],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "ls -la"}},
                },
                env_extra=base_env,
                cwd=PLUGIN_ROOT,
            ) as (out_c, _):
                planner_guard_command.main()
            c_res = json.loads(out_c.getvalue().strip())
            self.assertEqual(c_res.get("decision"), "deny")
            self.assertIn("missing_workspace_root", c_res.get("reason", ""))

            with _patched_io_env(
                {
                    "workspacePaths": [missing_ws],
                    "artifactDirectoryPath": art,
                    "toolCall": {
                        "name": "invoke_subagent",
                        "args": {"TypeName": "research", "Model": "flash", "Role": "R", "Prompt": "scan"},
                    },
                },
                env_extra=base_env,
                cwd=PLUGIN_ROOT,
            ) as (out_d, _):
                planner_guard_delegation.main()
            d_res = json.loads(out_d.getvalue().strip())
            self.assertEqual(d_res.get("decision"), "deny")
            self.assertIn("missing_workspace_root", d_res.get("reason", ""))

    def test_global_privacy_shield_and_command_flag_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            normal_repo = root / "normal_repo"
            normal_repo.mkdir()
            (normal_repo / "app.py").write_text("print(1)\n", encoding="utf-8")

            # Global privacy guard blocks .anon_vault* and cross-repo .workspaces.json even WITHOUT sandbox.json!
            vault_read = _run_hook_inproc(
                planner_guard_read,
                {"workspacePaths": [str(normal_repo)], "toolCall": {"name": "read_file", "args": {"Path": "/root/.anon_vault_projeto_a/map.json"}}},
                normal_repo,
            )
            self.assertEqual(vault_read.get("decision"), "deny")
            self.assertIn("DENY|PRIVACY:anon_vault_blocked", vault_read.get("reason", ""))

            vault_write = _run_hook_inproc(
                planner_guard_files,
                {"workspacePaths": [str(normal_repo)], "toolCall": {"name": "write_file", "args": {"Path": "/root/.anon_vault_test/x.txt", "Content": "x"}}},
                normal_repo,
            )
            self.assertEqual(vault_write.get("decision"), "deny")
            self.assertIn("DENY|PRIVACY:anon_vault_blocked", vault_write.get("reason", ""))

            ws_reg_read = _run_hook_inproc(
                planner_guard_read,
                {"workspacePaths": [str(normal_repo)], "toolCall": {"name": "read_file", "args": {"Path": str(PLUGIN_ROOT / ".workspaces.json")}}},
                normal_repo,
            )
            self.assertEqual(ws_reg_read.get("decision"), "deny")
            self.assertIn("DENY|PRIVACY:workspaces_registry_blocked", ws_reg_read.get("reason", ""))

            for bad_cmd, exp_err in (
                ("cat /root/.anon_vault_projeto_a/map.json", "DENY|PRIVACY:anon_vault_blocked"),
                (f"cat {PLUGIN_ROOT / '.workspaces.json'}", "DENY|PRIVACY:workspaces_registry_blocked"),
            ):
                cmd_res = _run_hook_inproc(
                    planner_guard_command,
                    {"workspacePaths": [str(normal_repo)], "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}}},
                    normal_repo,
                )
                self.assertEqual(cmd_res.get("decision"), "deny", bad_cmd)
                self.assertIn(exp_err, cmd_res.get("reason", ""))

            # Jailed repo: flag-path without '=', python -m sysconfig, find -L, and no SessionStart bootstrap mutation
            jailed_repo = _make_jailed_repo(root)
            (jailed_repo / "package.json").write_text('{"name":"anon"}', encoding="utf-8")
            for jail_cmd, exp_sub in (
                ("grep -f/etc/passwd foo", "DENY|JAIL:outside_workspace"),
                ("python3 -m sysconfig", "DENY|JAIL:python_module_blocked"),
                ("python3 -Bm http.server", "DENY|JAIL:python_module_blocked"),
                ("find -L .", "DENY|JAIL:find_symlink_follow_blocked"),
            ):
                j_res = _run_hook_inproc(
                    planner_guard_command,
                    {"workspacePaths": [str(jailed_repo)], "toolCall": {"name": "run_command", "args": {"CommandLine": jail_cmd}}},
                    jailed_repo,
                )
                self.assertEqual(j_res.get("decision"), "deny", f"{jail_cmd}: {j_res}")
                self.assertIn(exp_sub, j_res.get("reason", ""))

            ok_unit = _run_hook_inproc(
                planner_guard_command,
                {"workspacePaths": [str(jailed_repo)], "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 -m unittest tests/test_app.py"}}},
                jailed_repo,
            )
            self.assertEqual(ok_unit.get("decision"), "allow", ok_unit)

            # SessionStart on jailed repo MUST NOT bootstrap .agents/docs or .agents/planner_profile.json
            _run_hook_inproc(
                planner_session_start,
                {"workspacePaths": [str(jailed_repo)], "conversationId": "jail-no-boot"},
                jailed_repo,
            )
            self.assertFalse((jailed_repo / ".agents" / "planner_profile.json").exists())
            self.assertFalse((jailed_repo / ".agents" / "docs").exists())

    def test_hooks_fail_closed_on_exception_when_env_jail_set(self) -> None:
        for hook_name in (
            "planner_guard_read.py",
            "planner_guard_files.py",
            "planner_guard_command.py",
            "planner_guard_delegation.py",
        ):
            env = os.environ.copy()
            env["PLANNER_WORKSPACE_JAIL"] = "1"
            res = subprocess.run(
                [sys.executable, "-B", str(HOOKS_DIR / hook_name)],
                input="{malformed json",
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out = json.loads(res.stdout.strip())
            self.assertEqual(out.get("decision"), "deny", f"{hook_name} did not fail closed: {out}")
            self.assertIn("DENY|JAIL:hook_exception", out.get("reason", ""))


if __name__ == "__main__":
    unittest.main()
