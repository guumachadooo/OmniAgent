#!/usr/bin/env python3
"""Comprehensive regression suite for Dynamic Fractal Planner v3.

Supports:
  --fast : Single-process in-memory execution (<5s on Termux ARM64 PRoot)
  --full : Full subprocess integration execution (default)
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import copy
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = TESTS_DIR.parent
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"
HOOKS_DIR = PLUGIN_ROOT / "hooks"
FIXTURES_DIR = TESTS_DIR / "fixtures"

for p in (str(SCRIPTS_DIR), str(HOOKS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import blueprint_engine  # noqa: E402
import complexity_triage  # noqa: E402
import log_digest  # noqa: E402
import model_mode_cache  # noqa: E402
import planner_state  # noqa: E402
import plugin_diagnostics  # noqa: E402
import repo_map  # noqa: E402
import schema_migrations  # noqa: E402
import verify_universal  # noqa: E402

FAST_MODE = False
_MOD_CACHE: dict[str, Any] = {}


def _load_mod(path: Path) -> Any:
    key = str(path)
    if key in _MOD_CACHE:
        return _MOD_CACHE[key]
    spec = importlib.util.spec_from_file_location(f"_dyn_{path.stem}", str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _MOD_CACHE[key] = mod
    return mod


@contextlib.contextmanager
def _patched_env(env_extra: dict[str, str] | None, cwd: Path | None = None, stdin_txt: str | None = None):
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
        sys.stdin = io.StringIO(stdin_txt or "")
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


def run_hook(
    script_name: str,
    payload: dict[str, Any],
    env_extra: dict[str, str] | None = None,
    extra_args: list[str] | None = None,
) -> tuple[int, str, dict[str, Any]]:
    merged_env = {"PLANNER_DISABLE_TELEMETRY": "1"}
    if env_extra:
        merged_env.update(env_extra)
    cli_args = list(extra_args or [])
    if FAST_MODE:
        mod = _load_mod(HOOKS_DIR / script_name)
        rc = 0
        old_argv = sys.argv
        try:
            sys.argv = [str(HOOKS_DIR / script_name), *cli_args]
            with _patched_env(merged_env, stdin_txt=json.dumps(payload)) as (out_buf, err_buf):
                try:
                    mod.main()
                except SystemExit as exc:
                    rc = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
                out_txt = out_buf.getvalue().strip()
                err_txt = err_buf.getvalue().strip()
        finally:
            sys.argv = old_argv
        parsed: dict[str, Any] = {}
        if out_txt:
            try:
                parsed = json.loads(out_txt)
            except Exception:
                parsed = {"_raw": out_txt}
        return rc, err_txt, parsed

    env = os.environ.copy()
    env.update(merged_env)
    res = subprocess.run(
        [sys.executable, str(HOOKS_DIR / script_name), *cli_args],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )
    out_txt = res.stdout.strip()
    parsed = {}
    if out_txt:
        try:
            parsed = json.loads(out_txt)
        except Exception:
            parsed = {"_raw": out_txt}
    return res.returncode, res.stderr.strip(), parsed


def run_script(
    script_name: str,
    args: list[str],
    cwd: Path | None = None,
    env_extra: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = {"PLANNER_DISABLE_TELEMETRY": "1"}
    if env_extra:
        merged_env.update(env_extra)
    if FAST_MODE:
        mod = _load_mod(SCRIPTS_DIR / script_name)
        rc = 0
        old_argv = sys.argv
        try:
            sys.argv = [str(SCRIPTS_DIR / script_name), *args]
            with _patched_env(merged_env, cwd=cwd or PLUGIN_ROOT, stdin_txt=input_text) as (out_buf, err_buf):
                try:
                    mod.main()
                except SystemExit as exc:
                    if isinstance(exc.code, int):
                        rc = exc.code
                    elif exc.code:
                        print(str(exc.code), file=sys.stderr)
                        rc = 1
                return subprocess.CompletedProcess(
                    args=[script_name, *args],
                    returncode=rc,
                    stdout=out_buf.getvalue(),
                    stderr=err_buf.getvalue(),
                )
        finally:
            sys.argv = old_argv

    env = os.environ.copy()
    env.update(merged_env)
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name), *args],
        cwd=str(cwd) if cwd else str(PLUGIN_ROOT),
        input=input_text,
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )


_GIT_TEMPLATE_DIR: Path | None = None


def _get_git_template() -> Path:
    global _GIT_TEMPLATE_DIR
    if _GIT_TEMPLATE_DIR is None or not (_GIT_TEMPLATE_DIR / ".git").is_dir():
        tpl = Path(tempfile.mkdtemp(prefix="dfp_git_tpl_"))
        subprocess.run(["git", "init", "-q"], cwd=str(tpl), check=True)
        with (tpl / ".git" / "config").open("a", encoding="utf-8") as fh:
            fh.write("[user]\n\temail = test@example.com\n\tname = Test User\n")
        _GIT_TEMPLATE_DIR = tpl
        atexit.register(shutil.rmtree, str(tpl), True)
    return _GIT_TEMPLATE_DIR


def init_git_repo(repo: Path) -> None:
    shutil.copytree(_get_git_template() / ".git", repo / ".git")


class TestSchemaMigrations(unittest.TestCase):
    def test_v1_generic_fixture_migrates_losslessly_to_v3(self) -> None:
        raw = json.loads((FIXTURES_DIR / "profile_v1_generic.json").read_text(encoding="utf-8"))
        snapshot = copy.deepcopy(raw)
        migrated, ver, warnings = schema_migrations.migrate_profile(raw)

        self.assertEqual(raw, snapshot, "migrate_profile must never mutate input dict")
        self.assertEqual(ver, 5)
        self.assertEqual(migrated["schema_version"], 5)
        self.assertEqual(warnings, [])
        self.assertEqual(migrated["custom_owner_note"], "preserve-me-losslessly")
        self.assertEqual(migrated["planner_mode"], "lean")
        self.assertEqual(migrated["read_budget"], {"max_full_read_lines": 300, "max_slice_lines": 250})
        self.assertEqual(migrated["secret_guard"], {"enabled": True})
        self.assertEqual(migrated["blast_radius"], {"simple_tier_max_files": 3})
        self.assertEqual(migrated["code_weight_limits"], {"enabled": True, "warn_lines": 1500, "warn_lines_all": 2000})
        self.assertTrue(migrated["delegation"]["enabled"])
        self.assertTrue(migrated["delegation"]["enforce_google_only"])
        self.assertEqual(migrated["delegation"]["model_tiers"], {"trivial": "flash_lite", "routine": "flash", "complex": "pro"})

        cmds = {r.get("label"): r for r in (migrated.get("build_rules") or [])}
        self.assertIn("verify_command", cmds)
        self.assertEqual(cmds["verify_command"]["command"], "npm test")
        self.assertIn("verify_non_code_command", cmds)
        self.assertTrue(cmds["verify_non_code_command"].get("run_without_build"))
        self.assertTrue(migrated["memory_feedback"]["enabled"])
        self.assertIn("payments", migrated["domains"])

    def test_v1_and_v2_cavern_fixtures_migrate_losslessly(self) -> None:
        v1 = json.loads((FIXTURES_DIR / "profile_v1_cavern.json").read_text(encoding="utf-8"))
        self.assertNotIn("schema_version", v1)
        m1, ver1, w1 = schema_migrations.migrate_profile(v1)
        self.assertEqual(ver1, 5)
        self.assertEqual(w1, [])
        self.assertEqual(m1["build_rules"], v1["build_rules"])
        self.assertEqual(m1["file_guards"], v1["file_guards"])
        self.assertEqual(m1["diff_rules"], v1["diff_rules"])
        self.assertEqual(m1["planner_mode"], "lean")

        v2 = json.loads((FIXTURES_DIR / "profile_v2_cavern.json").read_text(encoding="utf-8"))
        self.assertEqual(v2.get("schema_version"), 2)
        m2, ver2, w2 = schema_migrations.migrate_profile(v2)
        self.assertEqual(ver2, 5)
        self.assertEqual(w2, [])
        self.assertEqual(m2["schema_version"], 5)
        self.assertEqual(m2["planner_mode"], "lean")
        self.assertEqual(m2["build_rules"], v2["build_rules"])
        self.assertEqual(m2["command_guards"], v2["command_guards"])
        self.assertEqual(m2["key_parity_rules"], v2["key_parity_rules"])

        v3 = json.loads((FIXTURES_DIR / "profile_v3_cavern.json").read_text(encoding="utf-8"))
        self.assertEqual(v3.get("schema_version"), 3)
        m3, ver3, w3 = schema_migrations.migrate_profile(v3)
        self.assertEqual(ver3, 5)
        self.assertEqual(w3, [])
        self.assertEqual(m3["schema_version"], 5)
        self.assertEqual(m3["planner_mode"], "auto")
        self.assertEqual(m3["diff_rules"], v3["diff_rules"])
        self.assertTrue(m3["code_weight_limits"]["enabled"])

        v4 = json.loads((FIXTURES_DIR / "profile_v4_cavern.json").read_text(encoding="utf-8"))
        self.assertEqual(v4.get("schema_version"), 4)
        m4, ver4, w4 = schema_migrations.migrate_profile(v4)
        self.assertEqual(ver4, 5)
        self.assertEqual(w4, [])
        self.assertEqual(m4["schema_version"], 5)
        self.assertEqual(m4["code_weight_limits"], v4["code_weight_limits"])
        self.assertEqual(m4["file_budget_limits"], v4["file_budget_limits"])
        self.assertTrue(m4["delegation"]["enabled"])
        self.assertTrue(m4["delegation"]["enforce_google_only"])

    def test_synthetic_chain_v1_to_v10(self) -> None:
        def make_hop(src_v: int):
            def _hop(d: dict[str, Any]) -> dict[str, Any]:
                out = copy.deepcopy(d)
                hops = list(out.get("hops") or [])
                hops.append(f"{src_v}->{src_v + 1}")
                out["hops"] = hops
                out[f"field_v{src_v + 1}"] = True
                return out
            return _hop

        chain = {v: make_hop(v) for v in range(1, 10)}
        v1 = {"project_name": "ChainProj", "keep": "yes"}
        out, ver, warnings = schema_migrations.migrate_profile(v1, migrators=chain, target_version=10)
        self.assertEqual(ver, 10)
        self.assertEqual(out["schema_version"], 10)
        self.assertEqual(warnings, [])
        self.assertEqual(out["hops"], [f"{i}->{i + 1}" for i in range(1, 10)])

    def test_newer_schema_warns_without_crashing(self) -> None:
        future = {"schema_version": 99, "project_name": "FutureRepo", "future_field": [1, 2, 3]}
        out, ver, warnings = schema_migrations.migrate_profile(future)
        self.assertEqual(ver, 99)
        self.assertTrue(any("99" in w for w in warnings))
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents").mkdir()
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(future), encoding="utf-8")
            warns: list[str] = []
            loaded = planner_state.load_project_profile(repo, warnings_out=warns)
            self.assertEqual(loaded["schema_version"], 99)
            self.assertTrue(any("99" in w for w in warns))

    def test_in_memory_load_and_cli_migrate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            agents_dir = repo / ".agents"
            agents_dir.mkdir()
            prof_file = agents_dir / "planner_profile.json"
            v1_text = (FIXTURES_DIR / "profile_v1_generic.json").read_text(encoding="utf-8")
            prof_file.write_text(v1_text, encoding="utf-8")

            loaded = planner_state.load_project_profile(repo)
            self.assertEqual(loaded["schema_version"], 5)
            self.assertEqual(prof_file.read_text(encoding="utf-8"), v1_text)

            res = run_script("plan_tool.py", ["--workspace", str(repo), "migrate"])
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertTrue((agents_dir / "planner_profile.json.bak").is_file())
            disk_after = json.loads(prof_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_after["schema_version"], 5)
            self.assertEqual(disk_after["planner_mode"], "lean")

            res2 = run_script("plan_tool.py", ["--workspace", str(repo), "migrate"])
            self.assertEqual(res2.returncode, 0)
            self.assertIn("already up to date", res2.stdout.lower())


class TestAutoBootstrapAndHeadings(unittest.TestCase):
    def test_is_real_project_root_guards(self) -> None:
        self.assertFalse(planner_state.is_real_project_root(Path("/")))
        self.assertFalse(planner_state.is_real_project_root(Path("/tmp")))
        self.assertFalse(planner_state.is_real_project_root(Path.home()))
        self.assertFalse(planner_state.is_real_project_root(Path.home() / ".gemini"))
        self.assertFalse(planner_state.is_real_project_root(PLUGIN_ROOT))

        with tempfile.TemporaryDirectory() as empty_td:
            empty_dir = Path(empty_td)
            (empty_dir / "notes.txt").write_text("just a note", encoding="utf-8")
            self.assertFalse(planner_state.is_real_project_root(empty_dir))

        with tempfile.TemporaryDirectory() as dart_td:
            d = Path(dart_td)
            (d / "pubspec.yaml").write_text("name: flutter_app\n", encoding="utf-8")
            self.assertTrue(planner_state.is_real_project_root(d))

    def test_bootstrap_v3_stacks(self) -> None:
        # TS / Next / Vite
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            (r / "package.json").write_text(json.dumps({"scripts": {"lint": "eslint .", "build": "next build"}}), encoding="utf-8")
            (r / "tsconfig.json").write_text("{}", encoding="utf-8")
            planner_state.bootstrap_workspace(r)
            prof = json.loads((r / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            self.assertEqual(prof["schema_version"], 5)
            self.assertEqual(prof["planner_mode"], "lean")
            self.assertTrue(prof["delegation"]["enabled"])
            cmds = [x["command"] for x in prof["build_rules"]]
            self.assertIn("npx tsc --noEmit", cmds)
            self.assertIn("npm run lint", cmds)

        # Generic .NET / C#
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            (r / "App.csproj").write_text("<Project Sdk=\"Microsoft.NET.Sdk\"></Project>", encoding="utf-8")
            planner_state.bootstrap_workspace(r)
            prof = json.loads((r / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            self.assertTrue(any("dotnet build" in x["command"] for x in prof["build_rules"]))

        # Android / Gradle / Kotlin
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            (r / "build.gradle.kts").write_text("plugins {}", encoding="utf-8")
            (r / "gradlew").write_text("#!/bin/sh\n", encoding="utf-8")
            planner_state.bootstrap_workspace(r)
            prof = json.loads((r / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            self.assertTrue(any("./gradlew test" in x["command"] for x in prof["build_rules"]))

        # Flutter / Dart
        with tempfile.TemporaryDirectory() as td:
            r = Path(td)
            (r / "pubspec.yaml").write_text("name: app\n", encoding="utf-8")
            planner_state.bootstrap_workspace(r)
            prof = json.loads((r / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            self.assertTrue(any("flutter test" in x["command"] for x in prof["build_rules"]))

    def test_session_start_auto_bootstrap_and_non_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / "package.json").write_text(json.dumps({"name": "demo", "scripts": {"test": "jest"}}), encoding="utf-8")
            rc, err, parsed = run_hook("planner_session_start.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
            })
            self.assertEqual(rc, 0, err)
            msg = parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("Auto-initialized project docs/profile", msg)
            prof = json.loads((repo / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            self.assertEqual(prof["schema_version"], 5)

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            empty_dir = Path(td)
            rc, err, _ = run_hook("planner_session_start.py", {
                "workspacePaths": [str(empty_dir)],
                "artifactDirectoryPath": art,
            })
            self.assertEqual(rc, 0, err)
            self.assertFalse((empty_dir / ".agents").exists())

    def test_tolerant_extra_requests_headings(self) -> None:
        variants = [
            ("## Pending Extra Requests\n- Task A\n", ["Task A"]),
            ("## Pedidos Extras Pendentes\n- Tarefa B\n", ["Tarefa B"]),
            ("### Queue:\n- Item D\n## Completed\n- Done E\n", ["Item D"]),
            ("# Pending\n- Item G\n", ["Item G"]),
            ("# Extra Request Queue\n\n## Pending Extra Requests\n(No pending requests.)\n", []),
        ]
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            docs = repo / ".agents" / "docs"
            docs.mkdir(parents=True)
            extra = docs / "EXTRA_REQUESTS.md"
            for content, expected_sub in variants:
                extra.write_text(content, encoding="utf-8")
                _, items = planner_state.get_pending_extra_requests(repo, {})
                self.assertEqual(len(items), len(expected_sub))


class TestSelfProtectionGate(unittest.TestCase):
    def test_triage_detects_plugin_self(self) -> None:
        res = complexity_triage.analyze_prompt(
            "Update ~/.gemini/config/plugins/dynamic-fractal-planner/hooks/planner_stop.py and schema_migrations.py",
            PLUGIN_ROOT,
        )
        self.assertIn("plugin-self", res["detected_domains"])
        self.assertGreaterEqual(res["tier"], 2)

    def test_plugin_edit_gate_strict_finish_and_stop(self) -> None:
        strict_env = {"PLANNER_MODE": "strict"}
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            ws = Path(td)
            init_git_repo(ws)
            target_plugin_file = str(PLUGIN_ROOT / "hooks" / "planner_stop.py")

            # Strict mode denies outside-repo plugin edit without plan
            rc, _, resp = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(ws)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Edit planner_stop.py in dynamic-fractal-planner plugin",
                "toolCall": {"name": "edit_file", "args": {"Path": target_plugin_file, "Target": "a", "Replacement": "b"}},
            }, env_extra=strict_env)
            self.assertEqual(rc, 0)
            self.assertEqual(resp.get("decision"), "deny")
            self.assertIn("PLAN GATE", resp.get("reason", ""))

            # Frozen v1 & v2 fixtures protected with force_ask
            for fx in ("profile_v1_generic.json", "profile_v2_cavern.json"):
                _, _, resp_fix = run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(ws)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(FIXTURES_DIR / fx), "Target": "a", "Replacement": "b"}},
                }, env_extra=strict_env)
                self.assertEqual(resp_fix.get("decision"), "force_ask", fx)

            # Initialize plan -> allow edit
            init_res = run_script("plan_tool.py", [
                "--dir", art, "--workspace", str(ws), "init",
                "--tier", "2", "--goal", "Update plugin", "--req", "REQ-01: Update stop hook",
            ])
            self.assertEqual(init_res.returncode, 0, init_res.stderr)

            _, _, resp_ok = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(ws)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Update plugin",
                "toolCall": {"name": "edit_file", "args": {"Path": target_plugin_file, "Target": "a", "Replacement": "b"}},
            }, env_extra=strict_env)
            self.assertEqual(resp_ok.get("decision"), "allow")

            # PostToolUse marks needs_plugin_tests=True
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(ws)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": target_plugin_file}},
            })
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            self.assertTrue(json.loads(hook_file.read_text(encoding="utf-8")).get("needs_plugin_tests"))

            # Stop blocked while needs_plugin_tests & open plan
            _, _, stop_blocked = run_hook("planner_stop.py", {
                "workspacePaths": [str(ws)],
                "artifactDirectoryPath": art,
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
            })
            self.assertEqual(stop_blocked.get("decision"), "continue")
            self.assertIn("run_plugin_tests.py", stop_blocked.get("reason", ""))

            # plan_tool.py finish closes all modules & REQs in 1 turn + compacts done modules
            fin = run_script("plan_tool.py", ["--dir", art, "--workspace", str(ws), "finish", "--evidence", "tested"])
            self.assertEqual(fin.returncode, 0, fin.stdout + fin.stderr)
            self.assertIn("PLAN AUDIT PASS", fin.stdout)
            task_md_txt = (Path(art) / "TASK_PLAN.md").read_text(encoding="utf-8")
            self.assertIn("- [x] `MOD-AUDIT` |", task_md_txt)
            self.assertNotIn("### [x] `MOD-AUDIT`", task_md_txt)

            # run_plugin_tests clears needs_plugin_tests -> Stop allows
            time.sleep(0.01)
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(ws)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": f"python3 {TESTS_DIR / 'run_plugin_tests.py'}"}},
            })
            _, _, stop_ok = run_hook("planner_stop.py", {
                "workspacePaths": [str(ws)],
                "artifactDirectoryPath": art,
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
            })
            self.assertEqual(stop_ok, {})

    def test_verify_universal_plugin_tests_flag(self) -> None:
        if FAST_MODE or os.environ.get("PLANNER_PLUGIN_TEST_DEPTH") == "1":
            return
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            hook_dir = Path(art) / "scratch"
            hook_dir.mkdir(parents=True)
            hook_file = hook_dir / ".hook_state.json"
            hook_file.write_text(json.dumps({
                "needs_plugin_tests": True,
                "last_plugin_edit_ts": time.time() - 5,
            }), encoding="utf-8")
            res = run_script(
                "verify_universal.py",
                ["--workspace", str(repo), "--files", "--plugin-tests"],
                cwd=repo,
                env_extra={"PLANNER_ARTIFACT_DIR": art, "PLANNER_PLUGIN_TEST_DEPTH": "1"},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("plugin tests passed", res.stdout)
            self.assertFalse(json.loads(hook_file.read_text(encoding="utf-8")).get("needs_plugin_tests"))


class TestV3Features(unittest.TestCase):
    def test_bypass_switch(self) -> None:
        bypass_file = PLUGIN_ROOT / ".bypass_gates"
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            try:
                bypass_file.write_text("1", encoding="utf-8")
                _, _, r_read = run_hook("planner_guard_read.py", {
                    "workspacePaths": [str(repo)],
                    "toolCall": {"name": "read_file", "args": {"Path": "/root/.gemini/antigravity/brain/abc/transcript.jsonl"}},
                })
                self.assertEqual(r_read.get("decision"), "allow")
                _, _, r_cmd = run_hook("planner_guard_command.py", {
                    "workspacePaths": [str(repo)],
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "dotnet build CavernizeAndroid.csproj"}},
                })
                self.assertEqual(r_cmd.get("decision"), "allow")
                _, _, r_pre = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "lastUserInput": "1. A\n2. B\n3. C",
                    "invocationNum": 1,
                })
                self.assertEqual(r_pre, {})
            finally:
                if bypass_file.exists():
                    bypass_file.unlink()

    def test_neon_handoff_preserves_turn_state(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            prompt = "1. Implement parser\n2. Add tests\n3. Update docs"
            _, _, first = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": prompt,
                "invocationNum": 1,
            })
            self.assertIn("injectSteps", first)

            # Simulate edits during planning/execution turn
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            hs = json.loads(hook_file.read_text(encoding="utf-8"))
            hs["code_files_edited"] = ["src/a.py"]
            hs["needs_verify"] = True
            hs["last_invocation_num"] = 4
            hook_file.write_text(json.dumps(hs), encoding="utf-8")

            # Neon handoff resets invocationNum back to 1 with identical prompt within window
            _, _, handoff = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": prompt,
                "invocationNum": 1,
            })
            self.assertEqual(handoff, {}, "Must NOT treat Neon handoff as new turn or re-inject triage")
            hs_after = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(hs_after["code_files_edited"], ["src/a.py"])
            self.assertTrue(hs_after["needs_verify"])
            self.assertTrue(hs_after["triage_injected"])

    def test_lean_auto_reqs_jit_and_blast_radius(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "src").mkdir()
            # Tier >= 2 in lean mode -> auto REQs + JIT checklists, no PLAN GATE
            _, _, pre = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "1. Fix CSS layout clipping\n2. Add pytest unit tests\n3. Update API endpoint",
                "invocationNum": 1,
            })
            msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("mode=lean", msg)
            self.assertIn("REQS|REQ-01:", msg)
            self.assertIn("JIT|", msg)

            # Simple Tier 1 turn -> Blast Radius Guard triggers on 4th distinct code file
            _, _, _ = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Fix typo in helper.py",
                "invocationNum": 1,
            })
            for idx in range(3):
                fp = repo / "src" / f"f{idx}.py"
                fp.write_text("x = 1\n", encoding="utf-8")
                _, _, dec = run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "lastUserInput": "Fix typo in helper.py",
                    "toolCall": {"name": "edit_file", "args": {"Path": str(fp), "Target": "x = 1", "Replacement": "x = 2"}},
                })
                self.assertEqual(dec.get("decision"), "allow", f"File {idx} should allow")
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(fp)}},
                })
            f4 = repo / "src" / "f3.py"
            f4.write_text("x = 1\n", encoding="utf-8")
            _, _, dec4 = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Fix typo in helper.py",
                "toolCall": {"name": "edit_file", "args": {"Path": str(f4), "Target": "x = 1", "Replacement": "x = 2"}},
            })
            # Default action is non-blocking "warn" (no force_ask popup spam)
            self.assertEqual(dec4.get("decision"), "allow")
            _, _, pre_br = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Fix typo in helper.py",
                "invocationNum": 2,
            })
            self.assertIn("BLAST RADIUS", pre_br["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Opt-in action="force_ask" asks ONCE per turn, then allows 5th file once approved
            (repo / ".agents").mkdir(exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 3, "blast_radius": {"simple_tier_max_files": 3, "action": "force_ask"}}),
                encoding="utf-8",
            )
            _, _, dec4_ask = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Fix typo in helper.py",
                "toolCall": {"name": "edit_file", "args": {"Path": str(f4), "Target": "x = 1", "Replacement": "x = 2"}},
            })
            self.assertEqual(dec4_ask.get("decision"), "force_ask")
            self.assertIn("BLAST RADIUS", dec4_ask.get("reason", ""))
            # Approve 4th file edit -> 5th file must NOT re-ask
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(f4)}},
            })
            f5 = repo / "src" / "f4.py"
            f5.write_text("x = 1\n", encoding="utf-8")
            _, _, dec5 = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Fix typo in helper.py",
                "toolCall": {"name": "edit_file", "args": {"Path": str(f5), "Target": "x = 1", "Replacement": "x = 2"}},
            })
            self.assertEqual(dec5.get("decision"), "allow")

    def test_eco_mode_memory_anchor_14_and_long_chat_nudge(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text("# History\n", encoding="utf-8")
            os.utime(repo / ".agents" / "docs" / "PROJECT_HISTORY.md", (time.time() - 7200, time.time() - 7200))
            for i in range(2):
                p = repo / f"m{i}.py"
                p.write_text("a=1\n", encoding="utf-8")

            # ECO_MODE prompt injects directive & suppresses memory_feedback on commit
            _, _, pre_eco = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Economiza cota, corrige m0.py rápido",
                "invocationNum": 1,
            })
            self.assertIn("ECO_MODE|ON", pre_eco["injectSteps"][0]["systemMessage"]["systemMessage"])
            _, _, cg_eco = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'eco'"}},
            })
            self.assertEqual(cg_eco.get("decision"), "allow")

        # Memory anchor every 14 invocations ONLY when open_reqs >= 3
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            prompt = "Anchor test"
            run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": prompt, "invocationNum": 1,
            })
            run_script("plan_tool.py", [
                "--dir", art, "--workspace", str(repo), "init", "--tier", "2", "--goal", "Anchor test",
                "--req", "REQ-01: A", "--req", "REQ-02: B", "--req", "REQ-03: C",
            ])
            # At inv 8 -> must NOT trigger yet (interval is 14)
            saw_anchor_early = False
            for inv in range(2, 13):
                _, _, out = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": prompt, "invocationNum": inv,
                })
                if "Memory Anchor" in json.dumps(out):
                    saw_anchor_early = True
            self.assertFalse(saw_anchor_early)
            # By inv 15 -> MUST trigger
            saw_anchor_14 = False
            for inv in range(13, 17):
                _, _, out = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": prompt, "invocationNum": inv,
                })
                if "Memory Anchor" in json.dumps(out):
                    saw_anchor_14 = True
            self.assertTrue(saw_anchor_14)

            # With open_reqs < 3, Memory Anchor must NOT trigger even after 14 invocations
            run_script("plan_tool.py", ["--dir", art, "--workspace", str(repo), "req-verify", "REQ-01", "--evidence", "done"])
            hs_reset = json.loads((Path(art) / "scratch" / ".hook_state.json").read_text(encoding="utf-8"))
            hs_reset["invocations_since_anchor"] = 14
            (Path(art) / "scratch" / ".hook_state.json").write_text(json.dumps(hs_reset), encoding="utf-8")
            _, _, out_lt3 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": prompt, "invocationNum": 18,
            })
            self.assertNotIn("Memory Anchor", json.dumps(out_lt3))

            # Long-chat nudge at total_turns >= 25
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            hs = json.loads(hook_file.read_text(encoding="utf-8"))
            hs["total_turns"] = 25
            hs["handoff_nudged"] = False
            hook_file.write_text(json.dumps(hs), encoding="utf-8")
            _, _, nudge_out = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": "Turn 26", "invocationNum": 1,
            })
            self.assertIn("QUOTA TIP", json.dumps(nudge_out))

    def test_read_guard_log_digest_and_repo_map(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)

            # 1. transcript*.jsonl blocked
            _, _, r_tr = run_hook("planner_guard_read.py", {
                "workspacePaths": [str(repo)],
                "toolCall": {"name": "read_file", "args": {"Path": "/root/.gemini/antigravity/brain/xyz/transcript_full.jsonl"}},
            })
            self.assertEqual(r_tr.get("decision"), "deny")

            # 2. PROJECT_HISTORY.md > 150L without EndLine blocked; with EndLine=60 allowed
            hist = repo / ".agents" / "docs" / "PROJECT_HISTORY.md"
            hist.write_text("\n".join(f"- Line {i}" for i in range(180)), encoding="utf-8")
            _, _, r_h1 = run_hook("planner_guard_read.py", {
                "workspacePaths": [str(repo)],
                "toolCall": {"name": "read_file", "args": {"Path": str(hist)}},
            })
            self.assertEqual(r_h1.get("decision"), "deny")
            _, _, r_h2 = run_hook("planner_guard_read.py", {
                "workspacePaths": [str(repo)],
                "toolCall": {"name": "read_file", "args": {"Path": str(hist), "StartLine": 1, "EndLine": 60}},
            })
            self.assertEqual(r_h2.get("decision"), "allow")

            # 3. Large code file > 300L -> deny + free symbol map; slice <= 250L -> allow
            big_cs = repo / "PlayerEngine.cs"
            cs_lines = ["namespace Cavernize {", "  public class PlayerEngine {"]
            for i in range(360):
                if i == 40:
                    cs_lines.append("    public void CreateEnglish() {}")
                elif i == 200:
                    cs_lines.append("    public int ComputeLatency(int x) { return x; }")
                else:
                    cs_lines.append(f"    int _f{i} = {i};")
            cs_lines.extend(["  }", "}"])
            big_cs.write_text("\n".join(cs_lines), encoding="utf-8")

            _, _, r_cs_full = run_hook("planner_guard_read.py", {
                "workspacePaths": [str(repo)],
                "toolCall": {"name": "read_file", "args": {"Path": str(big_cs)}},
            })
            self.assertEqual(r_cs_full.get("decision"), "deny")
            self.assertIn("CreateEnglish()", r_cs_full.get("reason", ""))
            self.assertIn("L43|", r_cs_full.get("reason", ""))

            _, _, r_cs_slice = run_hook("planner_guard_read.py", {
                "workspacePaths": [str(repo)],
                "toolCall": {"name": "read_file", "args": {"Path": str(big_cs), "StartLine": 35, "EndLine": 120}},
            })
            self.assertEqual(r_cs_slice.get("decision"), "allow")

            # 4. Large log > 300L -> deny + log_digest.py test
            big_log = repo / "app.log"
            log_lines = ["=== Session 1 ===", "Error: old error that should not appear"] + ["info ok" for _ in range(320)]
            log_lines += [
                "=== Session 2 ===",
                "2026-11-19 00:00:01 info boot",
                "2026-11-19 00:00:02 info loading",
                "2026-11-19 00:00:03 warn retrying",
                "2026-11-19 00:00:04 warn retrying",
                "2026-11-19 00:00:05 warn retrying",
                "2026-11-19 00:00:06 FATAL crash in decoder",
                "2026-11-19 00:00:07 stack frame 1",
            ]
            big_log.write_text("\n".join(log_lines), encoding="utf-8")
            _, _, r_log = run_hook("planner_guard_read.py", {
                "workspacePaths": [str(repo)],
                "toolCall": {"name": "read_file", "args": {"Path": str(big_log)}},
            })
            self.assertEqual(r_log.get("decision"), "deny")
            self.assertIn("log_digest.py", r_log.get("reason", ""))

            dig = log_digest.digest_log_text(big_log.read_text(encoding="utf-8"), name="app.log")
            self.assertNotIn("old error", dig)
            self.assertIn("FATAL crash in decoder", dig)
            self.assertIn("[repeated 3x]", dig)

            # 5. repo_map.py cached in /tmp, zero repo pollution, invalidates on git change
            subprocess.run(["git", "add", "PlayerEngine.cs"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add cs"], cwd=str(repo), check=True)
            rm1 = repo_map.build_repo_map(repo, use_cache=True)
            self.assertIn("PlayerEngine.cs|", rm1)
            self.assertIn("CreateEnglish()", rm1)
            st_clean = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True)
            self.assertNotIn("repomap", st_clean.stdout)
            (repo / "ExtraModule.py").write_text("def BrandNewFunc():\n    pass\n", encoding="utf-8")
            subprocess.run(["git", "add", "ExtraModule.py"], cwd=str(repo), check=True)
            rm2 = repo_map.build_repo_map(repo, use_cache=True)
            self.assertIn("BrandNewFunc()", rm2)

    def test_shift_left_destructive_write_secrets_and_undo_turn(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "Cavern.Format").mkdir()
            (repo / "CavernSamples" / "CavernizeAndroid").mkdir(parents=True)
            good = repo / "Cavern.Format" / "Codec.cs"
            good.write_text("\n".join(f"class C{i} {{ }}" for i in range(180)) + "\n", encoding="utf-8")
            pre_dirty = repo / "PreDirty.txt"
            pre_dirty.write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)
            pre_dirty.write_text("preexisting_uncommitted_change\n", encoding="utf-8")

            prof = json.loads((FIXTURES_DIR / "profile_v2_cavern.json").read_text(encoding="utf-8"))
            (repo / ".agents").mkdir(exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof), encoding="utf-8")

            # Shift-left fail diff_rule blocks BEFORE disk write
            _, _, sl_bad = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(good), "Target": "class C0 { }", "Replacement": "class C0 { void F(object x) { if (x is not null) {} } }"},
                },
            })
            self.assertEqual(sl_bad.get("decision"), "deny")
            self.assertIn("SHIFT-LEFT", sl_bad.get("reason", ""))

            # Warn diff_rule does NOT block
            ui = repo / "CavernSamples" / "CavernizeAndroid" / "Ui.cs"
            ui.write_text("class Ui {}\n", encoding="utf-8")
            _, _, sl_warn = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(ui), "Target": "class Ui {}", "Replacement": "class Ui { void F() { Orientation.Horizontal; new Button(); } }"},
                },
            })
            self.assertEqual(sl_warn.get("decision"), "allow")

            # Destructive write_file on >150L file: <70% -> force_ask; >=70% -> deny
            _, _, dw_ask = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "write_file", "args": {"Path": str(good), "Content": "class Only { }\n"}},
            })
            self.assertEqual(dw_ask.get("decision"), "force_ask")

            _, _, dw_deny = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "write_file", "args": {"Path": str(good), "Content": "\n".join(f"class D{i} {{ }}" for i in range(160))}},
            })
            self.assertEqual(dw_deny.get("decision"), "deny")

            # Secret & merge conflict shields (no false positives on regex definitions)
            fake_ghp = "ghp_" + "A1b2C3d4E5" * 3
            _, _, sec_deny = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(ui), "Target": "class Ui {}", "Replacement": f'var tok = "{fake_ghp}";'}},
            })
            self.assertEqual(sec_deny.get("decision"), "deny")

            _, _, conf_deny = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(ui), "Target": "class Ui {}", "Replacement": "<<<<<<< HEAD\nint a = 1;\n=======\nint a = 2;\n>>>>>>> main"}},
            })
            self.assertEqual(conf_deny.get("decision"), "deny")

            _, _, regex_ok = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(ui), "Target": "class Ui {}", "Replacement": 'var rx = @"ghp_[A-Za-z0-9]{20,}";'}},
            })
            self.assertEqual(regex_ok.get("decision"), "allow")

            # Invisible Tier>=2 git snapshot + undo-turn
            _, _, _ = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "1. Refactor Codec\n2. Fix Ui\n3. Update logic",
                "invocationNum": 1,
            })
            _, _, _ = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(good), "Target": "class C0 { }", "Replacement": "class C0 { int x; }"}},
            })
            good.write_text("MODIFIED_IN_TURN\n", encoding="utf-8")
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(good)}},
            })
            dry = run_script("plan_tool.py", ["--dir", art, "--workspace", str(repo), "undo-turn", "--dry-run"])
            self.assertEqual(dry.returncode, 0)
            self.assertIn("RESTORE|Cavern.Format/Codec.cs|", dry.stdout)
            applied = run_script("plan_tool.py", ["--dir", art, "--workspace", str(repo), "undo-turn"])
            self.assertEqual(applied.returncode, 0)
            self.assertIn("class C0 { }", good.read_text(encoding="utf-8"))
            self.assertEqual(pre_dirty.read_text(encoding="utf-8"), "preexisting_uncommitted_change\n")

    def test_circuit_breaker_cmd_diet_push_flight_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / ".github" / "workflows" / "ci.yml").write_text("name: CI\n", encoding="utf-8")
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            (repo / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            # Circuit Breaker on 2 failed same commands
            run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": "Fix test", "invocationNum": 1,
            })
            for _ in range(2):
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "exitCode": 1,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                })
            _, _, cb = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": "Fix test", "invocationNum": 2,
            })
            self.assertIn("CIRCUIT BREAKER", cb["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Stop blocked while last_build_failed == True; passing pytest clears it
            _, _, st_fail = run_hook("planner_stop.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
            })
            self.assertEqual(st_fail.get("decision"), "continue")
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "exitCode": 0,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
            })
            _, _, st_ok = run_hook("planner_stop.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
            })
            self.assertEqual(st_ok, {})

            # Batched 5 edits in the SAME invocation must NOT trip Circuit Breaker
            for _ in range(5):
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "app.py")}},
                })
            _, _, cb_batch = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": "Fix test", "invocationNum": 3,
            })
            self.assertNotIn("CIRCUIT BREAKER", json.dumps(cb_batch))

            # Circuit Breaker DOES trigger across 4 distinct edit invocations without passing build/test
            for inv_num in (4, 5, 6):
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "app.py")}},
                })
                _, _, cb_edit = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": "Fix test", "invocationNum": inv_num,
                })
            cb_edit_msg = cb_edit["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("CIRCUIT BREAKER", cb_edit_msg)
            self.assertIn("edited 4x", cb_edit_msg)
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "exitCode": 0,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
            })

            # Silent static auto-verify on Stop (<0.5s): valid edit -> Stop clears & allows!
            (repo / "app.py").write_text("def ok():\n    return 2\n", encoding="utf-8")
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "app.py")}},
            })
            _, _, st_auto = run_hook("planner_stop.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
            })
            self.assertEqual(st_auto, {})

            # Syntax error in .py -> Stop blocks with file:line error
            (repo / "app.py").write_text("def broken(:\n", encoding="utf-8")
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "app.py")}},
            })
            _, _, st_err = run_hook("planner_stop.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "fullyIdle": True, "terminationReason": "NO_TOOL_CALL",
            })
            self.assertEqual(st_err.get("decision"), "continue")
            self.assertIn("app.py", st_err.get("reason", ""))
            (repo / "app.py").write_text("def ok():\n    return 2\n", encoding="utf-8")

            # Command diet: dotnet build -> --nologo -v:minimal; existing -v:detailed untouched; raw cat on >300L log -> deny
            _, _, cg_dn = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "dotnet build Foo.csproj"}},
            })
            self.assertIn("--nologo -v:minimal", cg_dn.get("overwrite", {}).get("CommandLine", ""))
            _, _, cg_dn_keep = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "dotnet build Foo.csproj -v:detailed"}},
            })
            self.assertNotIn("overwrite", cg_dn_keep)
            _, _, cg_py = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest tests/"}},
            })
            self.assertEqual(cg_py.get("overwrite", {}).get("CommandLine"), "pytest tests/ -q --tb=short")
            _, _, cg_py_v = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -v tests/"}},
            })
            self.assertNotIn("overwrite", cg_py_v)
            _, _, cg_grep = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "grep -n foo scripts/plan_tool.py"}},
            })
            self.assertNotIn("overwrite", cg_grep)
            _, _, cg_pt = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "python3 scripts/plan_tool.py status"}},
            })
            self.assertIn("PLANNER_ARTIFACT_DIR=", cg_pt.get("overwrite", {}).get("CommandLine", ""))

            # Pre-push blocked when code edited with needs_build=True
            hs_b = json.loads((Path(art) / "scratch" / ".hook_state.json").read_text(encoding="utf-8"))
            hs_b["code_files_edited"] = ["app.py"]
            hs_b["needs_build"] = True
            (Path(art) / "scratch" / ".hook_state.json").write_text(json.dumps(hs_b), encoding="utf-8")
            _, _, cg_unbuilt = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
            }, env_extra={"PLANNER_SKIP_DNS_CHECK": "1"})
            self.assertEqual(cg_unbuilt.get("decision"), "deny")
            self.assertIn("needs_build", cg_unbuilt.get("reason", ""))
            hs_b["code_files_edited"] = []
            hs_b["needs_build"] = False
            (Path(art) / "scratch" / ".hook_state.json").write_text(json.dumps(hs_b), encoding="utf-8")

            big_log = repo / "run.log"
            big_log.write_text("\n".join("ok" for _ in range(320)), encoding="utf-8")
            _, _, cg_cat = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "cat run.log"}},
            })
            self.assertEqual(cg_cat.get("decision"), "deny")
            big_log.unlink()

            # Pre-push flight checks: untracked code file blocks push; offline DNS blocks push; docs-only triggers [skip ci] tip
            (repo / "orphan.py").write_text("x = 1\n", encoding="utf-8")
            _, _, cg_untr = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
            }, env_extra={"PLANNER_SKIP_DNS_CHECK": "1"})
            self.assertEqual(cg_untr.get("decision"), "deny")
            self.assertIn("Untracked code", cg_untr.get("reason", ""))
            (repo / "orphan.py").unlink()

            _, _, cg_off = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
            }, env_extra={"PLANNER_FORCE_OFFLINE": "1"})
            self.assertEqual(cg_off.get("decision"), "deny")
            self.assertIn("Offline/DNS", cg_off.get("reason", ""))

            (repo / "README.md").write_text("# Updated\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "docs update"], cwd=str(repo), check=True)
            _, _, cg_skip = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
            }, env_extra={"PLANNER_SKIP_DNS_CHECK": "1"})
            self.assertEqual(cg_skip.get("decision"), "force_ask")
            self.assertIn("[skip ci]", cg_skip.get("reason", ""))

    def test_verify_brackets_orphan_weight_handoff_stats_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text("\n".join(f"L{i}" for i in range(160)), encoding="utf-8")
            (repo / "Program.cs").write_text(
                'class Program {\n  static void LegacyHelperMethod() {}\n  static void Main() { LegacyHelperMethod(); var s = "{"; /* { */ }\n}\n',
                encoding="utf-8",
            )
            (repo / "Ui.tsx").write_text("export const x = `val ${fn(\"(\")}`;\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            # Remove LegacyHelperMethod declaration while call in Main remains -> orphan warning
            (repo / "Program.cs").write_text(
                'class Program {\n  static void Main() { LegacyHelperMethod(); var s = "{"; /* { */ }\n}\n',
                encoding="utf-8",
            )
            res_ok = run_script("verify_universal.py", ["--workspace", str(repo)], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout)
            self.assertIn("LegacyHelperMethod", res_ok.stdout)
            self.assertIn("PROJECT_HISTORY.md", res_ok.stdout)

            # Unbalanced bracket in .cs fails
            (repo / "Program.cs").write_text('class Program { void F() { }\n', encoding="utf-8")
            res_bad = run_script("verify_universal.py", ["--workspace", str(repo)], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertNotEqual(res_bad.returncode, 0)
            self.assertIn("Unclosed `{`", res_bad.stdout)

            # should_run_plugin_tests must NOT trigger on unrelated repo even if plugin repo is dirty
            with _patched_env({"PLANNER_ARTIFACT_DIR": str(art), "CAVERN_ARTIFACT_DIR": str(art)}):
                self.assertFalse(verify_universal.should_run_plugin_tests(repo, PLUGIN_ROOT, ["Program.cs"], False))

            # HANDOFF.md write, SessionStart injection, clear
            ho = run_script("plan_tool.py", ["--workspace", str(repo), "handoff", "--summary", "Refactored X", "--next", "Run build"])
            self.assertEqual(ho.returncode, 0)
            _, _, ss = run_hook("planner_session_start.py", {"workspacePaths": [str(repo)], "artifactDirectoryPath": art})
            self.assertIn("HANDOFF|", ss["injectSteps"][0]["systemMessage"]["systemMessage"])
            ho_clr = run_script("plan_tool.py", ["--workspace", str(repo), "handoff", "--clear"])
            self.assertEqual(ho_clr.returncode, 0)
            self.assertFalse((repo / ".agents" / "docs" / "HANDOFF.md").exists())

            # Telemetry stats
            metrics_p = Path(art) / "metrics.jsonl"
            planner_state.record_telemetry("turn", {"tier": 2})
            with _patched_env({"PLANNER_METRICS_FILE": str(metrics_p), "PLANNER_DISABLE_TELEMETRY": "0"}):
                planner_state.record_telemetry("read_deflected_symbol_map", {"file": "A.cs"})
            st_out = run_script("plan_tool.py", ["stats"], env_extra={"PLANNER_METRICS_FILE": str(metrics_p)})
            self.assertIn("read_deflected_symbol_map|1", st_out.stdout)

            # install.sh --rollback tested in isolated temp copy
            if not FAST_MODE:
                plug_copy = Path(td) / "plug_copy"
                shutil.copytree(
                    PLUGIN_ROOT,
                    plug_copy,
                    ignore=shutil.ignore_patterns(".git", ".last_good_backup", "__pycache__", "*.pyc", ".metrics.jsonl"),
                )
                ins = subprocess.run([str(plug_copy / "install.sh"), "--target", str(plug_copy), "--skip-tests"], capture_output=True, text=True, check=False)
                self.assertEqual(ins.returncode, 0, ins.stderr + ins.stdout)
                orig_ver = (plug_copy / "plugin.json").read_text(encoding="utf-8")
                (plug_copy / "plugin.json").write_text('{"broken": true}', encoding="utf-8")
                rb = subprocess.run([str(plug_copy / "install.sh"), "--target", str(plug_copy), "--rollback"], capture_output=True, text=True, check=False)
                self.assertEqual(rb.returncode, 0, rb.stderr + rb.stdout)
                self.assertEqual((plug_copy / "plugin.json").read_text(encoding="utf-8"), orig_ver)


class TestCavernV1V2V3Parity(unittest.TestCase):
    LIVE_CAVERN_PROFILE = Path("/root/.gemini/antigravity/scratch/Cavern/.agents/planner_profile.json")

    def _make_cavern_repo(self, td: str, profile_data: dict[str, Any]) -> Path:
        repo = Path(td)
        init_git_repo(repo)
        (repo / ".agents" / "docs").mkdir(parents=True)
        (repo / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text("# History\n", encoding="utf-8")
        (repo / ".agents" / "docs" / "SAVED_IDEAS.md").write_text("# Ideas\n", encoding="utf-8")
        (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text("## Pending Extra Requests\n(No pending requests.)\n", encoding="utf-8")
        (repo / "CavernSamples" / "CavernizeAndroid" / "Properties").mkdir(parents=True)
        (repo / "CavernSamples" / "CavernizeAndroid" / "Language").mkdir(parents=True)
        (repo / "Cavern.Format").mkdir(parents=True)
        (repo / ".github" / "workflows").mkdir(parents=True)

        (repo / "CavernSamples" / "CavernizeAndroid" / "CavernizeAndroid.csproj").write_text(
            "<Project><PropertyGroup><ApplicationDisplayVersion>2.8.28</ApplicationDisplayVersion></PropertyGroup></Project>\n",
            encoding="utf-8",
        )
        (repo / ".github" / "workflows" / "BuildAndroid.yml").write_text(
            "run: dotnet publish -p:ApplicationDisplayVersion=2.8.${{ github.run_number }}\n",
            encoding="utf-8",
        )
        expected_sdk = "35" if any("35" in (g.get("must_contain_regex") or "") for g in (profile_data.get("file_guards") or [])) else "28"
        (repo / "CavernSamples" / "CavernizeAndroid" / "Properties" / "AndroidManifest.xml").write_text(
            f'<manifest><uses-sdk android:targetSdkVersion="{expected_sdk}" /></manifest>\n',
            encoding="utf-8",
        )
        (repo / "CavernSamples" / "CavernizeAndroid" / "Language" / "AndroidStrings.cs").write_text(
            'class AndroidStrings {\n  static Dictionary<string, string> CreateEnglish() => new() {\n    ["Hello"] = "Hello",\n  };\n  static void ApplyPortuguese(Dictionary<string, string> d) {\n    d["Hello"] = "Olá";\n  }\n}\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

        prof = copy.deepcopy(profile_data)
        dotnet_marker = repo / ".fake_dotnet"
        dotnet_marker.write_text("#!/bin/sh\n", encoding="utf-8")
        for g in prof.get("command_guards") or []:
            cond = g.get("conditions") or {}
            if "exists_path" in cond:
                cond["exists_path"] = str(dotnet_marker)
            if "not_exists_glob" in cond:
                cond["not_exists_glob"] = str(repo / ".nonexistent_android_pack*")
        (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
        return repo

    def _assert_parity_for_profile(self, label: str, profile_data: dict[str, Any]) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = self._make_cavern_repo(td, profile_data)

            # 1. Triage
            tri = complexity_triage.analyze_prompt(
                "Corrigir layout One UI na tela Play, ajustar decoder TrueHD em Cavern.Format, resolver AudioTrack e gerar APK release",
                repo,
            )
            self.assertEqual(tri["tier"], 3, label)
            for dom in ("ui-oneui9", "dsp-format", "media-native", "build-deliver"):
                self.assertIn(dom, tri["detected_domains"], f"{label} missing {dom}")

            # 2. SessionStart
            rc, err, ss = run_hook("planner_session_start.py", {"workspacePaths": [str(repo)], "artifactDirectoryPath": art})
            self.assertEqual(rc, 0, err)
            ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("csproj=2.8.28 | CI=2.8.${{ github.run_number }}", ss_msg)
            self.assertNotIn("Schema warning", ss_msg)

            # 3. Lean PreInvocation (auto_reqs + JIT checklists)
            multi_prompt = "1. Ajustar decoder em Cavern.Format\n2. Corrigir layout One UI na tela Play\n3. Gerar APK release"
            _, _, pre_lean = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": multi_prompt, "invocationNum": 1,
            }, env_extra={"PLANNER_MODE": "lean"})
            lean_msg = pre_lean["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("mode=lean", lean_msg)
            self.assertIn("REQS|REQ-01:", lean_msg)

            # 4. Strict PreInvocation + PLAN GATE
            with tempfile.TemporaryDirectory() as art_strict:
                _, _, pre_strict = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)], "artifactDirectoryPath": art_strict, "lastUserInput": multi_prompt, "invocationNum": 1,
                }, env_extra={"PLANNER_MODE": "strict"})
                self.assertIn("mode=strict", pre_strict["injectSteps"][0]["systemMessage"]["systemMessage"])
                _, _, fg_gate = run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(repo)], "artifactDirectoryPath": art_strict, "lastUserInput": multi_prompt,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "Cavern.Format" / "Sample.cs"), "Target": "a", "Replacement": "b"}},
                }, env_extra={"PLANNER_MODE": "strict"})
                self.assertEqual(fg_gate.get("decision"), "deny", label)
                self.assertIn("PLAN GATE", fg_gate.get("reason", ""))

            # 5. File guard: targetSdkVersion mismatch
            expected_sdk = "35" if any("35" in (g.get("must_contain_regex") or "") for g in (profile_data.get("file_guards") or [])) else "28"
            manifest = str(repo / "CavernSamples" / "CavernizeAndroid" / "Properties" / "AndroidManifest.xml")
            _, _, fg_bad = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
                "toolCall": {"name": "edit_file", "args": {"Path": manifest, "Target": f'android:targetSdkVersion="{expected_sdk}"', "Replacement": 'android:targetSdkVersion="34"'}},
            })
            self.assertEqual(fg_bad.get("decision"), "force_ask", label)

            # 6. Command guards & rewrite
            _, _, cg_apk = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "DOTNET_GCHeapHardLimit=20000000 DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 dotnet build CavernSamples/CavernizeAndroid/CavernizeAndroid.csproj"}},
            })
            self.assertEqual(cg_apk.get("decision"), "deny", label)

            _, _, cg_ok = run_hook("planner_guard_command.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "DOTNET_GCHeapHardLimit=20000000 DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 /root/.dotnet/dotnet build CavernSamples/Reusable/Cavernize.Logic/Cavernize.Logic.csproj"}},
            })
            self.assertEqual(cg_ok.get("decision"), "allow", label)
            self.assertIn("--nologo -v:minimal", cg_ok.get("overwrite", {}).get("CommandLine", ""))

            # 7. verify_universal diff_rules & key_parity_rules
            (repo / "Cavern.Format" / "Bad.cs").write_text("namespace Foo;\nclass Bad { void F(object x) { if (x is not null) {} } }\n", encoding="utf-8")
            (repo / "CavernSamples" / "CavernizeAndroid" / "BadUi.cs").write_text("class BadUi { void F() { var d = new AlertDialog(); var s = new Spinner(); } }\n", encoding="utf-8")
            (repo / "CavernSamples" / "CavernizeAndroid" / "Language" / "AndroidStrings.cs").write_text(
                'class AndroidStrings {\n  static Dictionary<string, string> CreateEnglish() => new() {\n    ["Hello"] = "Hello",\n    ["MissingPtKey"] = "Missing",\n  };\n  static void ApplyPortuguese(Dictionary<string, string> d) {\n    d["Hello"] = "Olá";\n  }\n}\n',
                encoding="utf-8",
            )
            v_fail = run_script("verify_universal.py", ["--workspace", str(repo)], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertNotEqual(v_fail.returncode, 0, label)
            self.assertIn("is not", v_fail.stdout)
            self.assertIn("AlertDialog", v_fail.stdout)
            self.assertIn("MissingPtKey", v_fail.stdout)

            (repo / "Cavern.Format" / "Bad.cs").unlink()
            (repo / "CavernSamples" / "CavernizeAndroid" / "BadUi.cs").unlink()
            (repo / "CavernSamples" / "CavernizeAndroid" / "Language" / "AndroidStrings.cs").write_text(
                'class AndroidStrings {\n  static Dictionary<string, string> CreateEnglish() => new() {\n    ["Hello"] = "Hello",\n    ["MissingPtKey"] = "Missing",\n  };\n  static void ApplyPortuguese(Dictionary<string, string> d) {\n    d["Hello"] = "Olá";\n    d["MissingPtKey"] = "Faltando";\n  }\n}\n',
                encoding="utf-8",
            )
            v_pass = run_script("verify_universal.py", ["--workspace", str(repo)], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertEqual(v_pass.returncode, 0, v_pass.stdout + v_pass.stderr)
            self.assertIn("UNIVERSAL VERIFY PASS", v_pass.stdout)

    def test_cavern_v1_v2_and_live_parity(self) -> None:
        if not FAST_MODE:  # v1->v5 migration parity already covered by TestSchemaMigrations fixtures
            v1_cavern = json.loads((FIXTURES_DIR / "profile_v1_cavern.json").read_text(encoding="utf-8"))
            self._assert_parity_for_profile("v1_cavern_fixture", v1_cavern)
            v4_cavern = json.loads((FIXTURES_DIR / "profile_v4_cavern.json").read_text(encoding="utf-8"))
            self._assert_parity_for_profile("v4_cavern_fixture", v4_cavern)

        v2_cavern = json.loads((FIXTURES_DIR / "profile_v2_cavern.json").read_text(encoding="utf-8"))
        self.assertEqual(v2_cavern.get("schema_version"), 2)
        self._assert_parity_for_profile("v2_cavern_fixture", v2_cavern)

        try:
            has_live_cavern_profile = self.LIVE_CAVERN_PROFILE.is_file()
        except OSError:
            has_live_cavern_profile = False
        if has_live_cavern_profile:
            live_cavern = json.loads(self.LIVE_CAVERN_PROFILE.read_text(encoding="utf-8"))
            self.assertIn(live_cavern.get("schema_version"), (2, 3, 4, 5))
            self._assert_parity_for_profile(f"live_v{live_cavern.get('schema_version')}_cavern", live_cavern)


class TestDocMcpIntegration(unittest.TestCase):
    def test_detect_doc_mcps_and_profile_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            self.assertEqual(planner_state.detect_doc_mcps({}, plugins_dir=pdir), {"gdk": False, "context7": False})

            (pdir / "google-developer-knowledge").mkdir()
            (pdir / "google-developer-knowledge" / "mcp_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(planner_state.detect_doc_mcps({}, plugins_dir=pdir), {"gdk": True, "context7": False})

            (pdir / "context7").mkdir()
            (pdir / "context7" / "mcp_config.json").write_text("{}", encoding="utf-8")
            self.assertEqual(planner_state.detect_doc_mcps({}, plugins_dir=pdir), {"gdk": True, "context7": True})

            # Profile disable & per-provider override
            self.assertEqual(
                planner_state.detect_doc_mcps({"doc_lookup": {"enabled": False}}, plugins_dir=pdir),
                {"gdk": False, "context7": False},
            )
            self.assertEqual(
                planner_state.detect_doc_mcps({"doc_lookup": {"gdk": False, "context7": True}}, plugins_dir=pdir),
                {"gdk": False, "context7": True},
            )

    def test_triage_and_hooks_doc_mcp_routing(self) -> None:
        self.assertIn("gdk", complexity_triage.detect_doc_lookup_targets("Como configurar MediaSession e targetSdkVersion no Android?"))
        self.assertIn("context7", complexity_triage.detect_doc_lookup_targets("Write a Prisma query for Next.js 15"))
        hybrid = complexity_triage.detect_doc_lookup_targets("Integrate Firebase Auth with React and Next.js")
        self.assertEqual(hybrid, ["gdk", "context7"])
        self.assertEqual(complexity_triage.detect_doc_lookup_targets("oi"), [])

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as pdir, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            plugins = Path(pdir)
            for slug in ("google-developer-knowledge", "context7"):
                (plugins / slug).mkdir()
                (plugins / slug / "mcp_config.json").write_text("{}", encoding="utf-8")

            env_mcps = {"PLANNER_PLUGINS_DIR": str(plugins)}

            # SessionStart emits DOC_MCP
            rc, err, sess = run_hook("planner_session_start.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
            }, env_extra=env_mcps)
            self.assertEqual(rc, 0, err)
            sess_msg = sess["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("DOC_MCP|google-developer-knowledge(search_documents/answer_query) + context7(resolve-library-id->query-docs)", sess_msg)

            # Tier 0 technical question routes to GDK
            _, _, pre_q = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
                "lastUserInput": "Como funciona MediaStore no Android?",
                "invocationNum": 1,
            }, env_extra=env_mcps)
            q_msg = pre_q["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("DOC_LOOKUP|GDK(", q_msg)
            self.assertNotIn("Context7(", q_msg)

            # Same turn inv 2 does NOT repeat DOC_LOOKUP
            _, _, pre_q2 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
                "lastUserInput": "Como funciona MediaStore no Android?",
                "invocationNum": 2,
            }, env_extra=env_mcps)
            self.assertNotIn("DOC_LOOKUP|", json.dumps(pre_q2))

            # ECO_MODE suppresses Tier 0 DOC_LOOKUP
            _, _, pre_eco = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
                "lastUserInput": "Economiza cota, explica MediaStore no Android",
                "invocationNum": 1,
            }, env_extra=env_mcps)
            eco_msg = pre_eco["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("ECO_MODE|ON", eco_msg)
            self.assertNotIn("DOC_LOOKUP|", eco_msg)

            # Circuit breaker includes GDK/Context7 hint
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            hs = json.loads(hook_file.read_text(encoding="utf-8"))
            hs["same_cmd_fails"] = 2
            hs["last_failed_cmd_sig"] = "dotnet build Foo.csproj"
            hook_file.write_text(json.dumps(hs), encoding="utf-8")
            _, _, pre_cb = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)], "artifactDirectoryPath": art,
                "lastUserInput": "Economiza cota, explica MediaStore no Android",
                "invocationNum": 2,
            }, env_extra=env_mcps)
            cb_msg = pre_cb["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("CIRCUIT BREAKER", cb_msg)
            self.assertIn("GDK/Context7", cb_msg)


class TestAutoModelMode(unittest.TestCase):
    @staticmethod
    def _run_hook_args(
        script_name: str,
        payload: dict[str, Any],
        extra_args: list[str] | None = None,
        env_extra: dict[str, str] | None = None,
    ) -> tuple[int, str, dict[str, Any]]:
        merged_env = {"PLANNER_DISABLE_TELEMETRY": "1"}
        if env_extra:
            merged_env.update(env_extra)
        cli_args = list(extra_args or [])
        if FAST_MODE:
            mod = _load_mod(HOOKS_DIR / script_name)
            rc = 0
            old_argv = sys.argv
            try:
                sys.argv = [str(HOOKS_DIR / script_name), *cli_args]
                with _patched_env(merged_env, stdin_txt=json.dumps(payload)) as (out_buf, err_buf):
                    try:
                        mod.main()
                    except SystemExit as exc:
                        rc = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
                    out_txt = out_buf.getvalue().strip()
                    err_txt = err_buf.getvalue().strip()
            finally:
                sys.argv = old_argv
            parsed = json.loads(out_txt) if out_txt.startswith("{") else ({"_raw": out_txt} if out_txt else {})
            return rc, err_txt, parsed

        env = os.environ.copy()
        env.update(merged_env)
        res = subprocess.run(
            [sys.executable, str(HOOKS_DIR / script_name), *cli_args],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        out_txt = res.stdout.strip()
        parsed = json.loads(out_txt) if out_txt.startswith("{") else ({"_raw": out_txt} if out_txt else {})
        return res.returncode, res.stderr.strip(), parsed

    def test_seed_cache_hit_fast_path_and_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            cache_file = repo / ".cache_models.json"
            prof_auto = {"schema_version": 3, "planner_mode": "auto"}
            base_env = {
                "PLANNER_MODEL_CACHE_FILE": str(cache_file),
                "PLANNER_MODEL_OFFLINE": "1",
                "PLANNER_MODEL_DISABLE_AGY_CLI": "1",
                "PLANNER_MODE": "",
            }

            with _patched_env(base_env):
                # Seeded frontier/orchestrator models -> lean (zero network)
                for m in (
                    "gemini-4-neon",
                    "Gemini 4 Neon (Medium)",
                    "gemini-4-neon-xhigh",
                    "gemini-pro-orchestrator-neon",
                    "Orchestrator (Carbon)",
                    "claude-opus-5-5",
                ):
                    mode, src, _ = planner_state.resolve_planner_mode_info(prof_auto, {"modelName": m})
                    self.assertEqual(mode, "lean", m)
                    self.assertEqual(src, "auto:seed", m)

                # Seeded lightweight/executor models -> strict
                for m in ("gemini-4-hydrogen", "gemini-3.6-flash-medium", "claude-sonnet-5-5", "gpt-oss-120b"):
                    mode, src, _ = planner_state.resolve_planner_mode_info(prof_auto, {"modelName": m})
                    self.assertEqual(mode, "strict", m)
                    self.assertEqual(src, "auto:seed", m)

                # Missing or literal "auto" -> safe lean
                self.assertEqual(planner_state.resolve_planner_mode_info(prof_auto, {})[:2], ("lean", "auto:no_model"))
                self.assertEqual(
                    planner_state.resolve_planner_mode_info(prof_auto, {"modelName": "auto"})[:2],
                    ("lean", "auto:no_model"),
                )

                # Zero regex/keyword guessing: unknown models stay safe lean ("auto:unseen")
                for unseen_m in ("future-flash-9000", "future-sonnet-9", "future-orchestrator-z"):
                    mode, src, _ = planner_state.resolve_planner_mode_info(prof_auto, {"modelName": unseen_m})
                    self.assertEqual(mode, "lean", unseen_m)
                    self.assertEqual(src, "auto:unseen", unseen_m)

                # Precedence: PLANNER_MODE env > profile.planner_mode > auto_mode.overrides > cache > seed
                override_prof = {
                    "schema_version": 3,
                    "planner_mode": "auto",
                    "auto_mode": {"overrides": {"gemini-4-neon": "strict", "my-custom-v9": "strict"}},
                }
                self.assertEqual(
                    planner_state.resolve_planner_mode_info(override_prof, {"modelName": "gemini-4-neon"})[:2],
                    ("strict", "auto:profile_override"),
                )
                self.assertEqual(
                    planner_state.resolve_planner_mode_info(override_prof, {"modelName": "my-custom-v9"})[:2],
                    ("strict", "auto:profile_override"),
                )
                strict_prof = {"schema_version": 3, "planner_mode": "strict"}
                self.assertEqual(
                    planner_state.resolve_planner_mode_info(strict_prof, {"modelName": "gemini-4-neon"})[:2],
                    ("strict", "profile"),
                )
                with _patched_env({"PLANNER_MODE": "lean"}):
                    self.assertEqual(
                        planner_state.resolve_planner_mode_info(strict_prof, {"modelName": "gemini-3.6-flash-medium"})[:2],
                        ("lean", "env"),
                    )

                # Cache overrides seed
                model_mode_cache.set_model_mode("gemini-4-hydrogen", "lean", why="user override", cache_path=cache_file)
                self.assertEqual(
                    planner_state.resolve_planner_mode_info(prof_auto, {"modelName": "gemini-4-hydrogen"})[:2],
                    ("lean", "auto:cache:ai"),
                )

                # Fast-path timing: 50 lookups < 250ms (PRoot-safe)
                t0 = time.monotonic()
                for _ in range(50):
                    planner_state.resolve_planner_mode_info(prof_auto, {"modelName": "Gemini 4 Neon (Medium)"})
                self.assertLess(time.monotonic() - t0, 0.25)

            # Known model in PreInvocation -> zero MODEL_MODE_CLASSIFY & live mid-conversation switch
            (repo / ".agents").mkdir()
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof_auto), encoding="utf-8")
            src_f = repo / "app.py"
            src_f.write_text("x = 1\n", encoding="utf-8")
            complex_prompt = "1. Refactor auth\n2. Add pytest tests\n3. Update API routes"

            _, _, pre_known = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-4-neon",
                "lastUserInput": complex_prompt,
                "invocationNum": 1,
            }, env_extra=base_env)
            self.assertNotIn("MODEL_MODE_CLASSIFY", json.dumps(pre_known))

            _, _, dec_neon = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-4-neon",
                "lastUserInput": complex_prompt,
                "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "x = 1", "Replacement": "x = 2"}},
            }, env_extra=base_env)
            self.assertEqual(dec_neon.get("decision"), "allow")

            _, _, dec_flash = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-3.6-flash-medium",
                "lastUserInput": complex_prompt,
                "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "x = 1", "Replacement": "x = 2"}},
            }, env_extra=base_env)
            self.assertEqual(dec_flash.get("decision"), "deny")
            self.assertIn("PLAN GATE", dec_flash.get("reason", ""))

    def test_unseen_model_ai_classification_and_persistence(self) -> None:
        hits = {"count": 0}
        mock_md = (
            "# Choose a model\n\n"
            "## Reasoning model\n"
            "| Model | Free | Pro | Ultra | Enterprise |\n"
            "| Gemini 5 Krypton | ✅ | ✅ | ✅ | ✅ |\n\n"
            "### Gemini 5 Krypton\n"
            "Fast, lightweight everyday coding and execution model for routine edits.\n"
        ).encode("utf-8")

        class MockDocsHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hits["count"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.end_headers()
                self.wfile.write(mock_md)

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), MockDocsHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
                repo = Path(td)
                init_git_repo(repo)
                (repo / ".agents").mkdir()
                (repo / ".agents" / "planner_profile.json").write_text(
                    json.dumps({"schema_version": 3, "planner_mode": "auto"}),
                    encoding="utf-8",
                )
                src_f = repo / "app.py"
                src_f.write_text("x = 1\n", encoding="utf-8")
                cache_file = repo / ".cache_models.json"
                docs_url = f"http://127.0.0.1:{port}/docs/models.md"
                env_live = {
                    "PLANNER_MODEL_CACHE_FILE": str(cache_file),
                    "PLANNER_MODEL_DOCS_URL": docs_url,
                    "PLANNER_MODEL_DISABLE_AGY_CLI": "1",
                    "PLANNER_MODEL_COOLDOWN_SECS": "900",
                    "PLANNER_MODE": "",
                }
                complex_prompt = "1. Refactor parser\n2. Add unit tests\n3. Update docs"

                # First unseen invocation fetches docs once & injects compact prompt while temporarily lean
                _, _, pre1 = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-5-krypton-high",
                    "lastUserInput": complex_prompt,
                    "invocationNum": 1,
                }, env_extra=env_live)
                self.assertEqual(hits["count"], 1)
                msg1 = pre1["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[MODEL_MODE_CLASSIFY|model=gemini-5-krypton-high|key=gemini-5-krypton|tmp=lean]", msg1)
                self.assertIn("CRITERIA|", msg1)
                self.assertIn("CTX|", msg1)
                self.assertIn("Krypton", msg1)
                self.assertIn('model-mode set "gemini-5-krypton"', msg1)

                # While unclassified -> safe lean (no PLAN GATE block)
                _, _, dec_tmp = run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-5-krypton-high",
                    "lastUserInput": complex_prompt,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "x = 1", "Replacement": "x = 2"}},
                }, env_extra=env_live)
                self.assertEqual(dec_tmp.get("decision"), "allow")

                # Second invocation in same turn -> NO duplicate classify prompt & NO extra HTTP fetch
                _, _, pre2 = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-5-krypton-high",
                    "lastUserInput": complex_prompt,
                    "invocationNum": 2,
                }, env_extra=env_live)
                self.assertEqual(hits["count"], 1)
                self.assertNotIn("MODEL_MODE_CLASSIFY", json.dumps(pre2))

                # Persist AI verdict via CLI -> strict
                res_set = run_script("plan_tool.py", [
                    "--workspace", str(repo), "model-mode", "set", "gemini-5-krypton", "strict",
                    "--why", "Fast lightweight everyday executor",
                ], env_extra=env_live)
                self.assertEqual(res_set.returncode, 0, res_set.stderr)
                self.assertIn("MODEL_MODE_SET|key=gemini-5-krypton|mode=strict|src=ai|", res_set.stdout)

                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                self.assertEqual(cached["models"]["gemini-5-krypton"]["mode"], "strict")
                self.assertNotIn("gemini-5-krypton", cached["pending"])

                # New turn with different effort suffix -> 0 network, cached strict enforces PLAN GATE
                new_prompt = "1. Refactor cache\n2. Add pytest tests\n3. Update API routes"
                _, _, pre3 = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-5-krypton-low",
                    "lastUserInput": new_prompt,
                    "invocationNum": 1,
                }, env_extra=env_live)
                self.assertEqual(hits["count"], 1)
                self.assertNotIn("MODEL_MODE_CLASSIFY", json.dumps(pre3))

                _, _, dec_strict = run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-5-krypton-low",
                    "lastUserInput": new_prompt,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "x = 1", "Replacement": "x = 2"}},
                }, env_extra=env_live)
                self.assertEqual(dec_strict.get("decision"), "deny")
                self.assertIn("PLAN GATE", dec_strict.get("reason", ""))

                # Verify CLI get / list / clear subcommands
                res_get = run_script("plan_tool.py", [
                    "--workspace", str(repo), "model-mode", "get", "gemini-5-krypton-low",
                ], env_extra=env_live)
                self.assertEqual(res_get.returncode, 0)
                self.assertIn("MODEL_MODE|key=gemini-5-krypton|mode=strict|src=auto:cache:ai", res_get.stdout)

                res_list = run_script("plan_tool.py", ["--workspace", str(repo), "model-mode", "list"], env_extra=env_live)
                self.assertEqual(res_list.returncode, 0)
                self.assertIn("gemini-5-krypton|strict|ai|", res_list.stdout)

                res_clr = run_script("plan_tool.py", [
                    "--workspace", str(repo), "model-mode", "clear", "gemini-5-krypton",
                ], env_extra=env_live)
                self.assertEqual(res_clr.returncode, 0)
                self.assertIn("MODEL_MODE_CLEARED|removed=1", res_clr.stdout)
        finally:
            server.shutdown()
            server.server_close()

    def test_unseen_model_offline_fallback_and_cooldown(self) -> None:
        hits = {"count": 0}

        class MockDocsHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hits["count"] += 1
                self.send_response(200)
                self.send_header("Content-Type", "text/markdown; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"# Models\n| Gemini 9 Offline | New |\n")

            def log_message(self, fmt: str, *args: Any) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), MockDocsHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
                repo = Path(td)
                init_git_repo(repo)
                (repo / ".agents").mkdir()
                (repo / ".agents" / "planner_profile.json").write_text(
                    json.dumps({"schema_version": 3, "planner_mode": "auto"}),
                    encoding="utf-8",
                )
                src_f = repo / "app.py"
                src_f.write_text("x = 1\n", encoding="utf-8")
                cache_file = repo / ".cache_models.json"
                docs_url = f"http://127.0.0.1:{port}/docs/models.md"

                env_off = {
                    "PLANNER_MODEL_CACHE_FILE": str(cache_file),
                    "PLANNER_MODEL_OFFLINE": "1",
                    "PLANNER_MODEL_DISABLE_AGY_CLI": "1",
                    "PLANNER_MODEL_COOLDOWN_SECS": "3600",
                    "PLANNER_MODE": "",
                }
                prompt1 = "1. Refactor auth\n2. Add tests\n3. Update docs"
                _, _, pre_off = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-9-offline",
                    "lastUserInput": prompt1,
                    "invocationNum": 1,
                }, env_extra=env_off)
                self.assertNotIn("MODEL_MODE_CLASSIFY", json.dumps(pre_off))

                # Safe lean when offline (no PLAN GATE)
                _, _, dec_off = run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-9-offline",
                    "lastUserInput": prompt1,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "x = 1", "Replacement": "x = 2"}},
                }, env_extra=env_off)
                self.assertEqual(dec_off.get("decision"), "allow")

                cache = json.loads(cache_file.read_text(encoding="utf-8"))
                pend = cache["pending"]["gemini-9-offline"]
                self.assertEqual(pend["status"], "offline")
                self.assertGreater(pend["next_retry_ts"], pend["last_attempt_ts"])

                # Next turn inside cooldown -> 0 HTTP requests
                env_on = {
                    "PLANNER_MODEL_CACHE_FILE": str(cache_file),
                    "PLANNER_MODEL_DOCS_URL": docs_url,
                    "PLANNER_MODEL_DISABLE_AGY_CLI": "1",
                    "PLANNER_MODEL_COOLDOWN_SECS": "3600",
                    "PLANNER_MODE": "",
                }
                _, _, pre_cd = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-9-offline",
                    "lastUserInput": "Retry check",
                    "invocationNum": 1,
                }, env_extra=env_on)
                self.assertEqual(hits["count"], 0)
                self.assertNotIn("MODEL_MODE_CLASSIFY", json.dumps(pre_cd))

                # Expire cooldown -> triggers fetch & classification prompt once
                cache["pending"]["gemini-9-offline"]["next_retry_ts"] = 0
                cache_file.write_text(json.dumps(cache), encoding="utf-8")
                _, _, pre_retry = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-9-offline",
                    "lastUserInput": "Retry after cooldown",
                    "invocationNum": 1,
                }, env_extra=env_on)
                self.assertEqual(hits["count"], 1)
                msg_retry = pre_retry["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[MODEL_MODE_CLASSIFY|model=gemini-9-offline|key=gemini-9-offline|tmp=lean]", msg_retry)
        finally:
            server.shutdown()
            server.server_close()

    def test_native_plan_mode_auto_pin_and_handoff_no_collision(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir()
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 3, "planner_mode": "auto"}),
                encoding="utf-8",
            )
            src_f = repo / "app.py"
            src_f.write_text("x = 1\n", encoding="utf-8")
            cache_file = repo / ".cache_models.json"
            env_pin = {
                "PLANNER_MODEL_CACHE_FILE": str(cache_file),
                "PLANNER_MODEL_OFFLINE": "1",
                "PLANNER_MODEL_DISABLE_AGY_CLI": "1",
                "PLANNER_MODE": "",
            }

            # 1. PreToolUse --pre on exit_plan_mode auto-pins unseen model to lean
            _, _, pre_pin = self._run_hook_args(
                "planner_post_tool.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "future-planner-x",
                    "toolCall": {"name": "exit_plan_mode", "args": {}},
                },
                extra_args=["--pre"],
                env_extra=env_pin,
            )
            self.assertEqual(pre_pin.get("decision"), "allow")
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(cache["models"]["future-planner-x"]["mode"], "lean")
            self.assertEqual(cache["models"]["future-planner-x"]["source"], "native_plan_tool")

            # 2. PostToolUse on enter_plan_mode upgrades previously strict model to lean
            with _patched_env(env_pin):
                model_mode_cache.set_model_mode("hybrid-exec-y", "strict", why="initial", cache_path=cache_file)
            _, _, post_pin = self._run_hook_args(
                "planner_post_tool.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "hybrid-exec-y",
                    "toolCall": {"name": "enter_plan_mode", "args": {}},
                },
                env_extra=env_pin,
            )
            self.assertEqual(post_pin, {})
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(cache["models"]["hybrid-exec-y"]["mode"], "lean")
            self.assertEqual(cache["models"]["hybrid-exec-y"]["source"], "native_plan_tool")

            # 3. Mid-turn Orchestrator handoff to seeded strict executor (gemini-4-hydrogen) keeps lean -> NO collision!
            turn1_prompt = "1. Refactor auth\n2. Add pytest tests\n3. Update API routes"
            run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-pro-orchestrator-neon",
                "lastUserInput": turn1_prompt,
                "invocationNum": 1,
            }, env_extra=env_pin)
            self._run_hook_args(
                "planner_post_tool.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "modelName": "gemini-pro-orchestrator-neon",
                    "lastUserInput": turn1_prompt,
                    "toolCall": {"name": "exit_plan_mode", "args": {}},
                },
                extra_args=["--pre"],
                env_extra=env_pin,
            )
            _, _, dec_handoff = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-4-hydrogen",
                "lastUserInput": turn1_prompt,
                "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "x = 1", "Replacement": "x = 2"}},
            }, env_extra=env_pin)
            self.assertEqual(dec_handoff.get("decision"), "allow")

            # 4. New standalone turn directly on gemini-4-hydrogen -> strict enforces PLAN GATE
            turn2_prompt = "1. Refactor cache\n2. Add pytest tests\n3. Update API routes"
            run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-4-hydrogen",
                "lastUserInput": turn2_prompt,
                "invocationNum": 1,
            }, env_extra=env_pin)
            _, _, dec_new = run_hook("planner_guard_files.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-4-hydrogen",
                "lastUserInput": turn2_prompt,
                "toolCall": {"name": "edit_file", "args": {"Path": str(src_f), "Target": "x = 1", "Replacement": "x = 2"}},
            }, env_extra=env_pin)
            self.assertEqual(dec_new.get("decision"), "deny")
            self.assertIn("PLAN GATE", dec_new.get("reason", ""))


class TestSymbolicTelegraphicStyle(unittest.TestCase):
    def test_symbolic_telegraphic_en_rules_templates_and_nudges(self) -> None:
        agents_txt = (PLUGIN_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        mem_skill = (PLUGIN_ROOT / "skills" / "project-memory" / "SKILL.md").read_text(encoding="utf-8")
        plan_skill = (PLUGIN_ROOT / "skills" / "dynamic-planner" / "SKILL.md").read_text(encoding="utf-8")

        for txt in (agents_txt, mem_skill, plan_skill):
            self.assertIn("symbolic telegraphic en", txt.lower())
        self.assertIn("user's language", agents_txt)
        self.assertIn("regardless of chat language", agents_txt)

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            planner_state.bootstrap_workspace(repo)

            docs_dir = repo / ".agents" / "docs"
            for name in ("PROJECT_HISTORY.md", "SAVED_IDEAS.md", "EXTRA_REQUESTS.md"):
                content = (docs_dir / name).read_text(encoding="utf-8")
                self.assertIn("STYLE|lossless symbolic telegraphic EN", content)
                self.assertIn("->", content)

            _, pending = planner_state.get_pending_extra_requests(repo, {})
            self.assertEqual(pending, [])

            # Stale memory docs + 2 dirty code files trigger MEMORY_FEEDBACK with symbolic telegraphic EN hint
            old_ts = time.time() - 7200
            for doc in docs_dir.glob("*.md"):
                os.utime(doc, (old_ts, old_ts))
            for idx in range(2):
                (repo / f"mod_{idx}.py").write_text(f"val = {idx}\n", encoding="utf-8")

            conv_id = f"sym_style_test_{os.getpid()}"
            marker = Path(f"/tmp/.agy_mem_reminded_{conv_id}")
            if marker.exists():
                marker.unlink()
            try:
                _, _, dec_mem = run_hook("planner_guard_command.py", {
                    "conversationId": conv_id,
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'test'"}},
                })
                self.assertEqual(dec_mem.get("decision"), "deny")
                self.assertIn("symbolic telegraphic EN", dec_mem.get("reason", ""))
            finally:
                if marker.exists():
                    marker.unlink()

            # Long-chat QUOTA TIP nudge includes symbolic telegraphic EN guidance
            run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Check status",
                "invocationNum": 1,
            })
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            hs = json.loads(hook_file.read_text(encoding="utf-8"))
            hs["total_turns"] = 25
            hs["handoff_nudged"] = False
            hook_file.write_text(json.dumps(hs), encoding="utf-8")
            _, _, nudge_out = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Turn 26",
                "invocationNum": 1,
            })
            nudge_str = json.dumps(nudge_out)
            self.assertIn("QUOTA TIP", nudge_str)
            self.assertIn("symbolic telegraphic EN", nudge_str)

    def test_auto_upgrade_legacy_profile_and_empty_boilerplate_docs(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            agents_dir = repo / ".agents"
            docs_dir = agents_dir / "docs"
            docs_dir.mkdir(parents=True)

            v1_text = (FIXTURES_DIR / "profile_v1_generic.json").read_text(encoding="utf-8")
            prof_file = agents_dir / "planner_profile.json"
            prof_file.write_text(v1_text, encoding="utf-8")

            (docs_dir / "PROJECT_HISTORY.md").write_text(
                "# Project History & Engineering Pitfalls (`PROJECT_HISTORY.md`)\n\n"
                "> **Chronological Archive Only:** Never write `Current State`.\n\n"
                "## 1. Environment & Stack Overview\n"
                "- (Document runtime/build/test commands and key environments here.)\n\n"
                "## 2. Technical Lessons & Known Pitfalls\n"
                "- (Record non-obvious bugs, edge cases, and invariants so future sessions never repeat them.)\n\n"
                "## 3. Version History (Newest First)\n"
                "<!-- MAINTENANCE RULE: Always PREPEND -->\n",
                encoding="utf-8",
            )
            (docs_dir / "SAVED_IDEAS.md").write_text(
                "# Saved Ideas & Archived Prototypes (`SAVED_IDEAS.md`)\n\n"
                "> Stores promising ideas.\n\n---\n",
                encoding="utf-8",
            )
            (docs_dir / "EXTRA_REQUESTS.md").write_text(
                "# Extra Request Queue (Parallel `/btw` Threads)\n\n"
                "> **Instructions for the Primary Agent:**\n"
                "> Before finishing any task, read this file.\n\n"
                "## Pending Extra Requests\n(No pending requests.)\n\n"
                "## Completed Requests\n(No completed requests recorded yet.)\n",
                encoding="utf-8",
            )

            rc, err, ss = run_hook("planner_session_start.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
            })
            self.assertEqual(rc, 0, err)
            ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("AUTO_UPGRADED|", ss_msg)
            self.assertNotIn("DOCS_AUTO_MIGRATE", ss_msg)

            upgraded_prof = json.loads(prof_file.read_text(encoding="utf-8"))
            self.assertEqual(upgraded_prof["schema_version"], 5)
            self.assertEqual(upgraded_prof["docs_format_version"], 1)
            self.assertEqual(upgraded_prof["custom_owner_note"], "preserve-me-losslessly")

            for name in ("PROJECT_HISTORY.md", "SAVED_IDEAS.md", "EXTRA_REQUESTS.md"):
                self.assertIn("STYLE|lossless symbolic telegraphic EN", (docs_dir / name).read_text(encoding="utf-8"))
            self.assertEqual(planner_state.get_pending_extra_requests(repo, {})[1], [])

    def test_auto_migrate_populated_legacy_docs_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            agents_dir = repo / ".agents"
            docs_dir = agents_dir / "docs"
            docs_dir.mkdir(parents=True)

            v2_prof = {"schema_version": 2, "project_name": "PopulatedLegacy", "build_rules": []}
            prof_file = agents_dir / "planner_profile.json"
            prof_file.write_text(json.dumps(v2_prof), encoding="utf-8")

            pop_hist = "# Project History\n\n## 3. Version History\n- 2026-01-10: Corrigido bug no AudioTrack\n"
            pop_ideas = "# Saved Ideas\n\n- Ideia shader bloom com render target separado\n"
            empty_extra = (
                "# Extra Request Queue\n\n"
                "## Pending Extra Requests\n(No pending requests.)\n\n"
                "## Completed Requests\n(No completed requests recorded yet.)\n"
            )
            (docs_dir / "PROJECT_HISTORY.md").write_text(pop_hist, encoding="utf-8")
            (docs_dir / "SAVED_IDEAS.md").write_text(pop_ideas, encoding="utf-8")
            (docs_dir / "EXTRA_REQUESTS.md").write_text(empty_extra, encoding="utf-8")

            # 1. SessionStart upgrades profile v2->v4 & empty EXTRA_REQUESTS.md, preserves populated docs byte-for-byte
            rc, err, ss = run_hook("planner_session_start.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
            })
            self.assertEqual(rc, 0, err)
            ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("DOCS_AUTO_MIGRATE|v0->v1", ss_msg)
            self.assertIn("PROJECT_HISTORY.md", ss_msg)
            self.assertIn("SAVED_IDEAS.md", ss_msg)
            self.assertNotIn("EXTRA_REQUESTS.md", ss_msg.split("DOCS_AUTO_MIGRATE", 1)[1].split("ACT:", 1)[0])

            prof_after_ss = json.loads(prof_file.read_text(encoding="utf-8"))
            self.assertEqual(prof_after_ss["schema_version"], 5)
            self.assertEqual(prof_after_ss.get("docs_format_version", 0), 0)
            self.assertEqual((docs_dir / "PROJECT_HISTORY.md").read_text(encoding="utf-8"), pop_hist)
            self.assertEqual((docs_dir / "SAVED_IDEAS.md").read_text(encoding="utf-8"), pop_ideas)
            self.assertIn("STYLE|lossless symbolic telegraphic EN", (docs_dir / "EXTRA_REQUESTS.md").read_text(encoding="utf-8"))

            # 2. PreInvocation injects [DOCS_AUTO_MIGRATE once per turn & Neon handoff does not re-inject
            prompt = "Fix bug in AudioTrack"
            _, _, pre1 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": prompt,
                "invocationNum": 1,
            })
            pre1_msg = pre1["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[DOCS_AUTO_MIGRATE|v0->v1|", pre1_msg)

            _, _, pre_handoff = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": prompt,
                "invocationNum": 1,
            })
            self.assertEqual(pre_handoff, {})

            # 3. docs-migrated fails before populated docs are converted
            dm_fail = run_script("plan_tool.py", ["--workspace", str(repo), "docs-migrated"])
            self.assertNotEqual(dm_fail.returncode, 0)
            self.assertIn("DOCS_MIGRATION_INCOMPLETE", dm_fail.stdout)

            # 4. Convert populated docs and stamp docs_format_version=1
            (docs_dir / "PROJECT_HISTORY.md").write_text(
                "# Project History\n> STYLE|lossless symbolic telegraphic EN ONLY\n- 2026-01-10|fix|AudioTrack glitch -> sync buffer\n",
                encoding="utf-8",
            )
            (docs_dir / "SAVED_IDEAS.md").write_text(
                "# Saved Ideas\n> STYLE|lossless symbolic telegraphic EN ONLY\n- IDEA|bloom shader -> deferred | offscreen RT\n",
                encoding="utf-8",
            )
            dm_ok = run_script("plan_tool.py", ["--workspace", str(repo), "docs-migrated"])
            self.assertEqual(dm_ok.returncode, 0, dm_ok.stdout + dm_ok.stderr)
            self.assertIn("DOCS_MIGRATED|docs_format_version=1", dm_ok.stdout)
            prof_done = json.loads(prof_file.read_text(encoding="utf-8"))
            self.assertEqual(prof_done["docs_format_version"], 1)

            # 5. Fast path on subsequent SessionStart & new-turn PreInvocation
            _, _, ss2 = run_hook("planner_session_start.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
            })
            self.assertNotIn("DOCS_AUTO_MIGRATE", ss2["injectSteps"][0]["systemMessage"]["systemMessage"])
            _, _, pre2 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "New task turn 2",
                "invocationNum": 1,
            })
            self.assertNotIn("DOCS_AUTO_MIGRATE", json.dumps(pre2))

    def test_handoff_v1_marker_and_future_schema_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            planner_state.bootstrap_workspace(repo)

            ho = run_script("plan_tool.py", ["--workspace", str(repo), "handoff", "--summary", "fix|a.py", "--next", "test"])
            self.assertEqual(ho.returncode, 0, ho.stdout + ho.stderr)
            ho_txt = (repo / ".agents" / "docs" / "HANDOFF.md").read_text(encoding="utf-8")
            self.assertIn("fmt=1", ho_txt)
            self.assertTrue(planner_state.doc_has_current_format(".agents/docs/HANDOFF.md", ho_txt))

            future_prof = {"schema_version": 99, "docs_format_version": 99, "project_name": "FutureApp"}
            future_raw = json.dumps(future_prof)
            prof_path = repo / ".agents" / "planner_profile.json"
            prof_path.write_text(future_raw, encoding="utf-8")
            up = planner_state.auto_upgrade_workspace(repo)
            self.assertIsNone(up["profile_migrated"])
            self.assertEqual(prof_path.read_text(encoding="utf-8"), future_raw)

    def test_verify_universal_dedup_plugin_tests_and_git_stat(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            # 1. should_run_plugin_tests skips redundant re-run when tests already passed since last plugin edit
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            hook_file.parent.mkdir(parents=True, exist_ok=True)
            now = time.time()
            hook_file.write_text(json.dumps({
                "needs_plugin_tests": False,
                "last_plugin_edit_ts": now - 10,
                "last_plugin_test_ts": now - 1,
                "needs_build": True,
                "needs_verify": True,
                "file_edit_counts": {"app.py": 3},
                "file_edit_last_inv": {"app.py": "1:2"},
            }), encoding="utf-8")
            with _patched_env({"PLANNER_ARTIFACT_DIR": art, "CAVERN_ARTIFACT_DIR": art}):
                self.assertFalse(verify_universal.should_run_plugin_tests(PLUGIN_ROOT, PLUGIN_ROOT, ["README.md"], False))
                self.assertTrue(verify_universal.should_run_plugin_tests(PLUGIN_ROOT, PLUGIN_ROOT, ["README.md"], True))

            hook_file.write_text(json.dumps({
                "needs_plugin_tests": True,
                "last_plugin_edit_ts": now,
                "last_plugin_test_ts": now - 10,
            }), encoding="utf-8")
            with _patched_env({"PLANNER_ARTIFACT_DIR": art, "CAVERN_ARTIFACT_DIR": art}):
                self.assertTrue(verify_universal.should_run_plugin_tests(repo, PLUGIN_ROOT, [], False))

            # 2. Chained `pytest && python3 verify_universal.py` clears BOTH needs_verify AND needs_build
            hook_file.write_text(json.dumps({
                "needs_build": True,
                "needs_verify": True,
                "file_edit_counts": {"app.py": 3},
                "file_edit_last_inv": {"app.py": "1:2"},
            }), encoding="utf-8")
            run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "exitCode": 0,
                "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q && python3 scripts/verify_universal.py"}},
            })
            hs_after = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertFalse(hs_after.get("needs_verify"))
            self.assertFalse(hs_after.get("needs_build"))
            self.assertEqual(hs_after.get("file_edit_counts"), {})

            # 3. verify_universal.py --git-stat appends git status -s and git diff --stat
            (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
            res_gs = run_script(
                "verify_universal.py",
                ["--workspace", str(repo), "--git-stat"],
                cwd=repo,
                env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1", "PLANNER_ARTIFACT_DIR": art, "CAVERN_ARTIFACT_DIR": art},
            )
            self.assertEqual(res_gs.returncode, 0, res_gs.stdout + res_gs.stderr)
            self.assertIn("UNIVERSAL VERIFY PASS", res_gs.stdout)
            self.assertIn("M app.py", res_gs.stdout)
            self.assertIn("1 file changed", res_gs.stdout)

    def test_plugin_edits_not_double_counted_in_blast_radius(self) -> None:
        with tempfile.TemporaryDirectory() as art:
            run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(PLUGIN_ROOT)],
                "artifactDirectoryPath": art,
                "lastUserInput": "Fix hook bug",
                "invocationNum": 1,
            })
            for rel in ("hooks/planner_stop.py", "hooks/planner_state.py", "scripts/plan_tool.py"):
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(PLUGIN_ROOT)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(PLUGIN_ROOT / rel)}},
                })
            hs = json.loads((Path(art) / "scratch" / ".hook_state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(hs.get("plugin_files_edited") or []), 3)
            self.assertEqual(hs.get("code_files_edited") or [], [])

    def test_root_agents_md_auto_migration_and_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            planner_state.bootstrap_workspace(repo)
            # Simulate an outdated project that also has verbose root AGENTS.md
            prof_file = repo / ".agents" / "planner_profile.json"
            prof = json.loads(prof_file.read_text(encoding="utf-8"))
            prof["docs_format_version"] = 0
            prof_file.write_text(json.dumps(prof), encoding="utf-8")

            root_agents = repo / "AGENTS.md"
            verbose_agents = "# Project Rules\n\nPlease make sure to always run npm test before pushing.\n"
            root_agents.write_text(verbose_agents, encoding="utf-8")

            managed = planner_state.get_managed_project_docs(repo, prof)
            self.assertIn("AGENTS.md", managed)

            rc, err, ss = run_hook("planner_session_start.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
            })
            self.assertEqual(rc, 0, err)
            ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("DOCS_AUTO_MIGRATE|v0->v1", ss_msg)
            self.assertIn("AGENTS.md", ss_msg)
            # Never overwritten by Python
            self.assertEqual(root_agents.read_text(encoding="utf-8"), verbose_agents)

            # Opt-out via docs_migration.include_root_agent_docs: false excludes root AGENTS.md
            prof["docs_migration"] = {"include_root_agent_docs": False}
            prof_file.write_text(json.dumps(prof), encoding="utf-8")
            self.assertNotIn("AGENTS.md", planner_state.get_managed_project_docs(repo, prof))

            # Re-enable, convert AGENTS.md, and stamp docs-migrated
            del prof["docs_migration"]
            prof_file.write_text(json.dumps(prof), encoding="utf-8")
            root_agents.write_text(
                "# Rules\n> STYLE|lossless symbolic telegraphic EN ONLY\n- Pre-push -> `npm test`.\n",
                encoding="utf-8",
            )
            dm = run_script("plan_tool.py", ["--workspace", str(repo), "docs-migrated"])
            self.assertEqual(dm.returncode, 0, dm.stdout + dm.stderr)
            self.assertEqual(json.loads(prof_file.read_text(encoding="utf-8"))["docs_format_version"], 1)

    def test_unstructured_prose_skips_auto_reqs_echo(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            prose = (
                "Eu percebi que tem um problema no sistema. "
                "Precisa melhorar o cache da api no servidor e também corrigir o fluxo de build e testes antes de publicar a nova versão."
            )
            _, _, pre = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": prose,
                "invocationNum": 1,
            })
            msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[Triage|", msg)
            self.assertIn("JIT|", msg)
            self.assertNotIn("REQS|", msg)


class TestSelfDiagnostics(unittest.TestCase):
    def test_diagnostics_isolation_redaction_and_ring_buffer(self) -> None:
        # 1. Isolated during tests without PLANNER_DIAGNOSTICS_DIR
        with _patched_env({"PLANNER_DISABLE_TELEMETRY": "1", "PLANNER_DIAGNOSTICS_DIR": ""}):
            self.assertIsNone(plugin_diagnostics.resolve_diagnostics_file())
            self.assertFalse(plugin_diagnostics.record_anomaly("hook_slow", "test.py", "sig", "detail"))

        # 2. Secret redaction + ring-buffer trimming
        with tempfile.TemporaryDirectory() as diag_dir:
            fake_ghp = "ghp_" + "A1b2C3d4E5" * 3
            fake_sk = "sk-" + "proj-" + "AbCdEf123456789012"
            fake_bearer = "Bearer " + "tokSecretVal123456"
            with _patched_env({"PLANNER_DIAGNOSTICS_DIR": diag_dir}):
                ok = plugin_diagnostics.record_anomaly(
                    "hook_exception",
                    "test_hook.py",
                    "ValueError:test",
                    f"bad {fake_ghp} and {fake_sk} auth={fake_bearer}",
                )
                self.assertTrue(ok)
                diag_file = Path(diag_dir) / "anomalies.jsonl"
                txt = diag_file.read_text(encoding="utf-8")
                self.assertNotIn(fake_ghp, txt)
                self.assertNotIn(fake_sk, txt)
                self.assertNotIn("tokSecretVal123456", txt)
                self.assertIn("<REDACTED>", txt)

                # Write >240 bulky entries to exceed TRIM_THRESHOLD_BYTES and cap at <= 200 lines
                pad = "X" * 190
                for idx in range(250):
                    plugin_diagnostics.record_anomaly("hook_slow", "test.py", f"s:{idx}", f"{idx}:{pad}")
                lines = [ln for ln in diag_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertLessEqual(len(lines), plugin_diagnostics.MAX_ANOMALY_LINES)

    def test_diagnostics_detectors_and_cli_report(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art, tempfile.TemporaryDirectory() as diag_dir:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
            planner_state.bootstrap_workspace(repo)
            env_diag = {"PLANNER_DIAGNOSTICS_DIR": diag_dir}

            # 1. record_hook_exception captures exception type + frame
            with _patched_env(env_diag):
                try:
                    raise RuntimeError("boom_diag_test")
                except RuntimeError as exc:
                    self.assertTrue(plugin_diagnostics.record_hook_exception("fake_hook.py", exc, repo=repo))

            # 2. stop_gate_loop: 2 consecutive identical Stop blocks record loop; passing Stop resets streak
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            hook_file.parent.mkdir(parents=True, exist_ok=True)
            hook_file.write_text(json.dumps({"needs_build": True, "code_files_edited": ["app.py"]}), encoding="utf-8")
            for _ in range(2):
                _, _, st = run_hook("planner_stop.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "fullyIdle": True,
                    "terminationReason": "NO_TOOL_CALL",
                }, env_extra=env_diag)
                self.assertEqual(st.get("decision"), "continue")

            hs = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(hs.get("stop_block_streak"), 2)
            hs["needs_build"] = False
            hook_file.write_text(json.dumps(hs), encoding="utf-8")
            _, _, st_ok = run_hook("planner_stop.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
            }, env_extra=env_diag)
            self.assertEqual(st_ok, {})
            self.assertEqual(json.loads(hook_file.read_text(encoding="utf-8")).get("stop_block_streak"), 0)

            # 3. guard_deny_burst: 2 consecutive read-budget denies in same turn
            big_py = repo / "big.py"
            big_py.write_text("\n".join(f"x_{i} = {i}" for i in range(340)), encoding="utf-8")
            for _ in range(2):
                _, _, rd = run_hook("planner_guard_read.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "read_file", "args": {"Path": str(big_py)}},
                }, env_extra=env_diag)
                self.assertEqual(rd.get("decision"), "deny")

            # 4. circuit_breaker_suspect & injection_bloat in PreInvocation
            prompt = "1. Fix auth\n2. Add pytest tests\n3. Update API"
            hook_file.write_text(json.dumps({
                "turn_id": 1,
                "total_turns": 1,
                "turn_sig": f"1:{planner_state.prompt_hash(prompt)}",
                "prompt_hash": planner_state.prompt_hash(prompt),
                "turn_started_ts": time.time(),
                "last_activity_ts": time.time(),
                "last_invocation_num": 1,
                "triage": {"tier": 2, "tier_name": "META_MODULES", "detected_domains": ["api-backend", "tests-qa"]},
                "file_edit_counts": {"app.py": 4},
                "same_cmd_fails": 0,
                "last_build_failed": False,
            }), encoding="utf-8")
            env_bloat = {"PLANNER_DIAGNOSTICS_DIR": diag_dir, "PLANNER_INJECTION_BLOAT_CHARS": "50"}
            _, _, pre = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": prompt,
                "invocationNum": 2,
            }, env_extra=env_bloat)
            self.assertIn("CIRCUIT BREAKER", json.dumps(pre))

            # 5. CLI `plan_tool.py diag`, filtering, SessionStart scoping & `--clear`
            diag_out = run_script("plan_tool.py", ["diag"], env_extra=env_diag)
            self.assertEqual(diag_out.returncode, 0, diag_out.stdout + diag_out.stderr)
            for expected in ("hook_exception", "stop_gate_loop", "guard_deny_burst", "circuit_breaker_suspect", "injection_bloat"):
                self.assertIn(expected, diag_out.stdout)

            filt_out = run_script("plan_tool.py", ["diag", "--kind", "stop_gate_loop"], env_extra=env_diag)
            self.assertEqual(filt_out.returncode, 0)
            self.assertIn("stop_gate_loop", filt_out.stdout)
            self.assertNotIn("guard_deny_burst", filt_out.stdout)

            # User repo SessionStart MUST NOT inject DIAGNOSTICS|, PLUGIN_ROOT SessionStart MUST
            _, _, ss_user = run_hook("planner_session_start.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
            }, env_extra=env_diag)
            self.assertNotIn("DIAGNOSTICS|", json.dumps(ss_user))

            _, _, ss_plugin = run_hook("planner_session_start.py", {
                "workspacePaths": [str(PLUGIN_ROOT)],
                "artifactDirectoryPath": art,
            }, env_extra=env_diag)
            self.assertIn("DIAGNOSTICS|", ss_plugin["injectSteps"][0]["systemMessage"]["systemMessage"])

            clr = run_script("plan_tool.py", ["diag", "--clear"], env_extra=env_diag)
            self.assertEqual(clr.returncode, 0)
            self.assertIn("DIAGNOSTICS_CLEARED|", clr.stdout)
            empty_out = run_script("plan_tool.py", ["diag"], env_extra=env_diag)
            self.assertIn("DIAGNOSTICS|total=0|clean", empty_out.stdout)


class TestAdaptiveTriageAndContinuity(unittest.TestCase):
    def test_single_prompt_adaptive_triage(self) -> None:
        # 1. Explicit file refs >=4 -> T>=2; URLs + framework tokens (Next.js/Vue.js) ignored
        r_files = complexity_triage.analyze_prompt(
            "Adjust hooks/a.py, hooks/b.py, scripts/c.py and tests/d.py after checking https://example.com/foo.js and Next.js / Vue.js"
        )
        self.assertGreaterEqual(r_files["tier"], 2)
        self.assertEqual(len(r_files["file_refs"]), 4)

        # 2. Broad cross-cutting scope disqualifies tiny_fix -> T>=2
        r_broad = complexity_triage.analyze_prompt("Fix typo across all files")
        self.assertNotEqual(r_broad["intent"], "tiny_fix")
        self.assertGreaterEqual(r_broad["tier"], 2)

        # 3. Verb-chained "e/and" splits into >=2 clauses vs noun pair stays 1 clause
        r_verb = complexity_triage.analyze_prompt("corrige o auth e adiciona testes")
        r_noun = complexity_triage.analyze_prompt("atualiza hooks e scripts")
        self.assertGreaterEqual(r_verb["breadth_est"], 2)
        self.assertEqual(r_noun["breadth_est"], 1)

        # 4. Greeting + question -> Tier 0 pure_question
        r_greet_q = complexity_triage.analyze_prompt("Oi, tudo bem? Como funciona o plugin?")
        self.assertEqual(r_greet_q["tier"], 0)
        self.assertEqual(r_greet_q["intent"], "pure_question")

        # 5. Read-only catch-up capped vs explicit audit/plan proposal preserved
        r_ro = complexity_triage.analyze_prompt(
            "Só me situa como está o sistema de auth e hooks, ainda não faz nada nem altera arquivo"
        )
        self.assertEqual(r_ro["intent"], "read_only_analysis")
        self.assertLessEqual(r_ro["tier"], 1)

        r_plan = complexity_triage.analyze_prompt(
            "Não faça merge ainda, mas faça uma auditoria e um plano de arquitetura para migrar o backend e testes"
        )
        self.assertEqual(r_plan["intent"], "plan_proposal")
        self.assertGreaterEqual(r_plan["tier"], 2)

        # 6. Long pasted quote (>120 chars) stripped from imperative scoring
        big_quote = '"' + ("Tier 3 refactor architecture pipeline migration across 5 files and rewrite everything. " * 2) + '"'
        r_quoted_q = complexity_triage.analyze_prompt(
            f"Valeu! Só me explica o que significa esse trecho {big_quote}?"
        )
        self.assertEqual(r_quoted_q["tier"], 0)
        self.assertEqual(r_quoted_q["intent"], "pure_question")

        # 7. unique_edited_files deduplicates plugin files listed in both code & plugin sets
        deduped = planner_state.unique_edited_files({
            "code_files_edited": ["hooks/a.py", "src/app.py"],
            "plugin_files_edited": ["hooks/a.py"],
        })
        self.assertEqual(deduped, ["src/app.py", "plugin:hooks/a.py"])

    def test_multiturn_task_context_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art, tempfile.TemporaryDirectory() as diag_dir:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "src").mkdir()
            env_diag = {"PLANNER_DIAGNOSTICS_DIR": diag_dir, "PLANNER_SLOW_HOOK_MS": "10000"}
            hook_file = Path(art) / "scratch" / ".hook_state.json"

            # Turn 1: Large Tier 3 proposal (0 edits)
            t1_prompt = "Audita e refatora toda a arquitetura de pipeline e hooks do backend e testes antes do deploy"
            _, _, pre1 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": t1_prompt,
                "invocationNum": 1,
            }, env_extra=env_diag)
            self.assertIn("[Triage|T3", pre1["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Turn 2: Approval follow-up inherits T3 + domains + avoids Blast Radius / triage_mismatch on 6 edits
            t2_prompt = "Muito bom, pode fazer tudo isso que você propôs!"
            _, _, pre2 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": t2_prompt,
                "invocationNum": 1,
            }, env_extra=env_diag)
            msg2 = pre2["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[Triage|T3(ctx)|", msg2)
            hs2 = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(hs2["triage"]["source"], "context_approval")

            for idx in range(6):
                fp = repo / "src" / f"m{idx}.py"
                fp.write_text("x = 1\n", encoding="utf-8")
                _, _, dec = run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "lastUserInput": t2_prompt,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(fp), "Target": "x = 1", "Replacement": "x = 2"}},
                }, env_extra=env_diag)
                self.assertEqual(dec.get("decision"), "allow")
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(fp)}},
                }, env_extra=env_diag)

            _, _, pre2_next = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": t2_prompt,
                "invocationNum": 2,
            }, env_extra=env_diag)
            self.assertNotIn("BLAST RADIUS", json.dumps(pre2_next))
            _, _, stop2 = run_hook("planner_stop.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
            }, env_extra=env_diag)
            self.assertEqual(stop2, {})
            diag_file = Path(diag_dir) / "anomalies.jsonl"
            self.assertFalse(diag_file.is_file() and diag_file.read_text(encoding="utf-8").strip())

            # Intervening Q&A turns preserve proposed T3 context across 3 turns
            with tempfile.TemporaryDirectory() as art_qa:
                for p in (
                    t1_prompt,
                    "O que é a opção 1?",
                    "Qual arquivo muda?",
                ):
                    run_hook("planner_pre_invocation.py", {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art_qa,
                        "lastUserInput": p,
                        "invocationNum": 1,
                    }, env_extra=env_diag)
                _, _, pre_t4 = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art_qa,
                    "lastUserInput": "Perfeito, pode seguir com tudo isso!",
                    "invocationNum": 1,
                }, env_extra=env_diag)
                self.assertIn("[Triage|T3(ctx)|", pre_t4["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Exclusions & in_progress continuation rules (pure analyze_prompt + context state)
            now = 1_700_000_000.0
            ctx_proposed = {
                "turn_id": 1,
                "tier": 3,
                "depth_level": "high",
                "depth_signals": ["arquitetura"],
                "detected_domains": ["api-backend"],
                "doc_lookup_targets": ["context7"],
                "file_refs": [],
                "status": "proposed",
                "build_failed": False,
                "ts": now - 60.0,
                "ttl_secs": 1800.0,
            }
            self.assertEqual(complexity_triage.analyze_prompt("Valeu, obrigado!", repo, context=ctx_proposed, now=now)["tier"], 0)
            self.assertEqual(complexity_triage.analyze_prompt("Fix typo in helper.py", repo, context=ctx_proposed, now=now)["tier"], 0)
            expired = dict(ctx_proposed, ts=now - 2000.0)
            self.assertEqual(complexity_triage.analyze_prompt("Sim, pode fazer tudo isso", repo, context=expired, now=now)["tier"], 0)

            ctx_prog = dict(ctx_proposed, status="in_progress")
            self.assertEqual(complexity_triage.analyze_prompt("ok", repo, context=ctx_prog, now=now)["tier"], 0)
            r_cont = complexity_triage.analyze_prompt("continua a parte 2", repo, context=ctx_prog, now=now)
            self.assertEqual(r_cont["tier"], 3)
            self.assertEqual(r_cont["source"], "context_continuation")

            # Post-commit clears carried task_context
            cleared = planner_state.build_carried_task_context(
                {"turn_id": 2, "triage": {"tier": 3}, "code_files_edited": ["a.py"], "post_commit_nudge": True},
                {},
                now,
            )
            self.assertEqual(cleared, {})

    def test_exit_plan_mode_live_plan_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art, tempfile.TemporaryDirectory() as diag_dir:
            repo = Path(td)
            init_git_repo(repo)
            (repo / "src").mkdir()
            env_diag = {"PLANNER_DIAGNOSTICS_DIR": diag_dir}
            vague = "arruma aí"

            # 1. Vague Turn 1 + 5-file exit_plan_mode(plan=...) upgrades to T3(plan) on handoff
            _, _, pre1 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-pro-orchestrator-neon",
                "lastUserInput": vague,
                "invocationNum": 1,
            }, env_extra=env_diag)
            self.assertEqual(pre1, {})

            plan_5 = (
                "1. Fix auth in src/a.py\n"
                "2. Update API in src/b.py\n"
                "3. Refactor core in src/c.py\n"
                "4. Add pytest tests in tests/d.py\n"
                "5. Update CI in scripts/e.py"
            )
            _, _, pre_exit = run_hook("planner_post_tool.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-pro-orchestrator-neon",
                "lastUserInput": vague,
                "toolCall": {"name": "exit_plan_mode", "args": {"plan": plan_5}},
            }, env_extra=env_diag, extra_args=["--pre"])
            self.assertEqual(pre_exit.get("decision"), "allow")

            # Neon handoff re-invokes with invocationNum=1 and same prompt -> injects T3(plan) + JIT
            _, _, pre_exec = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "modelName": "gemini-4-hydrogen",
                "lastUserInput": vague,
                "invocationNum": 1,
            }, env_extra=env_diag)
            exec_msg = pre_exec["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[Triage|T3(plan)|", exec_msg)
            self.assertIn("JIT|", exec_msg)

            for idx in range(5):
                fp = repo / "src" / f"p{idx}.py"
                fp.write_text("x = 1\n", encoding="utf-8")
                run_hook("planner_guard_files.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "lastUserInput": vague,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(fp), "Target": "x = 1", "Replacement": "x = 2"}},
                }, env_extra=env_diag)
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(fp)}},
                }, env_extra=env_diag)

            _, _, pre_after = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": vague,
                "invocationNum": 2,
            }, env_extra=env_diag)
            self.assertNotIn("BLAST RADIUS", json.dumps(pre_after))
            _, _, stop_ok = run_hook("planner_stop.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
            }, env_extra=env_diag)
            self.assertEqual(stop_ok, {})
            diag_file = Path(diag_dir) / "anomalies.jsonl"
            self.assertFalse(diag_file.is_file() and diag_file.read_text(encoding="utf-8").strip())

            # 2. Vague Turn 1 + 1-file plan stays T1 and STILL warns Blast Radius on 4th edit
            with tempfile.TemporaryDirectory() as art_small:
                run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art_small,
                    "modelName": "gemini-pro-orchestrator-neon",
                    "lastUserInput": vague,
                    "invocationNum": 1,
                }, env_extra=env_diag)
                run_hook("planner_post_tool.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art_small,
                    "modelName": "gemini-pro-orchestrator-neon",
                    "lastUserInput": vague,
                    "toolCall": {"name": "exit_plan_mode", "args": {"plan": "1. Fix typo in src/only.py"}},
                }, env_extra=env_diag, extra_args=["--pre"])
                for idx in range(4):
                    fp = repo / "src" / f"s{idx}.py"
                    fp.write_text("x = 1\n", encoding="utf-8")
                    run_hook("planner_guard_files.py", {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art_small,
                        "lastUserInput": vague,
                        "toolCall": {"name": "edit_file", "args": {"Path": str(fp), "Target": "x = 1", "Replacement": "x = 2"}},
                    }, env_extra=env_diag)
                    run_hook("planner_post_tool.py", {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art_small,
                        "toolCall": {"name": "edit_file", "args": {"Path": str(fp)}},
                    }, env_extra=env_diag)
                _, _, pre_warn = run_hook("planner_pre_invocation.py", {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art_small,
                    "lastUserInput": vague,
                    "invocationNum": 2,
                }, env_extra=env_diag)
                self.assertIn("BLAST RADIUS", json.dumps(pre_warn))


class TestV25EvolutionMechanics(unittest.TestCase):
    def test_m1_wiring_gate_orphan_apis_branches_settings_and_refs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir()
            (repo / "Lib").mkdir()
            (repo / "Ui").mkdir()
            (repo / "Lang").mkdir()
            (repo / "Docs").mkdir()
            (repo / "Lang" / "Strings.cs").write_text(
                'class Strings {\n  static Dictionary<string, string> En = new() {\n    ["Hello"] = "Hello",\n  };\n}\n',
                encoding="utf-8",
            )
            (repo / "Lib" / "Settings.cs").write_text(
                "public class Settings {\n  public bool OldFlag { get; set; }\n}\n",
                encoding="utf-8",
            )
            (repo / "Lib" / "Core.cs").write_text("public class Core { }\n", encoding="utf-8")
            (repo / "Ui" / "Screen.cs").write_text("class Screen { }\n", encoding="utf-8")
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "wiring_gate": {
                            "enabled": True,
                            "severity": "fail",
                            "library_prefixes": ["Lib/"],
                            "settings_files": ["Lib/Settings.cs"],
                        },
                        "key_parity_rules": [
                            {
                                "path": "Lang/Strings.cs",
                                "added_key_regex": '^\\s*\\["([^"]+)"\\]\\s*=',
                                "source_key_regex": '\\["([^"]+)"\\]\\s*=',
                                "target_section_regex": "En = new\\(\\) \\{(.*?)\\};",
                                "ref_regex": 'S\\["([^"]+)"\\]',
                                "ref_path_prefixes": ["Ui/"],
                                "ref_severity": "fail",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            # Orphan APIs (C#/TS/Py), .md-only mention, identical if/else (brace + Py), unwired setting, missing ref key
            (repo / "Lib" / "Core.cs").write_text(
                "public class Core {\n"
                "  public override string ToString() => \"Core\";\n"
                "  public void OrphanMethod(int x) {\n"
                "    if (x > 0) { DoOne(x); } else { DoOne(x); }\n"
                "  }\n"
                "  public string BranchOk(bool f) {\n"
                '    if (f) { return "A"; } else { return "B"; }\n'
                "  }\n"
                "  private void DoOne(int x) { }\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "Lib" / "mod.ts").write_text("export function orphanExportFn(v: number) { return v; }\n", encoding="utf-8")
            (repo / "Lib" / "algo.py").write_text(
                "def orphan_py_api(x):\n"
                "    if x:\n"
                "        return x + 1\n"
                "    else:\n"
                "        return x + 1\n",
                encoding="utf-8",
            )
            (repo / "Lib" / "Settings.cs").write_text(
                "public class Settings {\n  public bool OldFlag { get; set; }\n  public bool UnwiredToggle { get; set; }\n}\n",
                encoding="utf-8",
            )
            (repo / "Docs" / "notes.md").write_text(
                "Mentions OrphanMethod and orphanExportFn and orphan_py_api and UnwiredToggle.\n",
                encoding="utf-8",
            )
            (repo / "Ui" / "Screen.cs").write_text(
                'class Screen {\n  void Render(dynamic S, Core c, string dyn) {\n    var ok = c.BranchOk(true);\n    var a = S["Hello"];\n    var b = S["MissingUiKey"];\n    var c2 = S[$"Key_{dyn}"];\n    var commentOnly = "if (a) { b(); } else { b(); }";\n  }\n}\n',
                encoding="utf-8",
            )

            res_fail = run_script("verify_universal.py", ["--workspace", str(repo)], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertNotEqual(res_fail.returncode, 0, res_fail.stdout)
            self.assertIn("new public symbol `OrphanMethod`", res_fail.stdout)
            self.assertIn("new public symbol `orphanExportFn`", res_fail.stdout)
            self.assertIn("new public symbol `orphan_py_api`", res_fail.stdout)
            self.assertNotIn("BranchOk", res_fail.stdout)
            self.assertNotIn("ToString", res_fail.stdout)
            self.assertIn("Lib/Core.cs:4: identical if/else branches", res_fail.stdout)
            self.assertIn("Lib/algo.py:2: identical if/else branches", res_fail.stdout)
            self.assertNotIn("Ui/Screen.cs", [ln for ln in res_fail.stdout.splitlines() if "identical if/else" in ln])
            self.assertIn("setting/config key `UnwiredToggle`", res_fail.stdout)
            self.assertIn("MissingUiKey", res_fail.stdout)
            self.assertNotIn("Key_{dyn}", res_fail.stdout)

            # Test warn severity does not fail exit code
            prof = json.loads((repo / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            prof["wiring_gate"]["severity"] = "warn"
            prof["key_parity_rules"][0]["ref_severity"] = "warn"
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof), encoding="utf-8")
            res_warn = run_script("verify_universal.py", ["--workspace", str(repo)], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertEqual(res_warn.returncode, 0, res_warn.stdout)
            self.assertIn("WARNINGS:", res_warn.stdout)
            self.assertIn("OrphanMethod", res_warn.stdout)

            # Wire callers, fix identical branches, fix UI key -> clean pass
            prof["wiring_gate"]["severity"] = "fail"
            prof["key_parity_rules"][0]["ref_severity"] = "fail"
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof), encoding="utf-8")
            (repo / "Lib" / "Core.cs").write_text(
                "public class Core {\n"
                "  public void OrphanMethod(int x) {\n"
                "    if (x > 0) { DoOne(x); } else { DoTwo(x); }\n"
                "  }\n"
                "  public string BranchOk(bool f) {\n"
                '    if (f) { return "A"; } else { return "B"; }\n'
                "  }\n"
                "  private void DoOne(int x) { }\n"
                "  private void DoTwo(int x) { }\n"
                "}\n",
                encoding="utf-8",
            )
            (repo / "Lib" / "algo.py").write_text(
                "def orphan_py_api(x):\n    if x:\n        return x + 1\n    else:\n        return x - 1\n",
                encoding="utf-8",
            )
            (repo / "Ui" / "Screen.cs").write_text(
                'class Screen {\n  void Render(dynamic S, Core c, Settings st) {\n    var ok = c.BranchOk(true);\n    var a = S["Hello"];\n    if (st.UnwiredToggle) { c.OrphanMethod(1); }\n  }\n}\n',
                encoding="utf-8",
            )
            (repo / "Ui" / "consumer.ts").write_text("import { orphanExportFn } from '../Lib/mod';\norphanExportFn(1);\n", encoding="utf-8")
            (repo / "Ui" / "caller.py").write_text("from Lib.algo import orphan_py_api\norphan_py_api(2)\n", encoding="utf-8")
            res_pass = run_script("verify_universal.py", ["--workspace", str(repo)], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertEqual(res_pass.returncode, 0, res_pass.stdout + res_pass.stderr)
            self.assertNotIn("Wiring-gate", res_pass.stdout)

    def test_m2_recon_sweep_cli_guard_and_turn_continuity(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / "src").mkdir()
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / ".agents" / "docs" / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 3, "code_path_prefixes": ["src/"], "code_extensions": [".py"]}),
                encoding="utf-8",
            )

            r_start = run_script(
                "plan_tool.py",
                ["--dir", art, "--workspace", str(repo), "recon", "start", "--scope", "Slot 3+5"],
                cwd=repo,
            )
            self.assertEqual(r_start.returncode, 0, r_start.stderr)
            self.assertIn("RECON_START|active=true|scope=Slot 3+5", r_start.stdout)
            self.assertIn("[BUG] | [UNWIRED] | [STRUCTURAL] | [UPGRADE]", r_start.stdout)

            # Code edit denied while recon active
            _, _, fg_code = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py"), "Target": "x = 1", "Replacement": "x = 2"}},
                },
            )
            self.assertEqual(fg_code.get("decision"), "deny")
            self.assertIn("RECON MODE", fg_code.get("reason", ""))
            self.assertIn("[BUG] | [UNWIRED]", fg_code.get("reason", ""))

            # Docs, roadmaps, and TASK_PLAN.md allowed while recon active
            _, _, fg_doc = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / ".agents" / "docs" / "ROADMAP.md"), "Target": "# Roadmap", "Replacement": "# Roadmap\n- [BUG] src/app.py:1"}},
                },
            )
            self.assertEqual(fg_doc.get("decision"), "allow")
            _, _, fg_plan = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "write_file", "args": {"Path": str(Path(art) / "TASK_PLAN.md"), "Content": "# Plan\n"}},
                },
            )
            self.assertEqual(fg_plan.get("decision"), "allow")

            # SessionStart & new-turn PreInvocation carry recon state
            _, _, ss = run_hook("planner_session_start.py", {"workspacePaths": [str(repo)], "artifactDirectoryPath": art})
            ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("RECON|ACTIVE|scope=Slot 3+5", ss_msg)

            _, _, pre = run_hook(
                "planner_pre_invocation.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "lastUserInput": "New turn while recon active",
                    "invocationNum": 1,
                },
            )
            pre_msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[RECON|READ-ONLY|scope=Slot 3+5]", pre_msg)

            r_stat = run_script("plan_tool.py", ["--dir", art, "--workspace", str(repo), "recon", "status"], cwd=repo)
            self.assertIn("RECON_STATUS|active=true|scope=Slot 3+5", r_stat.stdout)

            r_stop = run_script("plan_tool.py", ["--dir", art, "--workspace", str(repo), "recon", "stop"], cwd=repo)
            self.assertIn("RECON_STOP|active=false", r_stop.stdout)

            _, _, fg_after = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py"), "Target": "x = 1", "Replacement": "x = 2"}},
                },
            )
            self.assertEqual(fg_after.get("decision"), "allow")

    def test_m3_wave_handoff_and_archive_read_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs" / "archive").mkdir(parents=True)
            big_lines = ["# Archive", "## Sec 1"] + [f"def old_fn_{i}(): pass" for i in range(180)]
            arch_1 = repo / ".agents" / "docs" / "archive" / "OLD.md"
            arch_2 = repo / ".agents" / "docs" / "PHASE1.md"
            arch_3 = repo / ".agents" / "docs" / "LEGACY_PLAN.md"
            for ap in (arch_1, arch_2, arch_3):
                ap.write_text("\n".join(big_lines) + "\n", encoding="utf-8")

            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 3, "archive_docs": [".agents/docs/LEGACY_PLAN.md"]}),
                encoding="utf-8",
            )

            res = run_script(
                "plan_tool.py",
                [
                    "--workspace", str(repo),
                    "handoff",
                    "--roadmap", ".agents/docs/PHASE2_ROADMAP.md",
                    "--wave", "W21",
                    "--archive", ".agents/docs/PHASE1.md",
                    "--summary", "W20 complete",
                    "--next", "Audit W21",
                ],
                cwd=repo,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            ho_txt = (repo / ".agents" / "docs" / "HANDOFF.md").read_text(encoding="utf-8")
            self.assertLessEqual(len(ho_txt.splitlines()), 20)
            self.assertIn("ROADMAP|.agents/docs/PHASE2_ROADMAP.md", ho_txt)
            self.assertIn("WAVE|W21", ho_txt)
            self.assertIn("ARCHIVE|.agents/docs/PHASE1.md", ho_txt)

            _, _, ss = run_hook("planner_session_start.py", {"workspacePaths": [str(repo)], "artifactDirectoryPath": art})
            ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("WAVE_BRIDGE|roadmap=.agents/docs/PHASE2_ROADMAP.md|wave=W21|archive=.agents/docs/PHASE1.md", ss_msg)

            # Archive read guard across all 3 mechanisms: archive/ dir, HANDOFF ARCHIVE|, profile.archive_docs
            for ap in (arch_1, arch_2, arch_3):
                _, _, deny_full = run_hook("planner_guard_read.py", {"workspacePaths": [str(repo)], "toolCall": {"name": "read_file", "args": {"Path": str(ap)}}})
                self.assertEqual(deny_full.get("decision"), "deny", ap.name)
                self.assertIn("ARCHIVE DOC", deny_full.get("reason", ""))
                self.assertIn("[SYMBOL_MAP]", deny_full.get("reason", ""))

                _, _, deny_open_end = run_hook("planner_guard_read.py", {"workspacePaths": [str(repo)], "toolCall": {"name": "read_file", "args": {"Path": str(ap), "StartLine": 1}}})
                self.assertEqual(deny_open_end.get("decision"), "deny", ap.name)

                _, _, deny_big_slice = run_hook("planner_guard_read.py", {"workspacePaths": [str(repo)], "toolCall": {"name": "read_file", "args": {"Path": str(ap), "StartLine": 1, "EndLine": 160}}})
                self.assertEqual(deny_big_slice.get("decision"), "deny", ap.name)

                _, _, allow_slice = run_hook("planner_guard_read.py", {"workspacePaths": [str(repo)], "toolCall": {"name": "read_file", "args": {"Path": str(ap), "StartLine": 1, "EndLine": 80}}})
                self.assertEqual(allow_slice.get("decision"), "allow", ap.name)

    def test_m4_build_cascade_shadow_dedup_and_diff_prefixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir()
            (repo / "Layer1").mkdir()
            (repo / "Layer2").mkdir()
            (repo / "App").mkdir()
            (repo / "Layer1" / "A.cs").write_text("class A { }\n", encoding="utf-8")
            (repo / "Layer2" / "B.cs").write_text("class B { }\n", encoding="utf-8")
            (repo / "App" / "C.cs").write_text("class C { }\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            # Edit only Layer1; verify continue_on_error=false skips Layer2 and triggers App shadow fallback w/ dedup
            (repo / "Layer1" / "A.cs").write_text("class A { int x = 1; }\n", encoding="utf-8")
            (repo / "Layer2" / "B.cs").write_text("class B { void F(object x) { if (x is not null) {} } }\n", encoding="utf-8")

            profile_data = {
                "schema_version": 3,
                "diff_rules": [
                    {
                        "path_prefixes": ["Layer1/", "Layer2/"],
                        "path_regex": "\\.cs$",
                        "forbid_regex": "\\bis\\s+not\\b",
                        "severity": "fail",
                        "message": "C# 9 is not forbidden across Layer1 and Layer2.",
                    }
                ],
                "build_rules": [
                    {
                        "label": "01_Layer1",
                        "trigger_path_prefixes": ["Layer1/"],
                        "trigger_extensions": [".cs"],
                        "continue_on_error": False,
                        "command": "python3 -c \"import sys; print('Layer1/A.cs(1,1): error CS0103: MissingX [/repo/L1.csproj]'); sys.exit(1)\"",
                    },
                    {
                        "label": "02_Layer2",
                        "trigger_path_prefixes": ["Layer1/", "Layer2/"],
                        "trigger_extensions": [".cs"],
                        "continue_on_error": False,
                        "command": "python3 -c \"print('SHOULD_NOT_RUN')\"",
                    },
                    {
                        "label": "03_AppShadow",
                        "trigger_path_prefixes": ["App/"],
                        "trigger_extensions": [".cs"],
                        "command": "python3 -c \"print('NORMAL_OK')\"",
                        "on_upstream_fail_command": "python3 -c \"import sys; print('Layer1/A.cs(1,1): error CS0103: MissingX [/repo/Shadow.csproj]'); print('App/C.cs(5,2): error CS0246: MissingY [/repo/Shadow.csproj]'); sys.exit(1)\"",
                    },
                ],
            }
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(profile_data), encoding="utf-8")

            # Shift-left guard & verify_universal both enforce diff_rules.path_prefixes
            _, _, fg_shift = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "Layer1" / "A.cs"), "Target": "int x = 1;", "Replacement": "if (x is not null) {}"}},
                },
            )
            self.assertEqual(fg_shift.get("decision"), "deny")
            self.assertIn("SHIFT-LEFT BLOCK", fg_shift.get("reason", ""))

            # Clear Layer2 diff_rule violation so --build proceeds to run_build_rules
            (repo / "Layer2" / "B.cs").write_text("class B { }\n", encoding="utf-8")
            res_bld = run_script("verify_universal.py", ["--workspace", str(repo), "--build"], cwd=repo, env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1"})
            self.assertNotEqual(res_bld.returncode, 0)
            self.assertNotIn("SHOULD_NOT_RUN", res_bld.stdout)
            self.assertIn("BUILD_SUMMARY|layers=01_Layer1:FAIL(1),02_Layer2:SKIPPED_UPSTREAM,03_AppShadow:SHADOW_FAIL(1)|unique_errors=2|deduped=1", res_bld.stdout)

            # log_digest --errors-only dedup test
            log_p = repo / "build.log"
            log_p.write_text(
                "A.cs(1,1): error CS0103: Foo [/a/L1.csproj]\n"
                "A.cs(1,1): error CS0103: Foo [/a/Shadow.csproj]\n"
                "src/x.ts(2,1): error TS2304: Bar\n",
                encoding="utf-8",
            )
            ld_res = run_script("log_digest.py", [str(log_p), "--errors-only"], cwd=repo)
            self.assertEqual(ld_res.returncode, 0)
            self.assertIn("[LOG_DIGEST_ERRORS|build.log|unique=2|deduped=1]", ld_res.stdout)

    def test_m5_jit_discovery_and_domain_lenses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir()
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "planner_mode": "lean",
                        "domains": {
                            "ui-frontend": {
                                "lens": "Principal UX/UI: Nielsen heuristics, single primary CTA, zero jargon.",
                                "checklist": ["Guard responsive layout."],
                            },
                            "payments": {
                                "module_id": "MOD-PAY",
                                "module_title": "Payments",
                                "keywords": ["stripe", "billing"],
                                "lens": "Audit idempotency && webhook replay safety.",
                                "checklist": ["Verify webhook signature."],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            # T2 -> AUDIT_EXISTING only (no CURATE_OSS), active domain lens only
            t2_prompt = "1. Update React CSS button spacing\n2. Fix frontend layout clipping\n3. Style responsive modal dialog\n4. Adjust sidebar theme colors"
            with tempfile.TemporaryDirectory() as art2:
                _, _, pre2 = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art2,
                        "lastUserInput": t2_prompt,
                        "invocationNum": 1,
                    },
                )
                msg2 = pre2["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[Triage|T2", msg2)
                self.assertIn("DISC|AUDIT_EXISTING:", msg2)
                self.assertNotIn("CURATE_OSS", msg2)
                self.assertIn("LENS|ui-frontend:Principal UX/UI", msg2)
                self.assertNotIn("payments:", msg2)

            # T3 -> AUDIT_EXISTING + CURATE_OSS
            with tempfile.TemporaryDirectory() as art3:
                _, _, pre3 = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art3,
                        "lastUserInput": "Architect and refactor authentication, API endpoints, database schema, billing stripe webhooks, UI layout and test suite across 6 modules",
                        "invocationNum": 1,
                    },
                )
                msg3 = pre3["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("DISC|AUDIT_EXISTING:", msg3)
                self.assertIn("CURATE_OSS:", msg3)
                self.assertIn("LENS|", msg3)

            # ECO_MODE suppresses DISC and LENS
            with tempfile.TemporaryDirectory() as art_eco:
                _, _, pre_eco = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art_eco,
                        "lastUserInput": "low quota: Architect and refactor UI layout, API endpoints, database schema and stripe billing",
                        "invocationNum": 1,
                    },
                )
                msg_eco = pre_eco["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertNotIn("DISC|", msg_eco)
                self.assertNotIn("LENS|", msg_eco)

            # Tight bloat budget suppresses secondary DISC/LENS without bloat anomaly
            with tempfile.TemporaryDirectory() as art_tight:
                _, _, pre_tight = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art_tight,
                        "lastUserInput": t2_prompt,
                        "invocationNum": 1,
                    },
                    env_extra={"PLANNER_INJECTION_BLOAT_CHARS": "260"},
                )
                msg_tight = pre_tight["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[Triage|", msg_tight)
                self.assertNotIn("DISC|", msg_tight)
                self.assertNotIn("LENS|", msg_tight)

    def test_m6_btw_queue_intent_and_ultra_terse_hint(self) -> None:
        for p in (
            "manda ele fazer push quando acabar",
            "lembra ele de fazer push quando acabar",
            "quando terminar, atualiza o README",
            "coloca nas requests para testar",
            "tell the main agent to run install.sh when it finishes",
            "/btw queue release",
        ):
            res = complexity_triage.analyze_prompt(p)
            self.assertTrue(res.get("btw_queue_intent"), p)

        self.assertFalse(complexity_triage.detect_btw_queue_intent("Fix layout clipping in Button.tsx"))
        self.assertFalse(planner_state.is_plugin_path(str(PLUGIN_ROOT / ".agents" / "docs" / "EXTRA_REQUESTS.md"))[1])

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir()
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps({"schema_version": 3}), encoding="utf-8")

            # Editing plugin's .agents/docs/EXTRA_REQUESTS.md must NOT flip needs_plugin_tests
            _, _, post_extra = run_hook(
                "planner_post_tool.py",
                {
                    "workspacePaths": [str(PLUGIN_ROOT)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(PLUGIN_ROOT / ".agents" / "docs" / "EXTRA_REQUESTS.md")}},
                },
            )
            self.assertEqual(post_extra, {})
            hook_file = Path(art) / "scratch" / ".hook_state.json"
            if hook_file.is_file():
                self.assertFalse(json.loads(hook_file.read_text(encoding="utf-8")).get("needs_plugin_tests"))

            # Short /btw prompt injects ONLY [BTW_QUEUE] without [Triage|, JIT|, or DOC_LOOKUP|
            _, _, pre_btw = run_hook(
                "planner_pre_invocation.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "lastUserInput": "lembra ele de fazer push no React quando acabar",
                    "invocationNum": 1,
                },
            )
            msg_btw = pre_btw["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("[BTW_QUEUE]", msg_btw)
            self.assertIn(".agents/docs/EXTRA_REQUESTS.md", msg_btw)
            self.assertIn("<=2L", msg_btw)
            self.assertNotIn("[Triage|", msg_btw)
            self.assertNotIn("JIT|", msg_btw)
            self.assertNotIn("DOC_LOOKUP|", msg_btw)

            # Stop-gate circuit breaker: blocks streak 1 & 2, fails open at streak 3
            hs_blk = json.loads(hook_file.read_text(encoding="utf-8"))
            hs_blk["needs_build"] = True
            hook_file.write_text(json.dumps(hs_blk), encoding="utf-8")
            stop_payload = {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
            }
            _, _, st1 = run_hook("planner_stop.py", stop_payload)
            _, _, st2 = run_hook("planner_stop.py", stop_payload)
            _, _, st3 = run_hook("planner_stop.py", stop_payload)
            self.assertEqual(st1.get("decision"), "continue")
            self.assertEqual(st2.get("decision"), "continue")
            self.assertEqual(st3, {})
            self.assertEqual(json.loads(hook_file.read_text(encoding="utf-8")).get("stop_block_streak"), 0)

            with tempfile.TemporaryDirectory() as art2:
                _, _, pre_norm = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art2,
                        "lastUserInput": "Fix layout clipping in Button.tsx",
                        "invocationNum": 1,
                    },
                )
                msg_norm = json.dumps(pre_norm)
                self.assertNotIn("[BTW_QUEUE]", msg_norm)


class TestV260UniversalEfficiencyAndSelfEvolution(unittest.TestCase):
    def test_universal_error_learner_timeless_and_multistack(self) -> None:
        import error_learner as el

        self.assertEqual(el.extract_code_from_line("src/app.ts(10,3): error TS2322: Type 'number' is not assignable"), "TS2322")
        self.assertEqual(el.extract_code_from_line("error[E0382]: borrow of moved value"), "E0382")
        self.assertTrue(el.lint_timelessness("Always target Android 16 and actions/checkout@v4"))
        self.assertEqual(el.lint_timelessness("Guard API-gated calls with runtime OS version checks"), [])

        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "BUILD_LESSONS.md"
            lp.write_text(
                "# Lessons\n\n### `BL-001` | Starter\n"
                "- `Category`: `build-process`\n- `Codes`: `CS0104`\n- `Keywords`: `ambiguous`\n"
                "- `RootCause`: Ambiguous type reference.\n- `TimelessRule`: Qualify ambiguous types explicitly.\n"
                "- `DynamicLookup`: Inspect symbol declarations in repo.\n- `AutoGuard`: `verify_universal.py`\n\n"
                f"{el.AUTO_START_MARKER}\n{el.EMPTY_AUTO_PLACEHOLDER}\n{el.AUTO_END_MARKER}\n",
                encoding="utf-8",
            )
            ok, errs = el.audit_lessons_file(lp)
            self.assertTrue(ok, errs)
            items = el.load_diagnostics_from_log_text("src/x.ts(1,1): error TS2322: Type 'string' is not assignable to 'number'")
            res = el.analyze_diagnostics(items, el.parse_lessons(lp.read_text(encoding="utf-8")))
            self.assertEqual(len(res.new_candidates), 1)
            changed, _ = el.apply_new_lessons(lp, res.new_candidates)
            self.assertTrue(changed)
            ok2, errs2 = el.audit_lessons_file(lp)
            self.assertTrue(ok2, errs2)

    def test_live_bridge_client_hmac_and_encrypt_then_mac(self) -> None:
        import live_bridge_client as lbc

        raw_secret = "CAVPAIR-" + "a1b2c3d4" * 8
        norm = lbc.normalize_pair_secret_hex(raw_secret)
        self.assertEqual(len(norm), 64)
        h1 = lbc.compute_wake_channel_hash(norm)
        self.assertEqual(len(h1), 64)

        sig = lbc.sign_wake_request(norm, "wake123", 1700000000, 2, 1800, "Inspect DSP")
        self.assertEqual(len(sig), 64)

        payload = {"sessionCode": "CAV-ABCD-EFGH-IJKL-MNOP-QRST-UVWX", "tier": 2, "ttlSeconds": 1800}
        env = lbc.encrypt_approval_payload(norm, "wake123", payload)
        self.assertNotIn("CAV-ABCD", json.dumps(env))
        dec = lbc.decrypt_approval_payload(norm, "wake123", env)
        self.assertEqual(dec, payload)

        tampered = dict(env)
        tampered["ct"] = "AA" + env["ct"][2:]
        with self.assertRaises(ValueError):
            lbc.decrypt_approval_payload(norm, "wake123", tampered)

    def test_self_evolve_classifier_and_dual_sync_ledger(self) -> None:
        import self_evolve as se

        r_uni = se.classify_improvement("Universalize timeless error_learner and live diagnostics fetcher in planner hooks")
        self.assertEqual(r_uni["scope"], "plugin-universal")

        r_proj = se.classify_improvement("Tune HRIR room reflections and OneUI player volume slider in MainActivity.cs")
        self.assertEqual(r_proj["scope"], "project-only")

        r_dual = se.classify_improvement("Upgrade live bridge protocol client in plugin and add Android BiometricPrompt wake service in MainActivity.cs")
        self.assertEqual(r_dual["scope"], "dual-project+plugin")

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            touched = se.record_sync_entry(
                repo,
                scope="dual",
                title="Test Dual Sync",
                summary="Added universal client + host integration",
                files=["scripts/live_bridge_client.py", "Services/LiveBridge.cs"],
            )
            self.assertEqual(len(touched), 2)
            host_txt = (repo / ".agents/docs/EXTERNAL_AI_SYNC.md").read_text(encoding="utf-8")
            plug_txt = (repo / ".agents/plugins/dynamic-fractal-planner/.agents/docs/EXTERNAL_AI_SYNC.md").read_text(encoding="utf-8")
            self.assertIn("Test Dual Sync", host_txt)
            self.assertIn("## Plugin (`dynamic-fractal-planner`) Sync Entries", host_txt)
            self.assertIn("Test Dual Sync", plug_txt)

    def test_verify_universal_audits_build_lessons_timelessness(self) -> None:
        import error_learner as el

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            bad = repo / ".agents" / "docs" / "BUILD_LESSONS.md"
            bad.write_text(
                "# Lessons\n\n### `BL-001` | Bad\n"
                "- `Category`: `build`\n- `Codes`: `CS0001`\n- `Keywords`: `bad`\n"
                "- `RootCause`: Fails on Android 16.\n- `TimelessRule`: Use actions/checkout@v4.\n"
                "- `DynamicLookup`: Check docs.\n- `AutoGuard`: `manual`\n\n"
                f"{el.AUTO_START_MARKER}\n{el.EMPTY_AUTO_PLACEHOLDER}\n{el.AUTO_END_MARKER}\n",
                encoding="utf-8",
            )
            _, fails, _ = verify_universal.run_static_checks(repo, {}, changed=[".agents/docs/BUILD_LESSONS.md"])
            self.assertTrue(any("timelessness audit failed" in f for f in fails), fails)

    def test_verify_universal_csharp_syntax_deep_and_gitless_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)  # intentionally gitless container
            (repo / "src").mkdir()
            cs = repo / "src" / "Strings.cs"
            cs.write_text(
                'class Strings {\n'
                '    static Dictionary<string, string> Create() => new() {\n'
                '        ["ValidInit"] = "ok",\n'
                '    };\n'
                '    static void Apply(Dictionary<string, string> d) {\n'
                '        d["OkStmt"] = "ok";\n'
                '        d["BrokenStmt"] = "oops",\n'
                '    }\n'
                '}\n',
                encoding="utf-8",
            )
            discovered, fails, _ = verify_universal.run_static_checks(repo, {})
            self.assertIn("src/Strings.cs", discovered)
            self.assertTrue(any("src/Strings.cs:7:" in f and "ends with `,`" in f for f in fails), fails)
            self.assertFalse(any("src/Strings.cs:3:" in f for f in fails), fails)

    def test_v280_sota_preflight_lens_budget_and_memory_byte_guard(self) -> None:
        # 1) Tier 3 recommended_modules includes MOD-SOTA-PREFLIGHT right after MOD-DISCOVERY
        mods_t3 = complexity_triage.build_recommended_modules(3, ["backend"], "deep")
        mod_ids_t3 = [m["id"] for m in mods_t3]
        self.assertIn("MOD-SOTA-PREFLIGHT", mod_ids_t3)
        self.assertEqual(mod_ids_t3.index("MOD-SOTA-PREFLIGHT"), mod_ids_t3.index("MOD-DISCOVERY") + 1)
        mods_t2 = complexity_triage.build_recommended_modules(2, ["backend"], "medium")
        self.assertNotIn("MOD-SOTA-PREFLIGHT", [m["id"] for m in mods_t2])

        # 2) PreInvocation injects SOTA_PREFLIGHT| on T3, suppresses on ECO/tight bloat, and preserves >220-char lens
        long_lens = (
            "Principal DSP Architect: challenge prior seed via Tabu recon, run Physics-vs-AI tournament, "
            "split RT CPU vs NPU planes, validate offline golden bench before production code, enforce zero-GC audio thread."
        )
        self.assertGreater(len(long_lens), 200)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "planner_mode": "lean",
                        "domains": {
                            "audio-dsp": {
                                "module_id": "MOD-DSP",
                                "module_title": "Audio DSP",
                                "keywords": ["dsp", "kalman", "audio"],
                                "lens": long_lens,
                                "checklist": ["Enforce zero-GC RT path."],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            t3_prompt = (
                "Architect and refactor audio dsp kalman filter, api endpoints, database schema, "
                "authentication pipeline, ui controls and benchmark suite across 6 modules"
            )
            with tempfile.TemporaryDirectory() as art3:
                _, _, pre3 = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art3,
                        "lastUserInput": t3_prompt,
                        "invocationNum": 1,
                    },
                )
                msg3 = pre3["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("SOTA_PREFLIGHT|", msg3)
                self.assertIn("zero-GC audio thread.", msg3)

            with tempfile.TemporaryDirectory() as art_eco:
                _, _, pre_eco = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art_eco,
                        "lastUserInput": "low quota: " + t3_prompt,
                        "invocationNum": 1,
                    },
                )
                msg_eco = pre_eco["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertNotIn("SOTA_PREFLIGHT|", msg_eco)

            # 3) check_memory_weight warns on byte bloat even when line count <= 150
            (repo / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text(
                "# History\n" + ("- " + ("x" * 1000) + "\n") * 32,
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "EXTERNAL_AI_SYNC.md").write_text(
                "# Sync\n" + ("- " + ("y" * 2000) + "\n") * 26,
                encoding="utf-8",
            )
            warns: list[str] = []
            verify_universal.check_memory_weight(repo, {}, warns)
            self.assertTrue(any("PROJECT_HISTORY.md" in w and "KB" in w for w in warns), warns)
            self.assertTrue(any("EXTERNAL_AI_SYNC.md" in w and "KB" in w for w in warns), warns)

    def test_v290_retroactive_upgrade_higher_version_sync_and_code_weight_guard(self) -> None:
        import self_evolve

        # 1) Retroactive auto_upgrade_workspace stamps v4 + plugin_version and blocks downgrades
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "package.json").write_text('{"name":"retro"}\n', encoding="utf-8")
            (repo / ".agents" / "docs").mkdir(parents=True)
            prof_p = repo / ".agents" / "planner_profile.json"
            prof_p.write_text(
                json.dumps({"schema_version": 3, "docs_format_version": 1, "plugin_version": "2.5.1"}),
                encoding="utf-8",
            )
            up = planner_state.auto_upgrade_workspace(repo)
            self.assertEqual(up["profile_migrated"], (3, 5))
            self.assertEqual(up["plugin_upgraded"][0], "2.5.1")
            self.assertEqual(up["plugin_upgraded"][1], planner_state.read_plugin_version())
            disk = json.loads(prof_p.read_text(encoding="utf-8"))
            self.assertEqual(disk["schema_version"], 5)
            self.assertEqual(disk["plugin_version"], planner_state.read_plugin_version())

            # Higher workspace plugin_version must NEVER downgrade
            disk["plugin_version"] = "9.9.9"
            prof_p.write_text(json.dumps(disk), encoding="utf-8")
            up2 = planner_state.auto_upgrade_workspace(repo)
            self.assertIsNone(up2["plugin_upgraded"])
            self.assertEqual(up2["plugin_downgrade_blocked"], ("9.9.9", planner_state.read_plugin_version()))

        # 2) Bidirectional higher-version plugin sync (embedded > global -> backup + runtime preserved; global > embedded -> upgrades repo)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            emb = repo / ".agents" / "plugins" / "dynamic-fractal-planner"
            glob = root / "global_plugin"
            emb.mkdir(parents=True)
            glob.mkdir(parents=True)

            (emb / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "2.9.0"}), encoding="utf-8")
            (emb / "marker.txt").write_text("from-2.9.0", encoding="utf-8")
            (glob / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "2.5.1"}), encoding="utf-8")
            (glob / ".metrics.jsonl").write_text('{"ev":"keep"}\n', encoding="utf-8")

            chk = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=False)
            self.assertEqual(chk["direction"], "embedded->global")
            self.assertFalse(chk["applied"])

            applied = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=True)
            self.assertTrue(applied["applied"])
            self.assertEqual(json.loads((glob / "plugin.json").read_text(encoding="utf-8"))["version"], "2.9.0")
            self.assertEqual((glob / "marker.txt").read_text(encoding="utf-8"), "from-2.9.0")
            self.assertEqual((glob / ".metrics.jsonl").read_text(encoding="utf-8"), '{"ev":"keep"}\n')
            self.assertTrue((glob / ".last_good_backup" / "plugin.json").is_file())

            # Equal versions -> in-sync no-op
            eq = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=True)
            self.assertEqual(eq["direction"], "in-sync")
            self.assertFalse(eq["applied"])

            # Global newer than embedded -> propagates global->embedded
            (glob / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "3.0.0"}), encoding="utf-8")
            (glob / "marker.txt").write_text("from-3.0.0", encoding="utf-8")
            rev = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=True)
            self.assertEqual(rev["direction"], "global->embedded")
            self.assertTrue(rev["applied"])
            self.assertEqual(json.loads((emb / "plugin.json").read_text(encoding="utf-8"))["version"], "3.0.0")
            self.assertEqual((emb / "marker.txt").read_text(encoding="utf-8"), "from-3.0.0")

        # 3) code_weight_limits monolith guard + cross-file key_parity_rules.target_path + gitless --all plugin-sync parity
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "Huge.cs").write_text("// line\n" * 60, encoding="utf-8")
            cw_warns: list[str] = []
            verify_universal.check_code_weight(
                repo,
                ["src/Huge.cs"],
                {"code_weight_limits": {"enabled": True, "warn_lines": 50, "warn_lines_all": 100}},
                cw_warns,
                scan_all=False,
            )
            self.assertTrue(any("src/Huge.cs: 60L (>50L)" in w for w in cw_warns), cw_warns)

            cw_all_warns: list[str] = []
            verify_universal.check_code_weight(
                repo,
                ["src/Huge.cs"],
                {"code_weight_limits": {"enabled": True, "warn_lines": 50, "warn_lines_all": 100}},
                cw_all_warns,
                scan_all=True,
            )
            self.assertEqual(cw_all_warns, [])

            # Cross-file key_parity_rules.target_path
            (repo / "src" / "Strings.cs").write_text(
                'static Dictionary<string, string> CreateEnglish() => new() {\n'
                '    ["Hello"] = "Hello",\n'
                '    ["MissingKey"] = "Missing",\n'
                '};\n',
                encoding="utf-8",
            )
            (repo / "src" / "Strings.PtBr.cs").write_text(
                'static void ApplyPortuguese(Dictionary<string, string> d) {\n'
                '    d["Hello"] = "Olá";\n'
                '}\n',
                encoding="utf-8",
            )
            kp_fails: list[str] = []
            kp_warns: list[str] = []
            verify_universal.check_key_parity_rules(
                repo,
                ["src/Strings.cs"],
                {
                    "key_parity_rules": [
                        {
                            "path": "src/Strings.cs",
                            "target_path": "src/Strings.PtBr.cs",
                            "added_key_regex": r'^\s*\["([^"]+)"\]\s*=',
                            "target_section_regex": r"static\s+void\s+ApplyPortuguese\b(.*)",
                            "target_key_template": 'd["{key}"]',
                            "severity": "fail",
                        }
                    ]
                },
                kp_fails,
                kp_warns,
            )
            self.assertTrue(any("MissingKey" in f for f in kp_fails), kp_fails)
            self.assertFalse(any("Hello" in f for f in kp_fails), kp_fails)

            # Gitless --all plugin-sync parity emits 0 false warnings when EXTERNAL_AI_SYNC.md mentions plugin.json version
            plug = repo / ".agents" / "plugins" / "dynamic-fractal-planner"
            (plug / ".agents" / "docs").mkdir(parents=True)
            (plug / "plugin.json").write_text(json.dumps({"version": "2.9.0"}), encoding="utf-8")
            (plug / ".agents" / "docs" / "EXTERNAL_AI_SYNC.md").write_text("### 2026-11-23 | Plugin v2.9.0\n", encoding="utf-8")
            ps_warns: list[str] = []
            verify_universal.check_plugin_sync_parity(
                repo,
                [".agents/plugins/dynamic-fractal-planner/plugin.json"],
                ps_warns,
                scan_all=True,
            )
            self.assertEqual(ps_warns, [])

    def test_v210_file_budget_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src" / "sub").mkdir(parents=True)
            for i in range(6):
                (repo / "src" / "sub" / f"f{i}.cs").write_text("// ok\n", encoding="utf-8")

            # Below warn -> 0 warnings, 0 failures
            f1: list[str] = []
            w1: list[str] = []
            verify_universal.check_file_budget(
                repo,
                {"file_budget_limits": {"enabled": True, "warn_files": 8, "fail_files": 10, "hard_platform_cap": 999}},
                f1,
                w1,
            )
            self.assertEqual((f1, w1), ([], []))

            # Above warn, below fail -> 1 warning with heaviest dir diagnostic
            f2: list[str] = []
            w2: list[str] = []
            verify_universal.check_file_budget(
                repo,
                {"file_budget_limits": {"enabled": True, "warn_files": 4, "fail_files": 10, "hard_platform_cap": 999}},
                f2,
                w2,
            )
            self.assertEqual(f2, [])
            self.assertTrue(any("6/999" in w and "src/sub=6" in w for w in w2), w2)

            # Above fail -> 1 failure
            f3: list[str] = []
            w3: list[str] = []
            verify_universal.check_file_budget(
                repo,
                {"file_budget_limits": {"enabled": True, "warn_files": 3, "fail_files": 5, "hard_platform_cap": 999}},
                f3,
                w3,
            )
            self.assertTrue(any("6/999" in f for f in f3), f3)
            self.assertEqual(w3, [])

    def test_v211_host_context_matrix_baton_and_auto_classifier(self) -> None:
        import host_context  # noqa: E402

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents" / "scripts").mkdir(parents=True)
            (repo / ".agents" / "preview").mkdir(parents=True)
            (repo / ".agents" / "docs").mkdir(parents=True)

            # Isolated empty probe paths so host OS (/sdcard, /root/.dotnet) never bleeds into unit checks
            empty_probes = {
                "termux_dir": repo / ".no_termux",
                "sdcard_dir": repo / ".no_sdcard",
                "local_dotnet_bin": repo / ".no_dotnet",
                "gh_hosts_file": repo / ".no_gh",
                "omni_local_config": repo / ".no_omni",
                "runtime_env_bridge": repo / ".no_rt_env",
            }

            # 1. Host detection across all 5 host profiles
            (repo / ".agents" / "preview" / "server.mjs").write_text("// preview\n", encoding="utf-8")
            h_cloud = host_context.detect_host(repo, env={}, probe_paths=empty_probes)
            self.assertEqual(h_cloud["host_id"], "ai-studio-cloud")
            self.assertTrue(h_cloud["is_cloud"])

            h_ci = host_context.detect_host(repo, env={"GITHUB_ACTIONS": "true"}, probe_paths=empty_probes)
            self.assertEqual(h_ci["host_id"], "ci-runner")

            h_ag_local = host_context.detect_host(repo, env={"ANTIGRAVITY_AGENT": "1"}, probe_paths=empty_probes)
            self.assertEqual(h_ag_local["host_id"], "antigravity-local")
            self.assertTrue(h_ag_local["is_antigravity"])

            termux_probes = dict(empty_probes)
            termux_probes["termux_dir"] = repo / "fake_termux"
            termux_probes["termux_dir"].mkdir()
            h_ag_termux = host_context.detect_host(repo, env={"ANTIGRAVITY_AGENT": "1"}, probe_paths=termux_probes)
            self.assertEqual(h_ag_termux["host_id"], "antigravity-termux")

            (repo / ".git").mkdir()
            h_ide = host_context.detect_host(repo, env={}, probe_paths=empty_probes)
            self.assertEqual(h_ide["host_id"], "local-ide")

            # 2. Matrix audit catches unclassified new script & stale exact path
            (repo / ".agents" / "scripts" / "check_ok.py").write_text("# universal\n", encoding="utf-8")
            (repo / ".agents" / "scripts" / "cloud_watcher.py").write_text(
                "# /tmp/.cavern_runtime_env.json watcher\n", encoding="utf-8"
            )
            (repo / ".agents" / "host_matrix.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "strict_coverage": False,
                        "hosts": {
                            "antigravity-termux": {"ignore_cloud_env_alerts": True, "boot_steps": ["host-boot"]},
                            "ai-studio-cloud": {"ignore_cloud_env_alerts": False, "boot_steps": ["recover"]},
                        },
                        "scan_globs": [".agents/scripts/*.py"],
                        "ignore_globs": ["**/test_*.py"],
                        "entries": [
                            {
                                "id": "check-ok",
                                "category": "universal",
                                "paths": [".agents/scripts/check_ok.py", ".agents/scripts/missing_gone.py"],
                                "purpose": "Universal check",
                                "per_host": {"antigravity-termux": {"mode": "active"}},
                            }
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            aud = host_context.audit_host_matrix(repo)
            self.assertFalse(aud["ok"])
            self.assertEqual(aud["stale"], [".agents/scripts/missing_gone.py"])
            self.assertEqual(len(aud["unclassified"]), 1)
            self.assertEqual(aud["unclassified"][0]["path"], ".agents/scripts/cloud_watcher.py")
            self.assertEqual(aud["unclassified"][0]["suggested_category"], "ai-studio-only")

            # verify_universal surfaces unclassified + stale warnings
            vf_fails: list[str] = []
            vf_warns: list[str] = []
            verify_universal.check_host_matrix_coverage(repo, vf_fails, vf_warns)
            self.assertEqual(vf_fails, [])
            self.assertTrue(any("missing_gone.py" in w for w in vf_warns), vf_warns)
            self.assertTrue(any("cloud_watcher.py" in w and "host-classify" in w for w in vf_warns), vf_warns)

            # 3. host-classify --apply registers tool & clears unclassified
            cls_res = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "host-classify", ".agents/scripts/cloud_watcher.py", "--apply", "--json"],
                cwd=repo,
            )
            self.assertEqual(cls_res.returncode, 0, cls_res.stderr)
            cls_json = json.loads(cls_res.stdout)
            self.assertTrue(cls_json["applied"])
            self.assertEqual(cls_json["category"], "ai-studio-only")
            aud2 = host_context.audit_host_matrix(repo)
            self.assertEqual(aud2["unclassified"], [])

            # 4. handoff auto-stamps host= & preserves ROADMAP| / WAVE| / ARCHIVE|
            handoff_p = repo / ".agents" / "docs" / "HANDOFF.md"
            handoff_p.write_text(
                "# Session Handoff\n"
                "ts=1700000000|branch=master|head=abc1234|dirty=0|host=ai-studio-cloud|fmt=1\n"
                "ROADMAP|.agents/docs/PLAN.md\n"
                "WAVE|W48 [x]\n"
                "ARCHIVE|.agents/docs/archive/{A,B}.md (!read_full)\n",
                encoding="utf-8",
            )
            ho_res = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "handoff", "--summary", "Shipped host matrix", "--next", "Start W49"],
                cwd=repo,
                env_extra={"PLANNER_HOST_OVERRIDE": "antigravity-termux"},
            )
            self.assertEqual(ho_res.returncode, 0, ho_res.stderr)
            ho_txt = handoff_p.read_text(encoding="utf-8")
            self.assertIn("host=antigravity-termux", ho_txt)
            self.assertIn("ROADMAP|.agents/docs/PLAN.md", ho_txt)
            self.assertIn("WAVE|W48 [x]", ho_txt)
            self.assertIn("ARCHIVE|.agents/docs/archive/{A,B}.md", ho_txt)

            # 5. BATON_SWITCH & BRIDGE_AHEAD detection
            bridge_ho = repo / "LATEST_HANDOFF.md"
            bridge_ho.write_text(
                "# AI Studio — live\n- **UTC**: `2099-01-01T00:00:00Z`\nLive AI Studio edit\n",
                encoding="utf-8",
            )
            now_t = time.time()
            os.utime(handoff_p, (now_t - 120, now_t - 120))
            os.utime(bridge_ho, (now_t, now_t))
            baton = host_context.detect_baton_state(repo, "ai-studio-cloud", bridge_handoff_path=bridge_ho)
            self.assertTrue(baton["switched"])
            self.assertEqual(baton["from_host"], "antigravity-termux")
            self.assertEqual(baton["to_host"], "ai-studio-cloud")
            self.assertTrue(baton["bridge_ahead"])

            ss_lines = host_context.format_session_start_lines(
                repo, env={"PLANNER_HOST_OVERRIDE": "ai-studio-cloud"}, bridge_handoff_path=bridge_ho, probe_paths=empty_probes
            )
            self.assertTrue(any(ln.startswith("HOST|") for ln in ss_lines), ss_lines)
            self.assertTrue(any("BATON_SWITCH|" in ln and "BRIDGE_AHEAD|" in ln for ln in ss_lines), ss_lines)

            # 5b. PermissionError (EACCES on /root/.dotnet on non-root CI runners) must never crash detect_host
            class _EaccesPath(type(Path())):
                def is_file(self) -> bool:
                    raise PermissionError(13, "Permission denied", str(self))

                def is_dir(self) -> bool:
                    raise PermissionError(13, "Permission denied", str(self))

                def exists(self) -> bool:
                    raise PermissionError(13, "Permission denied", str(self))

            eacces_probes = {
                "termux_dir": _EaccesPath("/root/restricted_termux"),
                "sdcard_dir": _EaccesPath("/root/restricted_sdcard"),
                "local_dotnet_bin": _EaccesPath("/root/.dotnet/dotnet"),
                "gh_hosts_file": _EaccesPath("/root/.config/gh/hosts.yml"),
                "omni_local_config": _EaccesPath("/root/.omni_agent/config.json"),
                "runtime_env_bridge": _EaccesPath("/root/runtime_env.json"),
            }
            ci_host = host_context.detect_host(repo, env={"GITHUB_ACTIONS": "true"}, probe_paths=eacces_probes)
            self.assertEqual(ci_host["host_id"], "ci-runner")
            self.assertFalse(ci_host["capabilities"]["has_sdcard"])

            # 6. Real Cavern SessionStart char budget (<1800) when host_matrix.json present
            live_cavern = Path("/root/.gemini/antigravity/scratch/Cavern")
            try:
                has_live_cavern = live_cavern.is_dir() and (live_cavern / ".agents" / "host_matrix.json").is_file()
            except OSError:
                has_live_cavern = False
            if has_live_cavern:
                rc_ss, err_ss, ss_live = run_hook(
                    "planner_session_start.py",
                    {"workspacePaths": [str(live_cavern)], "artifactDirectoryPath": art},
                )
                self.assertEqual(rc_ss, 0, err_ss)
                msg_live = ss_live["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("HOST|", msg_live)
                self.assertLess(len(msg_live), 1800, f"SessionStart bloat ({len(msg_live)} chars):\n{msg_live}")



class TestDelegationGuardAndPreInvocation(unittest.TestCase):
    def _guard(self, repo: Path, art: str, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        rc, err, parsed = run_hook(
            "planner_guard_delegation.py",
            {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "toolCall": {"name": tool_name, "args": args},
            },
        )
        self.assertEqual(rc, 0, err)
        return parsed

    def test_v212_delegation_guard_google_only_and_complexity_routing(self) -> None:
        hooks_cfg = json.loads((PLUGIN_ROOT / "hooks.json").read_text(encoding="utf-8"))
        pre_hooks = hooks_cfg["dynamic-fractal-planner"]["PreToolUse"]
        self.assertTrue(
            any(
                h.get("matcher") == "invoke_subagent|swarm|run_workflow"
                and any("planner_guard_delegation.py" in sub.get("command", "") for sub in h.get("hooks", []))
                for h in pre_hooks
            )
        )

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )

            # 1) Non-Google/OpenAI/Claude models are denied across invoke_subagent, swarm, run_workflow
            for bad in ("claude-3-7-sonnet", "claude-opus-4", "gpt-4o", "openai/o3-mini", "o3", "chatgpt-4o-latest", "anthropic/haiku", "codex-mini"):
                res = self._guard(repo, art, "invoke_subagent", {"TypeName": "research", "Role": "Finder", "Prompt": "find files", "Model": bad})
                self.assertEqual(res["decision"], "deny", f"{bad}: {res}")
                self.assertIn("google_only", res["reason"])

                sw = self._guard(repo, art, "swarm", {"action": "add", "name": "w1", "model": bad, "brief": "do work"})
                self.assertEqual(sw["decision"], "deny", bad)
                sw_m = self._guard(repo, art, "swarm", {"action": "model", "name": "w1", "model": bad})
                self.assertEqual(sw_m["decision"], "deny", bad)

            wf_deny = self._guard(
                repo,
                art,
                "run_workflow",
                {"Description": "fanout", "Script": 'agent("audit", model="claude-3-5-sonnet")'},
            )
            self.assertEqual(wf_deny["decision"], "deny")
            self.assertIn("google_only", wf_deny["reason"])
            wf_ok = self._guard(
                repo,
                art,
                "run_workflow",
                {"Description": "fanout", "Script": 'agent("audit", model="gemini-2.5-flash")'},
            )
            self.assertEqual(wf_ok["decision"], "allow")

            # 2) Omitted Model & unannotated inherit are denied; exempt image-generator passes
            omit = self._guard(repo, art, "invoke_subagent", {"TypeName": "research", "Role": "Scout", "Prompt": "check files"})
            self.assertEqual(omit["decision"], "deny")
            self.assertIn("explicit_model", omit["reason"])

            inh_bad = self._guard(repo, art, "invoke_subagent", {"TypeName": "self", "Role": "Worker", "Prompt": "edit file", "Model": "inherit"})
            self.assertEqual(inh_bad["decision"], "deny")
            inh_ok = self._guard(repo, art, "invoke_subagent", {"TypeName": "self", "Role": "Worker [L3]", "Prompt": "complex refactor", "Model": "inherit"})
            self.assertEqual(inh_ok["decision"], "allow")

            img_ok = self._guard(repo, art, "invoke_subagent", {"TypeName": "image-generator", "Role": "Icon", "Prompt": "make icon"})
            self.assertEqual(img_ok["decision"], "allow")

            # 3) pro alias is blocked (resolves to xhigh -> use inherit+[L3]); research w/ [L3]+inherit passes; flash_lite/flash pass
            triv_pro = self._guard(repo, art, "invoke_subagent", {"TypeName": "research", "Role": "File Finder", "Prompt": "list files in src", "Model": "pro"})
            self.assertEqual(triv_pro["decision"], "deny")
            self.assertIn("no_pro_xhigh", triv_pro["reason"])
            dsp_pro = self._guard(repo, art, "invoke_subagent", {"TypeName": "research", "Role": "DSP Auditor [L3]", "Prompt": "audit kalman dsp math", "Model": "inherit"})
            self.assertEqual(dsp_pro["decision"], "allow")
            self.assertEqual(
                self._guard(repo, art, "invoke_subagent", {"TypeName": "research", "Role": "Finder", "Prompt": "grep foo", "Model": "flash_lite"})["decision"],
                "allow",
            )
            self.assertEqual(
                self._guard(repo, art, "invoke_subagent", {"TypeName": "self", "Role": "Impl", "Prompt": "implement helper", "Model": "flash"})["decision"],
                "allow",
            )

            # 4) Swarm add without model denies; explicit gemini-2.5-flash & status allow
            self.assertEqual(self._guard(repo, art, "swarm", {"action": "add", "name": "w1", "brief": "work"})["decision"], "deny")
            self.assertEqual(self._guard(repo, art, "swarm", {"action": "add", "name": "w1", "model": "gemini-2.5-flash", "brief": "work"})["decision"], "allow")
            self.assertEqual(self._guard(repo, art, "swarm", {"action": "status"})["decision"], "allow")

            # 5) delegation.enabled: false bypasses all delegation checks
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean", "delegation": {"enabled": False}}),
                encoding="utf-8",
            )
            self.assertEqual(self._guard(repo, art, "invoke_subagent", {"TypeName": "research", "Role": "R", "Prompt": "p"})["decision"], "allow")
            self.assertEqual(
                self._guard(repo, art, "invoke_subagent", {"TypeName": "research", "Role": "R", "Prompt": "p", "Model": "claude-3-5-sonnet"})["decision"],
                "allow",
            )

    def test_v212_pre_invocation_delegate_directive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            t2_prompt = "1. Refactor playback state machine\n2. Add batch queue unit tests\n3. Update docs"

            # T2 normal & eco_mode both emit DELEGATE|
            with tempfile.TemporaryDirectory() as art2:
                _, _, pre2 = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art2, "lastUserInput": t2_prompt, "invocationNum": 1},
                )
                msg2 = pre2["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("DELEGATE|", msg2)
                self.assertIn("!cmd-echo", msg2)
                self.assertIn("Google-only(L0:flash_lite|L1-2:flash|L3:pro)", msg2)
                self.assertIn("reply<=20L", msg2)

            with tempfile.TemporaryDirectory() as art3:
                _, _, pre3 = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art3,
                        "lastUserInput": "Architect audio dsp filter, api schema, auth pipeline, ui tabs and tests across 5 modules",
                        "invocationNum": 1,
                    },
                )
                msg3 = pre3["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("DELEGATE|", msg3)
                self.assertIn("SOTA_PREFLIGHT|", msg3)
                self.assertLessEqual(len(msg3), 1500)

            with tempfile.TemporaryDirectory() as art_eco:
                _, _, pre_eco = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art_eco, "lastUserInput": "low quota: " + t2_prompt, "invocationNum": 1},
                )
                msg_eco = pre_eco["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("DELEGATE|", msg_eco)

            # T0/T1 trivial prompt omits DELEGATE|
            with tempfile.TemporaryDirectory() as art0:
                _, _, pre0 = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art0, "lastUserInput": "fix typo in README.md", "invocationNum": 1},
                )
                self.assertEqual(pre0, {})

            # delegation.enabled: false suppresses DELEGATE|
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean", "delegation": {"enabled": False}}),
                encoding="utf-8",
            )
            with tempfile.TemporaryDirectory() as art_off:
                _, _, pre_off = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art_off, "lastUserInput": t2_prompt, "invocationNum": 1},
                )
                msg_off = pre_off["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertNotIn("DELEGATE|", msg_off)


class TestSotaBlueprintEngine(unittest.TestCase):
    """Tests for v2.13.0 Universal 6-Stage SOTA Blueprint Engine & Popperian Linter."""

    @staticmethod
    def _valid_blueprint_text(status: str = "SEED-v1", h2_override: str | None = None, body_override: dict[str, str] | None = None) -> str:
        sections = {
            "meta": f"BP_META|id=BP_OMNISCIENT_SPATIAL|domain_vec=dsp-hw:1.00,ai-ml:0.85,ux-product:0.45|door=1-way|tier=T3|status={status}|h1_wave=W0",
            "value": "VALUE|Convert stereo songs into beat-locked 3D Atmos/IAMF trajectories achieving >=4.2/5 MOS listener preference.",
            "wardley": "WARDLEY|Custom Trajectory Governor + Lyric Director (Genesis) over existing ONNX stems & ADM/IAMF writers (Product/OSS).",
            "ng1": "NON_GOAL|Zero per-song neural retraining on user phone.",
            "ng2": "NON_GOAL|Never pan Lead Vocals >15 deg or rotate LFE sub-bass.",
            "sota": "SOTA_SOURCES|Audio-driven beat/onset trackers + BS.2076 audioBlockFormat + constrained LLM JSON choreography.",
            "triz": "TRIZ_CONTRADICTION|Rich 3D motion vs vocal clarity/motion-sickness -> Dynamics + Cushion-in-advance (Governor clamps).",
            "c1": "CANDIDATE|A|Pure DSP LFO Orbit|Zero AI, deterministic beat-synchronous panning; misses lyric semantics.",
            "r1": "REJECTED_BECAUSE|A|Fails lyric cues ('left/right') and repeats generic 8D motion yielding <2.8 MOS.",
            "c2": "CANDIDATE|B|Unconstrained Video/LLM Frame Predictor|Predicts raw XYZ per 20ms frame directly from LLM.",
            "r2": "REJECTED_BECAUSE|B|Exceeds 50 ms frame jitter budget and rotates Lead Vocal/Kick causing >25 deg phase smear.",
            "win": "WINNER|3-Plane Hybrid: Offline Beat/Stem Forensics + Compact INT4 JSON Cue Director + Deterministic Spline Governor (<0.3 ms/block).",
            "pm": "PREMORTEM|T+6mo|Bad external BPM tag or unguarded LLM cue rotates Lead Vocal mid-chorus causing listener fatigue.",
            "th": "THREAT|Malformed LLM JSON / OOD tempo sweep -> strict schema validator + angular velocity ceiling <=45 deg/s.",
            "k1": "KILL|R1|Vocal phase smearing|vocal_anchor_err_deg > 15 deg|10 songs eval|Lock Lead Vocal azimuth <= 10 deg.",
            "k2": "KILL|R2|Mobile OOM/thermal stall|peak_rss_mb > 900 MB|10 min batch|Switch SLM to rule-only semantic cue fallback.",
            "budget": "BUDGET|latency=<0.5 ms/block|mem=<450 MB|cost=0 USD offline|degraded_floor=DSP-only stem orbits",
            "planes": "PLANES|offline=stems+beat+SLM JSON cues|rt=0-alloc Catmull-Rom trajectory interpolator|async=section telemetry bus",
            "q1": "QAS|Q1|Tempo transition 90->140 BPM|On-device offline|Spline locks beat grid|<=15 ms drift|pytest tests/test_traj.py",
            "q2": "QAS|Q2|Lyric cue 'left, right'|Sync LRC+ADM|Voice/ad-lib sweeps L->R|<=0.1 deg zipper|dotnet test --filter AdmTraj",
            "spike": "SPIKE|S1|VoI=0.8|Test BS.2076 audioBlockFormat + IAMF decoder parity|ffmpeg + IamfReader roundtrip == 0 errors",
            "h1": "SLICE|W1|TrajectoryGovernor+BeatMap|stems+LRC->spline keyframes|pytest tests/test_traj.py",
            "h2": h2_override if h2_override is not None else "STUB|W2|Wire ADM/IAMF block writers & 3D Room X-Ray playback <=1% CPU overhead.",
            "fit": "FITNESS|CI runs python3 -B .agents/plugins/dynamic-fractal-planner/scripts/plan_tool.py blueprint lint BP_OMNISCIENT_SPATIAL.md --strict",
            "evo": "EVOLVE_RULE|on(kill_trigger || fitness_fail) -> mark SEED-v1 SUPERSEDED && delta-reenter Stage2-3",
        }
        if body_override:
            sections.update(body_override)
        return (
            "# Omniscient Spatial Cortex (`BP_OMNISCIENT_SPATIAL`)\n\n"
            "> STYLE|lossless symbolic telegraphic EN ONLY.\n\n"
            f"## 0. Meta & Lineage\n{sections['meta']}\nPARENT_ADR|none\n\n"
            f"## 1. Value & Non-Goals\n{sections['value']}\n{sections['wardley']}\n{sections['ng1']}\n{sections['ng2']}\n\n"
            f"## 2. Live SOTA & Blind Morphogenesis\n{sections['sota']}\n{sections['triz']}\n"
            f"{sections['c1']}\n{sections['r1']}\n{sections['c2']}\n{sections['r2']}\n{sections['win']}\n\n"
            f"## 3. Cold-Ctx Red-Team, Pre-Mortem & Kill Criteria\n{sections['pm']}\n{sections['th']}\n{sections['k1']}\n{sections['k2']}\n\n"
            f"## 4. Invariants, Budgets & QAS\n{sections['budget']}\n{sections['planes']}\n{sections['q1']}\n{sections['q2']}\n\n"
            f"## 5. Epistemic Wave-0 Spikes\n{sections['spike']}\n\n"
            f"## 6. Rolling-Wave DSM Graph\n### H1 Atomic Slices\n{sections['h1']}\n\n### H2+ Outcome Stubs\n{sections['h2']}\n\n"
            f"## 7. Fitness Functions & Evolution\n{sections['fit']}\n{sections['evo']}\n"
        )

    def test_classify_multi_domain_and_topology(self) -> None:
        c1 = blueprint_engine.classify_blueprint_request(
            "Build real-time spatial audio DSP + ONNX neural classifier + OneUI 3D screen"
        )
        self.assertIn("dsp-hw", c1["active_domains"])
        self.assertIn("ai-ml", c1["active_domains"])
        self.assertEqual(c1["risk_tier"], "T3")
        for lens in c1["active_lenses"].values():
            self.assertLessEqual(len(lens), 420)
        self.assertGreaterEqual(len(c1["morph_axes"]), 2)
        topo = c1["subagent_topology"]
        self.assertEqual(topo["stage_1_scouts"]["model"], "flash")
        self.assertEqual(topo["stage_2_blind_solvers"]["model"], "pro")
        self.assertEqual(topo["stage_3_cold_redteam"]["round_cap"], 1)

        c2 = blueprint_engine.classify_blueprint_request("OAuth JWT API microservice with SELinux key isolation and UI login modal")
        self.assertIn("security", c2["active_domains"])
        self.assertIn("software", c2["active_domains"])

        c3 = blueprint_engine.classify_blueprint_request("Wardley strategy pricing unit econ SLA roadmap for Q3")
        self.assertIn("biz-org", c3["active_domains"])

    def test_detect_blueprint_intent_positive_and_negative(self) -> None:
        pos = (
            "Cria um blueprint SOTA completo para o córtex espacial",
            "Write a SOTA blueprint and RFC for our distributed audio sync protocol",
            "Elabora uma especificação técnica / design doc para autenticação zero-trust",
        )
        for p in pos:
            self.assertTrue(complexity_triage.detect_blueprint_intent(p), f"Expected True for: {p}")
            res = complexity_triage.analyze_prompt(p)
            self.assertIn("blueprint_intent", res)
            self.assertTrue(res["blueprint_intent"], f"analyze_prompt missed blueprint_intent for: {p}")

        neg = (
            "Architect audio dsp filter, api schema, auth pipeline, ui tabs and tests across 5 modules",
            "Fix null reference crash in MainActivity.cs when exporting IAMF",
            "O que é um blueprint?",
            "Ô, não faz o blueprint não, só salva as ideias",
            "Don't create a blueprint yet, just explain",
            "Update blueprint_engine.py to fix typo",
            "obrigado",
        )
        for n in neg:
            self.assertFalse(complexity_triage.detect_blueprint_intent(n), f"Expected False for: {n}")
            res = complexity_triage.analyze_prompt(n)
            self.assertIn("blueprint_intent", res)
            self.assertFalse(res["blueprint_intent"], f"analyze_prompt false positive for: {n}")

    def test_scaffold_and_popperian_lint_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            sc = blueprint_engine.scaffold_blueprint("Spatial Cortex", "spatial_cortex", repo, prompt="DSP audio AI neural system")
            bp_path = Path(sc["path"])
            self.assertTrue(bp_path.is_file())
            r_sc = blueprint_engine.lint_blueprint(bp_path, strict=True)
            self.assertFalse(r_sc["passed"])
            self.assertGreater(r_sc["metrics"]["placeholders"], 0)

            good_path = repo / ".agents" / "docs" / "blueprints" / "BP_GOOD.md"
            good_path.write_text(self._valid_blueprint_text(), encoding="utf-8")
            r_good = blueprint_engine.lint_blueprint(good_path, strict=True)
            self.assertTrue(r_good["passed"], f"Expected PASS, got issues={r_good['issues']}")
            self.assertGreaterEqual(r_good["score"], 90)

            # Unqualified weasel words fail WBS
            weasel_p = repo / "BP_WEASEL.md"
            weasel_p.write_text(
                self._valid_blueprint_text(body_override={"value": "VALUE|Deliver fast, robust and seamless spatial audio.", "q1": "QAS|Q1|Beat|Live|Seamless fast output|fast|<cmd>"}),
                encoding="utf-8",
            )
            r_w = blueprint_engine.lint_blueprint(weasel_p, strict=True)
            self.assertFalse(r_w["passed"])
            self.assertLess(r_w["subscores"]["WBS"], 10)

            # Missing REJECTED_BECAUSE fails ORI
            noori_p = repo / "BP_NOORI.md"
            noori_p.write_text(self._valid_blueprint_text(body_override={"r1": "", "r2": ""}), encoding="utf-8")
            r_o = blueprint_engine.lint_blueprint(noori_p, strict=True)
            self.assertFalse(r_o["passed"])
            self.assertEqual(r_o["subscores"]["ORI"], 0)

            # Missing KILL fails KCC (drops below 15 when PREMORTEM exists, 0 when both absent)
            nokill_p = repo / "BP_NOKILL.md"
            nokill_p.write_text(self._valid_blueprint_text(body_override={"k1": "", "k2": ""}), encoding="utf-8")
            r_k = blueprint_engine.lint_blueprint(nokill_p, strict=True)
            self.assertFalse(r_k["passed"])
            self.assertLess(r_k["subscores"]["KCC"], 15)

            # Bloated H2+ with code leak fails AWF
            bloat_h2 = "\n".join(
                ["STUB|W2|Implement Cavern/Spatial/TrajectoryEngine.cs `public class TrajectoryEngine { }`"]
                + [f"STUB|W{i}|Extra verbose step {i} detailing internal structs" for i in range(3, 18)]
            )
            awf_p = repo / "BP_AWF.md"
            awf_p.write_text(self._valid_blueprint_text(h2_override=bloat_h2), encoding="utf-8")
            r_a = blueprint_engine.lint_blueprint(awf_p, strict=True)
            self.assertFalse(r_a["passed"])
            self.assertLess(r_a["subscores"]["AWF"], 10)

    def test_cli_pre_invocation_and_verify_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            p_cls = run_script("plan_tool.py", ["--workspace", str(repo), "blueprint", "classify", "--prompt", "Create DSP AI blueprint", "--json"], cwd=repo)
            self.assertEqual(p_cls.returncode, 0, p_cls.stderr)
            self.assertIn("dsp-hw", json.loads(p_cls.stdout)["active_domains"])

            p_init = run_script("plan_tool.py", ["--workspace", str(repo), "blueprint", "init", "--title", "Demo BP", "--slug", "DEMO_BP", "--prompt", "DSP AI system"], cwd=repo)
            self.assertEqual(p_init.returncode, 0, p_init.stderr)
            bp_file = repo / ".agents" / "docs" / "blueprints" / "BP_DEMO_BP.md"
            self.assertTrue(bp_file.is_file())

            # Replace with valid complete blueprint and test lint + status + handoff
            bp_file.write_text(self._valid_blueprint_text(status="LOCKED"), encoding="utf-8")
            p_lint = run_script("plan_tool.py", ["--workspace", str(repo), "blueprint", "lint", str(bp_file), "--strict"], cwd=repo)
            self.assertEqual(p_lint.returncode, 0, p_lint.stdout + p_lint.stderr)
            p_st = run_script("plan_tool.py", ["--workspace", str(repo), "blueprint", "status"], cwd=repo)
            self.assertEqual(p_st.returncode, 0)
            self.assertIn("PASS", p_st.stdout)
            p_ho = run_script("plan_tool.py", ["--workspace", str(repo), "blueprint", "handoff", str(bp_file), "--json"], cwd=repo)
            self.assertEqual(p_ho.returncode, 0)
            self.assertIn("plan_tool.py init", json.loads(p_ho.stdout)["plan_init_cmd"])

            # PreInvocation hook injects [BLUEPRINT_MODE|SOTA] within 1500c cap, silent on normal prompts
            with tempfile.TemporaryDirectory() as art1:
                _, _, pre_bp = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art1,
                        "lastUserInput": "Crie um blueprint SOTA completo para audio espacial, neural e interface 3D",
                        "invocationNum": 1,
                    },
                )
                msg_bp = pre_bp["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[BLUEPRINT_MODE|SOTA]", msg_bp)
                self.assertLessEqual(len(msg_bp), 1500)

            with tempfile.TemporaryDirectory() as art2:
                _, _, pre_norm = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art2,
                        "lastUserInput": "Refactor audio decoder buffer, cache, and unit tests across 3 files",
                        "invocationNum": 1,
                    },
                )
                msg_norm = pre_norm["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertNotIn("[BLUEPRINT_MODE|SOTA]", msg_norm)

            # verify_universal check_blueprint_quality warn vs strict fail & pass
            fails: list[str] = []
            warns: list[str] = []
            verify_universal.check_blueprint_quality(repo, [".agents/docs/blueprints/BP_DEMO_BP.md"], {}, fails, warns)
            self.assertEqual(fails, [])
            self.assertEqual(warns, [])

            bad_rel = ".agents/docs/blueprints/BP_BAD.md"
            (repo / bad_rel).write_text("# Bad (`BP_BAD`)\nBP_META|id=BP_BAD|status=SEED-v1\n<FILL:x>\n", encoding="utf-8")
            warns.clear()
            verify_universal.check_blueprint_quality(repo, [bad_rel], {}, fails, warns)
            self.assertEqual(fails, [])
            self.assertEqual(len(warns), 1)
            verify_universal.check_blueprint_quality(repo, [bad_rel], {"blueprint": {"strict_verify": True}}, fails, warns)
            self.assertEqual(len(fails), 1)


class TestFleetSyncAndFastPath(unittest.TestCase):
    def test_equal_semver_content_drift_mtime_and_in_sync(self) -> None:
        import self_evolve

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            emb = repo / ".agents" / "plugins" / "dynamic-fractal-planner"
            glob = root / "global_plugin"
            emb.mkdir(parents=True)
            glob.mkdir(parents=True)

            manifest = json.dumps({"name": "dynamic-fractal-planner", "version": "2.14.0"})
            (emb / "plugin.json").write_text(manifest, encoding="utf-8")
            (glob / "plugin.json").write_text(manifest, encoding="utf-8")
            (emb / "marker.txt").write_text("same", encoding="utf-8")
            (glob / "marker.txt").write_text("same", encoding="utf-8")

            eq = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=True)
            self.assertEqual(eq["direction"], "in-sync")
            self.assertFalse(eq["applied"])

            t_old = 1_700_000_000.0
            t_new = 1_700_000_100.0
            (emb / "marker.txt").write_text("emb-newer", encoding="utf-8")
            (glob / "marker.txt").write_text("glob-older", encoding="utf-8")
            for p in (emb / "plugin.json", emb / "marker.txt"):
                os.utime(p, (t_new, t_new))
            for p in (glob / "plugin.json", glob / "marker.txt"):
                os.utime(p, (t_old, t_old))

            fwd = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=True)
            self.assertEqual(fwd["direction"], "embedded->global")
            self.assertTrue(fwd["applied"])
            self.assertEqual((glob / "marker.txt").read_text(encoding="utf-8"), "emb-newer")

            (glob / "marker.txt").write_text("glob-newer", encoding="utf-8")
            (emb / "marker.txt").write_text("emb-older", encoding="utf-8")
            for p in (glob / "plugin.json", glob / "marker.txt"):
                os.utime(p, (t_new + 50, t_new + 50))
            for p in (emb / "plugin.json", emb / "marker.txt"):
                os.utime(p, (t_old, t_old))

            rev = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=True)
            self.assertEqual(rev["direction"], "global->embedded")
            self.assertTrue(rev["applied"])
            self.assertEqual((emb / "marker.txt").read_text(encoding="utf-8"), "glob-newer")

    def test_standalone_host_excludes_and_preservation(self) -> None:
        import self_evolve

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_file = root / ".workspaces.json"
            glob = root / "global_plugin"
            standalone = root / "standalone_plugin"
            host = root / "host_repo"
            emb = host / ".agents" / "plugins" / "dynamic-fractal-planner"
            glob.mkdir(parents=True)
            standalone.mkdir(parents=True)
            emb.mkdir(parents=True)

            host_sentinels = {
                "package.json": '{"name":"standalone-shim"}\n',
                "AGENTS.md": "# Standalone AGENTS\n",
                ".agents/preview/server.mjs": "// keep preview server\n",
                ".agents/federation.json": '{"standalone":true}\n',
                ".agents/bridge_profile.json": '{"bridge":"keep"}\n',
                ".agents/env_manifest.json": '{"env":"keep"}\n',
                ".agents/host_matrix.json": '{"host":"keep"}\n',
                ".agents/planner_profile.json": '{"planner_mode":"lean"}\n',
            }
            for rel, body in host_sentinels.items():
                p = standalone / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(body, encoding="utf-8")

            (standalone / "plugin.json").write_text(
                json.dumps({"name": "dynamic-fractal-planner", "version": "2.0.0"}),
                encoding="utf-8",
            )
            (standalone / "scripts").mkdir(parents=True)
            (standalone / "scripts" / "core.py").write_text("VER = '2.0.0'\n", encoding="utf-8")

            (emb / "plugin.json").write_text(
                json.dumps({"name": "dynamic-fractal-planner", "version": "2.1.0"}),
                encoding="utf-8",
            )
            (emb / "scripts").mkdir(parents=True)
            (emb / "scripts" / "core.py").write_text("VER = '2.1.0'\n", encoding="utf-8")

            with _patched_env({"PLANNER_WORKSPACES_FILE": str(ws_file)}):
                res1 = self_evolve.sync_plugin_fleet(
                    host,
                    apply=True,
                    push=False,
                    run_tests=False,
                    global_dir=glob,
                    extra_repos=[str(standalone)],
                )
            self.assertTrue(res1["ok"])
            self.assertEqual(res1["authoritative"]["kind"], "embedded")
            self.assertEqual(json.loads((standalone / "plugin.json").read_text(encoding="utf-8"))["version"], "2.1.0")
            self.assertEqual((standalone / "scripts" / "core.py").read_text(encoding="utf-8"), "VER = '2.1.0'\n")
            for rel, body in host_sentinels.items():
                self.assertEqual((standalone / rel).read_text(encoding="utf-8"), body, rel)

            (standalone / "plugin.json").write_text(
                json.dumps({"name": "dynamic-fractal-planner", "version": "2.2.0"}),
                encoding="utf-8",
            )
            (standalone / "scripts" / "core.py").write_text("VER = '2.2.0'\n", encoding="utf-8")
            with _patched_env({"PLANNER_WORKSPACES_FILE": str(ws_file)}):
                res2 = self_evolve.sync_plugin_fleet(
                    standalone,
                    apply=True,
                    push=False,
                    run_tests=False,
                    global_dir=glob,
                    extra_repos=[str(host)],
                )
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["authoritative"]["kind"], "standalone")
            self.assertEqual(json.loads((emb / "plugin.json").read_text(encoding="utf-8"))["version"], "2.2.0")
            self.assertEqual((emb / "scripts" / "core.py").read_text(encoding="utf-8"), "VER = '2.2.0'\n")
            for excl in self_evolve.STANDALONE_HOST_EXCLUDES:
                self.assertFalse((emb / excl).exists(), f"excluded path leaked into embedded: {excl}")

    def test_fleet_multi_repo_sync_and_metadata_bump(self) -> None:
        import self_evolve

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws_file = root / ".workspaces.json"
            glob = root / "global_plugin"
            standalone = root / "standalone_plugin"
            host1 = root / "host_one"
            host2 = root / "host_two"
            for d in (glob, standalone, host1, host2):
                d.mkdir(parents=True)

            (standalone / "package.json").write_text('{"name":"dfp"}\n', encoding="utf-8")
            (standalone / "plugin.json").write_text(
                json.dumps({"name": "dynamic-fractal-planner", "version": "2.14.0"}),
                encoding="utf-8",
            )
            (standalone / ".agents" / "docs").mkdir(parents=True)
            (standalone / ".agents" / "docs" / "HANDOFF.md").write_text(
                "# Handoff\n- `Release`: `v2.12.0`\n",
                encoding="utf-8",
            )

            (glob / "plugin.json").write_text(
                json.dumps({"name": "dynamic-fractal-planner", "version": "2.10.0"}),
                encoding="utf-8",
            )

            for hdir, ver in ((host1, "2.10.0"), (host2, "2.11.0")):
                emb = hdir / ".agents" / "plugins" / "dynamic-fractal-planner"
                (emb / ".agents" / "docs").mkdir(parents=True)
                (emb / "plugin.json").write_text(
                    json.dumps({"name": "dynamic-fractal-planner", "version": ver}),
                    encoding="utf-8",
                )
                (emb / ".agents" / "docs" / "HANDOFF.md").write_text(
                    f"# Handoff\n- `Release`: `v{ver}`\n",
                    encoding="utf-8",
                )
                (hdir / ".agents" / "planner_profile.json").write_text(
                    json.dumps({"schema_version": 5, "plugin_version": ver}),
                    encoding="utf-8",
                )
                (hdir / "AGENTS.md").write_text(
                    f"# Repo\nPlanner (`dynamic-fractal-planner v{ver}`)\n",
                    encoding="utf-8",
                )

            with _patched_env({"PLANNER_WORKSPACES_FILE": str(ws_file)}):
                self.assertTrue(self_evolve.register_workspace(standalone, global_dir=glob))
                self.assertTrue(self_evolve.register_workspace(host1, global_dir=glob))
                res = self_evolve.sync_plugin_fleet(
                    host1,
                    apply=True,
                    push=False,
                    run_tests=False,
                    global_dir=glob,
                    extra_repos=[str(host2)],
                )

            self.assertTrue(res["ok"])
            self.assertEqual(res["authoritative"]["kind"], "standalone")
            self.assertEqual(res["authoritative"]["version"], "2.14.0")
            kinds = {t["kind"] for t in res["targets"]}
            self.assertEqual(kinds, {"standalone", "global", "embedded"})
            self.assertEqual(len(res["targets"]), 4)
            for t in res["targets"]:
                self.assertEqual(t["version_after"], "2.14.0")

            self.assertIn("`v2.14.0`", (standalone / ".agents" / "docs" / "HANDOFF.md").read_text(encoding="utf-8"))
            self.assertIn("`v2.14.0`", (glob / ".agents" / "docs" / "HANDOFF.md").read_text(encoding="utf-8"))
            for hdir in (host1, host2):
                prof = json.loads((hdir / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
                self.assertEqual(prof["plugin_version"], "2.14.0")
                self.assertIn("dynamic-fractal-planner v2.14.0", (hdir / "AGENTS.md").read_text(encoding="utf-8"))
                emb_handoff = (hdir / ".agents" / "plugins" / "dynamic-fractal-planner" / ".agents" / "docs" / "HANDOFF.md").read_text(encoding="utf-8")
                self.assertIn("`v2.14.0`", emb_handoff)

            # Monotonic: lower target_ver never downgrades metadata or Release
            self.assertEqual(self_evolve._update_host_metadata(host1, "2.10.0", apply=True), [])
            self.assertFalse(self_evolve._refresh_plugin_handoff_release(standalone / ".agents" / "docs" / "HANDOFF.md", "2.10.0"))
            self.assertEqual(json.loads((host1 / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))["plugin_version"], "2.14.0")
            self.assertIn("`v2.14.0`", (standalone / ".agents" / "docs" / "HANDOFF.md").read_text(encoding="utf-8"))

    def test_detect_plugin_sync_intent_positive_and_negative(self) -> None:
        positives = (
            "Atualiza o plugin no cavern. Vai rápido",
            "sincroniza o plugin em todos os repos",
            "sync plugin",
            "update plugin to github",
        )
        for p in positives:
            self.assertTrue(complexity_triage.detect_plugin_sync_intent(p), f"expected True for: {p!r}")

        negatives = (
            "Implementa nova feature no plugin",
            "Corrige bug no complexity_triage.py",
            "Crie um blueprint do plugin",
            "Como funciona o plugin?",
            "sync plugin " + ("x" * 215),
        )
        for n in negatives:
            self.assertFalse(complexity_triage.detect_plugin_sync_intent(n), f"expected False for: {n!r}")

    def test_analyze_prompt_plugin_sync_fastpath(self) -> None:
        res = complexity_triage.analyze_prompt("Atualiza o plugin no cavern. Vai rápido")
        self.assertEqual(res["tier"], 0)
        self.assertEqual(res["intent"], "plugin_sync_fastpath")
        self.assertTrue(res["plugin_sync_intent"])

    def test_pre_invocation_plugin_sync_fastpath_normal_and_eco(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )

            with tempfile.TemporaryDirectory() as art1:
                _, _, pre_norm = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art1,
                        "lastUserInput": "Atualiza o plugin no cavern. Vai rápido",
                        "invocationNum": 1,
                    },
                )
                msg_norm = pre_norm["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[PLUGIN_SYNC_FASTPATH]", msg_norm)
                for forbidden in ("Triage|", "DELEGATE|", "SOTA_PREFLIGHT|"):
                    self.assertNotIn(forbidden, msg_norm)

            with tempfile.TemporaryDirectory() as art2:
                _, _, pre_eco = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art2,
                        "lastUserInput": "low quota: sync plugin",
                        "invocationNum": 1,
                    },
                )
                msg_eco = pre_eco["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[ECO_MODE|ON]", msg_eco)
                self.assertIn("[PLUGIN_SYNC_FASTPATH]", msg_eco)
                for forbidden in ("Triage|", "DELEGATE|", "SOTA_PREFLIGHT|"):
                    self.assertNotIn(forbidden, msg_eco)

    def test_bootstrap_workspace_embed_plugin_and_registry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "new_project"
            repo.mkdir()
            ws_file = root / ".workspaces.json"
            gemini_home = root / ".gemini"

            with _patched_env({"PLANNER_WORKSPACES_FILE": str(ws_file), "GEMINI_HOME": str(gemini_home)}):
                created, _ = planner_state.bootstrap_workspace(repo, embed_plugin=True)

            self.assertIn(".agents/planner_profile.json", created)
            self.assertIn(".agents/plugins/dynamic-fractal-planner", created)
            self.assertIn(".agents/host_matrix.json", created)

            prof = json.loads((repo / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            self.assertEqual(prof["planner_mode"], "auto")
            self.assertIn("file_budget_limits", prof)
            self.assertIn("plugin_evolution", prof)
            self.assertTrue(prof["plugin_evolution"]["auto_sync_higher_version"])
            self.assertTrue((repo / ".agents" / "plugins" / "dynamic-fractal-planner" / "plugin.json").is_file())
            self.assertTrue((repo / ".agents" / "host_matrix.json").is_file())

            reg = json.loads(ws_file.read_text(encoding="utf-8"))
            self.assertIn(str(repo.resolve()), reg["workspaces"])


class TestV215PaceAndZeroQuotaSync(unittest.TestCase):
    """Tests for v2.15.0 turbo/eco/normal parallel cubicle pace, zero-quota global->embedded SessionStart sync & PROJECT_HISTORY parity."""

    def test_v215_pace_modes_zero_quota_global_to_embedded_and_history_sync(self) -> None:
        import self_evolve  # noqa: E402

        # 1) Pace detection: turbo default, eco on quota-low cues, normal on explicit normal/step-by-step
        self.assertEqual(planner_state.detect_pace_mode("Implement feature across 4 modules"), "turbo")
        self.assertEqual(planner_state.detect_pace_mode("vai rápido e implementa isso"), "turbo")
        self.assertEqual(planner_state.detect_pace_mode("cota tá acabando, economiza cota"), "eco")
        self.assertEqual(planner_state.detect_pace_mode("low quota: fix auth"), "eco")
        self.assertEqual(planner_state.detect_pace_mode("modo normal, passo a passo sem pressa"), "normal")
        self.assertEqual(
            planner_state.detect_pace_mode("do this task", {"delegation": {"default_pace_mode": "normal"}}),
            "normal",
        )

        # 2) PreInvocation: DELEGATE|pace=... & [ECO_MODE|ON] parallel cubicle permission
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            t2_prompt = "Implement audio spatial filter, API contract, auth pipeline, and tests across 4 files"
            with tempfile.TemporaryDirectory() as art1:
                _, _, pre_t = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art1, "lastUserInput": t2_prompt, "invocationNum": 1},
                )
                msg_t = pre_t["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("DELEGATE|pace=turbo|", msg_t)
                self.assertIn("parallel 1-shot cubicles", msg_t)
                self.assertLessEqual(len(msg_t), 1500)

            with tempfile.TemporaryDirectory() as art2:
                _, _, pre_e = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art2, "lastUserInput": "cota tá acabando: " + t2_prompt, "invocationNum": 1},
                )
                msg_e = pre_e["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[ECO_MODE|ON]", msg_e)
                self.assertIn("parallel flash_lite/flash subagent cubicles", msg_e)
                self.assertIn("DELEGATE|pace=eco|", msg_e)

            with tempfile.TemporaryDirectory() as art3:
                _, _, pre_n = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art3, "lastUserInput": "modo normal, passo a passo: " + t2_prompt, "invocationNum": 1},
                )
                msg_n = pre_n["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("DELEGATE|pace=normal|", msg_n)

        # 3) SessionStart zero-quota global->embedded auto-sync + automatic host PROJECT_HISTORY.md entry
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "host_app"
            emb = repo / ".agents" / "plugins" / "dynamic-fractal-planner"
            glob = root / ".gemini" / "config" / "plugins" / "dynamic-fractal-planner"
            (repo / ".agents" / "docs").mkdir(parents=True)
            (emb / ".agents" / "docs").mkdir(parents=True)
            glob.mkdir(parents=True)

            (repo / "package.json").write_text('{"name":"host-app"}\n', encoding="utf-8")
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "auto", "plugin_version": "2.12.0", "plugin_evolution": {"enabled": True, "auto_sync_higher_version": True}}),
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text(
                "# Project History (`PROJECT_HISTORY.md`)\n\n## 3. Version History (Newest First)\n- `v1.0` initial\n",
                encoding="utf-8",
            )
            (emb / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "2.12.0"}), encoding="utf-8")
            (glob / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "2.15.0"}), encoding="utf-8")
            (glob / "CHANGELOG.md").write_text(
                "# Plugin History\n\n- 2026-11-24|v2.15.0|turbo/eco/normal parallel cubicles & zero-quota sync\n",
                encoding="utf-8",
            )
            (glob / "marker.txt").write_text("from-2.15.0\n", encoding="utf-8")

            with tempfile.TemporaryDirectory() as art:
                # Test direct sync_plugin_versions global->embedded + host PROJECT_HISTORY auto-entry
                res = self_evolve.sync_plugin_versions(repo, global_dir=glob, apply=True)
                self.assertEqual(res["direction"], "global->embedded")
                self.assertTrue(res["applied"])
                self.assertEqual(json.loads((emb / "plugin.json").read_text(encoding="utf-8"))["version"], "2.15.0")
                self.assertEqual((emb / "marker.txt").read_text(encoding="utf-8"), "from-2.15.0\n")
                hist_txt = (repo / ".agents" / "docs" / "PROJECT_HISTORY.md").read_text(encoding="utf-8")
                self.assertIn("Plugin v2.15.0 [x]", hist_txt)
                self.assertIn("turbo/eco/normal", hist_txt)

                # Reset embedded to 2.12.0 and test SessionStart zero-quota auto-sync via GEMINI_HOME
                (emb / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "2.12.0"}), encoding="utf-8")
                (emb / "marker.txt").unlink()
                _, _, ss = run_hook(
                    "planner_session_start.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art},
                    env_extra={"GEMINI_HOME": str(root / ".gemini")},
                )
                ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("PLUGIN_SYNCED|global->embedded|v2.12.0->v2.15.0", ss_msg)
                self.assertEqual(json.loads((emb / "plugin.json").read_text(encoding="utf-8"))["version"], "2.15.0")

        # 4) check_plugin_sync_parity flags missing plugin PROJECT_HISTORY.md entry independently of EXTERNAL_AI_SYNC.md
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            plug = repo / ".agents" / "plugins" / "dynamic-fractal-planner"
            (plug / ".agents" / "docs").mkdir(parents=True)
            (plug / "plugin.json").write_text(json.dumps({"version": "2.15.0"}), encoding="utf-8")
            (plug / ".agents" / "docs" / "EXTERNAL_AI_SYNC.md").write_text("### 2026-11-24 | Plugin v2.15.0\n", encoding="utf-8")
            (plug / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text("## 3. Version History\n- 2026-11-23|v2.11.0|old\n", encoding="utf-8")
            w_miss: list[str] = []
            verify_universal.check_plugin_sync_parity(
                repo,
                [".agents/plugins/dynamic-fractal-planner/plugin.json", ".agents/plugins/dynamic-fractal-planner/.agents/docs/EXTERNAL_AI_SYNC.md"],
                w_miss,
                scan_all=False,
            )
            self.assertTrue(any("PROJECT_HISTORY.md" in w for w in w_miss), w_miss)
            (plug / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text("## 3. Version History\n- 2026-11-24|v2.15.0|new\n", encoding="utf-8")
            w_ok: list[str] = []
            verify_universal.check_plugin_sync_parity(
                repo,
                [".agents/plugins/dynamic-fractal-planner/plugin.json", ".agents/plugins/dynamic-fractal-planner/.agents/docs/EXTERNAL_AI_SYNC.md", ".agents/plugins/dynamic-fractal-planner/.agents/docs/PROJECT_HISTORY.md"],
                w_ok,
                scan_all=False,
            )
            self.assertEqual(w_ok, [])


class TestV216SubSubagentTiering(unittest.TestCase):
    """Tests for v2.16.0 configurable delegation.sub_subagent & Google medium/low tiering."""

    def test_v216_schema_sub_subagent_compat_and_normalization(self) -> None:
        v4 = json.loads((FIXTURES_DIR / "profile_v4_cavern.json").read_text(encoding="utf-8"))
        m4, ver4, w4 = schema_migrations.migrate_profile(v4)
        self.assertEqual(ver4, 5)
        self.assertEqual(w4, [])
        expected_sub = {
            "allow_nesting": True,
            "default_model": "flash_lite",
            "swarm_medium_model": "gemini-helium-medium",
            "allow_medium_tier": True,
        }
        self.assertEqual(m4["delegation"]["sub_subagent"], expected_sub)

        v5_partial = {
            "schema_version": 5,
            "planner_mode": "lean",
            "delegation": {"sub_subagent": {"allow_medium_tier": False}},
        }
        resolved = schema_migrations.resolve_delegation_config(v5_partial)
        self.assertTrue(resolved["sub_subagent"]["allow_nesting"])
        self.assertEqual(resolved["sub_subagent"]["default_model"], "flash_lite")
        self.assertEqual(resolved["sub_subagent"]["swarm_medium_model"], "gemini-helium-medium")
        self.assertFalse(resolved["sub_subagent"]["allow_medium_tier"])

    def test_v216_guard_nested_sub_subagent_and_swarm_medium_low(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )

            def guard(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
                rc, err, parsed = run_hook(
                    "planner_guard_delegation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "toolCall": {"name": tool_name, "args": args},
                    },
                )
                self.assertEqual(rc, 0, err)
                return parsed

            # Nested sub-subagent flash_lite & flash allowed
            for model in ("flash_lite", "flash"):
                res = guard(
                    "invoke_subagent",
                    {"TypeName": "self", "Role": "Nested Sub-Subagent Worker", "Prompt": "spawn nested sub-subagent slice", "Model": model},
                )
                self.assertEqual(res["decision"], "allow", f"{model}: {res}")

            # Swarm Google-only medium/low tier allowed for non-complex slices when allow_medium_tier=true
            for sw_m in ("gemini-4-hydrogen-medium", "gemini-2.5-flash-medium", "gemini-4-hydrogen-low"):
                res_add = guard("swarm", {"action": "add", "name": "leaf1", "model": sw_m, "brief": "non-complex bulk grep slice"})
                self.assertEqual(res_add["decision"], "allow", f"{sw_m}: {res_add}")
                res_mod = guard("swarm", {"action": "model", "name": "leaf1", "model": sw_m})
                self.assertEqual(res_mod["decision"], "allow", f"{sw_m}: {res_mod}")

            # Strict block on non-Google models remains enforced
            for bad in ("claude-3-7-sonnet", "anthropic/haiku", "gpt-4o", "openai/o3-mini", "chatgpt-4o-latest", "o4"):
                self.assertEqual(
                    guard("invoke_subagent", {"TypeName": "self", "Role": "Sub-Subagent", "Prompt": "check", "Model": bad})["decision"],
                    "deny",
                    bad,
                )
                self.assertEqual(
                    guard("swarm", {"action": "add", "name": "w1", "model": bad, "brief": "slice"})["decision"],
                    "deny",
                    bad,
                )

            # allow_medium_tier=false blocks medium on non-complex swarm slices while allowing low/flash_lite
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean", "delegation": {"sub_subagent": {"allow_medium_tier": False}}}),
                encoding="utf-8",
            )
            deny_med = guard("swarm", {"action": "add", "name": "w1", "model": "gemini-4-hydrogen-medium", "brief": "simple file scan"})
            self.assertEqual(deny_med["decision"], "deny")
            self.assertIn("allow_medium_tier=false", deny_med["reason"])
            self.assertEqual(
                guard("swarm", {"action": "add", "name": "w1", "model": "gemini-4-hydrogen-low", "brief": "simple file scan"})["decision"],
                "allow",
            )

            # allow_nesting=false blocks nested sub-subagent marker
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean", "delegation": {"sub_subagent": {"allow_nesting": False}}}),
                encoding="utf-8",
            )
            deny_nest = guard(
                "invoke_subagent",
                {"TypeName": "self", "Role": "Nested Sub-Subagent", "Prompt": "run nested subagent", "Model": "flash_lite"},
            )
            self.assertEqual(deny_nest["decision"], "deny")
            self.assertIn("allow_nesting=false", deny_nest["reason"])

    def test_v216_pre_invocation_delegate_nesting_cue_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            prompt = "modo normal: 1. Refactor state machine\n2. Add unit tests\n3. Update docs"
            with tempfile.TemporaryDirectory() as art1:
                _, _, pre1 = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art1, "lastUserInput": prompt, "invocationNum": 1},
                )
                msg1 = pre1["injectSteps"][0]["systemMessage"]["systemMessage"]
                del_lines = [ln for ln in msg1.splitlines() if ln.startswith("DELEGATE|")]
                self.assertEqual(len(del_lines), 1, msg1)
                self.assertIn("sub-sub:flash_lite+swarm-med/low", del_lines[0])
                self.assertLessEqual(len(del_lines[0]), 200, del_lines[0])

            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean", "delegation": {"sub_subagent": {"allow_nesting": False}}}),
                encoding="utf-8",
            )
            with tempfile.TemporaryDirectory() as art2:
                _, _, pre2 = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art2, "lastUserInput": prompt, "invocationNum": 1},
                )
                msg2 = pre2["injectSteps"][0]["systemMessage"]["systemMessage"]
                del_lines2 = [ln for ln in msg2.splitlines() if ln.startswith("DELEGATE|")]
                self.assertEqual(len(del_lines2), 1, msg2)
                self.assertNotIn("sub-sub:", del_lines2[0])
                self.assertLessEqual(len(del_lines2[0]), 200, del_lines2[0])


class TestAntiPollingGuard(unittest.TestCase):
    """Tests for v2.17.0 anti-polling PreToolUse guards, --fast auto-rewrite, and DELEGATE| cues."""

    def test_v217_schedule_and_manage_task_polling_guard(self) -> None:
        hooks_cfg = json.loads((PLUGIN_ROOT / "hooks.json").read_text(encoding="utf-8"))
        pre_hooks = hooks_cfg["dynamic-fractal-planner"]["PreToolUse"]
        self.assertTrue(
            any(
                h.get("matcher") == "schedule|manage_task"
                and any("planner_guard_polling.py" in sub.get("command", "") for sub in h.get("hooks", []))
                for h in pre_hooks
            )
        )

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)

            def poll_guard(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
                rc, err, parsed = run_hook(
                    "planner_guard_polling.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "toolCall": {"name": tool_name, "args": args},
                    },
                )
                self.assertEqual(rc, 0, err)
                return parsed

            # schedule: polling prompts or short unconditional timers denied w/ reactive/watch guidance
            deny_prompt = poll_guard("schedule", {"DurationSeconds": 120, "Prompt": "check build status"})
            self.assertEqual(deny_prompt["decision"], "deny")
            self.assertIn("DENY|anti_poll", deny_prompt["reason"])
            self.assertIn("NotificationTimeoutSeconds", deny_prompt["reason"])
            self.assertIn("gh run watch --exit-status", deny_prompt["reason"])

            deny_short = poll_guard("schedule", {"DurationSeconds": 15, "Prompt": "ping me", "TimerCondition": "never"})
            self.assertEqual(deny_short["decision"], "deny")
            self.assertIn("DENY|anti_poll", deny_short["reason"])

            deny_short_none = poll_guard("schedule", {"DurationSeconds": 30, "Prompt": "resume"})
            self.assertEqual(deny_short_none["decision"], "deny")

            # schedule: daemon, cron, and genuine >30s non-polling reminders allowed
            self.assertEqual(
                poll_guard("schedule", {"CronExpression": "*/15 * * * *", "Prompt": "check inbox", "IsDaemon": True})["decision"],
                "allow",
            )
            self.assertEqual(
                poll_guard("schedule", {"CronExpression": "0 9 * * 1", "Prompt": "weekly summary"})["decision"],
                "allow",
            )
            self.assertEqual(
                poll_guard("schedule", {"DurationSeconds": 120, "Prompt": "Remind user about lunch break"})["decision"],
                "allow",
            )

            # manage_task: 1st status/list allowed, 2nd within 90s denied; kill & send_input allowed
            self.assertEqual(poll_guard("manage_task", {"Action": "status", "TaskId": "t-1"})["decision"], "allow")
            deny_status = poll_guard("manage_task", {"Action": "status", "TaskId": "t-1"})
            self.assertEqual(deny_status["decision"], "deny")
            self.assertIn("DENY|anti_poll", deny_status["reason"])

            self.assertEqual(poll_guard("manage_task", {"Action": "list"})["decision"], "allow")
            deny_list = poll_guard("manage_task", {"Action": "list"})
            self.assertEqual(deny_list["decision"], "deny")
            self.assertIn("DENY|anti_poll", deny_list["reason"])

            self.assertEqual(poll_guard("manage_task", {"Action": "kill", "TaskId": "t-1"})["decision"], "allow")
            self.assertEqual(poll_guard("manage_task", {"Action": "send_input", "TaskId": "t-1", "Input": "y\n"})["decision"], "allow")

    def test_v217_command_polling_guards_and_fast_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)

            def cmd_guard(cmd: str) -> dict[str, Any]:
                rc, err, parsed = run_hook(
                    "planner_guard_command.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                    },
                )
                self.assertEqual(rc, 0, err)
                return parsed

            # ps aux | grep repeat poll within 120s denied
            self.assertEqual(cmd_guard("ps aux | grep dotnet")["decision"], "allow")
            deny_ps = cmd_guard("ps aux | grep dotnet")
            self.assertEqual(deny_ps["decision"], "deny")
            self.assertIn("DENY|anti_poll", deny_ps["reason"])

            # shell while/for + sleep polling gh run list/view denied
            for loop_cmd in (
                "while true; do gh run list --limit 1; sleep 10; done",
                "for i in 1 2 3; do gh run view 12345; sleep 5; done",
            ):
                deny_gh = cmd_guard(loop_cmd)
                self.assertEqual(deny_gh["decision"], "deny", loop_cmd)
                self.assertIn("DENY|anti_poll", deny_gh["reason"])
                self.assertIn("gh run watch --exit-status --compact", deny_gh["reason"])

            # run_plugin_tests.py auto-rewrites to --fast when bare
            rw_bare = cmd_guard("python3 -B tests/run_plugin_tests.py")
            self.assertEqual(rw_bare["decision"], "allow")
            self.assertIn("run_plugin_tests.py --fast", rw_bare.get("overwrite", {}).get("CommandLine", ""))

            for keep_cmd in (
                "python3 -B tests/run_plugin_tests.py --fast",
                "python3 -B tests/run_plugin_tests.py --full",
                "python3 -B tests/run_plugin_tests.py -h",
                "python3 -B tests/run_plugin_tests.py TestAntiPollingGuard",
            ):
                rw_keep = cmd_guard(keep_cmd)
                self.assertEqual(rw_keep["decision"], "allow")
                self.assertNotIn("--fast --fast", rw_keep.get("overwrite", {}).get("CommandLine", ""))
                self.assertNotIn(" --fast", rw_keep.get("overwrite", {}).get("CommandLine", "").replace(keep_cmd, ""))

    def test_v217_delegate_cue_contains_anti_poll_and_single_verify_owner(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            prompt = "1. Refactor state machine\n2. Add unit tests\n3. Update docs"
            _, _, pre = run_hook(
                "planner_pre_invocation.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": prompt, "invocationNum": 1},
            )
            msg = pre["injectSteps"][0]["systemMessage"]["systemMessage"]
            del_lines = [ln for ln in msg.splitlines() if ln.startswith("DELEGATE|")]
            self.assertEqual(len(del_lines), 1, msg)
            self.assertIn("!poll(!schedule/!manage_task-loop)", del_lines[0])
            self.assertIn("1-verify-owner", del_lines[0])
            self.assertLessEqual(len(del_lines[0]), 200, del_lines[0])


class TestPlanGovernanceAndHub(unittest.TestCase):
    """Tests for v2.18.0 Plan Governance, Central Plans Hub auto-sync, hygiene audit, and Blueprint-First default."""

    def _valid_bp_text(self, bp_id: str, status: str = "ACTIVE-v1", extra_meta: str = "") -> str:
        extra = f"{extra_meta}\n" if extra_meta else ""
        return (
            f"# SOTA Blueprint — {bp_id}\n\n"
            f"> STYLE|lossless symbolic telegraphic EN ONLY.\n"
            f"BP_META|id={bp_id}|domain_vec=software:0.90|door=2-way|tier=T2|status={status}|updated=2026-11-25\n"
            f"{extra}\n"
            "## 1. Strategic Frame\n"
            "VALUE|Measurable governance improvement >=95% compliance.\n"
            "WARDLEY|Build custom lint engine | reuse stdlib python3.\n"
            "NON_GOAL|No C# DSP rewrites.\n"
            "NON_GOAL|No third-party pip deps.\n\n"
            "## 2. Blind Morphogenesis & TRIZ\n"
            "TRIZ_CONTRADICTION|Freshness vs manual doc maintenance.\n"
            "CANDIDATE|PureManual|Hand-edited markdown hub only.\n"
            "CANDIDATE|HybridMarker|Curated prose + machine-synced marker inventory.\n"
            "WINNER|Hybrid curated + auto-synced marker hub.\n"
            "REJECTED_BECAUSE|PureManual|Drifts within 2 commits (>15% stale).\n"
            "REJECTED_BECAUSE|FullAutoGen|Destroys curated priority ordering (0% human narrative).\n\n"
            "## 3. Cold-Context Red-Team & Kill Criteria\n"
            "PREMORTEM|T+6mo|Hub drifts silently causing stale plan execution.\n"
            "THREAT|Stale superseded directive re-enabled -> mitigated by hygiene gate.\n"
            "KILL|K1|Hub drift|hub_check_exit!=0|every PR|Run blueprint hub --sync.\n"
            "KILL|K2|Runtime slow|hygiene_ms>250ms|every run|Skip heavy scans.\n\n"
            "## 4. Wave-0 Spikes\n"
            "SPIKE|S1|1-way|Verify marker preservation|0 B outside diff|python3 -c 'print(0)'|0 B diff\n\n"
            "## 5. Budgets & QAS\n"
            "BUDGET|latency<=150ms|mem<=32MB|cost=$0\n"
            "PLANES|offline=CLI | rt=hook <=10ms | async=CI\n"
            "QAS|Q1|Sync hub|Repo w/ blueprints|Updates marker block|0 B diff outside markers|python3 -B scripts/plan_tool.py blueprint hub --check\n\n"
            "## 6. Rolling-Wave DSM\n"
            "### H1 Atomic Slices\n"
            "SLICE|W1|Sync hub engine|scripts/blueprint_engine.py|<=150ms|tests pass\n"
            "### H2+ Outcome Stubs\n"
            "STUB|W2|Optional future extension <=10ms\n\n"
            "## 7. Fitness\n"
            "FITNESS|F1|Hub check stays green|0 drift|plan_tool.py blueprint hub --check\n"
        )

    def test_v218_hygiene_audit_and_hub_sync_preserves_curated_prose(self) -> None:
        import blueprint_engine

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            bp_dir = repo / ".agents" / "docs" / "blueprints"
            bp_dir.mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean", "blueprint": {"hub_file": ".agents/docs/PLANS_HUB.md"}}),
                encoding="utf-8",
            )
            # 1. Conflict + stale SUPERSEDED_BY + missing hub -> hygiene fails
            (bp_dir / "BP_ALPHA.md").write_text(
                self._valid_bp_text("BP_ALPHA", status="ACTIVE-v1", extra_meta="CONFLICTS_WITH|BP_BETA|Blur conflict"),
                encoding="utf-8",
            )
            (bp_dir / "BP_BETA.md").write_text(
                self._valid_bp_text("BP_BETA", status="ACTIVE-v1", extra_meta="SUPERSEDED_BY|BP_GAMMA"),
                encoding="utf-8",
            )
            res_bad = blueprint_engine.hygiene_audit(repo)
            self.assertFalse(res_bad["ok"])
            joined_bad = "\n".join(res_bad["issues"])
            self.assertIn("Unresolved CONFLICTS_WITH|", joined_bad)
            self.assertIn("declares SUPERSEDED_BY|BP_GAMMA", joined_bad)
            self.assertIn("Central Plans Hub missing", joined_bad)

            # 2. Resolve conflicts + create curated hub w/ markers -> sync preserves curated text 100%
            (bp_dir / "BP_ALPHA.md").write_text(
                self._valid_bp_text("BP_ALPHA", status="DONE", extra_meta="CONFLICT_RESOLVED|Blur disabled by W51.4"),
                encoding="utf-8",
            )
            (bp_dir / "BP_BETA.md").write_text(
                self._valid_bp_text("BP_BETA", status="SUPERSEDED", extra_meta="SUPERSEDED_BY|BP_GAMMA"),
                encoding="utf-8",
            )
            curated_head = "# Central Plans Hub\n\nCURATED_TOP_KEEP_EXACT\n\n"
            curated_tail = "\n\nCURATED_BOTTOM_KEEP_EXACT\n"
            hub_path = repo / ".agents" / "docs" / "PLANS_HUB.md"
            hub_path.write_text(
                f"{curated_head}{blueprint_engine.HUB_AUTO_START}\nstale\n{blueprint_engine.HUB_AUTO_END}{curated_tail}",
                encoding="utf-8",
            )

            # Check detects drift before sync
            rc_drift = blueprint_engine.main(["--workspace", str(repo), "hub", "--check"])
            self.assertEqual(rc_drift, 1)

            # Sync updates only inside markers and preserves curated sections verbatim
            sync_info = blueprint_engine.sync_plans_hub(repo)
            self.assertTrue(sync_info["changed"])
            hub_txt = hub_path.read_text(encoding="utf-8")
            self.assertTrue(hub_txt.startswith(curated_head))
            self.assertTrue(hub_txt.endswith(curated_tail))
            self.assertIn("`BP_ALPHA`", hub_txt)
            self.assertIn("`BP_BETA`", hub_txt)

            # Idempotent re-sync & clean hub --check + hygiene --strict
            sync_again = blueprint_engine.sync_plans_hub(repo)
            self.assertFalse(sync_again["changed"])
            self.assertEqual(blueprint_engine.main(["--workspace", str(repo), "hub", "--check"]), 0)
            self.assertEqual(blueprint_engine.main(["--workspace", str(repo), "hygiene", "--strict"]), 0)

    def test_v218_blueprint_first_default_opt_out_and_resume_hygiene_gate(self) -> None:
        # Pure helper checks (PT-BR & EN)
        for p_opt in (
            "Implementa o filtro de audio sem blueprint para economizar token",
            "nao faz blueprint, corrige o bug direto",
            "pula o blueprint e faz logo",
            "Add logging helper, skip blueprint to save tokens",
            "no blueprint needed, just patch auth.py",
        ):
            self.assertTrue(complexity_triage.detect_blueprint_opt_out(p_opt), p_opt)
        self.assertFalse(complexity_triage.detect_blueprint_opt_out("Cria um novo filtro de audio espacial"))

        for p_res in (
            "Vamos retomar o plano da fase 3 W31",
            "continua o roadmap de modularizacao",
            "Resume the deferred Phase B blueprint now",
            "executa o plano W4 que deixamos pendente",
        ):
            self.assertTrue(complexity_triage.detect_plan_resume_intent(p_res), p_res)
        self.assertFalse(complexity_triage.detect_plan_resume_intent("Como funciona o filtro de audio?"))

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "planner_mode": "lean",
                        "blueprint": {
                            "hub_file": ".agents/docs/PLANS_HUB.md",
                            "require_by_default": True,
                            "default_min_tier": 1,
                            "require_pre_resume_hygiene": True,
                        },
                    }
                ),
                encoding="utf-8",
            )
            import blueprint_engine

            (repo / ".agents" / "docs" / "blueprints" / "BP_ONE.md").write_text(
                self._valid_bp_text("BP_ONE", status="PARTIAL"),
                encoding="utf-8",
            )
            blueprint_engine.sync_plans_hub(repo)

            # 1. Feature task w/ require_by_default=True injects [BLUEPRINT_FIRST|SOTA]
            with tempfile.TemporaryDirectory() as art1:
                _, _, pre1 = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art1,
                        "lastUserInput": "Adiciona um novo modulo de cache de sessao no backend e testes unitarios",
                        "invocationNum": 1,
                    },
                )
                msg1 = pre1["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[BLUEPRINT_FIRST|SOTA]", msg1)

            # 2. Explicit token-saving opt-out suppresses [BLUEPRINT_FIRST|SOTA]
            with tempfile.TemporaryDirectory() as art2:
                _, _, pre2 = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art2,
                        "lastUserInput": "Adiciona um novo modulo de cache no backend sem blueprint para economizar token",
                        "invocationNum": 1,
                    },
                )
                msg2 = pre2.get("injectSteps", [{}])[0].get("systemMessage", {}).get("systemMessage", "")
                self.assertNotIn("[BLUEPRINT_FIRST|SOTA]", msg2)
                self.assertNotIn("[BLUEPRINT_MODE|SOTA]", msg2)

            # 3. Resuming an older plan injects [PLAN_HYGIENE_GATE]
            with tempfile.TemporaryDirectory() as art3:
                _, _, pre3 = run_hook(
                    "planner_pre_invocation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art3,
                        "lastUserInput": "Vamos retomar o plano da fase 3 W31 agora",
                        "invocationNum": 1,
                    },
                )
                msg3 = pre3["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("[PLAN_HYGIENE_GATE]", msg3)
                self.assertIn(".agents/docs/PLANS_HUB.md", msg3)

            # 4. SessionStart surfaces PLANS_HUB.md & compact PLANS_HUB| line
            with tempfile.TemporaryDirectory() as art4:
                _, _, ss = run_hook(
                    "planner_session_start.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art4},
                )
                ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("PLANS_HUB.md", ss_msg)
                self.assertIn("PLANS_HUB|bp=1(done=0,partial=1,active=0,def=0)|sync=OK|bp_default=ON", ss_msg)


class TestBlueprintArchitectureV2(unittest.TestCase):
    """v2.19.0: Tiered mini|compact|full formats, Anti-Gaming Linter v2, lossless DONE compaction, match, transition & triage alignment."""

    def test_tiered_format_classify_scaffold_lint_and_topology(self) -> None:
        import blueprint_engine

        # T1/2-way -> mini format, 0 subagents, zero dead boilerplate
        c_mini = blueprint_engine.classify_blueprint_request("Add a small toggle switch to disable album art blur in Settings")
        self.assertEqual(c_mini["recommended_format"], "mini")
        self.assertIn("ux-product", c_mini["domain_vector"])
        self.assertEqual(c_mini["subagent_topology"]["stage_1_scouts"]["count"], 0)
        self.assertEqual(c_mini["subagent_topology"]["stage_2_blind_solvers"]["count"], 0)
        self.assertEqual(c_mini["subagent_topology"]["stage_3_cold_redteam"]["count"], 0)

        # T3/1-way -> full format, full pro [L3] topology
        c_full = blueprint_engine.classify_blueprint_request(
            "Architect a new zero-alloc real-time neural ONNX DSP pipeline with SELinux security migration"
        )
        self.assertEqual(c_full["recommended_format"], "full")
        self.assertEqual(c_full["subagent_topology"]["stage_2_blind_solvers"]["model"], "pro")

        # Scaffold mini -> no EVOLVE_RULE or PARENT_ADR|none boilerplate, <=35L
        with tempfile.TemporaryDirectory() as td_sc:
            sc_res = blueprint_engine.scaffold_blueprint(
                "Album Art Blur Toggle",
                "ALBUM_BLUR_TOGGLE",
                Path(td_sc),
                prompt="Add a toggle switch to disable album art blur in Settings",
                fmt="mini",
            )
            mini_scaffold = Path(sc_res["path"]).read_text(encoding="utf-8")
        self.assertIn("|format=mini|", mini_scaffold)
        self.assertNotIn("EVOLVE_RULE|", mini_scaffold)
        self.assertNotIn("PARENT_ADR|none", mini_scaffold)
        self.assertLessEqual(len(mini_scaffold.splitlines()), 35)

        # Complete mini blueprint passes --strict >=95 in <=30L & <=3KB
        valid_mini = "\n".join([
            "# Album Art Blur Toggle (`BP_ALBUM_BLUR_TOGGLE`)",
            "",
            "## 0. Meta & Lineage",
            "BP_META|id=BP_ALBUM_BLUR_TOGGLE|format=mini|domain_vec=ux-product:1.00|door=2-way|tier=T1|status=ACTIVE|h1_wave=W1",
            "",
            "## 1. Value & Non-Goals",
            "VALUE|Allow disabling album art blur in Settings in <=2 taps, cutting GPU overdraw >=20% on scrolling.",
            "NON_GOAL|Zero redesign of NowPlaying layout or custom shader rewrite.",
            "",
            "## 2. Decision, Trade-off & Kill Guard",
            "CANDIDATE|A|Runtime Toggle Flag|Single SharedPreferences boolean checked before blur pass.",
            "CANDIDATE|B|Compile-Time Build Flavor|Separate APK build variant without blur.",
            "REJECTED_BECAUSE|B|Doubles CI APK matrix (+100% build cost) and forces uninstall/reinstall to change preference.",
            "WINNER|Candidate A: single persisted boolean toggle in Settings w/ immediate invalidation.",
            "KILL|R1|Visual Glitch or Jank|frame_time_p99 > 16.6ms or l10n_missing > 0|Unit & UI toggle check|Default blur enabled and revert view branch.",
            "",
            "## 3. Invariants, QAS & H1 Slices",
            "BUDGET|latency=<=16.6ms/frame|mem=<=1MB|cost=<=100L diff|degraded_floor=Fallback to default blur=true if pref corrupt.",
            "QAS|Q1|Toggle blur switch OFF in Settings|Android Settings screen|Blur layer skipped immediately|<=16.6ms && 0 crashes|python3 -B .agents/scripts/check_android_cs.py --ci-parity",
            "SLICE|W1|Add pref key, Settings toggle, EN/PT-BR strings, & draw guard|Toggle persists across restart|python3 -B .agents/scripts/check_android_cs.py --ci-parity",
            "FITNESS|python3 -B .agents/scripts/check_android_cs.py --ci-parity",
            "",
        ])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "BP_ALBUM_BLUR_TOGGLE.md"
            p.write_text(valid_mini, encoding="utf-8")
            res = blueprint_engine.lint_blueprint(p, strict=True)
            self.assertEqual(res["format"], "mini")
            self.assertTrue(res["passed"], f"Expected mini BP to pass, got {res}")
            self.assertGreaterEqual(res["score"], 95)
            self.assertLessEqual(len(valid_mini.splitlines()), 30)
            self.assertLessEqual(len(valid_mini.encode("utf-8")), 3072)

    def test_anti_gaming_linter_v2(self) -> None:
        import blueprint_engine

        # 1. Adversarial 1-word tautology blueprint MUST FAIL (<50)
        garbage = "\n".join([
            "# BP_GARBAGE",
            "BP_META|id=BP_GARBAGE|format=full|domain_vec=software:1.00|door=1-way|tier=T3|status=ACTIVE|h1_wave=W1",
            "## 1. Value & Non-Goals",
            "VALUE|1ms startup " + ("x " * 70) + "makes the system super fast and scalable.",
            "WARDLEY|Commodity=a | Product=b | Custom=c",
            "NON_GOAL|none1",
            "NON_GOAL|none2",
            "## 2. Live SOTA & Blind Morphogenesis",
            "AUDIT_EXISTING|checked",
            "SOTA_SOURCES|web",
            "TRIZ_CONTRADICTION|a vs b",
            "CANDIDATE|A|optA|desc",
            "REJECTED_BECAUSE|A|bad",
            "CANDIDATE|B|optB|desc",
            "REJECTED_BECAUSE|B|slow",
            "WINNER|C",
            "## 3. Cold-Ctx Red-Team, Pre-Mortem & Kill Criteria",
            "PREMORTEM|T+6mo|fails",
            "THREAT|bad -> fix",
            "KILL|R1|fail|bad|1d|revert",
            "KILL|R2|fail|worse|1d|revert",
            "## 4. Invariants, Budgets & QAS",
            "BUDGET|latency=1ms|mem=1MB|cost=1$|degraded_floor=ok",
            "PLANES|offline=a|rt=b|async=c",
            "QAS|Q1|s|e|r|1ms|echo ok",
            "## 5. Epistemic Wave-0 Spikes",
            "SPIKE|S1|VoI=1|check|done",
            "## 6. Rolling-Wave DSM Graph",
            "### H1 Atomic Slices",
            "SLICE|W1|do|done|echo ok",
            "### H2+ Outcome Stubs",
            "STUB|W2|later",
            "## 7. Fitness Functions & Evolution",
            "FITNESS|echo ok",
        ])
        with tempfile.TemporaryDirectory() as td:
            gp = Path(td) / "BP_GARBAGE.md"
            gp.write_text(garbage, encoding="utf-8")
            gres = blueprint_engine.lint_blueprint(gp, strict=True)
            self.assertFalse(gres["passed"])
            self.assertLessEqual(gres["score"], 50, f"Garbage BP scored too high: {gres}")
            joined = " ".join(gres["issues"] + gres["blockers"])
            self.assertIn("ORI|", joined)
            self.assertIn("KCC|", joined)
            self.assertIn("IDS|", joined)
            self.assertIn("WBS|", joined)
            self.assertIn("CTB|", joined)

            # 2. `--fast` CLI flag and `||` / backticked pipes MUST NOT false-positive
            valid_pipes = "\n".join([
                "# Pipe Safe (`BP_PIPE_SAFE`)",
                "## 0. Meta & Lineage",
                "BP_META|id=BP_PIPE_SAFE|format=mini|domain_vec=software:1.00|door=2-way|tier=T1|status=ACTIVE|h1_wave=W1",
                "## 1. Value & Non-Goals",
                "VALUE|Ensure `a || b` and `--fast` tests pass in <=5s with 0 regressions.",
                "NON_GOAL|No shell rewrites outside test runner.",
                "## 2. Decision, Trade-off & Kill Guard",
                "CANDIDATE|A|Code-aware parser|Track backticks and double-pipe operators.",
                "CANDIDATE|B|Regex split|Naive split on single pipe character.",
                "REJECTED_BECAUSE|B|Mangles `a || b` boolean logic and backticked pipes causing >10% false lint failures.",
                "WINNER|Candidate A: deterministic backtick-aware pipe splitter.",
                "KILL|R1|Parser Regression|`err_count > 0 || test_fails > 0`|`<=10s` suite|Revert parser helper and restore prior split.",
                "## 3. Invariants, QAS & H1 Slices",
                "BUDGET|latency=<=10ms|mem=<=8MB|cost=<=50L|degraded_floor=Fallback to line-level report on parse error.",
                "QAS|Q1|Run plugin suite w/ `--fast` & `a || b` expressions|Local Python 3|All assertions pass|0 errors && <=10s|python3 -B tests/run_plugin_tests.py --fast",
                "SLICE|W1|Implement `_split_pipe_fields` and unit test|Zero split bugs|python3 -B tests/run_plugin_tests.py --fast",
                "FITNESS|python3 -B tests/run_plugin_tests.py --fast",
            ])
            pp = Path(td) / "BP_PIPE_SAFE.md"
            pp.write_text(valid_pipes, encoding="utf-8")
            pres = blueprint_engine.lint_blueprint(pp, strict=True)
            self.assertTrue(pres["passed"], f"Valid pipe/--fast BP failed: {pres}")
            self.assertEqual(pres["score"], 100)

    def test_compact_done_blueprints_lossless_sha256_and_hub_sync(self) -> None:
        import blueprint_engine
        import hashlib
        import tarfile

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            bp_dir = repo / ".agents" / "docs" / "blueprints"
            bp_dir.mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "blueprint": {"require_by_default": True}}),
                encoding="utf-8",
            )

            def _mk(bp_id: str, status: str) -> str:
                return "\n".join([
                    f"# {bp_id}",
                    f"BP_META|id={bp_id}|format=mini|domain_vec=software:1.00|door=2-way|tier=T1|status={status}|h1_wave=W1",
                    "VALUE|Cut latency >=20% with 0 regressions.",
                    "NON_GOAL|Zero third-party deps.",
                    "CANDIDATE|A|Keep|Baseline.",
                    "CANDIDATE|B|Upgrade|Target.",
                    "REJECTED_BECAUSE|A|Fails latency budget by >25ms under peak load.",
                    "WINNER|Candidate B with deterministic checks.",
                    "KILL|R1|Regression|fail_count > 0|Unit test run|Revert commit immediately.",
                    "BUDGET|latency=<=10ms|mem=<=8MB|cost=<=50L|degraded_floor=Safe fallback.",
                    "QAS|Q1|Run suite|Local|Passes|0 errors|python3 -B tests/run_plugin_tests.py --fast",
                    "SLICE|W1|Apply change|Verified|python3 -B tests/run_plugin_tests.py --fast",
                    "FITNESS|python3 -B tests/run_plugin_tests.py --fast",
                ]) + "\n"

            done1_txt = _mk("BP_OLD_ONE", "DONE")
            done2_txt = _mk("BP_OLD_TWO", "DONE")
            keep_txt = _mk("BP_KEEP_DONE", "DONE")
            act_txt = _mk("BP_LIVE_WORK", "ACTIVE")
            (bp_dir / "BP_OLD_ONE.md").write_text(done1_txt, encoding="utf-8")
            (bp_dir / "BP_OLD_TWO.md").write_text(done2_txt, encoding="utf-8")
            (bp_dir / "BP_KEEP_DONE.md").write_text(keep_txt, encoding="utf-8")
            (bp_dir / "BP_LIVE_WORK.md").write_text(act_txt, encoding="utf-8")
            blueprint_engine.sync_plans_hub(repo)

            # Dry-run first must not delete anything
            dry = blueprint_engine.compact_done_blueprints(repo, apply=False, keep_ids={"BP_KEEP_DONE"})
            self.assertEqual(sorted(dry["candidates"]), ["BP_OLD_ONE", "BP_OLD_TWO"])
            self.assertTrue((bp_dir / "BP_OLD_ONE.md").is_file())

            # Apply compaction
            res = blueprint_engine.compact_done_blueprints(repo, apply=True, keep_ids={"BP_KEEP_DONE"})
            self.assertTrue(res["applied"], res)
            self.assertTrue(res["verified_sha256"], res)
            self.assertEqual(sorted(res["compacted"]), ["BP_OLD_ONE", "BP_OLD_TWO"])
            self.assertFalse((bp_dir / "BP_OLD_ONE.md").is_file())
            self.assertFalse((bp_dir / "BP_OLD_TWO.md").is_file())
            self.assertTrue((bp_dir / "BP_KEEP_DONE.md").is_file())
            self.assertTrue((bp_dir / "BP_LIVE_WORK.md").is_file())

            # Verify verbatim bytes & SHA-256 in tarball
            tar_p = repo / ".agents" / "docs" / "archive" / "blueprints_done.tar.gz"
            self.assertTrue(tar_p.is_file())
            with tarfile.open(tar_p, "r:gz") as tf:
                b1 = tf.extractfile("BP_OLD_ONE.md").read()
                b2 = tf.extractfile("BP_OLD_TWO.md").read()
            self.assertEqual(b1.decode("utf-8"), done1_txt)
            self.assertEqual(b2.decode("utf-8"), done2_txt)
            ledger_txt = (repo / ".agents" / "docs" / "archive" / "BLUEPRINTS_DONE_LEDGER.md").read_text(encoding="utf-8")
            self.assertIn(hashlib.sha256(b1).hexdigest()[:12], ledger_txt)
            self.assertIn("BP_OLD_TWO", ledger_txt)

            # PLANS_HUB & SessionStart reflect archived_done=2
            hub_txt = (repo / ".agents" / "docs" / "PLANS_HUB.md").read_text(encoding="utf-8")
            self.assertIn("ARCHIVED_DONE|count=2|", hub_txt)
            hyg = blueprint_engine.hygiene_audit(repo)
            self.assertTrue(hyg["ok"], hyg)
            self.assertEqual(hyg["counts"]["archived_done"], 2)

            with tempfile.TemporaryDirectory() as art:
                _, _, ss = run_hook(
                    "planner_session_start.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art},
                )
                ss_msg = ss["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("arch=2", ss_msg)

    def test_match_and_transition_blueprints(self) -> None:
        import blueprint_engine

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            bp_dir = repo / ".agents" / "docs" / "blueprints"
            bp_dir.mkdir(parents=True, exist_ok=True)
            bp_path = bp_dir / "BP_AUDIO_CACHE_ENGINE.md"
            bp_path.write_text(
                "\n".join([
                    "# Audio Cache Engine (`BP_AUDIO_CACHE_ENGINE`)",
                    "BP_META|id=BP_AUDIO_CACHE_ENGINE|format=mini|domain_vec=software:1.00|door=2-way|tier=T1|status=ACTIVE|h1_wave=W1",
                    "VALUE|Cache decoded audio frames for <=5ms lookup latency.",
                    "NON_GOAL|No network sync.",
                    "CANDIDATE|A|LRU Cache|Bounded memory cache.",
                    "CANDIDATE|B|No Cache|Decode every seek.",
                    "REJECTED_BECAUSE|B|Adds >150ms seek latency on every scrubber move.",
                    "WINNER|Candidate A bounded LRU cache.",
                    "KILL|R1|OOM|cache_mb > 64MB|Runtime monitor|Evict oldest entries.",
                    "BUDGET|latency=<=5ms|mem=<=64MB|cost=<=100L|degraded_floor=Bypass cache on pressure.",
                    "QAS|Q1|Seek cached track|Player|Frame ready|<=5ms|python3 -B tests/run_plugin_tests.py --fast",
                    "SLICE|W1|Build cache|Verified|python3 -B tests/run_plugin_tests.py --fast",
                    "FITNESS|python3 -B tests/run_plugin_tests.py --fast",
                ]) + "\n",
                encoding="utf-8",
            )
            blueprint_engine.sync_plans_hub(repo)

            m_hit = blueprint_engine.match_blueprints("Fix seek latency bug in audio cache engine LRU", repo)
            self.assertEqual(m_hit["action"], "AMEND")
            self.assertEqual(m_hit["top_match"]["id"], "BP_AUDIO_CACHE_ENGINE")

            m_miss = blueprint_engine.match_blueprints("Design new OAuth2 billing webhook service", repo)
            self.assertEqual(m_miss["action"], "CREATE")

            tr = blueprint_engine.transition_blueprint(
                bp_path,
                status="DONE",
                note="Shipped W1 LRU cache w/ 0 regressions.",
                sync_hub=True,
                repo=repo,
            )
            self.assertEqual(tr["status"], "DONE")
            self.assertTrue(tr["hub_synced"])
            updated_txt = bp_path.read_text(encoding="utf-8")
            self.assertIn("|status=DONE|", updated_txt)
            self.assertIn("HYGIENE_NOTE|Shipped W1 LRU cache w/ 0 regressions.", updated_txt)
            self.assertTrue(blueprint_engine.hygiene_audit(repo)["hub_in_sync"])

    def test_t0_tiny_copy_fix_and_domain_filename_stripping(self) -> None:
        import blueprint_engine
        import complexity_triage

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "blueprint": {"require_by_default": True, "default_min_tier": 1}}),
                encoding="utf-8",
            )

            # 1-line UI label change is T0 tiny_fix and MUST NOT force a blueprint
            t_copy = complexity_triage.analyze_prompt(
                "Muda o texto do botão de exportar para Salvar em FLAC",
                workspace_root=repo,
            )
            self.assertEqual(t_copy["tier"], 0)
            self.assertEqual(t_copy["intent"], "tiny_fix")
            self.assertFalse(t_copy["blueprint_required_by_policy"])

            # Code filename containing 'Studio' must not misclassify software refactor as ux-product
            c_ref = blueprint_engine.classify_blueprint_request(
                "Refactor StudioBatchExporter.cs into 3 smaller partial files"
            )
            self.assertIn("software", c_ref["domain_vector"])
            self.assertNotIn("ux-product", c_ref["domain_vector"])


class TestAdversarialQaGate(unittest.TestCase):
    def test_schema_config_validation_offline_contracts_and_tamper_resistance(self) -> None:
        import qa_gate
        import schema_migrations

        cfg_default = schema_migrations.resolve_adversarial_qa_config({"schema_version": 5})
        self.assertFalse(cfg_default["enabled"])
        cfg = schema_migrations.resolve_adversarial_qa_config({"schema_version": 5, "adversarial_qa": {"enabled": True}})
        self.assertTrue(cfg["enabled"])
        self.assertTrue(cfg["require_cold_context_subagent"])
        self.assertTrue(cfg["strict_verify"])
        self.assertEqual(cfg["contracts_file"], ".agents/qa/regression_contracts.json")

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir(parents=True)
            (repo / "src" / "theme.cs").write_text("public static bool EnableBlur = false;\n", encoding="utf-8")
            (repo / "cfg.json").write_text('{"mode": "strict", "limits": {"maxMb": 2400}}\n', encoding="utf-8")

            valid_doc = {
                "version": 1,
                "policy": "1-bug=1-permanent-automated-test-first",
                "contracts": [
                    {
                        "id": "REG-001",
                        "bug_ref": "H1",
                        "title": "Blur disabled",
                        "domain": "ui",
                        "severity": "HIGH",
                        "status": "frozen",
                        "immutable": True,
                        "mode": "offline",
                        "test_ref": "tests/t.py::test_blur",
                        "offline_checks": [
                            {"kind": "file_contains_regex", "path": "src/theme.cs", "pattern": r"EnableBlur\s*=\s*false"},
                        ],
                    },
                    {
                        "id": "REG-002",
                        "bug_ref": "H2",
                        "title": "No forbidden hack",
                        "domain": "runtime",
                        "severity": "CRITICAL",
                        "status": "frozen",
                        "immutable": True,
                        "mode": "offline",
                        "test_ref": "tests/t.py::test_clean",
                        "offline_checks": [
                            {"kind": "file_forbids_regex", "path": "src/theme.cs", "pattern": r"EnableBlur\s*=\s*true"},
                        ],
                    },
                    {
                        "id": "REG-003",
                        "bug_ref": "H3",
                        "title": "JSON limit matches",
                        "domain": "config",
                        "severity": "MEDIUM",
                        "status": "frozen",
                        "immutable": True,
                        "mode": "offline",
                        "test_ref": "tests/t.py::test_json",
                        "offline_checks": [
                            {"kind": "json_key_equals", "path": "cfg.json", "key": "limits.maxMb", "expected": 2400},
                        ],
                    },
                ],
            }

            self.assertEqual(qa_gate.validate_contracts_registry(valid_doc), [])
            ev = qa_gate.evaluate_offline_contracts(repo, valid_doc)
            self.assertTrue(ev["ok"], ev)
            self.assertEqual(ev["passed"], 3)
            self.assertEqual(ev["failed"], 0)

            # Tamper: disabling a frozen contract MUST fail schema validation
            tampered = json.loads(json.dumps(valid_doc))
            tampered["contracts"][0]["status"] = "disabled"
            val_bad = qa_gate.validate_contracts_registry(tampered)
            self.assertTrue(any("disabled" in e for e in val_bad), val_bad)

            # Waived skip without substantive reason fails; with waiver_reason passes validation
            tampered["contracts"][0]["status"] = "waived"
            self.assertTrue(len(qa_gate.validate_contracts_registry(tampered)) > 0)
            tampered["contracts"][0]["waiver_reason"] = "Superseded by v3 architecture"
            self.assertEqual(qa_gate.validate_contracts_registry(tampered), [])

            # Break the source invariant -> offline contracts MUST fail
            (repo / "src" / "theme.cs").write_text("public static bool EnableBlur = true;\n", encoding="utf-8")
            ev_broken = qa_gate.evaluate_offline_contracts(repo, valid_doc)
            self.assertFalse(ev_broken["ok"])
            self.assertEqual(ev_broken["failed"], 2)

    def test_blocking_gate_verdict_cold_prompt_cli_verify_and_pre_invocation_cue(self) -> None:
        import qa_gate

        # 1. Blocking gate ignores historical_archive but fails on live HIGH/CRITICAL/GEOM/P95/CONTRACTS
        clean_rep = {
            "findings": [{"severity": "CRITICAL", "origin": "historical_archive", "source": "exit_info_q2", "category": "exit_info_historical"}],
            "q2GateSummary": {"cpuP95Ms": 7.5, "newFatalCount": 0},
            "q3SoakSummary": {"passed": True},
        }
        g_ok = qa_gate.evaluate_qa_gate(clean_rep, contracts_eval={"ok": True, "failed": 0})
        self.assertTrue(g_ok["ok"], g_ok)
        self.assertEqual(g_ok["verdict"], "PASS")
        self.assertIn("QA_GATE|VERDICT=PASS|", g_ok["summaryLine"])

        bad_rep = {
            "findings": [
                {"severity": "HIGH", "source": "ui_tree_q1", "category": "ui_sibling_overlap"},
            ],
            "q2GateSummary": {"frameCpuP95Ms": 16.4, "exitNewFatal": 1, "totalFrames": 60},
            "q3SoakSummary": {"cycles": 8, "passed": False},
        }
        g_fail = qa_gate.evaluate_qa_gate(bad_rep, contracts_eval={"ok": False, "failed": 2})
        self.assertFalse(g_fail["ok"])
        self.assertEqual(g_fail["verdict"], "FAIL")
        self.assertGreaterEqual(len(g_fail["reasons"]), 5, g_fail["reasons"])

        # 2. Cold-context destroyer prompt strips builder rationale & embeds 1-bug=1-test + gate line
        built = qa_gate.build_cold_context_qa_prompt(
            goal="Verify Audio FX sheet under 120Hz",
            changed_files=["src/AudioSheet.cs"],
            acceptance_criteria=["Zero overlaps", "P95 <= 12ms"],
            profile={"schema_version": 5, "adversarial_qa": {"gate_command": "python3 -B .agents/agent/cavern_bug_hunter.py --vectors V12 --gate"}},
            contracts_count=12,
        )
        self.assertTrue(built["isolated"])
        self.assertTrue(built["stripBuilderHistory"])
        prompt = built["prompt"]
        self.assertIn("COLD_CONTEXT_ADVERSARIAL_QA_DESTROYER", prompt)
        self.assertIn("1-bug=1-test", prompt)
        self.assertIn("QA_GATE|VERDICT=", prompt)
        self.assertIn("src/AudioSheet.cs", prompt)

        # 3. CLI `plan_tool.py qa` + `verify_universal.py` enforcement + PreInvocation cue
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "adversarial_qa": {"enabled": True, "cold_context_qa_subagent": True}}),
                encoding="utf-8",
            )
            (repo / "app.py").write_text("SAFE_MODE = True\n", encoding="utf-8")

            add_res = run_script("plan_tool.py", [
                "--workspace", str(repo), "qa", "add-contract",
                "--id", "REG-APP-SAFE",
                "--bug", "B1",
                "--title", "SAFE_MODE stays True",
                "--domain", "runtime",
                "--severity", "HIGH",
                "--test-ref", "tests/test_app.py::test_safe",
                "--file", "app.py",
                "--must-match", r"SAFE_MODE\s*=\s*True",
            ])
            self.assertEqual(add_res.returncode, 0, add_res.stdout + add_res.stderr)
            self.assertIn("REG-APP-SAFE", add_res.stdout)

            st_res = run_script("plan_tool.py", ["--workspace", str(repo), "qa", "status"])
            self.assertEqual(st_res.returncode, 0, st_res.stdout + st_res.stderr)
            self.assertIn("QA_STATUS|enabled=True|contracts=1/1", st_res.stdout)

            vc_res = run_script("plan_tool.py", ["--workspace", str(repo), "qa", "verify-contracts", "--strict"])
            self.assertEqual(vc_res.returncode, 0, vc_res.stdout + vc_res.stderr)
            self.assertIn("QA_CONTRACTS|PASS|total=1|offline_pass=1|fail=0", vc_res.stdout)

            # verify_universal.py passes while contract holds, and FAILS when contract breaks!
            vu_ok = run_script(
                "verify_universal.py",
                ["--workspace", str(repo)],
                cwd=repo,
                env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1", "PLANNER_ARTIFACT_DIR": art},
            )
            self.assertEqual(vu_ok.returncode, 0, vu_ok.stdout + vu_ok.stderr)

            (repo / "app.py").write_text("SAFE_MODE = False\n", encoding="utf-8")
            vu_fail = run_script(
                "verify_universal.py",
                ["--workspace", str(repo)],
                cwd=repo,
                env_extra={"PLANNER_RUNNING_PLUGIN_TESTS": "1", "PLANNER_ARTIFACT_DIR": art},
            )
            self.assertNotEqual(vu_fail.returncode, 0)
            self.assertIn("REG-APP-SAFE", vu_fail.stdout)

            # PreInvocation injects [QA_GATE|COLD_CTX] on T2+ turn
            _, _, pre_t2 = run_hook("planner_pre_invocation.py", {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": art,
                "lastUserInput": "1. Refactor audio pipeline\n2. Add regression tests\n3. Update docs",
                "invocationNum": 1,
            })
            self.assertIn("[QA_GATE|COLD_CTX]", json.dumps(pre_t2))


class TestFractalParallelWaveOrchestration(unittest.TestCase):
    """v2.21.0: Multi-wave DAG epoch scheduling, `[LEASE:...]` auto-bind/guard, ScriptPath/define_subagent, & dirty-safe rollback."""

    def test_slice_dag_lint_valid_cycle_dangling_and_wbs_safe(self) -> None:
        import blueprint_engine
        import wave_scheduler

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            bp_ok = repo / "BP_DAG_OK.md"
            txt = TestSotaBlueprintEngine._valid_blueprint_text(
                body_override={
                    "h1": "\n".join([
                        "SLICE|W1|Update CI workflow|clean pipeline|python3 -B tests/x.py",
                        "SLICE_DAG|W1|deps=none|writes=.github/workflows/FastQualityGuard.yml,SmartClean.cs|locks=proot_build|tier=L2",
                        "SLICE|W2|Update UI view|new widget|python3 -B tests/y.py",
                        "SLICE_DAG|W2|deps=W1|writes=Views/Foo.cs|locks=proot_build|tier=L1",
                    ])
                }
            )
            bp_ok.write_text(txt, encoding="utf-8")
            res = blueprint_engine.lint_blueprint(bp_ok, strict=True)
            self.assertTrue(res["passed"], f"Expected 100/100 PASS, got {res}")
            self.assertEqual(res["score"], 100)

            # Cycle and unknown dep MUST fail strict lint
            bp_cyc = repo / "BP_DAG_CYC.md"
            bp_cyc.write_text(
                TestSotaBlueprintEngine._valid_blueprint_text(
                    body_override={
                        "h1": "\n".join([
                            "SLICE|W1|Step one|out1|pytest -q",
                            "SLICE_DAG|W1|deps=W2|writes=a.py|tier=L2",
                            "SLICE|W2|Step two|out2|pytest -q",
                            "SLICE_DAG|W2|deps=W1,W99|writes=b.py|tier=L9",
                        ])
                    }
                ),
                encoding="utf-8",
            )
            res_cyc = blueprint_engine.lint_blueprint(bp_cyc, strict=True)
            self.assertFalse(res_cyc["passed"])
            self.assertIn("DAG_CYCLE", " ".join(res_cyc["blockers"]))

            # Legacy unannotated BP with sub-bullets uses safe inference & __legacy_serial when needed
            parsed = wave_scheduler.parse_blueprint_waves("\n".join([
                "SLICE|W1|Alpha (`foo/a.py`)|done|pytest",
                "- `W1.1`: edit `foo/sub.py`",
                "SLICE|W2|Beta prose only|done|pytest",
            ]))
            m1 = wave_scheduler.infer_legacy_wave_meta(parsed["waves"][0])
            m2 = wave_scheduler.infer_legacy_wave_meta(parsed["waves"][1])
            self.assertIn("foo/sub.py", m1["writes"])
            self.assertIn("__legacy_serial", m2["locks"])

    def test_dual_mode_seq_vs_parallel_and_host_max_width(self) -> None:
        import wave_scheduler

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            bp = repo / "BP_MULTI.md"
            bp.write_text(
                "\n".join([
                    "BP_META|id=BP_MULTI|format=full|domain_vec=software:1.00|door=1-way|tier=T3|status=ACTIVE",
                    "## 6. Rolling-Wave DSM Graph",
                    "### H1 Atomic Slices",
                    "SLICE|W1|Core A|out|pytest a",
                    "SLICE_DAG|W1|deps=none|writes=src/a.py|locks=proot_build|tier=L2",
                    "SLICE|W2|Core B|out|pytest b",
                    "SLICE_DAG|W2|deps=none|writes=src/b.py|locks=proot_build|tier=L2",
                    "SLICE|W3|Core C|out|pytest c",
                    "SLICE_DAG|W3|deps=none|writes=src/c.py|locks=proot_build|tier=L1",
                    "SLICE|W4|Shared Strings|out|pytest d",
                    "SLICE_DAG|W4|deps=W1|writes=src/d.py|locks=l10n|tier=L2",
                    "SLICE|W5|Another Strings|out|pytest e",
                    "SLICE_DAG|W5|deps=none|writes=src/e.py|locks=l10n|tier=L2",
                ]),
                encoding="utf-8",
            )
            with _patched_env({"PLANNER_HOST_OVERRIDE": "antigravity-local", "PLANNER_LEASE_DIR": str(repo / ".leases")}):
                s_seq = wave_scheduler.schedule_blueprint(bp, repo, mode="seq")
                s_loc = wave_scheduler.schedule_blueprint(bp, repo, mode="parallel")
            self.assertEqual(s_seq["total_epochs"], 5)
            # Local allows max_width=4; proot_build is barrier-deferred, l10n serializes W4 & W5 -> 2 or 3 epochs (<5)
            self.assertLessEqual(s_loc["total_epochs"], 3)
            self.assertGreaterEqual(max(len(e["waves"]) for e in s_loc["epochs"]), 3)

            with _patched_env({"PLANNER_HOST_OVERRIDE": "antigravity-termux", "PLANNER_LEASE_DIR": str(repo / ".leases")}):
                s_tmx = wave_scheduler.schedule_blueprint(bp, repo, mode="parallel")
                s_tmx_opt = wave_scheduler.schedule_blueprint(
                    bp, repo, mode="parallel", profile={"delegation": {"wave_orchestration": {"max_width_termux": 2}}},
                )
            self.assertEqual(s_tmx["max_width"], 0)
            self.assertLessEqual(s_tmx["total_epochs"], 3)
            self.assertGreaterEqual(max(len(e["waves"]) for e in s_tmx["epochs"]), 3)
            self.assertEqual(s_tmx_opt["max_width"], 2)
            self.assertTrue(all(len(e["waves"]) <= 2 for e in s_tmx_opt["epochs"]))

    def test_emit_workflow_compile_and_subagent_prompts(self) -> None:
        import ast
        import wave_scheduler

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            bp = repo / "BP_WF.md"
            bp.write_text(
                "\n".join([
                    "BP_META|id=BP_WF|format=full|domain_vec=software:1.00|door=1-way|tier=T3|status=ACTIVE",
                    "## 6. Rolling-Wave DSM Graph",
                    "### H1 Atomic Slices",
                    "SLICE|W1|A|out|python3 -m py_compile a.py",
                    "SLICE_DAG|W1|deps=none|writes=a.py|tier=L1",
                    "SLICE|W2|B|out|python3 -m py_compile b.py",
                    "SLICE_DAG|W2|deps=none|writes=b.py|tier=L3",
                ]),
                encoding="utf-8",
            )
            with _patched_env({"PLANNER_HOST_OVERRIDE": "antigravity-local", "PLANNER_LEASE_DIR": str(repo / ".leases")}):
                sched = wave_scheduler.schedule_blueprint(bp, repo, mode="parallel")
                wf_p = wave_scheduler.emit_workflow_script(sched, bp, repo, Path(art) / "scratch" / "wf.py", artifact_dir=Path(art))
                prompts = wave_scheduler.emit_subagent_prompts(sched)
            wf_src = wf_p.read_text(encoding="utf-8")
            ast.parse(wf_src)
            self.assertIn("PLANNER_ARTIFACT_DIR", wf_src)
            self.assertIn("run_bounded_parallel", wf_src)
            self.assertIn("_run_plan_cli_seq", wf_src)
            self.assertIn("pipeline(SCHEDULE[\"epochs\"]", wf_src)
            self.assertIn("CUBICLE|id=", prompts)
            self.assertIn("EnableSubagentTools=false", prompts)

    def test_lease_autobind_guards_scriptpath_and_dirty_rollback(self) -> None:
        import wave_scheduler

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art, tempfile.TemporaryDirectory() as ldir:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps({"schema_version": 5, "planner_mode": "lean"}), encoding="utf-8")
            (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
            (repo / "b.py").write_text("B = 1\n", encoding="utf-8")
            (repo / "AndroidStrings.cs").write_text("// l10n\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)
            # Pre-existing dirty file that MUST survive rollback untouched
            (repo / "dirty_keep.txt").write_text("preexisting dirty content\n", encoding="utf-8")

            env_x = {"PLANNER_LEASE_DIR": ldir}
            with _patched_env(env_x):
                eb = wave_scheduler.epoch_begin(
                    repo, "BP_T", "E1",
                    [
                        {"id": "W1", "writes": ["a.py"], "locks": []},
                        {"id": "W2", "writes": ["b.py"], "locks": []},
                    ],
                    nonces={"W1": "n111", "W2": "n222"},
                )
                lease_w1 = eb["leases"]["W1"]
                # Auto-bind D1 Captain + D2 Leaf via PreInvocation
                _, _, _ = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "conversationId": "conv-w1", "lastUserInput": f"{lease_w1}\nImplement W1", "invocationNum": 1},
                    env_extra=env_x,
                )
                _, _, _ = run_hook(
                    "planner_pre_invocation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "conversationId": "conv-w1-leaf", "lastUserInput": f"[LEASE:BP_T:E1:W1:n111:sub=a.py]\nLeaf edit", "invocationNum": 1},
                    env_extra=env_x,
                )

                def _edit_guard(cid: str, rel: str) -> dict[str, Any]:
                    _, _, p = run_hook(
                        "planner_guard_files.py",
                        {
                            "workspacePaths": [str(repo)],
                            "artifactDirectoryPath": art,
                            "conversationId": cid,
                            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel), "Target": "1", "Replacement": "2"}},
                        },
                        env_extra=env_x,
                    )
                    return p

                self.assertEqual(_edit_guard("conv-w1", "a.py")["decision"], "allow")
                self.assertEqual(_edit_guard("conv-w1-leaf", "a.py")["decision"], "allow")
                self.assertEqual(_edit_guard("conv-w1", "b.py")["decision"], "deny")
                self.assertEqual(_edit_guard("conv-w1", "AndroidStrings.cs")["decision"], "deny")
                self.assertEqual(_edit_guard("conv-rogue", "b.py")["decision"], "deny")

                # Parallel worker blocked from running dotnet build / git push directly
                _, _, cmd_deny = run_hook(
                    "planner_guard_command.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "conversationId": "conv-w1",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin master"}},
                    },
                    env_extra=env_x,
                )
                self.assertEqual(cmd_deny["decision"], "deny")
                self.assertIn("LEASE CMD DENY", cmd_deny["reason"])

                _, _, cmd_ok = run_hook(
                    "planner_guard_command.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "conversationId": "conv-w1",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status -s"}},
                    },
                    env_extra=env_x,
                )
                self.assertEqual(cmd_ok["decision"], "allow")

                # Delegation guard inspects ScriptPath & define_subagent
                bad_wf = Path(art) / "bad_wf.py"
                bad_wf.write_text('async def f(): await agent("x", model="claude-3-7-sonnet")\n', encoding="utf-8")
                _, _, dg_sp = run_hook(
                    "planner_guard_delegation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "toolCall": {"name": "run_workflow", "args": {"ScriptPath": str(bad_wf)}}},
                    env_extra=env_x,
                )
                self.assertEqual(dg_sp["decision"], "deny")

                bad_wf2 = Path(art) / "bad_wf2.py"
                bad_wf2.write_text('async def run_one(w): await call_tool("run_command", CommandLine="dotnet build")\nawait parallel(["x"], run_one)\n', encoding="utf-8")
                _, _, dg_par = run_hook(
                    "planner_guard_delegation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "toolCall": {"name": "run_workflow", "args": {"ScriptPath": str(bad_wf2)}}},
                    env_extra=env_x,
                )
                self.assertEqual(dg_par["decision"], "deny")

                (repo / ".agents" / "planner_profile.json").write_text(
                    json.dumps({"schema_version": 5, "delegation": {"sub_subagent": {"allow_nesting": False}}}),
                    encoding="utf-8",
                )
                _, _, dg_def = run_hook(
                    "planner_guard_delegation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "toolCall": {"name": "define_subagent", "args": {"Name": "cap", "EnableSubagentTools": True}}},
                    env_extra=env_x,
                )
                self.assertEqual(dg_def["decision"], "deny")

                # Simulate W1 success + W2 half-baked failure -> barrier keeps a.py, reverts b.py, preserves dirty_keep.txt!
                (repo / "a.py").write_text("A = 2\n", encoding="utf-8")
                (repo / "b.py").write_text("B = BROKEN\n", encoding="utf-8")
                bar = wave_scheduler.epoch_barrier(
                    repo, "BP_T", "E1",
                    [{"slice_id": "W1", "status": "ok"}, {"slice_id": "W2", "status": "failed"}],
                    run_probes=False, artifact_dir=Path(art),
                )
                self.assertEqual(bar["kept_changes"], ["a.py"])
                self.assertEqual(bar["rolled_back"], ["b.py"])
                self.assertEqual((repo / "a.py").read_text(encoding="utf-8"), "A = 2\n")
                self.assertEqual((repo / "b.py").read_text(encoding="utf-8"), "B = 1\n")
                self.assertEqual((repo / "dirty_keep.txt").read_text(encoding="utf-8"), "preexisting dirty content\n")
                self.assertFalse(wave_scheduler.has_active_parallel_leases(repo))

    def test_wave_exec_mode_triage_and_eco_precedence(self) -> None:
        self.assertEqual(
            complexity_triage.detect_wave_exec_mode("Executa na menor quantidade possível de waves separadas e maior em paralelo sem conflito"),
            "parallel_max",
        )
        self.assertEqual(complexity_triage.detect_wave_exec_mode("Executa uma wave por vez em modo sequencial"), "sequential")

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art1, tempfile.TemporaryDirectory() as art2:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps({"schema_version": 5, "planner_mode": "lean"}), encoding="utf-8")
            _, _, pre_par = run_hook(
                "planner_pre_invocation.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art1, "lastUserInput": "Executa as waves em paralelo no mínimo de contextos", "invocationNum": 1},
            )
            self.assertIn("[WAVE_ORCH|MAX_PAR]", json.dumps(pre_par))

            _, _, pre_eco = run_hook(
                "planner_pre_invocation.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art2, "lastUserInput": "low quota: executa as waves em paralelo no mínimo de contextos", "invocationNum": 1},
            )
            self.assertNotIn("[WAVE_ORCH|MAX_PAR]", json.dumps(pre_eco))


class TestW56_1_FoundationSafety(unittest.TestCase):
    """W56.1 foundation safety tests: C1, C2, C4, C7, verify_wiring split, live_diagnostics, & error_learner."""

    _SAMPLE_BUILD_LESSONS = """# Timeless Build & Commit Error Lessons (`BUILD_LESSONS.md`)

> STYLE|lossless symbolic telegraphic EN ONLY (`!articles/copulas/filler`).
> LAW|ANTI-OBSOLESCENCE (MANDATORY): NEVER hardcode ephemeral versions.

## 1. Core Timeless Build & Commit Lessons (`BL-001` .. `BL-010`)

### `BL-001` | SDK, TFM, MSBuild & CI Runner Version Drift
- `Category`: `toolchain-ci`
- `Codes`: `XA1006, XA4211, NETSDK1045`
- `Keywords`: `TargetFramework, TargetPlatformVersion, targetSdkVersion`
- `RootCause`: Runner SDKs evolve continuously.
- `TimelessRule`: Keep `<TargetFramework>` aligned w/ active runner toolchain && audit `targetSdkVersion` delta warnings.
- `DynamicLookup`: Check live official `.NET Android` docs & CI diagnostics.

### `BL-002` | Platform OS Version Guards (`CA1416`)
- `Category`: `android-platform`
- `Codes`: `CA1416`
- `Keywords`: `Build.VERSION.SdkInt, IsAndroidVersionAtLeast, SupportedOSPlatform`
- `RootCause`: Analyzers do not propagate outer guards across lambdas.
- `TimelessRule`: Use `OperatingSystem.IsAndroidVersionAtLeast(N)` inside the exact call scope.
- `DynamicLookup`: Check live official Android docs.

### `BL-003` | Platform API Obsolescence (`CA1422`, `CS0618`)
- `Category`: `android-platform`
- `Codes`: `CA1422, CS0618`
- `Keywords`: `obsoleted on, deprecated, SetDecorFitsSystemWindows`
- `RootCause`: Platform bindings obsolete older APIs.
- `TimelessRule`: Prefer current non-obsolete stable APIs over legacy calls.
- `DynamicLookup`: Check live official Android docs.

### `BL-004` | Namespace Collisions (`CS0104`)
- `Category`: `android-bindings`
- `Codes`: `CS0104`
- `Keywords`: `ambiguous reference, Stream, Process, OperationCanceledException`
- `RootCause`: Importing Android namespaces alongside `System.*` collides.
- `TimelessRule`: Fully qualify collision-prone BCL types (`System.IO.Stream`).
- `DynamicLookup`: Check file `using` directives.

### `BL-006` | Cross-Layer Contract & Symbol Drift (`CS0103`, `CS0117`)
- `Category`: `cross-layer-contract`
- `Codes`: `CS0103, CS0117, CS1061`
- `Keywords`: `AndroidStrings.Active, AndroidStrings.Current, SpatialProgramMetadata`
- `RootCause`: Guessing member names breaks cross-layer builds.
- `TimelessRule`: Always grep exact symbol definitions before editing && use `AndroidStrings.Active`.
- `DynamicLookup`: Grep exact declaration across layers.

### `BL-008` | XML Documentation Comments (`CS1591`, `CS0419`)
- `Category`: `xml-docs`
- `Codes`: `CS1591, CS0419`
- `Keywords`: `missing XML comment, ambiguous reference in cref`
- `RootCause`: Undocumented public symbols or ambiguous crefs trigger warnings.
- `TimelessRule`: Add XML summaries on public members && qualify overloaded crefs.
- `DynamicLookup`: Check `<GenerateDocumentationFile>` in `.csproj`.

### `BL-010` | Android Packaging Duplicates (`XA4301`)
- `Category`: `android-packaging`
- `Codes`: `XA4301, XA4300`
- `Keywords`: `APK already contains, AndroidNativeLibrary`
- `RootCause`: Duplicate item inclusion in `.csproj` conflicts with SDK default globs.
- `TimelessRule`: Use `Update` instead of duplicating SDK-default items.
- `DynamicLookup`: Check current `.NET Android` SDK item glob rules.

## 2. Auto-Learned Build Lessons
<!-- AUTO-LEARNED-LESSONS:START -->
<!-- AUTO-LEARNED-LESSONS:END -->
"""

    def test_c7_session_start_reload_presync_version_bump(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            root = Path(td)
            repo = root / "host_app"
            emb = repo / ".agents" / "plugins" / "dynamic-fractal-planner"
            glob = root / ".gemini" / "config" / "plugins" / "dynamic-fractal-planner"
            ws_file = root / ".workspaces.json"
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / "package.json").write_text('{"name":"c7-host"}\n', encoding="utf-8")
            (repo / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text(
                planner_state.PROJECT_HISTORY_TEMPLATE, encoding="utf-8"
            )
            (repo / ".agents" / "docs" / "SAVED_IDEAS.md").write_text(
                planner_state.SAVED_IDEAS_TEMPLATE, encoding="utf-8"
            )
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                planner_state.EXTRA_REQUESTS_TEMPLATE, encoding="utf-8"
            )
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "planner_mode": "auto",
                        "plugin_version": "2.20.0",
                        "docs_format_version": 1,
                        "plugin_evolution": {"enabled": True, "auto_sync_higher_version": True},
                    }
                ),
                encoding="utf-8",
            )

            ignore_p = shutil.ignore_patterns(
                ".git", ".last_good_backup", "__pycache__", "*.pyc", ".metrics.jsonl",
                ".diagnostics", ".hook_state.json", ".workspaces.json", ".model_modes.json",
            )
            shutil.copytree(PLUGIN_ROOT, emb, ignore=ignore_p)
            shutil.copytree(PLUGIN_ROOT, glob, ignore=ignore_p)

            emb_manifest = json.loads((emb / "plugin.json").read_text(encoding="utf-8"))
            emb_manifest["version"] = "2.20.0"
            (emb / "plugin.json").write_text(json.dumps(emb_manifest), encoding="utf-8")

            glob_manifest = dict(emb_manifest)
            glob_manifest["version"] = "2.99.0"
            (glob / "plugin.json").write_text(json.dumps(glob_manifest), encoding="utf-8")
            (glob / "CHANGELOG.md").write_text(
                "# Plugin History\n\n- 2026-11-27|v2.99.0|simulated version bump for C7 pre-sync reload\n",
                encoding="utf-8",
            )

            env = os.environ.copy()
            env.update(
                {
                    "GEMINI_HOME": str(root / ".gemini"),
                    "PLANNER_WORKSPACES_FILE": str(ws_file),
                    "PLANNER_DISABLE_TELEMETRY": "1",
                }
            )
            env.pop("PLANNER_REEXEC", None)

            payload = {"workspacePaths": [str(repo)], "artifactDirectoryPath": art}
            res = subprocess.run(
                [sys.executable, str(emb / "hooks" / "planner_session_start.py")],
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                env=env,
                timeout=20,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            out_data = json.loads(res.stdout.strip())
            msg = out_data["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("PLUGIN_SYNCED|global->embedded|v2.20.0->v2.99.0", msg)
            self.assertEqual(json.loads((emb / "plugin.json").read_text(encoding="utf-8"))["version"], "2.99.0")
            # Pre-sync / reload ensures the updated plugin version is reflected immediately in the SAME SessionStart turn
            self.assertEqual(
                json.loads((repo / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))["plugin_version"],
                "2.99.0",
            )

    def test_c4_sync_excludes_perms_federation_and_tree_sha256(self) -> None:
        import stat
        import unittest.mock  # noqa: E402
        import self_evolve  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "standalone_src"
            dst = root / "embedded_dst"
            src.mkdir(parents=True)
            (src / ".github" / "workflows").mkdir(parents=True)
            (src / ".github" / "workflows" / "ReleasePlugin.yml").write_text("name: Release\n", encoding="utf-8")
            (src / "rules").mkdir(parents=True)
            (src / "skills" / "sota").mkdir(parents=True)
            (src / "scripts").mkdir(parents=True)
            (src / "plugin.json").write_text(json.dumps({"name": "dynamic-fractal-planner", "version": "2.21.0"}), encoding="utf-8")
            (src / "README.md").write_text("# Docs\n", encoding="utf-8")
            (src / "rules" / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
            (src / "skills" / "sota" / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
            (src / "install.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
            (src / "scripts" / "core.py").write_text("X = 1\n", encoding="utf-8")
            os.chmod(src / "README.md", 0o755)
            os.chmod(src / "rules" / "AGENTS.md", 0o755)
            os.chmod(src / "skills" / "sota" / "SKILL.md", 0o755)
            os.chmod(src / "install.sh", 0o644)

            self.assertTrue(self_evolve._is_rel_excluded(".github/workflows/ReleasePlugin.yml"))
            self_evolve._sync_plugin_tree(src, dst, snapshot_backup=False)
            self.assertFalse((dst / ".github").exists(), ".github must be excluded from synced plugin tree")
            self.assertTrue((dst / "rules" / "AGENTS.md").is_file())
            self.assertEqual(stat.S_IMODE((dst / "README.md").stat().st_mode) & 0o111, 0)
            self.assertEqual(stat.S_IMODE((dst / "rules" / "AGENTS.md").stat().st_mode) & 0o111, 0)
            self.assertEqual(stat.S_IMODE((dst / "skills" / "sota" / "SKILL.md").stat().st_mode) & 0o111, 0)
            self.assertTrue(bool((dst / "install.sh").stat().st_mode & 0o111), ".sh scripts must stay +x")

            # compute_plugin_tree_sha256 detects 1-byte canonical drift and ignores runtime/excluded files
            sha_fn = getattr(self_evolve, "compute_plugin_tree_sha256")
            r1 = sha_fn(dst)
            v1, h1 = r1 if isinstance(r1, tuple) else ("", r1)
            self.assertEqual(v1, "2.21.0")
            self.assertRegex(h1, r"^[0-9a-f]{64}$")
            self.assertEqual(sha_fn(dst), r1)
            (dst / ".metrics.jsonl").write_text('{"ev":"turn"}\n', encoding="utf-8")
            self.assertEqual(sha_fn(dst), r1)
            (dst / "scripts" / "core.py").write_text("X = 2\n", encoding="utf-8")
            r2 = sha_fn(dst)
            _, h2 = r2 if isinstance(r2, tuple) else ("", r2)
            self.assertNotEqual(h2, h1)

            # verify_universal.check_plugin_sync_parity compares (semver, tree_sha256) against mounted peers + standalone fallback
            peer = root / "peer_plugin"
            shutil.copytree(dst, peer)
            (peer / "scripts" / "core.py").write_text("X = 9\n", encoding="utf-8")
            repo_p = root / "host_repo"
            emb_p = repo_p / ".agents" / "plugins" / "dynamic-fractal-planner"
            shutil.copytree(dst, emb_p)
            (emb_p / ".agents" / "docs").mkdir(parents=True, exist_ok=True)
            (emb_p / ".agents" / "docs" / "EXTERNAL_AI_SYNC.md").write_text("### v2.21.0\n", encoding="utf-8")
            (emb_p / ".agents" / "docs" / "PROJECT_HISTORY.md").write_text("- v2.21.0\n", encoding="utf-8")

            warns_drift: list[str] = []
            verify_universal.check_plugin_sync_parity(
                repo_p,
                [".agents/plugins/dynamic-fractal-planner/scripts/core.py"],
                warns_drift,
                scan_all=True,
                global_dir=peer,
                sibling_dirs=[],
            )
            self.assertTrue(any("parity mismatch" in w for w in warns_drift), warns_drift)

            # Standalone inline fallback when self_evolve is unavailable
            with unittest.mock.patch.dict(sys.modules, {"self_evolve": None}):
                warns_fb: list[str] = []
                verify_universal.check_plugin_sync_parity(
                    repo_p,
                    [".agents/plugins/dynamic-fractal-planner/scripts/core.py"],
                    warns_fb,
                    scan_all=True,
                    global_dir=peer,
                    sibling_dirs=[],
                )
                self.assertTrue(any("parity mismatch" in w for w in warns_fb), warns_fb)

            # repo_federation preserves rules/AGENTS.md while excluding root AGENTS.md
            fed_candidates = [
                PLUGIN_ROOT.parents[2] / ".agents" / "agent" / "repo_federation.py" if len(PLUGIN_ROOT.parents) >= 3 else Path("/nonexistent"),
                PLUGIN_ROOT / ".agents" / "agent" / "repo_federation.py",
                Path("/tmp/cavern-federation/cavern/.agents/agent/repo_federation.py"),
            ]
            fed_path = next((p for p in fed_candidates if p.is_file()), None)
            if fed_path is not None:
                fed_mod = _load_mod(fed_path)
                self.assertTrue(fed_mod._is_excluded("AGENTS.md", ["AGENTS.md"]))
                self.assertFalse(fed_mod._is_excluded("rules/AGENTS.md", ["AGENTS.md"]))

                # Test generated Termux batch sync_global_plugin script preserves rules/AGENTS.md
                script_src = fed_mod._build_termux_batch_sync_script([{"alias": "fractal", "termuxPath": str(src), "branch": "main"}])
                ns: dict[str, Any] = {}
                exec(compile(script_src, "<batch_sync>", "exec"), ns)
                (src / "AGENTS.md").write_text("# Root AGENTS\n", encoding="utf-8")
                batch_dst = root / "batch_dst"
                batch_dst.mkdir()
                ns["sync_global_plugin"](src, batch_dst)
                self.assertTrue((batch_dst / "rules" / "AGENTS.md").is_file())
                self.assertFalse((batch_dst / "AGENTS.md").exists())
                self.assertFalse((batch_dst / ".github").exists())

    def test_c1_triage_bp_unification_and_match_threshold(self) -> None:
        import inspect  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            prof = {"schema_version": 5, "planner_mode": "lean", "blueprint": {"require_by_default": True, "tiered_formats": True}}
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof), encoding="utf-8")

            # 1) Sync vs feature disambiguation
            self.assertTrue(complexity_triage.detect_plugin_sync_intent("Atualiza o plugin no cavern"))
            self.assertFalse(
                complexity_triage.detect_plugin_sync_intent(
                    "Atualiza o plugin para adicionar novo hook de validação e refatorar triage"
                )
            )
            feat_tri = complexity_triage.analyze_prompt(
                "Atualiza o plugin para adicionar novo hook de validação e refatorar complexity_triage.py",
                workspace_root=repo,
            )
            self.assertFalse(feat_tri["plugin_sync_intent"])
            self.assertGreaterEqual(feat_tri["tier"], 1)

            if hasattr(complexity_triage, "classify_scope_and_tier"):
                fn = complexity_triage.classify_scope_and_tier
                sig = inspect.signature(fn)
                kw: dict[str, Any] = {}
                if "workspace_root" in sig.parameters:
                    kw["workspace_root"] = repo
                if "profile" in sig.parameters:
                    kw["profile"] = prof
                c_sync = fn("sync plugin", **kw)
                c_feat = fn("Atualiza o plugin para implementar novo hook e corrigir parser", **kw)
                self.assertTrue(c_sync.get("plugin_sync_intent"))
                self.assertFalse(c_feat.get("plugin_sync_intent"))

            # 2) "audit" must NOT clear read_only_block
            for ro_prompt in (
                "Read-only audit of the codebase without modifying any files",
                "Só analisa e faz uma auditoria sem alterar nada",
            ):
                ro_tri = complexity_triage.analyze_prompt(ro_prompt, workspace_root=repo)
                self.assertEqual(ro_tri["intent"], "read_only_analysis", ro_prompt)
                self.assertLessEqual(ro_tri["tier"], 1)
                self.assertFalse(ro_tri["blueprint_required_by_policy"])

            # 3) Triage <-> Blueprint format parity across T1/T2/T3
            for prompt in (
                "Fix timeout bug in cache loader",
                "Refactor audio pipeline across Core.cs, Engine.cs, View.cs, and Tests.cs",
                "Design cross-process NPU GPU spatial audio architecture across C# DSP, C++ NDK, JNI, and lifecycle",
            ):
                tri = complexity_triage.analyze_prompt(prompt, workspace_root=repo)
                bp_cls = blueprint_engine.classify_blueprint_request(prompt, profile=prof)
                self.assertEqual(tri["recommended_blueprint_format"], bp_cls["recommended_format"], prompt)
                self.assertEqual(f"T{tri['tier']}", bp_cls["risk_tier"], prompt)

            # 4) match_blueprints ratio >= 0.40 & ignores archived/done blueprints
            bp_act = repo / ".agents" / "docs" / "blueprints" / "BP_AUDIO_SPATIAL_CORTEX.md"
            bp_act.write_text(
                "BP_META|id=BP_AUDIO_SPATIAL_CORTEX|format=full|domain_vec=dsp-hw:1.00,software:0.80|door=1-way|tier=T3|status=ACTIVE\n"
                "VALUE|Spatial audio cortex pipeline dsp tuning\n",
                encoding="utf-8",
            )
            bp_done = repo / ".agents" / "docs" / "blueprints" / "BP_LEGACY_SYNC.md"
            bp_done.write_text(
                "BP_META|id=BP_LEGACY_SYNC|format=mini|domain_vec=software:1.00|door=2-way|tier=T1|status=DONE\n"
                "VALUE|Legacy sync tool refactor\n",
                encoding="utf-8",
            )
            low_match = blueprint_engine.match_blueprints(
                "Add authentication middleware header timeout handler for audio websocket", repo, profile=prof
            )
            self.assertEqual(low_match["action"], "CREATE", low_match)

            done_match = blueprint_engine.match_blueprints("Legacy sync tool refactor", repo, profile=prof)
            self.assertEqual(done_match["matches"], [], done_match)

            hi_match = blueprint_engine.match_blueprints("Enhance audio spatial cortex dsp", repo, profile=prof)
            self.assertEqual(hi_match["action"], "AMEND", hi_match)
            self.assertEqual((hi_match.get("top_match") or {}).get("id"), "BP_AUDIO_SPATIAL_CORTEX")

    def test_c2_shlex_ship_gates_verifiable_paths_and_doc_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            (repo / ".agents" / "qa").mkdir(parents=True)
            (repo / ".agents" / "plugins" / "dynamic-fractal-planner" / "rules").mkdir(parents=True)
            (repo / ".agents" / "preview").mkdir(parents=True)
            (repo / ".github" / "workflows").mkdir(parents=True)
            (repo / "node_modules" / "pkg").mkdir(parents=True)
            (repo / "src").mkdir()
            (repo / "package.json").write_text('{"name":"c2"}\n', encoding="utf-8")
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "planner_mode": "lean",
                        "code_path_prefixes": ["Cavern/"],
                        "code_extensions": [".cs", ".csproj"],
                        "build_extensions": [".cs", ".csproj"],
                        "build_rules": [{"label": "cs", "command": "echo build", "trigger_extensions": [".cs"]}],
                    }
                ),
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(planner_state.EXTRA_REQUESTS_TEMPLATE, encoding="utf-8")

            # 1) shlex command guard: wc/grep/cat/echo/py_compile untouched; python3 -B rewritten to --fast
            def run_cg(cmd: str, env_x: dict[str, str] | None = None) -> dict[str, Any]:
                ex = {"PLANNER_SKIP_DNS_CHECK": "1"}
                if env_x:
                    ex.update(env_x)
                rc, err, parsed = run_hook(
                    "planner_guard_command.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
                    },
                    env_extra=ex,
                )
                self.assertEqual(rc, 0, err)
                return parsed

            for untouched in (
                "wc -l .agents/plugins/dynamic-fractal-planner/tests/run_plugin_tests.py",
                "grep -n TestW56_1 tests/run_plugin_tests.py",
                "cat tests/run_plugin_tests.py",
                'echo "python3 tests/run_plugin_tests.py"',
                "python3 -m py_compile tests/run_plugin_tests.py",
            ):
                res_u = run_cg(untouched)
                self.assertEqual(res_u["decision"], "allow", untouched)
                self.assertNotIn("overwrite", res_u, untouched)

            rw_py = run_cg("ENV=1 env -u X python3 -B tests/run_plugin_tests.py 2>&1")
            self.assertEqual(rw_py["decision"], "allow")
            rw_cmd = rw_py.get("overwrite", {}).get("CommandLine", "")
            self.assertIn("tests/run_plugin_tests.py --fast 2>&1", rw_cmd)

            rw_chain = run_cg("wc -l tests/run_plugin_tests.py && python3 -B tests/run_plugin_tests.py")
            self.assertIn("wc -l tests/run_plugin_tests.py && python3 -B tests/run_plugin_tests.py --fast", rw_chain.get("overwrite", {}).get("CommandLine", ""))

            # 2) Gitless AI Studio fallback: intercept all ship entrypoints without calling git
            fake_bin = repo / ".fake_bin"
            fake_bin.mkdir()
            git_called_marker = repo / ".git_was_called"
            fake_git = fake_bin / "git"
            fake_git.write_text(f"#!/usr/bin/env bash\ntouch {git_called_marker}\nexit 99\n", encoding="utf-8")
            os.chmod(fake_git, 0o755)
            gitless_env = {"PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", "PLANNER_SKIP_DNS_CHECK": "1"}

            hs_file = Path(art) / "scratch" / ".hook_state.json"
            hs_file.parent.mkdir(parents=True, exist_ok=True)
            hs_file.write_text(json.dumps({"needs_verify": True}), encoding="utf-8")
            for ship_cmd in (
                'python3 -B .agents/scripts/omni_agent.py ship --commit "test"',
                'python3 -B .agents/scripts/omni_agent.py push-workspace --commit "test"',
                'python3 -B .agents/agent/github_direct.py push --commit "test"',
                "python3 -B .agents/plugins/dynamic-fractal-planner/scripts/plan_tool.py evolve sync-all --apply --push",
            ):
                d_nv = run_cg(ship_cmd, env_x=gitless_env)
                self.assertEqual(d_nv["decision"], "deny", ship_cmd)
                self.assertIn("needs_verify", d_nv["reason"], ship_cmd)
            self.assertFalse(git_called_marker.exists(), "gitless fallback must NOT call git")

            # Clear needs_verify -> dry-run sync-all allowed, pending EXTRA_REQUESTS blocks all ship entrypoints
            hs_file.write_text(json.dumps({"needs_verify": False}), encoding="utf-8")
            self.assertEqual(
                run_cg("python3 -B .agents/plugins/dynamic-fractal-planner/scripts/plan_tool.py evolve sync-all --apply", env_x=gitless_env)["decision"],
                "allow",
            )
            self.assertEqual(run_cg('echo "omni_agent.py ship"', env_x=gitless_env)["decision"], "allow")
            self.assertEqual(run_cg('python3 -B .agents/scripts/omni_agent.py ship --commit "ok"', env_x=gitless_env)["decision"], "allow")

            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Queue\n\n## Pending Extra Requests\n- REQ|c2 -> fix ship gate\n\n## Completed Requests\n(None)\n",
                encoding="utf-8",
            )
            for ship_cmd in (
                'python3 -B .agents/scripts/omni_agent.py ship --commit "test"',
                'python3 -B .agents/agent/github_direct.py push --commit "test"',
                "python3 -B .agents/plugins/dynamic-fractal-planner/scripts/plan_tool.py evolve sync-all --apply --push",
            ):
                d_ex = run_cg(ship_cmd, env_x=gitless_env)
                self.assertEqual(d_ex["decision"], "deny", ship_cmd)
                self.assertIn("Pending extra requests", d_ex["reason"], ship_cmd)
            self.assertFalse(git_called_marker.exists())

            # 3) is_verifiable_path & fast doc tracking without triggering heavy C# builds
            prof = planner_state.load_project_profile(repo)
            for vp in (
                ".agents/docs/blueprints/BP_C2_TEST.md",
                ".agents/docs/HANDOFF.md",
                ".agents/qa/regression_contracts.json",
                ".github/workflows/BuildAndroid.yml",
                ".agents/plugins/dynamic-fractal-planner/rules/AGENTS.md",
                ".agents/preview/dashboard.mjs",
                "src/worker.js",
                "package.json",
            ):
                fp = repo / vp
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("// stub\n", encoding="utf-8")
                self.assertTrue(planner_state.is_verifiable_path(str(fp), repo, prof), vp)
            nm = repo / "node_modules" / "pkg" / "index.js"
            nm.write_text("// dep\n", encoding="utf-8")
            self.assertFalse(planner_state.is_verifiable_path(str(nm), repo, prof))
            self.assertFalse(planner_state.is_build_relevant_path(str(repo / ".agents/docs/blueprints/BP_C2_TEST.md"), repo, prof))
            self.assertFalse(planner_state.is_build_relevant_path(str(repo / ".agents/preview/dashboard.mjs"), repo, prof))

            bp_file = repo / ".agents" / "docs" / "blueprints" / "BP_C2_TEST.md"
            bp_file.write_text("BP_META|id=BP_C2_TEST|format=mini|domain_vec=software:1.00|door=2-way|tier=T1|status=ACTIVE\n", encoding="utf-8")
            _, _, fg_bp = run_hook(
                "planner_guard_files.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "toolCall": {"name": "edit_file", "args": {"Path": str(bp_file), "Target": "ACTIVE", "Replacement": "ACTIVE"}}},
            )
            self.assertEqual(fg_bp["decision"], "allow")
            run_hook(
                "planner_post_tool.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "toolCall": {"name": "edit_file", "args": {"Path": str(bp_file)}}},
            )
            hs_doc = json.loads(hs_file.read_text(encoding="utf-8"))
            self.assertIn(".agents/docs/blueprints/BP_C2_TEST.md", hs_doc.get("doc_files_edited") or [])
            self.assertTrue(hs_doc.get("needs_verify"))
            self.assertTrue(hs_doc.get("doc_verify_only"))
            self.assertFalse(hs_doc.get("needs_build"))

            # 4) Doc compaction exemption vs blanking/code protection
            comp_doc = repo / ".agents" / "docs" / "PROJECT_HISTORY.md"
            comp_doc.write_text("\n".join(f"- entry {i}" for i in range(180)) + "\n", encoding="utf-8")
            _, _, fg_comp = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {
                        "name": "write_file",
                        "args": {"Path": str(comp_doc), "Content": "# Project History\n\n- 2026-11-27|compacted older entries\n- archived: 170 lines\n"},
                    },
                },
            )
            self.assertEqual(fg_comp["decision"], "allow")

            _, _, fg_blank = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "write_file", "args": {"Path": str(comp_doc), "Content": ""}},
                },
            )
            self.assertEqual(fg_blank["decision"], "force_ask")

            cl_file = repo / "CHANGELOG.md"
            cl_file.write_text("\n".join(f"- v{i}" for i in range(170)) + "\n", encoding="utf-8")
            _, _, fg_cl = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "write_file", "args": {"Path": str(cl_file), "Content": "# Changelog\n\n- v2.21.0|compacted release summary\n"}},
                },
            )
            self.assertEqual(fg_cl["decision"], "allow")

            # 5) verify_wiring re-exports stay intact
            import verify_wiring  # noqa: E402
            for sym_name in ("check_orphan_calls", "check_forward_wiring", "check_balanced_brackets", "_scan_brace_if_else", "ORPHAN_CHECK_EXTS"):
                self.assertIs(getattr(verify_universal, sym_name), getattr(verify_wiring, sym_name), sym_name)

    def test_live_diagnostics_mocked_cloudflare_and_github(self) -> None:
        import hashlib  # noqa: E402
        import unittest.mock  # noqa: E402
        import urllib.error  # noqa: E402
        import live_diagnostics  # noqa: E402

        raw_secret = "AB" * 32
        norm = live_diagnostics.normalize_pair_secret_hex(f"CAVPAIR-{raw_secret}")
        self.assertEqual(norm, "ab" * 32)
        headers = live_diagnostics.derive_telemetry_headers(raw_secret)
        self.assertEqual(headers["X-Device-Hash"], hashlib.sha256(f"wake-channel-v2:{norm}".encode()).hexdigest())
        self.assertEqual(headers["X-Telemetry-Key"], hashlib.sha256(f"telemetry-access-v3:{norm}".encode()).hexdigest())
        with self.assertRaises(ValueError):
            live_diagnostics.normalize_pair_secret_hex("too-short")

        bad_code, bad_res = live_diagnostics.fetch_cloudflare_telemetry("http://insecure.example", norm)
        self.assertEqual(bad_code, 0)
        self.assertFalse(bad_res["ok"])

        seen_reqs: list[tuple[str, dict[str, str]]] = []

        class _FakeResp:
            def __init__(self, status: int, body: str) -> None:
                self.status = status
                self._body = body.encode("utf-8")

            def read(self) -> bytes:
                return self._body

            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: Any) -> bool:
                return False

        def _fake_urlopen(req: Any, timeout: int = 15) -> _FakeResp:
            url = req.full_url
            hdrs = {k.lower(): v for k, v in req.header_items()}
            seen_reqs.append((url, hdrs))
            if "/v1/telemetry/latest" in url:
                return _FakeResp(
                    200,
                    json.dumps(
                        {
                            "ok": True,
                            "meta": {"uploadedAtUtc": "2026-11-27T12:00:00Z", "trigger": "manual", "appVersion": "2.9.82", "verdict": "PASS"},
                            "artifacts": {
                                "selfcheck_md": "# SelfCheck OK",
                                "summary": '{"errors":0}',
                                "log": "2026-11-27 [INFO] boot\n2026-11-27 [ERROR] Audio underrun",
                            },
                        }
                    ),
                )
            if "/commits/diagnostics" in url:
                return _FakeResp(200, json.dumps({"sha": "deadbeef1234", "commit": {"committer": {"date": "2026-11-27"}, "message": "ci diag"}}))
            if "/actions/runs" in url:
                return _FakeResp(200, json.dumps({"workflow_runs": [{"name": "CI", "status": "completed", "conclusion": "failure", "head_sha": "cafe1234", "created_at": "2026-11-27"}]}))
            if "ci/latest-build-diagnostics.md" in url:
                return _FakeResp(200, "error CS0103: missing symbol")
            if "ci/latest-learned-lessons.md" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"not found"))
            return _FakeResp(404, "not found")

        with unittest.mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            rc_missing = live_diagnostics.main(["--cloudflare", "--repo", "o/r"])
            self.assertEqual(rc_missing, 2)

            with _patched_env({}) as (out_buf, _):
                rc = live_diagnostics.main(
                    [
                        "--repo", "owner/repo",
                        "--all", "--errors-only",
                        "--cloudflare",
                        "--relay-url", "https://hub.example.workers.dev",
                        "--pair-secret", raw_secret,
                    ]
                )
            self.assertEqual(rc, 0)
            stdout_txt = out_buf.getvalue()
            self.assertIn("deadbeef", stdout_txt)
            self.assertIn("conclusion=failure", stdout_txt)
            self.assertIn("error CS0103: missing symbol", stdout_txt)
            self.assertIn("[HTTP 404]", stdout_txt)
            self.assertIn("[ERROR] Audio underrun", stdout_txt)
            self.assertNotIn("[INFO] boot", stdout_txt)
            cf_req_hdrs = next(h for u, h in seen_reqs if "/v1/telemetry/latest" in u)
            self.assertEqual(cf_req_hdrs.get("x-device-hash"), headers["X-Device-Hash"])
            self.assertEqual(cf_req_hdrs.get("x-telemetry-key"), headers["X-Telemetry-Key"])

    def test_error_learner_timelessness_and_auto_learn(self) -> None:
        import error_learner as el  # noqa: E402

        # Also validate live host BUILD_LESSONS.md when embedded inside a host repo
        if len(PLUGIN_ROOT.parents) >= 3 and PLUGIN_ROOT.parent.name == "plugins" and PLUGIN_ROOT.parents[1].name == ".agents":
            host_lessons = PLUGIN_ROOT.parents[2] / ".agents" / "docs" / "BUILD_LESSONS.md"
            if host_lessons.is_file():
                ok_host, errs_host = el.audit_lessons_file(host_lessons)
                self.assertTrue(ok_host, f"Host BUILD_LESSONS.md audit failed: {errs_host}")
                self.assertGreaterEqual(len(el.parse_lessons(host_lessons.read_text(encoding="utf-8"))), 16)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            lessons_file = tmp / "BUILD_LESSONS.md"
            lessons_file.write_text(self._SAMPLE_BUILD_LESSONS, encoding="utf-8")
            ok_s, errs_s = el.audit_lessons_file(lessons_file)
            self.assertTrue(ok_s, errs_s)
            lessons = el.parse_lessons(lessons_file.read_text(encoding="utf-8"))

            sample_ci_json = {
                "errorsByLayer": {
                    "04_CavernizeAndroid": [
                        "CavernSamples/CavernizeAndroid/Services/SelfDiagnosticEngine.cs(12,1): error CS0103: The name 'SpatialProgramMetadata' does not exist in the current context",
                        "CavernSamples/CavernizeAndroid/Services/SelfDiagnosticEngine.cs(22,1): error CS0117: 'AndroidStrings' does not contain a definition for 'Current'",
                        "CavernSamples/CavernizeAndroid/Services/SelfDiagnosticEngine.cs(33,1): error CS0104: 'Stream' is an ambiguous reference between 'Android.Media.Stream' and 'System.IO.Stream'",
                    ]
                },
                "warningsByLayer": {
                    "02_Cavern.Format": [
                        "Cavern.Format/Decoders/IamfDecoder.cs(10,5): warning CS1591: Missing XML comment for publicly visible type or member",
                    ],
                    "04_CavernizeAndroid": [
                        "CavernSamples/CavernizeAndroid/MainActivity.cs(705,13): warning CA1422: 'Window.SetDecorFitsSystemWindows(bool)' is obsoleted on: 'android' 35.0 and later.",
                        "CavernSamples/CavernizeAndroid/MainActivity.PlayerMusicTab.cs(4919,52): warning CA1416: 'WindowInsets.GetInsets(int)' is only supported on: 'android' 30.0 and later.",
                        "CavernSamples/CavernizeAndroid/Services/MediaServiceUtils.cs(65,121): warning CS0419: Ambiguous reference in cref attribute: 'TimeSpan.TryParse'.",
                        "Microsoft.Android.Sdk.Tooling.targets(72,5): warning XA1006: The TargetFrameworkVersion (Android API level 37) is higher than the targetSdkVersion (35).",
                        "NativeLibs/arm64-v8a/libffmpeg.so : warning XA4301: APK already contains the item lib/arm64-v8a/libffmpeg.so; ignoring.",
                    ],
                },
            }
            res_known = el.analyze_diagnostics(el.load_diagnostics_from_ci_json(sample_ci_json), lessons)
            self.assertEqual(len(res_known.new_candidates), 0, res_known.new_candidates)
            self.assertEqual(len(res_known.skipped_transient), 0)
            for bid in ("BL-001", "BL-002", "BL-003", "BL-004", "BL-006", "BL-008", "BL-010"):
                self.assertIn(bid, res_known.known_matches)

            raw_transient = "\n".join(
                [
                    "error NU1301: Unable to load the service index for source https://api.nuget.org/v3/index.json.",
                    "error MSB3021: Unable to copy file because it is being used by another process.",
                    "error: HTTP 503 Service Unavailable timed out",
                    "::warning::No space left on device",
                ]
            )
            res_tr = el.analyze_diagnostics(el.load_diagnostics_from_log_text(raw_transient), lessons)
            self.assertEqual(len(res_tr.new_candidates), 0)
            self.assertGreaterEqual(len(res_tr.skipped_transient), 3)

            for bad_txt in (
                "Always upgrade to Android 17 API 37 immediately.",
                "Target net11.0-android and .NET 11 in all projects.",
                "Use actions/setup-java@v5 with Java 21 on ubuntu-24.04.",
                "Pin libusb 1.0.27 and NDK r27 as of 2026.",
            ):
                self.assertTrue(el.lint_timelessness(bad_txt), bad_txt)
            for good_txt in (
                "Check live official Android & .NET Android docs for the current non-obsolete API replacement.",
                "Keep `<TargetFramework>` aligned w/ the active SDK installed in CI; verify `CS0104` / `CA1416`.",
                'Use `OperatingSystem.IsAndroidVersionAtLeast(N)` or `[SupportedOSPlatform("androidN.0")]`.',
                "Zero Fake DSP: follow ISO 226 / ITU-R BS.1770 / 16 KB ELF standards; keep C# 8.0 in `netstandard2.1`.",
            ):
                self.assertEqual(el.lint_timelessness(good_txt), [], good_txt)

            ci_json = tmp / "diag.json"
            ci_json.write_text(
                json.dumps(
                    {
                        "errorsByLayer": {
                            "04_CavernizeAndroid": [
                                "CavernSamples/CavernizeAndroid/Services/Foo.cs(42,9): error IL2026: Members annotated with RequiresUnreferencedCode break on net14.0-android and Android 42.0 and later [CavernizeAndroid.csproj]",
                            ]
                        },
                        "warningsByLayer": {
                            "03_Cavernize.Logic": [
                                "CavernSamples/Reusable/Cavernize.Logic/Bar.cs(18,5): warning CA1861: Prefer static readonly arrays for constant arguments on .NET 14 [Cavernize.Logic.csproj]",
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(el.main(["--lessons-file", str(lessons_file), "--from-ci-json", str(ci_json), "--apply"]), 0)
            after_1 = lessons_file.read_text(encoding="utf-8")
            self.assertIn("IL2026", after_1)
            self.assertIn("CA1861", after_1)
            self.assertNotIn("net14.0-android", after_1)
            self.assertNotIn("Android 42.0", after_1)
            self.assertNotIn(".NET 14", after_1)
            self.assertTrue(el.audit_lessons_file(lessons_file)[0])
            self.assertEqual(el.main(["--lessons-file", str(lessons_file), "--from-ci-json", str(ci_json), "--apply"]), 0)
            self.assertEqual(lessons_file.read_text(encoding="utf-8"), after_1)

            self.assertNotEqual(
                el.main(
                    [
                        "--lessons-file", str(lessons_file), "--record",
                        "--title", "Upgrade to Android 18", "--codes", "XA9999",
                        "--root-cause", "Older API fails on Android 18.",
                        "--rule", "Always target API 38 with actions/setup-java@v6.",
                        "--lookup", "Check docs.", "--apply",
                    ]
                ),
                0,
            )
            self.assertEqual(
                el.main(
                    [
                        "--lessons-file", str(lessons_file), "--record",
                        "--title", "Dynamic ABI Manifest Filter Hygiene", "--category", "android-packaging",
                        "--codes", "XA9998",
                        "--root-cause", "Mismatched ABI filters drop native libraries during APK packaging.",
                        "--rule", "Keep native library ABI folders aligned w/ `<RuntimeIdentifiers>` in `.csproj`.",
                        "--lookup", "Check current `.NET Android` ABI packaging docs && CI APK entry verifier.",
                        "--apply",
                    ]
                ),
                0,
            )
            self.assertTrue(el.audit_lessons_file(lessons_file)[0])
            self.assertIn("XA9998", lessons_file.read_text(encoding="utf-8"))


class TestW56_2_ZeroStaticCoherence(unittest.TestCase):
    """Regression suite for W56.2 (DFP v2.22.0): Coherence Engine, domains.json, @verify_check, safe hooks."""

    def test_coherence_engine_read_only_latency_sync_and_deprecations(self) -> None:
        import coherence_engine  # noqa: E402

        eng_lines = len((PLUGIN_ROOT / "scripts" / "coherence_engine.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(eng_lines, 450, f"coherence_engine.py exceeds 450L cap: {eng_lines}L")
        self.assertLess(len((PLUGIN_ROOT / "scripts" / "verify_universal.py").read_text(encoding="utf-8").splitlines()), 1500)
        self.assertLess(len((PLUGIN_ROOT / "scripts" / "blueprint_engine.py").read_text(encoding="utf-8").splitlines()), 1500)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "scripts").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "plugin_version": "2.22.0"}),
                encoding="utf-8",
            )
            (repo / ".agents" / "host_matrix.json").write_text(
                json.dumps({"schema": 1, "strict_coverage": True, "entries": []}),
                encoding="utf-8",
            )
            onb = repo / ".agents" / "docs" / "EXTERNAL_AI_ONBOARDING.md"
            onb.write_text(
                "# Onboarding\n<!--AUTO:START:cavern-ecosystem-ssot:sha256=000000000000-->\nstale\n<!--AUTO:END:cavern-ecosystem-ssot-->\n",
                encoding="utf-8",
            )

            # 1) Read-only check detects AUTO drift without mutating any files
            before_mtimes = {str(p): p.stat().st_mtime_ns for p in repo.rglob("*") if p.is_file()}
            chk_drift = coherence_engine.run_coherence_check(repo, local_only=True)
            after_mtimes = {str(p): p.stat().st_mtime_ns for p in repo.rglob("*") if p.is_file()}
            self.assertEqual(before_mtimes, after_mtimes, "run_coherence_check MUST be strictly read-only")
            self.assertFalse(chk_drift["ok"])
            self.assertTrue(any("AUTO doc drift" in f for f in chk_drift["fails"]), chk_drift["fails"])
            self.assertLess(chk_drift["elapsed_ms"], 200.0)

            # 2) sync stamps SHA-256 on AUTO block & generates <=150L COHERENCE_HUB.md
            s_res = coherence_engine.sync_coherence(repo, docs=True, hub=True, local_only=True)
            self.assertTrue(s_res["ok"])
            self.assertIn(".agents/docs/COHERENCE_HUB.md", s_res["touched"])
            hub_path = repo / ".agents" / "docs" / "COHERENCE_HUB.md"
            self.assertTrue(hub_path.is_file())
            self.assertLessEqual(len(hub_path.read_text(encoding="utf-8").splitlines()), 150)

            chk_ok = coherence_engine.run_coherence_check(repo, local_only=True)
            self.assertTrue(chk_ok["ok"], chk_ok)
            self.assertLess(chk_ok["elapsed_ms"], 200.0)

            # 3) TOMBSTONE file presence fails coherence check
            zombie = repo / ".agents" / "scripts" / "live_phone_bridge.py"
            zombie.write_text("# legacy\n", encoding="utf-8")
            chk_tomb = coherence_engine.run_coherence_check(repo, local_only=True)
            self.assertFalse(chk_tomb["ok"])
            self.assertTrue(any("TOMBSTONE" in f for f in chk_tomb["fails"]), chk_tomb["fails"])
            zombie.unlink()

            # 4) deprecate_surface enforces owner + expires_ver + valid stage & expired WARN surfaces warning
            with self.assertRaises(ValueError):
                coherence_engine.deprecate_surface(
                    repo, dep_id="x", stage="WARN", path="cli:old", replacement="cli:new", owner="", expires_ver="2.24.0"
                )
            with self.assertRaises(ValueError):
                coherence_engine.deprecate_surface(
                    repo, dep_id="x", stage="BAD", path="cli:old", replacement="cli:new", owner="dfp", expires_ver="2.24.0"
                )
            dep_res = coherence_engine.deprecate_surface(
                repo,
                dep_id="expired-cli",
                stage="WARN",
                path="cli:old_cmd",
                replacement="cli:new_cmd",
                owner="dfp",
                expires_ver="2.20.0",
                apply=True,
            )
            self.assertTrue(dep_res["applied"])
            chk_exp = coherence_engine.run_coherence_check(repo, local_only=True)
            self.assertTrue(chk_exp["ok"])
            self.assertTrue(any("expired-cli" in w for w in chk_exp["warns"]), chk_exp["warns"])

            # 5) SessionStart digest <= 40 chars
            digest = coherence_engine.format_session_start_digest(repo)
            self.assertLessEqual(len(digest), 40, digest)
            self.assertTrue(digest.startswith("COHERENCE|"), digest)

    def test_domains_json_ssot_and_verify_check_decorator_registry(self) -> None:
        import plan_tool  # noqa: E402

        dom_path = PLUGIN_ROOT / "scripts" / "domains.json"
        self.assertTrue(dom_path.is_file())
        dom_data = json.loads(dom_path.read_text(encoding="utf-8"))
        self.assertEqual(set(dom_data["triage_domains"].keys()), set(complexity_triage.UNIVERSAL_DOMAINS.keys()))
        self.assertEqual(set(dom_data["blueprint_domains"].keys()), set(blueprint_engine.DOMAIN_PROFILES.keys()))
        for dk in dom_data["triage_domains"]:
            self.assertIn(dk, plan_tool.UNIVERSAL_CHECKLISTS)
        for mod_id in dom_data["default_module_steps"]:
            self.assertIn(mod_id, plan_tool.DEFAULT_MODULE_STEPS)

        # @verify_check decorator registry replaces hardcoded calls (>=19 checks incl. coherence_local)
        self.assertGreaterEqual(len(verify_universal.VERIFY_CHECKS), 19)
        v_ids = {c["id"] for c in verify_universal.VERIFY_CHECKS}
        self.assertIn("coherence_local", v_ids)
        self.assertIn("host_matrix_coverage", v_ids)
        self.assertIn("adversarial_qa_contracts", v_ids)

    def test_pure_migrate_profile_wiring_and_host_live_probing(self) -> None:
        import blueprint_hub  # noqa: E402
        import host_context  # noqa: E402
        import planner_state  # noqa: E402
        import schema_migrations  # noqa: E402

        # 1) Pure migrate_profile across all v1..v4 fixtures (never mutates input dict)
        fixtures_dir = PLUGIN_ROOT / "tests" / "fixtures"
        for fx in sorted(fixtures_dir.glob("profile_v*.json")):
            raw = json.loads(fx.read_text(encoding="utf-8"))
            snap = json.dumps(raw, sort_keys=True)
            migrated, ver, _warns = schema_migrations.migrate_profile(raw)
            self.assertEqual(json.dumps(raw, sort_keys=True), snap, f"migrate_profile mutated input for {fx.name}")
            self.assertEqual(ver, schema_migrations.CURRENT_SCHEMA_VERSION)
            self.assertEqual(migrated["schema_version"], schema_migrations.CURRENT_SCHEMA_VERSION)

        # 2) blueprint_hub._load_profile_if_none migrates legacy v1 profile cleanly
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 1, "project_name": "legacy-app"}),
                encoding="utf-8",
            )
            loaded = blueprint_hub._load_profile_if_none(repo, None)
            self.assertEqual(loaded.get("schema_version"), schema_migrations.CURRENT_SCHEMA_VERSION)
            self.assertIn("delegation", loaded)

            # 3) bootstrap_workspace produces schema_version=5 profile and strict_coverage host_matrix
            repo2 = repo / "boot_repo"
            repo2.mkdir()
            created_boot, _skipped_boot = planner_state.bootstrap_workspace(repo2, embed_plugin=False)
            self.assertIn(".agents/planner_profile.json", created_boot)
            prof2 = json.loads((repo2 / ".agents" / "planner_profile.json").read_text(encoding="utf-8"))
            self.assertEqual(prof2.get("schema_version"), schema_migrations.CURRENT_SCHEMA_VERSION)

            # 4) host_context live capability probing & strict_coverage template
            h_info = host_context.detect_host(repo2, env={})
            self.assertIn("has_git_cli", h_info["capabilities"])
            self.assertIn("has_gh_cli", h_info["capabilities"])
            reg = host_context.register_tool_entry(repo2, ".agents/scripts/demo.py", apply=True)
            self.assertTrue(reg["applied"])
            hm = json.loads((repo2 / ".agents" / "host_matrix.json").read_text(encoding="utf-8"))
            self.assertTrue(hm.get("strict_coverage"))
            self.assertNotIn("recover", json.dumps(hm))

    def test_safe_blueprint_first_and_qa_stop_hook_gates(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            (repo / ".agents" / "qa").mkdir(parents=True)
            (repo / "src").mkdir(parents=True)
            (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "planner_mode": "lean",
                        "blueprint": {
                            "dir": ".agents/docs/blueprints",
                            "require_by_default": True,
                            "default_min_tier": 1,
                            "enforce_hook": "force_ask",
                        },
                        "adversarial_qa": {
                            "enabled": True,
                            "contracts_file": ".agents/qa/regression_contracts.json",
                            "enforce_stop_contracts": True,
                        },
                    }
                ),
                encoding="utf-8",
            )
            hook_state_p = Path(art) / "scratch" / ".hook_state.json"
            hook_state_p.parent.mkdir(parents=True, exist_ok=True)
            hook_state_p.write_text(
                json.dumps({"eco_mode": False, "triage": {"tier": 2, "blueprint_opt_out": False, "intent": "code"}}),
                encoding="utf-8",
            )

            # 1) Non-exempt T2 code edit w/ 0 active blueprints triggers force_ask once
            rc1, err1, res1 = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(repo / "src" / "app.py"), "ReplacementContent": "x = 2\n"}},
                },
            )
            self.assertEqual(rc1, 0, err1)
            self.assertEqual(res1["decision"], "force_ask")
            self.assertIn("BLUEPRINT_FIRST", res1["reason"])

            # 2) Docs edit is always exempt (even with fresh hook_state)
            hook_state_p.write_text(json.dumps({"eco_mode": False, "triage": {"tier": 2}}), encoding="utf-8")
            rc2, err2, res2 = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "write_to_file", "args": {"TargetFile": str(repo / ".agents" / "docs" / "NOTES.md"), "CodeContent": "# note\n"}},
                },
            )
            self.assertEqual(rc2, 0, err2)
            self.assertEqual(res2["decision"], "allow")

            # 3) T0, eco_mode, blueprint_opt_out, & plugin_sync_fastpath all stay allow
            for st_case in (
                {"triage": {"tier": 0}},
                {"eco_mode": True, "triage": {"tier": 2}},
                {"triage": {"tier": 2, "blueprint_opt_out": True}},
                {"triage": {"tier": 2, "is_plugin_sync_fastpath": True}},
            ):
                hook_state_p.write_text(json.dumps(st_case), encoding="utf-8")
                rc_ex, err_ex, res_ex = run_hook(
                    "planner_guard_files.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(repo / "src" / "app.py"), "ReplacementContent": "x = 3\n"}},
                    },
                )
                self.assertEqual(rc_ex, 0, err_ex)
                self.assertEqual(res_ex["decision"], "allow", st_case)

            # 4) Active blueprint present -> allow
            (repo / ".agents" / "docs" / "blueprints" / "BP_TEST.md").write_text(
                "# Test\nBP_META|id=BP_TEST|status=ACTIVE|tier=T2|door=2-way\n",
                encoding="utf-8",
            )
            hook_state_p.write_text(json.dumps({"eco_mode": False, "triage": {"tier": 2}}), encoding="utf-8")
            rc_bp, err_bp, res_bp = run_hook(
                "planner_guard_files.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "replace_file_content", "args": {"TargetFile": str(repo / "src" / "app.py"), "ReplacementContent": "x = 4\n"}},
                },
            )
            self.assertEqual(rc_bp, 0, err_bp)
            self.assertEqual(res_bp["decision"], "allow")

            # 5) QA_GATE stop hook catches failing offline frozen contract on edited code (and skips in eco_mode)
            (repo / ".agents" / "qa" / "regression_contracts.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "contracts": [
                            {
                                "id": "REG-TEST-001",
                                "status": "frozen",
                                "bug_ref": "BUG-1",
                                "title": "Must contain sentinel",
                                "severity": "critical",
                                "offline_checks": [
                                    {
                                        "type": "file_contains_regex",
                                        "path": "src/app.py",
                                        "regex": "SENTINEL_REQUIRED",
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            hook_state_p.write_text(
                json.dumps({"code_files_edited": ["src/app.py"], "eco_mode": False}),
                encoding="utf-8",
            )
            rc_stop, err_stop, res_stop = run_hook(
                "planner_stop.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art},
            )
            self.assertEqual(rc_stop, 0, err_stop)
            self.assertEqual(res_stop.get("decision"), "continue", res_stop)
            self.assertIn("QA_GATE", res_stop.get("reason", ""))

            hook_state_p.write_text(
                json.dumps({"code_files_edited": ["src/app.py"], "eco_mode": True}),
                encoding="utf-8",
            )
            rc_eco, err_eco, res_eco = run_hook(
                "planner_stop.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art},
            )
            self.assertEqual(rc_eco, 0, err_eco)
            self.assertEqual(res_eco, {})

            # SessionStart includes <=40c COHERENCE| digest and stays <1800c
            rc_ss, err_ss, res_ss = run_hook(
                "planner_session_start.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art},
            )
            self.assertEqual(rc_ss, 0, err_ss)
            ss_msg = res_ss["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("COHERENCE|", ss_msg)
            self.assertLess(len(ss_msg), 1800)


class TestW56_3_ReflexiveMetaGovernance(unittest.TestCase):
    def test_t0_mutation_canary_and_zero_hit_safety_survival(self) -> None:
        import meta_governance  # noqa: E402

        canary = meta_governance.run_t0_mutation_canary(PLUGIN_ROOT)
        self.assertTrue(canary["ok"], canary)
        self.assertEqual(canary["kill_rate"], 1.0)
        self.assertEqual(canary["fails"], 0)
        self.assertGreaterEqual(canary["total"], 6)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "src").mkdir()
            (repo / "src" / "live_mod.py").write_text("def active_symbol():\n    return 1\n", encoding="utf-8")
            metrics_p = repo / ".metrics.jsonl"
            rows = [
                # T0 zero-hit rule w/ extreme FP & missing target -> MUST NEVER be proposed for pruning
                {"ts": 1000, "ev": "rule_obs", "rule": "secrets_and_conflicts", "tier": "T0", "hits": 0, "fp_overrides": 25, "epoch": "e1", "target": "src/missing.py:gone"},
                {"ts": 2000, "ev": "rule_obs", "rule": "secrets_and_conflicts", "tier": "T0", "hits": 0, "fp_overrides": 25, "epoch": "e2", "target": "src/missing.py:gone"},
                {"ts": 3000, "ev": "rule_obs", "rule": "secrets_and_conflicts", "tier": "T0", "hits": 0, "fp_overrides": 25, "epoch": "e3", "target": "src/missing.py:gone"},
                # T2 0-hit rule w/ LIVE target -> MUST NOT be blindly pruned
                {"ts": 1000, "ev": "rule_obs", "rule": "style_zero_hit_live", "tier": "T2", "hits": 0, "fp_overrides": 0, "epoch": "e1", "target": "src/live_mod.py:active_symbol"},
                {"ts": 2000, "ev": "rule_obs", "rule": "style_zero_hit_live", "tier": "T2", "hits": 0, "fp_overrides": 0, "epoch": "e2", "target": "src/live_mod.py:active_symbol"},
                {"ts": 3000, "ev": "rule_obs", "rule": "style_zero_hit_live", "tier": "T2", "hits": 0, "fp_overrides": 0, "epoch": "e3", "target": "src/live_mod.py:active_symbol"},
                # T2 rule w/ DEAD AST target over 3 epochs -> PRUNED proposal
                {"ts": 1000, "ev": "rule_obs", "rule": "dead_ast_rule", "tier": "T2", "hits": 1, "fp_overrides": 0, "epoch": "e1", "target": "src/live_mod.py:deleted_fn"},
                {"ts": 2000, "ev": "rule_obs", "rule": "dead_ast_rule", "tier": "T2", "hits": 1, "fp_overrides": 0, "epoch": "e2", "target": "src/live_mod.py:deleted_fn"},
                {"ts": 3000, "ev": "rule_obs", "rule": "dead_ast_rule", "tier": "T2", "hits": 1, "fp_overrides": 0, "epoch": "e3", "target": "src/live_mod.py:deleted_fn"},
                # T2 rule w/ FP > 10% over 3 epochs -> PROBATION proposal
                {"ts": 1000, "ev": "rule_obs", "rule": "noisy_heuristic", "tier": "T2", "hits": 5, "fp_overrides": 1, "epoch": "e1", "target": "src/live_mod.py:active_symbol"},
                {"ts": 2000, "ev": "rule_obs", "rule": "noisy_heuristic", "tier": "T2", "hits": 5, "fp_overrides": 1, "epoch": "e2", "target": "src/live_mod.py:active_symbol"},
                {"ts": 3000, "ev": "rule_obs", "rule": "noisy_heuristic", "tier": "T2", "hits": 5, "fp_overrides": 1, "epoch": "e3", "target": "src/live_mod.py:active_symbol"},
            ]
            metrics_p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

            summary = meta_governance.summarize_rule_metrics(metrics_p, repo)
            props = meta_governance.evaluate_rule_lifecycle_proposals(summary, repo)
            by_rule = {p["rule"]: p for p in props}
            self.assertNotIn("secrets_and_conflicts", by_rule)
            self.assertNotIn("style_zero_hit_live", by_rule)
            self.assertEqual(by_rule["dead_ast_rule"]["proposed_stage"], "PRUNED")
            self.assertEqual(by_rule["noisy_heuristic"]["proposed_stage"], "PROBATION")

    def test_living_blueprint_code_anchors_compaction_drift_and_readonly_gov_audit(self) -> None:
        import blueprint_hub  # noqa: E402
        import coherence_engine  # noqa: E402
        import meta_governance  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            (repo / ".agents" / "docs" / "archive").mkdir(parents=True)
            (repo / "src").mkdir()
            target_py = repo / "src" / "engine.py"
            target_py.write_text("def compute_signal():\n    return 42\n", encoding="utf-8")
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "plugin_version": "2.22.5"}),
                encoding="utf-8",
            )
            bp_file = repo / ".agents" / "docs" / "blueprints" / "BP_LIVING_DEMO.md"
            bp_file.write_text(
                "# Living Demo\n"
                "BP_META|id=BP_LIVING_DEMO|format=mini|domain_vec=software:1.0|door=2-way|tier=T1|status=DONE\n"
                "VALUE|Verify living CODE_ANCHORS survival across compaction with <=50ms overhead.\n"
                "NON_GOAL|Zero runtime overhead.\n"
                "CANDIDATE|A|Static docs|Manual doc updates.\n"
                "REJECTED_BECAUSE|A|Drifts silently after >=1 refactor.\n"
                "WINNER|AST living CODE_ANCHORS.\n"
                "KILL|K1|Drift|anchor_missing >= 1|per commit|Flag DRIFTED.\n"
                "QAS|Q1|Check symbol|Repo|Symbol exists|missing == 0|python3 -B -c 'print(1)'\n"
                "CODE_ANCHORS|src/engine.py:compute_signal\n"
                "FITNESS|python3 -B -c 'import src.engine'\n",
                encoding="utf-8",
            )

            # 1) Compact DONE blueprint -> ledger preserves living=OBSERVING + CODE_ANCHORS + FITNESS
            comp = blueprint_hub.compact_done_blueprints(repo, apply=True, sync_hub=False)
            self.assertTrue(comp["applied"])
            self.assertFalse(bp_file.exists())
            ledger_txt = (repo / ".agents" / "docs" / "archive" / "BLUEPRINTS_DONE_LEDGER.md").read_text(encoding="utf-8")
            self.assertIn("living=OBSERVING", ledger_txt)
            self.assertIn("anchors=src/engine.py:compute_signal", ledger_txt)

            # 2) Sync coherence hub, snapshot mtimes, and verify gov-audit is strictly read-only & OK
            import hashlib
            coherence_engine.sync_coherence(repo, docs=False, hub=True, local_only=True)
            snap_before = {
                str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(repo.rglob("*")) if p.is_file()
            }
            audit_ok = meta_governance.run_gov_audit(repo)
            snap_after = {
                str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in sorted(repo.rglob("*")) if p.is_file()
            }
            self.assertEqual(snap_before, snap_after, "gov-audit MUST be strictly read-only (verify_mutations == 0)")
            self.assertTrue(audit_ok["ok"], audit_ok)
            self.assertEqual(audit_ok["t0_pruned"], 0)
            self.assertEqual(audit_ok["living_anchors"]["total_anchors"], 1)
            self.assertEqual(audit_ok["living_anchors"]["drifted_count"], 0)

            # 3) Rename anchored symbol -> Living Blueprint drift caught immediately without mutating files
            target_py.write_text("def compute_signal_v2():\n    return 42\n", encoding="utf-8")
            audit_drift = meta_governance.run_gov_audit(repo)
            self.assertEqual(audit_drift["living_anchors"]["drifted_count"], 1)
            self.assertTrue(any("LIVING_ANCHOR_DRIFT|BP_LIVING_DEMO" in w for w in audit_drift["warns"]))

    def test_plane2_meta_auditor_triggers_weekly_budget_and_cli(self) -> None:
        import meta_governance  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            live_pver = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "plugin_version": live_pver}),
                encoding="utf-8",
            )
            metrics_p = repo / ".metrics.jsonl"
            diag_p = repo / "anomalies.jsonl"
            now = time.time()

            # 1) Doc/bloat-only anomaly MUST NOT fire Plane-2 (KILL|K5)
            diag_p.write_text(
                "\n".join(json.dumps({"ts": int(now), "kind": "injection_bloat", "hook": "pre", "sig": "b", "detail": "x"}) for _ in range(5)) + "\n",
                encoding="utf-8",
            )
            p2_bloat = meta_governance.evaluate_plane2_trigger(repo, metrics_file=metrics_p, diag_file=diag_p, now_ts=now)
            self.assertFalse(p2_bloat["should_fire"])

            # 2) >=2 guard anomalies fire Plane-2 when weekly budget < 4
            diag_p.write_text(
                json.dumps({"ts": int(now), "kind": "guard_deny_burst", "hook": "g", "sig": "s1", "detail": "d1"}) + "\n"
                + json.dumps({"ts": int(now), "kind": "stop_gate_loop", "hook": "s", "sig": "s2", "detail": "d2"}) + "\n",
                encoding="utf-8",
            )
            p2_fire = meta_governance.evaluate_plane2_trigger(repo, metrics_file=metrics_p, diag_file=diag_p, now_ts=now)
            self.assertTrue(p2_fire["should_fire"])
            self.assertIn("guard_anomalies(2)", p2_fire["triggers"])

            # 3) 4 plane2_audit events in 7d exhaust budget -> blocks auto-fire (<=4/wk cap)
            metrics_p.write_text(
                "\n".join(json.dumps({"ts": int(now - i * 3600), "ev": "plane2_audit"}) for i in range(4)) + "\n",
                encoding="utf-8",
            )
            p2_cap = meta_governance.evaluate_plane2_trigger(repo, metrics_file=metrics_p, diag_file=diag_p, now_ts=now)
            self.assertTrue(p2_cap["budget_exhausted"])
            self.assertFalse(p2_cap["should_fire"])

            # 4) Cold-Context prompt mandates Plane-1 ratchet + T0-T2 or timed WONTFIX
            prompt = meta_governance.build_plane2_meta_audit_prompt(repo, metrics_file=metrics_p, diag_file=diag_p)
            self.assertIn("PLANE2_COLD_META_GOV_AUDIT", prompt)
            self.assertIn("T0", prompt)
            self.assertIn("WONTFIX", prompt)

            # 5) CLI `plan_tool.py coherence gov-audit` and `canary` exit 0
            r_gov = run_script("plan_tool.py", ["--workspace", str(PLUGIN_ROOT), "coherence", "gov-audit"])
            self.assertEqual(r_gov.returncode, 0, r_gov.stdout + r_gov.stderr)
            self.assertIn("GOV_AUDIT|OK|", r_gov.stdout)
            r_can = run_script("plan_tool.py", ["--workspace", str(PLUGIN_ROOT), "coherence", "canary"])
            self.assertEqual(r_can.returncode, 0, r_can.stdout + r_can.stderr)
            self.assertIn("T0_CANARY|OK|", r_can.stdout)


class TestW55_1b_CompoundingLearnerAndRatchet(unittest.TestCase):
    """W55.1b (DFP v2.23.0): Monolith Ratchet, 5-Domain Compounding Learner, Fitness Rules, LESSONS| & COMPOUND|."""

    def test_monolith_ratchet_blocks_growth_and_new_monoliths_and_preserves_legacy_compat(self) -> None:
        import fitness_ratchet  # noqa: E402

        with tempfile.TemporaryDirectory(prefix="dfp_w551b_ratchet_") as td:
            repo = Path(td)
            (repo / "src").mkdir(parents=True)
            big = repo / "src" / "Big.cs"
            big.write_text("\n".join(f"// line {i}" for i in range(2100)) + "\n", encoding="utf-8")
            new_big = repo / "src" / "NewBig.cs"
            new_big.write_text("\n".join(f"// line {i}" for i in range(2005)) + "\n", encoding="utf-8")
            near = repo / "src" / "NearCap.cs"
            near.write_text("\n".join(f"// line {i}" for i in range(1650)) + "\n", encoding="utf-8")

            # 1) Legacy compat when ratchet_enabled=False -> warn-only, 0 fails
            legacy_prof = {"code_weight_limits": {"enabled": True, "warn_lines": 1500, "warn_lines_all": 2000}}
            fails_l: list[str] = []
            warns_l: list[str] = []
            fitness_ratchet.check_code_weight_ratchet(repo, ["src/Big.cs", "src/NewBig.cs"], legacy_prof, fails_l, warns_l)
            self.assertEqual(fails_l, [])
            self.assertEqual(len(warns_l), 2)

            # 2) Ratchet enabled -> baseline file at exact baseline passes w/ SPLIT_ON_TOUCH warn; new >2000L FAILS; >1600L NEAR_CAP warn
            ratchet_prof = {
                "code_weight_limits": {
                    "enabled": True,
                    "ratchet_enabled": True,
                    "warn_lines": 1600,
                    "fail_lines": 2000,
                    "split_target_lines": 1800,
                    "monolith_baseline": {"src/Big.cs": 2100},
                }
            }
            fails_r: list[str] = []
            warns_r: list[str] = []
            fitness_ratchet.check_code_weight_ratchet(
                repo, ["src/Big.cs", "src/NewBig.cs", "src/NearCap.cs"], ratchet_prof, fails_r, warns_r
            )
            self.assertEqual(len(fails_r), 1, f"Expected 1 fail, got {fails_r}")
            self.assertIn("NEW_MONOLITH", fails_r[0])
            self.assertTrue(any("SPLIT_ON_TOUCH" in w for w in warns_r), warns_r)
            self.assertTrue(any("NEAR_CAP" in w for w in warns_r), warns_r)

            # 3) +1L growth on baseline monolith -> hard FAIL
            big.write_text("\n".join(f"// line {i}" for i in range(2101)) + "\n", encoding="utf-8")
            fails_g: list[str] = []
            warns_g: list[str] = []
            fitness_ratchet.check_code_weight_ratchet(repo, ["src/Big.cs"], ratchet_prof, fails_g, warns_g)
            self.assertEqual(len(fails_g), 1)
            self.assertIn("GROWN_MONOLITH", fails_g[0])

            # 4) Shift-left guard via planner_guard_files.py blocks +1L growth pre-disk
            big.write_text("\n".join(f"// line {i}" for i in range(2100)) + "\n", encoding="utf-8")
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, **ratchet_prof}), encoding="utf-8"
            )
            art = Path(td) / "art"
            rc, err, out = run_hook(
                "planner_guard_files.py",
                {
                    "toolCall": {
                        "name": "replace_file_content",
                        "args": {
                            "TargetFile": str(big),
                            "TargetContent": "// line 0",
                            "ReplacementContent": "// line 0\n// extra line",
                        },
                    },
                    "workspacePaths": [str(repo)],
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(out.get("decision"), "deny", f"Expected shift-left monolith deny, got out={out} err={err}")
            self.assertIn("MONOLITH_RATCHET|GROWN_MONOLITH", str(out.get("reason") or ""))

    def test_multi_domain_compounding_learner_enforces_guards_and_queries(self) -> None:
        import error_learner  # noqa: E402

        with tempfile.TemporaryDirectory(prefix="dfp_w551b_learn_") as td:
            repo = Path(td)
            lessons = repo / ".agents" / "docs" / "BUILD_LESSONS.md"
            lessons.parent.mkdir(parents=True)
            lessons.write_text(
                "# Lessons\n\n"
                "### `BL-001` | Existing Build Lesson\n"
                "- `Category`: `build-process`\n"
                "- `Codes`: `CS0103`\n"
                "- `Keywords`: `cs0103, missing`\n"
                "- `RootCause`: Missing using directive.\n"
                "- `TimelessRule`: Keep namespace imports explicit.\n"
                "- `DynamicLookup`: Check current compiler docs.\n"
                "- `AutoGuard`: check_android_cs.py\n\n"
                "<!-- AUTO-LEARNED-LESSONS:START -->\n"
                "(No new uncatalogued structural lessons pending.)\n"
                "<!-- AUTO-LEARNED-LESSONS:END -->\n",
                encoding="utf-8",
            )

            # 1) Non-BL domain without executable guard MUST be rejected
            rc_no_guard = error_learner.main(
                [
                    "--lessons-file", str(lessons),
                    "--record", "--domain", "UI",
                    "--title", "Avoid Legacy CheckBox",
                    "--root-cause", "Legacy CheckBox breaks unified One UI 9 grammar.",
                    "--rule", "Use OneUiComponents.CreateSwitch instead of CheckBox.",
                    "--lookup", "Check ONEUI9_REFERENCE.md.",
                    "--remediation-hint", "Use OneUiComponents.CreateSwitch.",
                    "--guard", "manual-review",
                    "--apply",
                ]
            )
            self.assertNotEqual(rc_no_guard, 0)

            # 2) Non-BL domain without remediation_hint MUST be rejected
            rc_no_hint = error_learner.main(
                [
                    "--lessons-file", str(lessons),
                    "--record", "--domain", "UI",
                    "--title", "Avoid Legacy CheckBox",
                    "--root-cause", "Legacy CheckBox breaks unified One UI 9 grammar.",
                    "--rule", "Use OneUiComponents.CreateSwitch instead of CheckBox.",
                    "--lookup", "Check ONEUI9_REFERENCE.md.",
                    "--guard", "fitness_rules:FIT-UI-LEGACY-CHECKBOX",
                    "--apply",
                ]
            )
            self.assertNotEqual(rc_no_hint, 0)

            # 3) Valid UI lesson with executable guard + remediation_hint MUST pass & assign UI-001
            rc_ok = error_learner.main(
                [
                    "--lessons-file", str(lessons),
                    "--record", "--domain", "UI",
                    "--title", "Avoid Legacy CheckBox",
                    "--codes", "UI_LEGACY_CHECKBOX",
                    "--keywords", "checkbox, oneui, switch",
                    "--root-cause", "Legacy CheckBox breaks unified One UI 9 grammar.",
                    "--rule", "Use OneUiComponents.CreateSwitch instead of CheckBox.",
                    "--lookup", "Check ONEUI9_REFERENCE.md.",
                    "--remediation-hint", "Replace new CheckBox() with OneUiComponents.CreateSwitch.",
                    "--guard", "fitness_rules:FIT-UI-LEGACY-CHECKBOX",
                    "--apply",
                ]
            )
            self.assertEqual(rc_ok, 0)
            ok, errs = error_learner.audit_lessons_file(lessons)
            self.assertTrue(ok, f"Audit failed: {errs}")
            parsed = error_learner.parse_lessons(lessons.read_text(encoding="utf-8"))
            self.assertIn("UI-001", [l.lesson_id for l in parsed])

            # 4) Domain-scoped relevance query returns <=5 UI lessons
            picked = error_learner.select_relevant_lessons(lessons, ["ui"], prompt_text="fix checkbox layout", max_items=5)
            self.assertTrue(picked and picked[0].lesson_id == "UI-001")
            self.assertLessEqual(len(picked), 5)

    def test_declarative_fitness_rules_and_shift_left_and_meta_tier(self) -> None:
        import fitness_ratchet  # noqa: E402
        import meta_governance  # noqa: E402

        self.assertEqual(meta_governance.VERIFY_CHECK_TIERS.get("fitness_rules"), "T1")
        self.assertEqual(meta_governance.GUARD_RULE_TIERS.get("monolith_ratchet"), "T1")
        self.assertEqual(meta_governance.GUARD_RULE_TIERS.get("fitness_rule_block"), "T1")

        with tempfile.TemporaryDirectory(prefix="dfp_w551b_fit_") as td:
            repo = Path(td)
            (repo / "ui").mkdir(parents=True)
            f1 = repo / "ui" / "ScreenA.cs"
            f1.write_text(
                "var c1 = new CheckBox(ctx);\n"
                "BindSetting(\"foo\");\n"
                "BindSetting(\"foo\");\n"
                "var x1 = MakeCtrl();\nvar x2 = MakeCtrl();\nvar x3 = MakeCtrl();\n",
                encoding="utf-8",
            )
            f2 = repo / "ui" / "ScreenB.cs"
            f2.write_text("BindSetting(\"bar\");\n", encoding="utf-8")

            profile = {
                "schema_version": 5,
                "fitness_rules": [
                    {
                        "id": "FIT-CB",
                        "lesson_id": "UI-001",
                        "severity": "fail",
                        "path_prefix": "ui/",
                        "forbid_regex": r"\bnew\s+CheckBox\s*\(",
                        "baseline_per_file": {"ui/ScreenA.cs": 1},
                        "message": "Legacy CheckBox forbidden.",
                        "remediation_hint": "Use OneUiComponents.CreateSwitch.",
                    },
                    {
                        "id": "FIT-MAX",
                        "lesson_id": "UI-003",
                        "severity": "fail",
                        "path_prefix": "ui/",
                        "match_regex": r"\bMakeCtrl\(",
                        "max_matches_per_file": 2,
                        "message": "Too many controls.",
                        "remediation_hint": "Split card.",
                    },
                    {
                        "id": "FIT-DUP",
                        "lesson_id": "ARCH-002",
                        "severity": "fail",
                        "path_prefix": "ui/",
                        "duplicate_capture_regex": r'BindSetting\("([^"]+)"\)',
                        "max_occurrences": 1,
                        "scope": "per_file",
                        "message": "Duplicate binding.",
                        "remediation_hint": "Deduplicate binding.",
                    },
                ],
            }
            # 1) Baseline passes for FIT-CB (1<=1), fails for FIT-MAX (3>2) & FIT-DUP (2>1)
            fails: list[str] = []
            warns: list[str] = []
            fitness_ratchet.check_fitness_rules(repo, ["ui/ScreenA.cs", "ui/ScreenB.cs"], profile, fails, warns)
            self.assertFalse(any("FIT-CB" in f for f in fails), fails)
            self.assertTrue(any("FIT-MAX" in f and "FIX: Split card." in f for f in fails), fails)
            self.assertTrue(any("FIT-DUP" in f and "duplicate `foo`" in f for f in fails), fails)

            # 2) Adding a 2nd CheckBox breaches baseline_per_file (2>1)
            f1.write_text(f1.read_text(encoding="utf-8") + "var c2 = new CheckBox(ctx);\n", encoding="utf-8")
            fails2: list[str] = []
            fitness_ratchet.check_fitness_rules(repo, ["ui/ScreenA.cs"], profile, fails2, [])
            self.assertTrue(any("FIT-CB" in f and "FIX: Use OneUiComponents.CreateSwitch." in f for f in fails2), fails2)

            # 3) Shift-left guard blocks adding a new CheckBox line pre-disk
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(profile), encoding="utf-8")
            art = Path(td) / "art"
            rc, err, out_fit = run_hook(
                "planner_guard_files.py",
                {
                    "toolCall": {
                        "name": "replace_file_content",
                        "args": {
                            "TargetFile": str(f2),
                            "TargetContent": "BindSetting(\"bar\");",
                            "ReplacementContent": "BindSetting(\"bar\");\nvar cb = new CheckBox(ctx);",
                        },
                    },
                    "workspacePaths": [str(repo)],
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(out_fit.get("decision"), "deny", f"Expected shift-left fitness deny, got out={out_fit} err={err}")
            self.assertIn("FITNESS|FIT-CB", str(out_fit.get("reason") or ""))

    def test_pre_invocation_lessons_injection_and_handoff_compound_gate(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfp_w551b_hook_") as td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "plugin_version": "2.23.0",
                        "error_learning": {"enabled": True, "lessons_file": ".agents/docs/BUILD_LESSONS.md"},
                        "code_weight_limits": {"enabled": True, "ratchet_enabled": True, "monolith_baseline": {"A.cs": 2100}},
                        "fitness_rules": [{"id": "FIT-1", "forbid_regex": "BAD_TOKEN"}],
                    }
                ),
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "BUILD_LESSONS.md").write_text(
                "# Lessons\n\n"
                "### `UI-001` | One UI Switch Grammar\n"
                "- `Category`: `ui-ux-contract`\n"
                "- `Codes`: `UI_SWITCH`\n"
                "- `Keywords`: `ui, checkbox, switch, oneui`\n"
                "- `RootCause`: Legacy checkboxes violate grammar.\n"
                "- `TimelessRule`: Use OneUiComponents.CreateSwitch.\n"
                "- `DynamicLookup`: Check ONEUI9_REFERENCE.md.\n"
                "- `RemediationHint`: Use OneUiComponents.CreateSwitch.\n"
                "- `AutoGuard`: fitness_rules:FIT-1\n\n"
                "<!-- AUTO-LEARNED-LESSONS:START -->\n"
                "(No new uncatalogued structural lessons pending.)\n"
                "<!-- AUTO-LEARNED-LESSONS:END -->\n",
                encoding="utf-8",
            )
            art = Path(td) / "art"
            rc, err, out = run_hook(
                "planner_pre_invocation.py",
                {"lastUserInput": "Refactor the UI card layout and replace old checkbox widgets cleanly", "workspacePaths": [str(repo)]},
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc, 0, err)
            steps = out.get("injectSteps") or []
            ctx = str(((steps[0].get("systemMessage") or {}).get("systemMessage")) if steps else "")
            self.assertIn("LESSONS|UI-001:", ctx)

            # Eco mode suppresses LESSONS| injection
            rc_eco, err_eco, out_eco = run_hook(
                "planner_pre_invocation.py",
                {"lastUserInput": "save quota: Refactor the UI card layout and replace old checkbox widgets", "workspacePaths": [str(repo)]},
                env_extra={"PLANNER_ARTIFACT_DIR": str(Path(td) / "art_eco")},
            )
            self.assertEqual(rc_eco, 0, err_eco)
            steps_eco = out_eco.get("injectSteps") or []
            ctx_eco = str(((steps_eco[0].get("systemMessage") or {}).get("systemMessage")) if steps_eco else "")
            self.assertNotIn("LESSONS|", ctx_eco)

            # plan_tool.py handoff emits read-only COMPOUND| gate
            r_ho = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "handoff", "--summary", "Done wave", "--next", "Next wave", "--compound-note", "UI-001 added"],
            )
            self.assertEqual(r_ho.returncode, 0, r_ho.stdout + r_ho.stderr)
            self.assertIn("COMPOUND|lessons=1(", r_ho.stdout)
            self.assertIn("timeless=OK|fitness_rules=1|monoliths=1", r_ho.stdout)


class TestV224TokenOverheadGovernor(unittest.TestCase):
    """W56.5 (DFP v2.24.0): Zero-Accumulation Token-Tax & Side-Effect Overhead Auto-Governor."""

    def test_session_start_diet_and_contract_preservation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfp_v224_ss_") as td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / "AGENTS.md").write_text("# Agents\nRules.\n", encoding="utf-8")
            (repo / ".agents" / "docs" / "HANDOFF.md").write_text(
                "# Session Handoff\n"
                "- ts=2026-11-27T10:00:00Z | host=ai-studio-cloud\n"
                "- summary: Completed structural coherence wave cleanly.\n"
                "- next: Run next app reform wave.\n"
                "ROADMAP|.agents/docs/PLANS_HUB.md\n"
                "WAVE|W56.5\n",
                encoding="utf-8",
            )
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "plugin_version": "2.24.0",
                        "token_budget": {"enabled": True, "ratchet_enabled": True, "session_start_max_chars": 1200},
                    }
                ),
                encoding="utf-8",
            )
            rc, err, out = run_hook(
                "planner_session_start.py",
                {"workspacePaths": [str(repo)]},
                env_extra={"PLANNER_ARTIFACT_DIR": str(Path(td) / "art")},
            )
            self.assertEqual(rc, 0, err)
            steps = out.get("injectSteps") or []
            msg = str(((steps[0].get("systemMessage") or {}).get("systemMessage")) if steps else "")
            self.assertLessEqual(len(msg), 1200, f"SessionStart exceeded 1200c: {len(msg)}c\n{msg}")
            self.assertNotIn("\nDOCS|", msg)
            self.assertNotIn("\nEVOLVE|", msg)
            self.assertNotIn("\nTOOLS|", msg)
            self.assertIn("WAVE_BRIDGE|", msg)
            self.assertIn("HANDOFF|", msg)
            self.assertIn("COHERENCE|", msg)

    def test_pre_invocation_session_dedup_priority_and_t0_zero(self) -> None:
        with tempfile.TemporaryDirectory(prefix="dfp_v224_pre_") as td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "plugin_version": "2.24.0",
                        "blueprint": {"require_by_default": True, "default_min_tier": 1},
                        "adversarial_qa": {"enabled": True},
                        "error_learning": {"enabled": True, "lessons_file": ".agents/docs/BUILD_LESSONS.md"},
                        "token_budget": {
                            "enabled": True,
                            "ratchet_enabled": True,
                            "pre_invocation_max_chars": 1250,
                            "pre_invocation_repeat_max_chars": 300,
                            "session_dedup_enabled": True,
                        },
                        "domains": {
                            "dsp-format": {
                                "module_id": "MOD-DSP",
                                "module_title": "Spatial DSP",
                                "keywords": ["dsp", "spatial", "equalizer"],
                                "lens": "RT Spatial DSP Architect",
                                "checklist": [
                                    "Rule 1: zero-GC real-time audio path strictly enforced across all DSP blocks.",
                                    "Rule 2: strict C# 8.0 compatibility across Cavern core.",
                                    "Rule 3: pure ISO/ITU/EBU physics only, zero fake EQ curves.",
                                    "Rule 4: extra verbose line that must be trimmed by compact checklist cap.",
                                ],
                            },
                            "ui-oneui9": {
                                "module_id": "MOD-UI",
                                "module_title": "One UI 9",
                                "keywords": ["ui", "settings", "button"],
                                "lens": "One UI 9 Designer",
                                "checklist": ["Use OneUiModalDialog and OneUiSwitch only."],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "BUILD_LESSONS.md").write_text(
                "# Lessons\n\n"
                "### `DSP-001` | Zero-GC RT Audio\n"
                "- `Category`: `dsp-rt`\n"
                "- `Codes`: `RT_GC`\n"
                "- `Keywords`: `dsp, spatial, equalizer`\n"
                "- `RootCause`: Allocations cause audio glitches.\n"
                "- `TimelessRule`: Preallocate buffers.\n"
                "- `DynamicLookup`: Check DSP guide.\n"
                "- `RemediationHint`: Preallocate buffers.\n"
                "- `AutoGuard`: fitness_rules:FIT-DSP\n",
                encoding="utf-8",
            )
            art = Path(td) / "art"
            art_t0 = Path(td) / "art_t0"
            # T0 Q&A stays strictly 0 chars
            rc0, err0, out0 = run_hook(
                "planner_pre_invocation.py",
                {
                    "lastUserInput": "what is the current app version?",
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": str(art_t0),
                    "conversationId": "c-t0",
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art_t0)},
            )
            self.assertEqual(rc0, 0, err0)
            self.assertEqual(out0.get("injectSteps") or [], [])

            # Turn 1 (T3 DSP): <= 1250c and retains SOTA_PREFLIGHT + BLUEPRINT_FIRST + LESSONS (never starved by JIT)
            rc1, err1, out1 = run_hook(
                "planner_pre_invocation.py",
                {
                    "lastUserInput": "design a complete multi-wave spatial equalizer dsp architecture with sota blueprint",
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": str(art),
                    "conversationId": "c-dedup",
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc1, 0, err1)
            msg1 = str((((out1.get("injectSteps") or [{}])[0].get("systemMessage") or {}).get("systemMessage")) or "")
            self.assertGreater(len(msg1), 0)
            self.assertLessEqual(len(msg1), 1250, f"Turn 1 exceeded 1250c: {len(msg1)}c\n{msg1}")
            self.assertIn("SOTA_PREFLIGHT|", msg1)
            self.assertIn("LESSONS|DSP-001:", msg1)

            # Turn 2 (same domain follow-up): session dedup slashes injection <= 300c (>= 70% savings)
            rc2, err2, out2 = run_hook(
                "planner_pre_invocation.py",
                {
                    "lastUserInput": "continue implementing the spatial equalizer dsp architecture refactor",
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": str(art),
                    "conversationId": "c-dedup",
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc2, 0, err2)
            steps2 = out2.get("injectSteps") or []
            msg2 = str(((steps2[0].get("systemMessage") or {}).get("systemMessage")) if steps2 else "")
            self.assertLessEqual(len(msg2), 300, f"Turn 2 repeat exceeded 300c: {len(msg2)}c\n{msg2}")
            self.assertLessEqual(len(msg2), int(len(msg1) * 0.30), f"Expected >=70% dedup savings: t1={len(msg1)}, t2={len(msg2)}")

            # Turn 3 (NEW domain ui-oneui9): injects only the new UI delta, NOT duplicate DELEGATE/DSP
            rc3, err3, out3 = run_hook(
                "planner_pre_invocation.py",
                {
                    "lastUserInput": "now add the settings button to the ui screen",
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": str(art),
                    "conversationId": "c-dedup",
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc3, 0, err3)
            steps3 = out3.get("injectSteps") or []
            msg3 = str(((steps3[0].get("systemMessage") or {}).get("systemMessage")) if steps3 else "")
            self.assertIn("ui-oneui9", msg3)
            self.assertNotIn("DELEGATE|", msg3)

    def test_doc_token_ratchet_shift_left_guard_and_stop_batching(self) -> None:
        import token_governor

        with tempfile.TemporaryDirectory(prefix="dfp_v224_ratchet_") as td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            agents_f = repo / "AGENTS.md"
            agents_f.write_text("A" * 200, encoding="utf-8")
            prof = {
                "schema_version": 5,
                "plugin_version": "2.24.0",
                "token_budget": {
                    "enabled": True,
                    "ratchet_enabled": True,
                    "doc_caps": {"AGENTS.md": 150},
                    "doc_baselines": {"AGENTS.md": 200},
                },
            }
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof), encoding="utf-8")

            # Baseline exact match passes
            fails: list[str] = []
            warns: list[str] = []
            token_governor.check_doc_token_ratchet(repo, prof, fails, warns, scan_all=True)
            self.assertEqual(fails, [])

            # Shift-left guard DENIES +1 char growth above baseline
            art = Path(td) / "art"
            rc, err, out_deny = run_hook(
                "planner_guard_files.py",
                {
                    "toolCall": {
                        "name": "write_to_file",
                        "args": {"TargetFile": str(agents_f), "CodeContent": "A" * 205},
                    },
                    "workspacePaths": [str(repo)],
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(out_deny.get("decision"), "deny", out_deny)
            self.assertIn("TOKEN_RATCHET|DOC_BLOAT", str(out_deny.get("reason") or ""))

            # Shift-left guard ALLOWS shrinking edit
            rc2, err2, out_ok = run_hook(
                "planner_guard_files.py",
                {
                    "toolCall": {
                        "name": "write_to_file",
                        "args": {"TargetFile": str(agents_f), "CodeContent": "A" * 180},
                    },
                    "workspacePaths": [str(repo)],
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art)},
            )
            self.assertEqual(rc2, 0, err2)
            self.assertNotEqual(out_ok.get("decision"), "deny", out_ok)

            # Stop hook collapses needs_build + needs_plugin_tests into 1 batched command
            art_stop = Path(td) / "art_stop"
            scratch = art_stop / "scratch"
            scratch.mkdir(parents=True)
            (scratch / ".hook_state.json").write_text(
                json.dumps({"needs_build": True, "needs_plugin_tests": True, "stop_block_streak": 0}),
                encoding="utf-8",
            )
            rc_s, err_s, out_s = run_hook(
                "planner_stop.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": str(art_stop),
                    "fullyIdle": True,
                    "continuationActive": False,
                    "terminationReason": "NO_TOOL_CALL",
                },
                env_extra={"PLANNER_ARTIFACT_DIR": str(art_stop)},
            )
            self.assertEqual(rc_s, 0, err_s)
            self.assertEqual(out_s.get("decision"), "continue", out_s)
            reason = str(out_s.get("reason") or "")
            self.assertIn("--build --plugin-tests --git-stat", reason)

    def test_closeout_token_audit_t0_canary_and_verify_check_tier(self) -> None:
        import coherence_engine
        import meta_governance

        # 7-probe T0 canary includes T0-TOKEN-BUDGET-GUARD & 100% kill rate
        canary = meta_governance.run_t0_mutation_canary()
        self.assertTrue(canary["ok"], canary)
        self.assertEqual(canary["kill_rate"], 1.0)
        self.assertIn("T0-TOKEN-BUDGET-GUARD", [p["id"] for p in canary["probes"]])
        self.assertEqual(meta_governance.VERIFY_CHECK_TIERS.get("token_overhead_budget"), "T1")
        v_checks = coherence_engine._introspect_verify_checks(PLUGIN_ROOT)
        unclassified = [c for c in v_checks if c not in meta_governance.VERIFY_CHECK_TIERS]
        self.assertEqual(unclassified, [], f"Unclassified @verify_check(s): {unclassified}")

        # 1-shot closeout & token-audit on a synthetic repo
        with tempfile.TemporaryDirectory(prefix="dfp_v224_closeout_") as td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / "AGENTS.md").write_text("# Agents\n> STYLE|lossless symbolic telegraphic EN ONLY.\nShort.\n", encoding="utf-8")
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "plugin_version": "2.24.0",
                        "docs_format_version": 1,
                        "token_budget": {"enabled": True, "ratchet_enabled": True},
                    }
                ),
                encoding="utf-8",
            )
            r_aud = run_script("plan_tool.py", ["--workspace", str(repo), "token-audit"])
            self.assertEqual(r_aud.returncode, 0, r_aud.stdout + r_aud.stderr)
            self.assertIn("TOKEN_AUDIT|OK|", r_aud.stdout)
            self.assertIn("dedup=", r_aud.stdout)

            r_cls = run_script(
                "plan_tool.py",
                [
                    "--workspace",
                    str(repo),
                    "closeout",
                    "--summary",
                    "Shipped v2.24.0 token governor",
                    "--next",
                    "Proceed to W55.2",
                ],
            )
            self.assertEqual(r_cls.returncode, 0, r_cls.stdout + r_cls.stderr)
            lines = [ln for ln in r_cls.stdout.splitlines() if ln.strip()]
            self.assertLessEqual(len(lines), 6, f"Expected <=6L closeout receipt, got:\n{r_cls.stdout}")
            self.assertIn("CLOSEOUT|OK|", r_cls.stdout)
            self.assertTrue((repo / ".agents" / "docs" / "HANDOFF.md").is_file())


class TestW58HorizontalCubicleOrchestration(unittest.TestCase):
    """W58 Horizontal Fine-Grain Cubicle Orchestration, AST guard, sealed barriers & classifier fixes."""

    def test_termux_proot_fallback_and_host_override_precedence(self) -> None:
        import host_context
        import wave_scheduler

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            fake_termux = repo / "termux_marker"
            fake_termux.mkdir()
            probes = {
                "gh_hosts_file": repo / "missing_gh",
                "local_dotnet_bin": repo / "missing_dotnet",
                "sdcard_dir": repo / "missing_sdcard",
                "omni_local_config": repo / "missing_omni",
                "runtime_env_bridge": repo / "missing_bridge",
                "termux_dir": fake_termux,
            }
            info = host_context.detect_host(repo, env={}, probe_paths=probes)
            self.assertEqual(info["host_id"], "local-ide")
            self.assertTrue(info["is_termux_proot"])
            self.assertTrue(info["capabilities"]["is_termux_proot"])

            with unittest.mock.patch.object(wave_scheduler, "detect_host", return_value=info):
                self.assertTrue(wave_scheduler.is_termux_constrained(repo))

            ovr_info = {
                "host_id": "antigravity-local",
                "reason": "env:PLANNER_HOST_OVERRIDE",
                "is_termux_proot": True,
                "capabilities": {"is_termux_proot": True},
            }
            with unittest.mock.patch.object(wave_scheduler, "detect_host", return_value=ovr_info):
                self.assertFalse(wave_scheduler.is_termux_constrained(repo))

    def test_preslice_decompose_and_legacy_tier_inference(self) -> None:
        import wave_scheduler

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            py_f = repo / "big.py"
            py_lines = []
            for idx in range(1, 15):
                py_lines.append(f"def fn_{idx}(x: int) -> int:")
                py_lines.extend([f"    v_{j} = x + {j}" for j in range(18)])
                py_lines.append("    return v_0")
            py_f.write_text("\n".join(py_lines) + "\n", encoding="utf-8")

            js_f = repo / "cfg.json"
            js_f.write_text("{\n" + ",\n".join(f'  "k{i}": {i}' for i in range(260)) + "\n}\n", encoding="utf-8")

            py_slices = wave_scheduler.preslice_wave_inputs(repo, [], ["big.py"], max_slice_lines=120, max_chunks_per_file=6)
            js_slices = wave_scheduler.preslice_wave_inputs(repo, [], ["cfg.json"], max_slice_lines=120, max_chunks_per_file=6)
            self.assertGreaterEqual(len(py_slices), 2)
            self.assertTrue(any(s["symbols"] for s in py_slices))
            self.assertGreaterEqual(len(js_slices), 2)
            self.assertEqual(js_slices[-1]["end_line"], 262)

            ro_meta = {"writes": [], "reads": ["big.py", "cfg.json"], "locks": [], "tier": "L0"}
            ro_cubs = wave_scheduler.decompose_wave_to_cubicles(
                {"id": "W_RO", "scope": "Inspect big files", "io": "findings", "probe": ""}, ro_meta, repo,
            )
            self.assertGreaterEqual(len(ro_cubs), 2)
            self.assertTrue(all(c["tier"] == "L0" and c["model"] == "flash_lite" and c["mode"] == "flat" for c in ro_cubs))

            wr_meta = {"writes": ["a.cs", "b.cs"], "reads": [], "locks": [], "tier": "L1"}
            wr_cubs = wave_scheduler.decompose_wave_to_cubicles(
                {"id": "W_WR", "scope": "Update coupled files", "io": "ok", "probe": ""}, wr_meta, repo,
            )
            self.assertEqual(len(wr_cubs), 1)
            self.assertEqual(wr_cubs[0]["writes"], ["a.cs", "b.cs"])
            self.assertEqual(wr_cubs[0]["model"], "flash")

            pro_meta = {"writes": ["sec.py"], "reads": [], "locks": [], "tier": "L3"}
            pro_cubs = wave_scheduler.decompose_wave_to_cubicles(
                {"id": "W_PRO", "scope": "[L3] security hardening", "io": "ok", "probe": ""}, pro_meta, repo,
            )
            self.assertEqual(pro_cubs[0]["model"], "inherit")

            self.assertEqual(wave_scheduler.infer_legacy_wave_meta({"id": "W0", "scope": "Audit notes", "io": "", "probe": "", "bullets": []})["tier"], "L0")
            self.assertEqual(wave_scheduler.infer_legacy_wave_meta({"id": "W1", "scope": "Edit foo.py", "io": "", "probe": "", "bullets": []})["tier"], "L1")
            self.assertEqual(wave_scheduler.infer_legacy_wave_meta({"id": "W2", "scope": "Edit a.py and b.py", "io": "", "probe": "", "bullets": []})["tier"], "L2")
            self.assertEqual(wave_scheduler.infer_legacy_wave_meta({"id": "W3", "scope": "Deep DSP architecture", "io": "", "probe": "", "bullets": []})["tier"], "L3")

    def test_emit_fanout_and_stage13_compile_and_ast_allow(self) -> None:
        import ast
        import planner_guard_delegation as pgd
        import schema_migrations as sm
        import wave_scheduler

        cfg = sm.resolve_delegation_config(None)
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
            bp = repo / "BP_T.md"
            bp.write_text(
                "\n".join([
                    "BP_META|id=BP_T|format=full|domain_vec=software:1.00|door=1-way|tier=T3|status=ACTIVE",
                    "## 6. Rolling-Wave DSM Graph",
                    "### H1 Atomic Slices",
                    "SLICE|W1|Update tests/run_plugin_tests.py|ok|python3 -B .agents/plugins/dynamic-fractal-planner/tests/run_plugin_tests.py --fast",
                    "SLICE_DAG|W1|deps=none|writes=tests/run_plugin_tests.py|tier=L2",
                ]),
                encoding="utf-8",
            )
            with _patched_env({"PLANNER_HOST_OVERRIDE": "antigravity-termux", "PLANNER_LEASE_DIR": str(repo / ".leases")}):
                sch = wave_scheduler.schedule_blueprint(bp, repo, mode="parallel")
                wf_s = wave_scheduler.emit_workflow_script(sch, bp, repo, Path(art) / "scratch" / "wf_s.py", artifact_dir=Path(art))
                fo = wave_scheduler.compile_fanout_schedule(repo, targets=["README.md", "AGENTS.md"], task="Inspect", writes=["RO"], tier="L0")
                wf_f = wave_scheduler.emit_fanout_workflow(fo, repo, Path(art) / "scratch" / "wf_f.py", artifact_dir=Path(art))
                s13 = wave_scheduler.compile_stage13_workflow("W59 Bug Hunter v3", repo, out_path=Path(art) / "scratch" / "wf_s13.py", artifact_dir=Path(art))
                wf_13 = Path(s13["workflow_path"])

                for p in (wf_s, wf_f, wf_13):
                    src = p.read_text(encoding="utf-8")
                    compile(src, str(p), "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
                    self.assertNotIn("call_tool(", src)
                    self.assertNotIn(": false", src)
                    self.assertIsNone(pgd._check_run_workflow({"ScriptPath": str(p)}, cfg, repo=repo), f"AST denied {p.name}")

    def test_single_writer_ro_flat_leases_dead_pid_reap_and_sealed_barrier(self) -> None:
        import wave_scheduler

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art, tempfile.TemporaryDirectory() as ldir:
            repo = Path(td)
            init_git_repo(repo)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps({"schema_version": 5, "planner_mode": "lean"}), encoding="utf-8")
            (repo / "w1.py").write_text("W1 = 1\n", encoding="utf-8")
            (repo / "ro.py").write_text("RO = 1\n", encoding="utf-8")
            (repo / "s1.py").write_text("S1 = 1\n", encoding="utf-8")
            (repo / "s2.py").write_text("S2 = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)

            env_x = {"PLANNER_LEASE_DIR": ldir}
            with _patched_env(env_x):
                # 1) Dead PID lease is auto-reaped by _locked_lease_store
                wave_scheduler.epoch_begin(repo, "BP_DEAD", "E0", [{"id": "WD", "writes": ["w1.py"], "locks": []}], nonces={"WD": "d000"}, owner_pid=99999999)
                with wave_scheduler._locked_lease_store(repo) as st:
                    self.assertEqual(st.get("leases"), {})

                # 2) 1-writer + 1-RO epoch activates leases; RO worker cannot write; flat worker cannot nest
                eb = wave_scheduler.epoch_begin(
                    repo, "BP_L", "E1",
                    [{"id": "W1", "writes": ["w1.py"], "locks": [], "mode": "flat"}, {"id": "WRO", "writes": [], "locks": [], "mode": "flat"}],
                    nonces={"W1": "n1", "WRO": "n2"}, owner_pid=os.getpid(), probes=["python3 -c 'print(1)'"],
                )
                self.assertTrue(wave_scheduler.has_active_parallel_leases(repo))
                self.assertTrue(wave_scheduler.bind_lease_conversation(repo, "cid-w1", "BP_L", "E1", "W1", "n1", mode="flat"))
                self.assertTrue(wave_scheduler.bind_lease_conversation(repo, "cid-ro", "BP_L", "E1", "WRO", "n2", mode="flat"))
                self.assertTrue(wave_scheduler.is_flat_lease_worker(repo, "cid-w1"))
                self.assertIsNotNone(wave_scheduler.check_file_lease(repo, "cid-ro", "ro.py"))
                self.assertIn("Read-only", wave_scheduler.check_file_lease(repo, "cid-ro", "ro.py"))

                _, _, nest_deny = run_hook(
                    "planner_guard_delegation.py",
                    {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "conversationId": "cid-w1", "toolCall": {"name": "invoke_subagent", "args": {"Model": "flash", "Role": "X", "Prompt": "Y"}}},
                    env_extra=env_x,
                )
                self.assertEqual(nest_deny["decision"], "deny")
                self.assertIn("flat_cubicle_no_nest", nest_deny["reason"])

                # 3) Tampered probes rejected by sealed epoch_barrier & needs_verify remains True
                (repo / "w1.py").write_text("W1 = 2\n", encoding="utf-8")
                bar_tamper = wave_scheduler.epoch_barrier(
                    repo, "BP_L", "E1", [{"slice_id": "W1", "status": "ok"}],
                    probes=["python3 -c 'print(\"PWNED\")'"], run_probes=True, artifact_dir=Path(art),
                )
                self.assertFalse(bar_tamper["probes_ok"])
                self.assertEqual(bar_tamper.get("tamper_error"), "PROBE_SIG_MISMATCH")
                hs = json.loads((Path(art) / "scratch" / ".hook_state.json").read_text(encoding="utf-8"))
                self.assertTrue(hs["needs_verify"])

                # 4) Split parent wave rolls back ALL sibling edits when one sibling fails
                wave_scheduler.epoch_begin(
                    repo, "BP_SIB", "E1",
                    [{"id": "WPAR.c1", "parent_id": "WPAR", "writes": ["s1.py"]}, {"id": "WPAR.c2", "parent_id": "WPAR", "writes": ["s2.py"]}],
                    nonces={"WPAR.c1": "a1", "WPAR.c2": "a2"}, owner_pid=os.getpid(),
                )
                (repo / "s1.py").write_text("S1 = 9\n", encoding="utf-8")
                (repo / "s2.py").write_text("S2 = BROKEN\n", encoding="utf-8")
                bar_sib = wave_scheduler.epoch_barrier(
                    repo, "BP_SIB", "E1",
                    [{"slice_id": "WPAR.c1", "status": "ok"}, {"slice_id": "WPAR.c2", "status": "failed"}],
                    run_probes=False, artifact_dir=Path(art),
                )
                self.assertIn("s1.py", bar_sib["rolled_back"])
                self.assertIn("s2.py", bar_sib["rolled_back"])
                self.assertEqual((repo / "s1.py").read_text(encoding="utf-8"), "S1 = 1\n")
                self.assertEqual((repo / "s2.py").read_text(encoding="utf-8"), "S2 = 1\n")

    def test_workflow_ast_auditor_blocks_bypasses_and_allows_safe_bounded(self) -> None:
        import planner_guard_delegation as pgd
        import schema_migrations as sm

        cfg = sm.resolve_delegation_config(None)
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            with _patched_env({"PLANNER_HOST_OVERRIDE": "antigravity-termux"}):
                over2_src = 'items=[1,2,3,4]\nawait parallel(items, lambda x: agent("hi", schema={"type":"string"}, model="flash"))'
                bad_cases = {
                    "missing_model": 'await agent("hi", schema={"type":"string"})',
                    "pro_xhigh_alias": 'await agent("[L3] architecture audit", schema={"type":"string"}, model="pro")',
                    "kwargs_agent": 'kw={"model":"flash"}; await agent("hi", schema={"type":"string"}, **kw)',
                    "eval_call": 'eval("1+1"); await agent("hi", schema={"type":"string"}, model="flash")',
                    "shell_true": 'import subprocess\nsubprocess.run("ls", shell=True)\nawait agent("hi", schema={"type":"string"}, model="flash")',
                    "os_system": 'import os\nos.system("id")\nawait agent("hi", schema={"type":"string"}, model="flash")',
                    "multihop_gather": 'import asyncio\ndef leaf(): return "git push origin master"\ndef wrap(): return leaf()\nawait asyncio.gather(agent(wrap(), schema={"type":"string"}, model="flash"))',
                }
                for name, src in bad_cases.items():
                    hit = pgd._check_run_workflow({"Script": src}, cfg, repo=repo)
                    self.assertIsNotNone(hit, f"Expected AST deny for {name}")
                self.assertIsNone(pgd._check_run_workflow({"Script": over2_src}, cfg, repo=repo))

                opt_cfg = copy.deepcopy(cfg)
                opt_cfg["wave_orchestration"]["enforce_termux_width_guard"] = True
                opt_cfg["wave_orchestration"]["max_width_termux"] = 2
                hit_opt = pgd._check_run_workflow({"Script": over2_src}, opt_cfg, repo=repo)
                self.assertIsNotNone(hit_opt, "Expected AST deny for opt-in Termux width guard")

                good_src = "\n".join([
                    "import subprocess, sys",
                    "PLAN_CLI = '/tmp/plan_tool.py'",
                    "subprocess.run([sys.executable, '-B', PLAN_CLI, 'status'], shell=False, check=True)",
                    "MAX_CONCURRENCY = 2",
                    "async def run_bounded_parallel(items, fn, max_width=MAX_CONCURRENCY):",
                    "    w = max(1, int(max_width or 1))",
                    "    for i in range(0, len(items), w):",
                    "        await parallel(items[i : i + w], fn)",
                    "await run_bounded_parallel([1, 2, 3, 4], lambda x: agent(f't{x}', schema={'type': 'string'}, model='flash'))",
                ])
                self.assertIsNone(pgd._check_run_workflow({"Script": good_src}, cfg, repo=repo))

    def test_domains_classifier_horizontal_triage_and_8_probe_canary(self) -> None:
        import blueprint_engine
        import complexity_triage
        import meta_governance

        clf_orch = blueprint_engine.classify_blueprint_request("W58 zero-coordinator-token horizontal subagent orchestration", repo_root=PLUGIN_ROOT)
        self.assertEqual(clf_orch["domain_vector"].get("security", 0.0), 0.0, clf_orch)
        clf_sec = blueprint_engine.classify_blueprint_request("Enforce HMAC bearer auth token rotation across API", repo_root=PLUGIN_ROOT)
        self.assertGreater(clf_sec["domain_vector"].get("security", 0.0), 0.0, clf_sec)

        self.assertEqual(complexity_triage.detect_wave_exec_mode("Pode trabalhar com os agentes horizontais"), "horizontal_cubicle")
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps({"schema_version": 5, "planner_mode": "lean"}), encoding="utf-8")
            _, _, pre_h = run_hook(
                "planner_pre_invocation.py",
                {"workspacePaths": [str(repo)], "artifactDirectoryPath": art, "lastUserInput": "Pode trabalhar com agentes horizontais cubicles", "invocationNum": 1},
            )
            txt_h = json.dumps(pre_h)
            self.assertIn("[WAVE_ORCH|MAX_PAR]", txt_h)
            self.assertIn("stage1-3", txt_h)

        canary = meta_governance.run_t0_mutation_canary()
        self.assertTrue(canary["ok"], canary)
        self.assertGreaterEqual(canary["total"], 9)
        self.assertEqual(canary["kill_rate"], 1.0)
        self.assertIn("T0-WORKFLOW-AST-GUARD", [p["id"] for p in canary["probes"]])
        self.assertIn("T0-AISTUDIO-SHIP-GATE", [p["id"] for p in canary["probes"]])


class TestW62HooklessCompatLayer(unittest.TestCase):
    """Tests for v2.26.0 AI Studio <-> Antigravity Hookless Multi-Host Workflow Compatibility Layer."""

    def test_host_capabilities_honest_execution_modes(self) -> None:
        import host_context

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            empty_probes = {
                "termux_dir": repo / "no_termux",
                "sdcard_dir": repo / "no_sdcard",
                "local_dotnet_bin": repo / "no_dotnet",
                "gh_hosts_file": repo / "no_gh",
                "omni_local_config": repo / "no_omni",
                "runtime_env_bridge": repo / "no_rt",
            }
            h_cloud = host_context.detect_host(repo, env={"AI_STUDIO": "1"}, probe_paths=empty_probes)
            self.assertEqual(h_cloud["host_id"], "ai-studio-cloud")
            self.assertEqual(h_cloud["execution_mode"], "hookless-single-agent")
            self.assertFalse(h_cloud["capabilities"]["has_native_hooks"])
            self.assertFalse(h_cloud["capabilities"]["has_subagents"])

            h_ag = host_context.detect_host(
                repo,
                env={"ANTIGRAVITY_AGENT": "1", "PROOT_L2S_DIR": "/tmp/proot"},
                probe_paths=empty_probes,
            )
            self.assertEqual(h_ag["host_id"], "antigravity-termux")
            self.assertEqual(h_ag["execution_mode"], "native-hooks-multi-agent")
            self.assertTrue(h_ag["capabilities"]["has_native_hooks"])
            self.assertTrue(h_ag["capabilities"]["has_subagents"])

            h_ci = host_context.detect_host(repo, env={"GITHUB_ACTIONS": "true"}, probe_paths=empty_probes)
            self.assertEqual(h_ci["host_id"], "ci-runner")
            self.assertEqual(h_ci["execution_mode"], "hookless-single-agent")
            self.assertFalse(h_ci["capabilities"]["has_native_hooks"])
            self.assertFalse(h_ci["capabilities"]["has_subagents"])

            rc_boot, boot_out = host_context.run_host_boot(repo, env={"AI_STUDIO": "1"}, probe_paths=empty_probes)
            self.assertEqual(rc_boot, 0)
            self.assertIn("mode=hookless-single-agent", boot_out)
            self.assertIn("hooks=0|subagents=0", boot_out)

    def test_gitless_snapshot_exact_turn_diff_and_preflight_budget(self) -> None:
        import hookless_compat

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "BUILD_LESSONS.md").write_text(
                "# Build Lessons\n- software: Always validate JSON schema before writing files.\n",
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Extra Requests\n## Pending Extra Requests\n- Fix pending audio check\n",
                encoding="utf-8",
            )
            (repo / "untouched.py").write_text("LEGACY_BAD = 'FORBIDDEN_TOKEN'\n", encoding="utf-8")
            (repo / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            (repo / "obsolete.py").write_text("OLD = 1\n", encoding="utf-8")

            env = {
                "AI_STUDIO": "1",
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "GITHUB_ACTIONS": "",
                "CI": "",
                "DFP_TURN_STATE_DIR": state_td,
            }
            pre = hookless_compat.run_preflight(
                repo,
                prompt="Refactor routing module and add tests",
                env=env,
            )
            self.assertTrue(pre["ok"])
            self.assertEqual(pre["host"]["execution_mode"], "hookless-single-agent")
            self.assertLessEqual(len(pre["lines"]), 22)
            joined_pre = "\n".join(pre["lines"])
            self.assertIn("PREFLIGHT|OK", joined_pre)
            self.assertIn("EXTRA_REQUESTS|PENDING=1", joined_pre)
            self.assertIn("LESSON_1|", joined_pre)
            self.assertIn("inline_cold_pass_critique", joined_pre)
            # Zero snapshot pollution inside repo
            self.assertFalse((repo / ".dfp_turn_state").exists())

            # Mutate workspace: create, modify, delete (untouched.py stays untouched)
            (repo / "new_helper.py").write_text("def helper():\n    return 42\n", encoding="utf-8")
            (repo / "app.py").write_text("def greet():\n    x = 10\n    return f'hi {x}'\n", encoding="utf-8")
            (repo / "obsolete.py").unlink()

            diff = hookless_compat.compute_turn_diff(repo, env=env)
            self.assertTrue(diff["snapshot_present"])
            self.assertEqual(diff["diff_source"], "turn_snapshot")
            self.assertEqual(diff["created"], ["new_helper.py"])
            self.assertEqual(diff["modified"], ["app.py"])
            self.assertEqual(diff["deleted"], ["obsolete.py"])
            self.assertNotIn("untouched.py", diff["changed_files"])
            app_added = diff["added_lines"]["app.py"]
            self.assertEqual([ln for _, ln in app_added], ["    x = 10", "    return f'hi {x}'"])
            self.assertEqual([no for no, _ in app_added], [2, 3])

    def test_postflight_blocks_defects_and_passes_clean_turn_via_cli(self) -> None:
        import hookless_compat

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            (repo / ".agents" / "scripts").mkdir(parents=True)
            (repo / ".agents" / "scripts" / "omni_agent.py").write_text("# shim\n", encoding="utf-8")
            profile = {
                "schema_version": 5,
                "planner_mode": "lean",
                "diff_rules": [
                    {
                        "path_regex": r"\.py$",
                        "forbid_regex": r"\bFORBIDDEN_TOKEN\b",
                        "severity": "fail",
                        "message": "Forbidden token added.",
                    }
                ],
                "blueprint": {"require_by_default": True, "min_score": 85},
            }
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(profile), encoding="utf-8")
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Extra Requests\n## Pending Extra Requests\n(No pending requests.)\n",
                encoding="utf-8",
            )
            # Pre-existing legacy line containing FORBIDDEN_TOKEN must NOT false-positive on untouched lines
            (repo / "core.py").write_text("OLD_REF = FORBIDDEN_TOKEN\ndef ok():\n    return 1\n", encoding="utf-8")
            env = {
                "AI_STUDIO": "1",
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "GITHUB_ACTIONS": "",
                "CI": "",
                "DFP_TURN_STATE_DIR": state_td,
            }

            # 1) Missing snapshot fallback warns honestly without crashing
            no_snap = hookless_compat.run_postflight(
                repo,
                do_sync=False,
                run_plugin_tests_flag=False,
                env=env,
            )
            self.assertTrue(any("SNAPSHOT_MISSING|" in w for w in no_snap["warns"]), no_snap["warns"])

            # 2) Preflight snapshot then edit clean line in core.py (legacy line untouched) -> no diff_rule false positive
            hookless_compat.run_preflight(
                repo,
                prompt="Architect new multi-module pipeline with core.py and worker.py",
                env=env,
            )
            (repo / "core.py").write_text("OLD_REF = FORBIDDEN_TOKEN\ndef ok():\n    return 2\n", encoding="utf-8")
            (repo / "worker.py").write_text("def work():\n    return 3\n", encoding="utf-8")
            # Missing blueprint on T2+ multi-file code edit MUST fail
            res_nobp = hookless_compat.run_postflight(
                repo,
                do_sync=False,
                run_plugin_tests_flag=False,
                env=env,
            )
            self.assertFalse(res_nobp["ok"])
            self.assertTrue(any("BLUEPRINT_FIRST|" in f for f in res_nobp["fails"]), res_nobp["fails"])
            self.assertFalse(any("Forbidden token added." in f for f in res_nobp["fails"]), res_nobp["fails"])

            # 3) Injecting FORBIDDEN_TOKEN on a newly added line + syntax error + pending EXTRA_REQUESTS all block
            (repo / "worker.py").write_text("BAD = FORBIDDEN_TOKEN\ndef broken(:\n", encoding="utf-8")
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Extra Requests\n## Pending Extra Requests\n- Unfinished item\n",
                encoding="utf-8",
            )
            res_bad = hookless_compat.run_postflight(
                repo,
                skip_blueprint=True,
                do_sync=False,
                run_plugin_tests_flag=False,
                env=env,
            )
            self.assertFalse(res_bad["ok"])
            fails_blob = "\n".join(res_bad["fails"])
            self.assertIn("Python syntax error", fails_blob)
            self.assertIn("Forbidden token added.", fails_blob)
            self.assertIn("EXTRA_REQUESTS|", fails_blob)

            # 4) Fix defects & test CLI roundtrip via plan_tool.py preflight + postflight
            (repo / "worker.py").write_text("def work():\n    return 3\n", encoding="utf-8")
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Extra Requests\n## Pending Extra Requests\n(No pending requests.)\n",
                encoding="utf-8",
            )
            cli_post = run_script(
                "plan_tool.py",
                [
                    "--workspace", str(repo),
                    "postflight",
                    "--skip-blueprint",
                    "--no-sync",
                    "--no-plugin-tests",
                ],
                cwd=repo,
                env_extra=env,
            )
            self.assertEqual(cli_post.returncode, 0, cli_post.stdout + cli_post.stderr)
            self.assertIn("POSTFLIGHT|PASS|", cli_post.stdout)
            self.assertIn("ADVERSARIAL_SELF_REVIEW|mode=single_thread_cold_pass", cli_post.stdout)
            self.assertIn("EVOLVE_SCOPE|", cli_post.stdout)
            self.assertIn("omni_agent.py ship", cli_post.stdout)


class TestW63AiStudioStructuralParityV2(unittest.TestCase):
    """Tests for v2.27.0 W63 AI Studio Real-Time Guard Daemon, DO Hook-State Mirror & Hard Ship Gate."""

    def test_qas_q1_zero_bypass_guard_secret_quarantine_and_status_file(self) -> None:
        import aistudio_guard_core

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            (repo / "Cavern").mkdir(parents=True)
            profile = {
                "schema_version": 5,
                "planner_mode": "lean",
                "diff_rules": [
                    {
                        "path_regex": r"^Cavern/.*\.cs$",
                        "forbid_regex": r"\bis\s+not\b",
                        "severity": "fail",
                        "message": "C# 8.0 violation: 'is not' forbidden in netstandard2.1.",
                    }
                ],
            }
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(profile), encoding="utf-8")
            status_file = Path(state_td) / ".dfp_guard_status.json"
            env = {
                "AI_STUDIO": "1",
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "GITHUB_ACTIONS": "",
                "CI": "",
                "DFP_AISTUDIO_STATE_DIR": state_td,
                "DFP_GUARD_STATUS_PATH": str(status_file),
            }

            tok = "ghp_" + ("A" * 36)
            (repo / "Cavern" / "Bad.cs").write_text(
                f"public class Bad {{\n    public string Key = \"{tok}\";\n    public bool Check(object x) => x is not null;\n}}\n",
                encoding="utf-8",
            )
            res = aistudio_guard_core.evaluate_file_guards(
                repo,
                ["Cavern/Bad.cs"],
                profile=profile,
                env=env,
                update_state=True,
                write_status_file=True,
                sync_do=False,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "FAIL")
            self.assertTrue(res["quarantine_auto_mirror"])
            self.assertFalse(res["secret_mirrored"])
            self.assertTrue(any("SECRET_SHIELD" in f for f in res["fails"]), res["fails"])
            self.assertTrue(any("C# 8.0 violation" in f for f in res["fails"]), res["fails"])
            self.assertTrue(status_file.is_file())
            st_json = json.loads(status_file.read_text(encoding="utf-8"))
            self.assertEqual(st_json["status"], "FAIL")
            self.assertTrue(st_json["quarantine_auto_mirror"])
            self.assertFalse(st_json["secret_mirrored"])

            piggy = aistudio_guard_core.format_cli_piggyback_lines(repo, env=env)
            self.assertTrue(any("GUARD_ALERT|" in ln for ln in piggy), piggy)

    def test_qas_q2_github_head_sha_diff_and_do_hook_state_inheritance(self) -> None:
        import aistudio_guard_core
        import hookless_compat

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Extra Requests\n## Pending Extra Requests\n(No pending requests.)\n",
                encoding="utf-8",
            )
            (repo / "keep.py").write_text("x = 1\n", encoding="utf-8")
            (repo / "mod.py").write_text("def run():\n    return 1\n", encoding="utf-8")

            env = {
                "AI_STUDIO": "1",
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "GITHUB_ACTIONS": "",
                "CI": "",
                "DFP_TURN_STATE_DIR": str(Path(state_td) / "turn"),
                "DFP_AISTUDIO_STATE_DIR": str(Path(state_td) / "aistudio"),
                "DFP_GUARD_STATUS_PATH": str(Path(state_td) / "status.json"),
            }
            # Seed GitHub HEAD SHA cache before editing (simulating live_sync_watcher / flight_recorder cache)
            head_blobs = {
                ".agents/planner_profile.json": (
                    aistudio_guard_core.git_blob_sha1((repo / ".agents" / "planner_profile.json").read_bytes()),
                    "100644",
                ),
                ".agents/docs/EXTRA_REQUESTS.md": (
                    aistudio_guard_core.git_blob_sha1((repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").read_bytes()),
                    "100644",
                ),
                "keep.py": (aistudio_guard_core.git_blob_sha1(b"x = 1\n"), "100644"),
                "mod.py": (aistudio_guard_core.git_blob_sha1(b"def run():\n    return 1\n"), "100644"),
                "removed.py": (aistudio_guard_core.git_blob_sha1(b"old = True\n"), "100644"),
            }
            aistudio_guard_core.save_github_head_blobs_cache(
                repo,
                head_blobs,
                head_sha="1234567890abcdef" * 2 + "12345678",
                env=env,
            )

            # Mutate files WITHOUT running preflight (so /tmp turn snapshot is absent)
            (repo / "mod.py").write_text("def run():\n    return 2\n", encoding="utf-8")
            (repo / "added.py").write_text("y = 3\n", encoding="utf-8")

            diff = hookless_compat.compute_turn_diff(repo, env=env)
            self.assertTrue(diff["snapshot_present"])
            self.assertEqual(diff["diff_source"], "github_head_sha")
            self.assertEqual(diff["created"], ["added.py"])
            self.assertEqual(diff["modified"], ["mod.py"])
            self.assertEqual(diff["deleted"], ["removed.py"])

            post = hookless_compat.run_postflight(
                repo,
                skip_blueprint=True,
                do_sync=False,
                run_plugin_tests_flag=False,
                env=env,
            )
            self.assertTrue(post["ok"], post["fails"])
            self.assertFalse(any("SNAPSHOT_MISSING|" in w for w in post["warns"]), post["warns"])

            # Verify DO hook-state mirror across container wipe / account switch
            do_cloud_store: dict[str, Any] = {}

            def _mock_do_push(st: dict[str, Any]) -> bool:
                do_cloud_store["state"] = json.loads(json.dumps(st))
                return True

            def _mock_do_pull() -> dict[str, Any] | None:
                return do_cloud_store.get("state")

            st_a = aistudio_guard_core.load_aistudio_state(repo, env=env)
            st_a["file_edit_counts"] = {"Cavern/Audio.cs": 4}
            st_a["needs_build"] = True
            st_a["session_injected_keys"] = ["LESSON_1", "HOST_BOOT"]
            aistudio_guard_core.save_aistudio_state(
                repo,
                st_a,
                env=env,
                sync_do=True,
                do_push_fn=_mock_do_push,
            )

            # Wipe local /tmp state completely (Account B fresh container)
            local_st_file = aistudio_guard_core._state_file_path(repo, env)
            if local_st_file.is_file():
                local_st_file.unlink()

            st_b = aistudio_guard_core.load_aistudio_state(
                repo,
                env=env,
                sync_do=True,
                do_pull_fn=_mock_do_pull,
            )
            self.assertEqual(st_b["file_edit_counts"].get("Cavern/Audio.cs"), 4)
            self.assertTrue(st_b["needs_build"])
            self.assertIn("LESSON_1", st_b["session_injected_keys"])
            piggy_b = aistudio_guard_core.format_cli_piggyback_lines(repo, state=st_b, env=env)
            self.assertTrue(any("CIRCUIT_BREAKER|" in ln for ln in piggy_b), piggy_b)

    def test_plan_tool_map_read_symbol_and_exec_rewrites(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            sample = repo / "sample_mod.py"
            sample.write_text(
                "class Engine:\n    def start(self):\n        return 'started'\n\ndef compute_gain(db: float) -> float:\n    return db * 2.0\n",
                encoding="utf-8",
            )
            env = {
                "AI_STUDIO": "1",
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "GITHUB_ACTIONS": "",
                "CI": "",
                "DFP_AISTUDIO_STATE_DIR": state_td,
            }

            r_map = run_script("plan_tool.py", ["--workspace", str(repo), "map", "sample_mod.py"], cwd=repo, env_extra=env)
            self.assertEqual(r_map.returncode, 0, r_map.stdout + r_map.stderr)
            self.assertIn("[SYMBOL_MAP]", r_map.stdout)
            self.assertIn("compute_gain", r_map.stdout)

            r_read = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "read", "sample_mod.py", "--symbol", "compute_gain"],
                cwd=repo,
                env_extra=env,
            )
            self.assertEqual(r_read.returncode, 0, r_read.stdout + r_read.stderr)
            self.assertIn("READ_SLICE|file=sample_mod.py", r_read.stdout)
            self.assertIn("return db * 2.0", r_read.stdout)

            r_exec = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "exec", "python3 -c \"print('EXEC_OK')\""],
                cwd=repo,
                env_extra=env,
            )
            self.assertEqual(r_exec.returncode, 0, r_exec.stdout + r_exec.stderr)
            self.assertIn("EXEC_OK", r_exec.stdout)
            self.assertIn("-B", r_exec.stderr)


class TestW66AiStudioAutoHooksAndPostflight(unittest.TestCase):
    """W66 (v2.28.0): Zero-opt-in AI Studio shell shims, auto-postflight gate & 10/10 T0 canary."""

    def test_shell_shims_host_gating_install_uninstall_and_preservation(self) -> None:
        import aistudio_shell_shims as shims

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as sdir_td:
            repo = Path(td)
            sdir = Path(sdir_td)

            # 1. Non-AI-Studio hosts MUST cleanly skip and write nothing
            for non_ais_host in ("antigravity-termux", "ci-runner", "local-ide"):
                env_non = {
                    "PLANNER_HOST_OVERRIDE": non_ais_host,
                    "DFP_SHIM_ALLOW_TEST_HOST": "0",
                    "DFP_DISABLE_SHELL_SHIMS": "0",
                }
                res_skip = shims.install_shims(repo, shim_dir=sdir, env=env_non)
                self.assertTrue(res_skip["ok"])
                self.assertTrue(res_skip["skipped"], non_ais_host)
                self.assertEqual(res_skip["installed"], [])
                self.assertEqual(list(sdir.iterdir()), [])

            # 2. Pre-existing non-DFP binary in shim_dir MUST be preserved untouched
            custom_cat = sdir / "cat"
            custom_cat.write_text("#!/bin/sh\necho CUSTOM_NON_DFP\n", encoding="utf-8")
            custom_cat.chmod(0o755)

            env_test = {
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "DFP_SHIM_ALLOW_TEST_HOST": "1",
                "DFP_DISABLE_SHELL_SHIMS": "0",
            }
            res_inst = shims.install_shims(repo, shim_dir=sdir, commands=("cat", "sleep", "ps", "python3"), env=env_test)
            self.assertTrue(res_inst["ok"])
            self.assertFalse(res_inst["skipped"])
            self.assertIn("sleep", res_inst["installed"])
            self.assertIn("ps", res_inst["installed"])
            self.assertIn("python3", res_inst["installed"])
            self.assertNotIn("cat", res_inst["installed"])
            self.assertIn("cat:preexisting_non_dfp", res_inst["unavailable"])
            self.assertIn("CUSTOM_NON_DFP", custom_cat.read_text(encoding="utf-8"))

            # 3. Status reflects installed shims; uninstall removes ONLY DFP-tagged wrappers
            st = shims.get_shims_status(repo, shim_dir=sdir, commands=("cat", "sleep", "ps", "python3"), env=env_test)
            self.assertTrue(st["active"])
            self.assertIn("sleep", st["installed"])
            self.assertIn("cat", st["missing"])

            un = shims.uninstall_shims(shim_dir=sdir, commands=("cat", "sleep", "ps", "python3"))
            self.assertTrue(un["ok"])
            self.assertIn("sleep", un["removed"])
            self.assertIn("cat", un["kept_non_dfp"])
            self.assertTrue(custom_cat.is_file())
            self.assertFalse((sdir / "sleep").exists())

    def test_shell_shims_evaluate_guards_and_post_exec_circuit_breaker(self) -> None:
        import aistudio_guard_core
        import aistudio_shell_shims as shims

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({
                    "schema_version": 5,
                    "planner_mode": "lean",
                    "read_budget": {"max_full_read_lines": 300},
                    "extra_requests_file": ".agents/docs/EXTRA_REQUESTS.md",
                }),
                encoding="utf-8",
            )
            big_log = repo / "build_failure.log"
            big_log.write_text("\n".join(f"line {i}: ok" for i in range(420)) + "\n", encoding="utf-8")
            small_log = repo / "small.log"
            small_log.write_text("line 1\nline 2\n", encoding="utf-8")

            env = {
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "DFP_AISTUDIO_STATE_DIR": state_td,
            }

            # 1. Raw cat on >300L .log -> DENY; small .log -> ALLOW
            v_big_cat = shims.evaluate_shim_command("cat", ["build_failure.log"], repo, env=env)
            self.assertEqual(v_big_cat["decision"], "deny", v_big_cat)
            v_small_cat = shims.evaluate_shim_command("cat", ["small.log"], repo, env=env)
            self.assertEqual(v_small_cat["decision"], "allow", v_small_cat)

            # 2. Blocking sleep >= 15s & gh polling loop -> DENY; short sleep 1 -> ALLOW
            v_long_sleep = shims.evaluate_shim_command("sleep", ["30"], repo, env=env)
            self.assertEqual(v_long_sleep["decision"], "deny", v_long_sleep)
            self.assertEqual(v_long_sleep["rule"], "anti_poll_sleep")
            v_short_sleep = shims.evaluate_shim_command("sleep", ["1"], repo, env=env)
            self.assertEqual(v_short_sleep["decision"], "allow", v_short_sleep)
            v_poll_loop = shims.evaluate_shim_command(
                "sleep",
                ["5"],
                repo,
                full_cmdline="while true; do gh run list --limit 1; sleep 5; done",
                env=env,
            )
            self.assertEqual(v_poll_loop["decision"], "deny", v_poll_loop)

            # 3. EXTRA_REQUESTS ship gate blocks omni_agent.py ship when pending items exist
            extra_md = repo / ".agents" / "docs" / "EXTRA_REQUESTS.md"
            extra_md.write_text(
                "# Extra Request Queue\n\n## Pending Extra Requests\n- REQ|audio -> Fix audio clipping bug\n\n## Completed Requests\n",
                encoding="utf-8",
            )
            v_ship = shims.evaluate_shim_command(
                "python3",
                ["-B", ".agents/scripts/omni_agent.py", "ship", "--commit", "test"],
                repo,
                env=env,
            )
            self.assertEqual(v_ship["decision"], "deny", v_ship)
            self.assertEqual(v_ship["rule"], "extra_requests_gate")

            # Clear pending EXTRA_REQUESTS -> ship allowed
            extra_md.write_text(
                "# Extra Request Queue\n\n## Pending Extra Requests\n(No pending requests.)\n\n## Completed Requests\n",
                encoding="utf-8",
            )
            v_ship_ok = shims.evaluate_shim_command(
                "python3",
                ["-B", ".agents/scripts/omni_agent.py", "ship", "--commit", "test"],
                repo,
                env=env,
            )
            self.assertEqual(v_ship_ok["decision"], "allow", v_ship_ok)

            # 4. Bare run_plugin_tests.py auto-injects --fast
            v_fast = shims.evaluate_shim_command(
                "python3",
                ["-B", ".agents/plugins/dynamic-fractal-planner/tests/run_plugin_tests.py"],
                repo,
                env=env,
            )
            self.assertEqual(v_fast["decision"], "allow")
            self.assertTrue(v_fast["rewritten"])
            self.assertIn("--fast", v_fast["argv"])

            # 5. PostToolUse tracking increments same_cmd_fails & emits CIRCUIT_BREAKER| on >=2 fails
            shims.record_shim_post_exec(repo, "python3", "python3 -B bad.py", 1, env=env)
            piggy2 = shims.record_shim_post_exec(repo, "python3", "python3 -B bad.py", 1, env=env)
            st = aistudio_guard_core.load_aistudio_state(repo, env=env, sync_do=False)
            self.assertEqual(st["same_cmd_fails"], 2)
            self.assertTrue(any("CIRCUIT_BREAKER|" in ln for ln in piggy2), piggy2)

    def test_auto_postflight_gate_and_t0_canary_10_of_10(self) -> None:
        import aistudio_guard_core
        import hookless_compat
        import meta_governance

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({
                    "schema_version": 5,
                    "planner_mode": "lean",
                    "secret_guard": {"enabled": True},
                    "extra_requests_file": ".agents/docs/EXTRA_REQUESTS.md",
                }),
                encoding="utf-8",
            )
            (repo / "clean.py").write_text("x = 1\n", encoding="utf-8")
            env = {
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "DFP_AISTUDIO_STATE_DIR": state_td,
                "DFP_TURN_STATE_DIR": state_td,
                "DFP_SKIP_AUTO_POSTFLIGHT": "0",
                "DFP_IN_AUTO_GATE": "0",
                "PLANNER_RUNNING_PLUGIN_TESTS": "0",
            }
            hookless_compat.capture_turn_snapshot(repo, env=env)

            # 1. Clean build auto-gate passes and stamps guard_status.json
            ok_res = hookless_compat.run_auto_gate(repo, mode="build", env=env)
            self.assertTrue(ok_res["ok"], ok_res)
            gs = aistudio_guard_core.read_guard_status(repo, env=env)
            self.assertEqual(gs.get("last_auto_postflight_status"), "PASS")
            self.assertTrue(bool(gs.get("last_auto_postflight_ok")))

            # 2. Leaked secret causes build auto-gate to FAIL and stamp FAIL
            leaked_tok = "ghp_" + "9876543210ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            (repo / "leak.py").write_text(f'TOKEN = "{leaked_tok}"\n', encoding="utf-8")
            bad_res = hookless_compat.run_auto_gate(repo, mode="build", env=env)
            self.assertFalse(bad_res["ok"])
            self.assertTrue(any("SECRET" in f.upper() for f in bad_res["fails"]), bad_res["fails"])
            gs_bad = aistudio_guard_core.read_guard_status(repo, env=env)
            self.assertFalse(bool(gs_bad.get("last_auto_postflight_ok", True)))
            (repo / "leak.py").unlink()

            # 3. Pending EXTRA_REQUESTS blocks build auto-gate
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Extra Request Queue\n\n## Pending Extra Requests\n- REQ|feat -> Must implement feature X\n\n## Completed Requests\n",
                encoding="utf-8",
            )
            extra_res = hookless_compat.run_auto_gate(repo, mode="build", env=env)
            self.assertFalse(extra_res["ok"])
            self.assertTrue(any("EXTRA_REQUESTS" in f for f in extra_res["fails"]), extra_res["fails"])

            # 4. Env opt-out skips cleanly
            skip_res = hookless_compat.run_auto_gate(repo, mode="build", env={**env, "DFP_SKIP_AUTO_POSTFLIGHT": "1"})
            self.assertTrue(skip_res["ok"])
            self.assertTrue(skip_res["skipped"])

        # 5. T0 mutation canary now executes >=10 probes including T0-AISTUDIO-AUTO-POSTFLIGHT with 100% kill_rate
        canary = meta_governance.run_t0_mutation_canary()
        self.assertTrue(canary["ok"], canary)
        self.assertEqual(canary["kill_rate"], 1.0)
        self.assertGreaterEqual(canary["total"], 10)
        self.assertIn("T0-AISTUDIO-AUTO-POSTFLIGHT", [p["id"] for p in canary["probes"]])

    def test_shell_shims_preserve_positional_args_and_recursive_proc_parent(self) -> None:
        import aistudio_shell_shims as shims

        tmp_parent = "/tmp" if (Path("/tmp").is_dir() and os.access("/tmp", os.W_OK)) else None
        with tempfile.TemporaryDirectory(dir=tmp_parent) as td:
            repo = Path(td).resolve()
            (repo / "wild_file.txt").write_text("x\n", encoding="utf-8")
            real_bin = repo / "real_echo.sh"
            real_bin.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
            real_bin.chmod(0o755)
            helper_py = repo / "mock_helper.py"
            helper_py.write_text(
                "import sys\nprint('INTERCEPTED:' + '|'.join(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            shim_path = repo / "shim_cmd"
            shim_script = shims.render_shim_script("echo", str(real_bin), helper_py, repo, sys.executable)
            self.assertNotIn("set --", shim_script)
            shim_path.write_text(shim_script, encoding="utf-8")
            shim_path.chmod(0o755)

            clean_env = {
                k: v for k, v in os.environ.items()
                if k not in ("DFP_SHIM_ACTIVE", "DFP_BYPASS_SHIMS", "DFP_SHIM_FORCE_INTERCEPT")
            }

            # 1. Non-agent parent runs _dfp_is_agent_parent -> must preserve $@ (spaces & '*' glob)
            args = ["alpha", "two words", "*", "--flag=a b"]
            res_passthru = subprocess.run(
                [str(shim_path), *args],
                cwd=str(repo),
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(res_passthru.returncode, 0, res_passthru.stderr)
            self.assertEqual(res_passthru.stdout.splitlines(), args)

            # 2. Nested subshell (>1 hop: sh -> sh -> control-plane-api) MUST intercept
            if Path("/proc/self/stat").is_file() and Path("/proc/self/cmdline").is_file():
                parent_code = (
                    "# control-plane-api\n"
                    "import subprocess, sys\n"
                    f"r = subprocess.run(['/bin/sh', '-c', '/bin/sh -c \"{shim_path} --ok\"'], cwd={str(repo)!r}, capture_output=True, text=True)\n"
                    "print(r.stdout.strip())\n"
                    "sys.exit(r.returncode)\n"
                )
                res_nested = subprocess.run(
                    [sys.executable, "-c", parent_code],
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(res_nested.returncode, 0, res_nested.stderr)
                self.assertIn("INTERCEPTED:--dispatch|echo|", res_nested.stdout)

    def test_update_guard_status_flock_concurrent_preservation(self) -> None:
        import concurrent.futures
        import aistudio_guard_core

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            env = {"DFP_AISTUDIO_STATE_DIR": state_td}

            def _worker(tid: int) -> None:
                for i in range(5):
                    def _upd(gs: dict[str, Any]) -> dict[str, Any]:
                        gs["counter"] = int(gs.get("counter") or 0) + 1
                        gs[f"k_{tid}_{i}"] = True
                        return gs
                    aistudio_guard_core.update_guard_status(repo, _upd, env=env)

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(_worker, range(6)))

            final_gs = aistudio_guard_core.read_guard_status(repo, env=env)
            self.assertEqual(final_gs.get("counter"), 30)
            for tid in range(6):
                for i in range(5):
                    self.assertTrue(final_gs.get(f"k_{tid}_{i}"), f"Lost key k_{tid}_{i}")

    def test_hookless_real_blob_destructive_write_shield_and_clear_flags(self) -> None:
        import aistudio_guard_core
        import hookless_compat

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean", "secret_guard": {"enabled": True}}),
                encoding="utf-8",
            )
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text(
                "# Extra Requests\n## Pending Extra Requests\n(No pending requests.)\n",
                encoding="utf-8",
            )
            big_file = repo / "big_mod.py"
            big_file.write_text("\n".join(f"v_{i} = {i}" for i in range(180)) + "\n", encoding="utf-8")
            env = {
                "PLANNER_HOST_OVERRIDE": "ai-studio-cloud",
                "DFP_AISTUDIO_STATE_DIR": state_td,
                "DFP_TURN_STATE_DIR": state_td,
                "DFP_SKIP_AUTO_POSTFLIGHT": "0",
                "DFP_IN_AUTO_GATE": "0",
                "PLANNER_RUNNING_PLUGIN_TESTS": "0",
            }
            hookless_compat.run_preflight(repo, prompt="Update big_mod.py", env=env)

            # Shrink 180L -> 10L (<70%): real blob comparison MUST trigger DESTRUCTIVE_WRITE_SHIELD
            big_file.write_text("\n".join(f"v_{i} = {i}" for i in range(10)) + "\n", encoding="utf-8")
            post_res = hookless_compat.run_postflight(
                repo, skip_blueprint=True, do_sync=False, run_plugin_tests_flag=False, env=env
            )
            self.assertFalse(post_res["ok"])
            self.assertTrue(any("DESTRUCTIVE WRITE SHIELD" in f for f in post_res["fails"]), post_res["fails"])

            gate_res = hookless_compat.run_auto_gate(repo, mode="build", env=env)
            self.assertFalse(gate_res["ok"])
            self.assertTrue(any("DESTRUCTIVE WRITE SHIELD" in f for f in gate_res["fails"]), gate_res["fails"])

            # Restore big_mod.py + test clear_verify_flags=False keeps needs_verify=True
            big_file.write_text("\n".join(f"v_{i} = {i}" for i in range(180)) + "\n", encoding="utf-8")
            hookless_compat.run_preflight(repo, prompt="Clean edit big_mod.py", env=env)
            big_file.write_text("\n".join(f"v_{i} = {i}" for i in range(180)) + "\n# ok\n", encoding="utf-8")
            clean_res = hookless_compat.run_postflight(
                repo, skip_blueprint=True, do_sync=False, run_plugin_tests_flag=False, clear_verify_flags=False, env=env
            )
            self.assertTrue(clean_res["ok"], clean_res["fails"])
            st_after = aistudio_guard_core.load_aistudio_state(repo, env=env, sync_do=False)
            self.assertTrue(st_after.get("needs_verify"))

    def test_stamp_auto_postflight_clears_stale_failure_on_ok(self) -> None:
        import aistudio_guard_core
        import hookless_compat

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as state_td:
            repo = Path(td)
            env = {"DFP_AISTUDIO_STATE_DIR": state_td}
            hookless_compat._stamp_auto_postflight_status(
                repo,
                mode="build",
                ok=False,
                status="FAIL(1)",
                fails=["EXTRA_REQUESTS|pending"],
                elapsed_ms=5.0,
                env=env,
            )
            gs_fail = aistudio_guard_core.read_guard_status(repo, env=env)
            self.assertFalse(gs_fail["ok"])
            self.assertEqual(gs_fail["status"], "FAIL(1)")
            self.assertIn("EXTRA_REQUESTS|pending", gs_fail["fails"])

            hookless_compat._stamp_auto_postflight_status(
                repo,
                mode="build",
                ok=True,
                status="PASS",
                fails=[],
                elapsed_ms=4.0,
                env=env,
            )
            gs_pass = aistudio_guard_core.read_guard_status(repo, env=env)
            self.assertTrue(gs_pass["ok"])
            self.assertEqual(gs_pass["status"], "PASS")
            self.assertEqual(gs_pass["fails"], [])
            self.assertTrue(gs_pass["last_auto_postflight_ok"])


class TestCapabilityActivationRatchet(unittest.TestCase):
    """Tests for W67 DFP Capability Activation & Adoption Ratchet."""

    @staticmethod
    def _write_test_bp(repo: Path, *, completed_waves: str = "none") -> Path:
        bp_dir = repo / ".agents" / "docs" / "blueprints"
        bp_dir.mkdir(parents=True, exist_ok=True)
        bp_path = bp_dir / "BP_TEST_CAP.md"
        bp_path.write_text(
            "\n".join(
                [
                    "# Test Capability Blueprint",
                    (
                        "BP_META|id=BP_TEST_CAP|format=compact|domain_vec=software:1.0|"
                        f"door=2-way|tier=T2|status=ACTIVE|h1_wave=W1|completed_waves={completed_waves}"
                    ),
                    "### H1 Atomic Slices",
                    "SLICE|W1-A|Update a.py|a->done|python3 -m py_compile a.py",
                    "SLICE|W1-B|Update b.py|b->done|python3 -m py_compile b.py",
                    "SLICE_DAG|W1-A|deps=none|writes=a.py|tier=L2",
                    "SLICE_DAG|W1-B|deps=none|writes=b.py|tier=L2",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        return bp_path

    def test_state_driven_wave_orch_cue_and_completed_wave_no_false_fire(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art1, tempfile.TemporaryDirectory() as art2:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            self._write_test_bp(repo, completed_waves="none")
            prompt = "Refactor multiple modules across scripts and hooks and run full verification"

            rc, err, res = run_hook(
                "planner_pre_invocation.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art1,
                    "lastUserInput": prompt,
                    "invocationNum": 1,
                },
            )
            self.assertEqual(rc, 0, err)
            steps = res.get("injectSteps") or []
            self.assertTrue(steps, res)
            msg = str(((steps[0].get("systemMessage") or {}).get("systemMessage")) or "")
            self.assertIn("[WAVE_ORCH|MAX_PAR]", msg)
            self.assertIn("BP_TEST_CAP", msg)
            self.assertIn("plan_tool.py wave schedule", msg)
            self.assertIn("--emit-workflow /tmp/wave_bp_test_cap.py", msg)
            self.assertLessEqual(len(msg), 1250)

            self._write_test_bp(repo, completed_waves="W1")
            rc2, err2, res2 = run_hook(
                "planner_pre_invocation.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art2,
                    "lastUserInput": prompt,
                    "invocationNum": 1,
                },
            )
            self.assertEqual(rc2, 0, err2)
            steps2 = res2.get("injectSteps") or []
            msg2 = str(((steps2[0].get("systemMessage") or {}).get("systemMessage")) if steps2 else "")
            self.assertNotIn("[WAVE_ORCH|MAX_PAR]", msg2)

    def test_manual_impl_subagent_redirect_exemptions_and_post_workflow_allow(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "planner_mode": "lean"}),
                encoding="utf-8",
            )
            self._write_test_bp(repo, completed_waves="none")

            def _sub(args: dict[str, Any]) -> dict[str, Any]:
                rc, err, out = run_hook(
                    "planner_guard_delegation.py",
                    {
                        "workspacePaths": [str(repo)],
                        "artifactDirectoryPath": art,
                        "toolCall": {"name": "invoke_subagent", "args": args},
                    },
                )
                self.assertEqual(rc, 0, err)
                return out

            first = _sub({"TypeName": "self", "Model": "flash", "Role": "Impl Worker 1", "Prompt": "Edit a.py"})
            self.assertEqual(first.get("decision"), "allow", first)

            second = _sub({"TypeName": "self", "Model": "flash", "Role": "Impl Worker 2", "Prompt": "Edit b.py"})
            self.assertEqual(second.get("decision"), "deny", second)
            self.assertIn("DENY|use_wave_workflow", str(second.get("reason") or ""))

            res_research = _sub({"TypeName": "research", "Model": "flash", "Role": "Codebase Researcher", "Prompt": "Read files"})
            self.assertEqual(res_research.get("decision"), "allow", res_research)

            res_destroyer = _sub(
                {"TypeName": "self", "Model": "flash", "Role": "Cold-Context Destroyer", "Prompt": "Adversarial QA gate review"}
            )
            self.assertEqual(res_destroyer.get("decision"), "allow", res_destroyer)

            res_optout = _sub(
                {"TypeName": "self", "Model": "flash", "Role": "Impl Worker 2", "Prompt": "[MANUAL_SLICE] Edit b.py"}
            )
            self.assertEqual(res_optout.get("decision"), "allow", res_optout)

            rc_wf, err_wf, _ = run_hook(
                "planner_post_tool.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "run_workflow", "args": {"Description": "Run wave"}},
                },
            )
            self.assertEqual(rc_wf, 0, err_wf)

            after_wf = _sub({"TypeName": "self", "Model": "flash", "Role": "Impl Worker 2", "Prompt": "Edit b.py"})
            self.assertEqual(after_wf.get("decision"), "allow", after_wf)

    def test_adoption_drift_warning_in_gov_audit_and_clears_on_used(self) -> None:
        import coherence_engine  # noqa: E402
        import meta_governance  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            live_pver = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "plugin_version": live_pver}),
                encoding="utf-8",
            )
            coherence_engine.sync_coherence(repo, docs=False, hub=True, local_only=True)

            metrics_p = repo / ".metrics.jsonl"
            now_ts = int(time.time())
            elig_rows = [
                json.dumps({"ts": now_ts, "ev": "adoption_obs", "cap": "wave_workflow", "outcome": "eligible", "detail": "BP_DEMO"})
                for _ in range(3)
            ]
            metrics_p.write_text("\n".join(elig_rows) + "\n", encoding="utf-8")

            audit_drift = meta_governance.run_gov_audit(repo, metrics_file=metrics_p)
            self.assertTrue(
                any("ADOPTION_DRIFT|wave_workflow|" in w for w in audit_drift["warns"]),
                audit_drift["warns"],
            )

            used_rows = [
                json.dumps({"ts": now_ts + 1, "ev": "adoption_obs", "cap": "wave_workflow", "outcome": "used", "detail": "BP_DEMO"})
                for _ in range(2)
            ]
            metrics_p.write_text("\n".join(elig_rows + used_rows) + "\n", encoding="utf-8")

            audit_ok = meta_governance.run_gov_audit(repo, metrics_file=metrics_p)
            self.assertFalse(
                any("ADOPTION_DRIFT|wave_workflow|" in w for w in audit_ok["warns"]),
                audit_ok["warns"],
            )

    def test_audit_capability_contracts_real_and_prose_only_failure(self) -> None:
        import capability_governor  # noqa: E402

        real_res = capability_governor.audit_capability_contracts(PLUGIN_ROOT)
        self.assertTrue(real_res["ok"], real_res)
        self.assertEqual(real_res["fails"], [])
        self.assertGreaterEqual(real_res["count"], 5)

        with tempfile.TemporaryDirectory() as td:
            bad_plugin = Path(td)
            (bad_plugin / "scripts").mkdir(parents=True)
            (bad_plugin / "hooks").mkdir(parents=True)
            (bad_plugin / "plugin.json").write_text(json.dumps({"name": "bad", "version": "1.0.0"}), encoding="utf-8")
            (bad_plugin / "hooks" / "h.py").write_text("# stub\n", encoding="utf-8")
            (bad_plugin / "scripts" / "domains.json").write_text(
                json.dumps(
                    {
                        "capabilities": {
                            "bad_cap": {
                                "trigger_kind": "prose_only",
                                "activation_hook": "hooks/h.py",
                                "legacy_guard": "",
                                "telemetry_event": "adoption_obs",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            bad_res = capability_governor.audit_capability_contracts(bad_plugin)
            self.assertFalse(bad_res["ok"], bad_res)
            self.assertTrue(any("prose_only" in f for f in bad_res["fails"]), bad_res["fails"])

    def test_emitted_workflow_receipt_pins_cubicle_sid(self) -> None:
        import wave_scheduler  # noqa: E402

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            self._write_test_bp(repo, completed_waves="none")
            bp_p = repo / ".agents" / "docs" / "blueprints" / "BP_TEST_CAP.md"
            sch = wave_scheduler.schedule_blueprint(bp_p, repo, mode="parallel")
            wf_p = wave_scheduler.emit_workflow_script(sch, bp_p, repo, Path(art) / "scratch" / "wf.py", artifact_dir=Path(art))
            src = wf_p.read_text(encoding="utf-8")
            fn_src = src.split("def _compact_receipt", 1)[1].split("\ndef ", 1)[0]
            ns: dict[str, Any] = {"json": json}
            exec("def _compact_receipt" + fn_src, ns)
            pinned = ns["_compact_receipt"]({"slice_id": "W1", "status": "ok", "files_modified": ["a.py"], "err": ""}, "W1.c1")
            self.assertEqual(pinned["slice_id"], "W1.c1")


class TestV2283ConvergingQaLoop(unittest.TestCase):
    """v2.28.3: Converging QA Destroyer + bounded [MANUAL_SLICE] flash Fixer loop."""

    def test_converging_qa_destroyer_and_fixer_prompts_and_cli(self) -> None:
        import qa_gate  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps({"schema_version": 5, "adversarial_qa": {"enabled": True}}),
                encoding="utf-8",
            )

            d_prompt = qa_gate.build_cold_context_qa_prompt(
                goal="Audit converging QA round",
                changed_files=["a.cs"],
                round_num=2,
                max_rounds=3,
            )
            self.assertEqual(d_prompt["round"], 2)
            self.assertEqual(d_prompt["maxRounds"], 3)
            self.assertIn("Round 2/3", d_prompt["prompt"])
            self.assertIn("VERDICT:", d_prompt["prompt"])
            self.assertIn("CRIT == 0 && HIGH == 0", d_prompt["prompt"])

            f_prompt = qa_gate.build_qa_fixer_prompt("CRIT-1 null deref in a.cs", scope_files=["a.cs"], round_num=2)
            self.assertEqual(f_prompt["round"], 2)
            self.assertEqual(f_prompt["scope_files"], ["a.cs"])
            self.assertIn("[MANUAL_SLICE]", f_prompt["prompt"])
            self.assertIn("a.cs", f_prompt["prompt"])
            self.assertIn("CRIT-1 null deref", f_prompt["prompt"])

            res_p = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "qa", "prompt", "--goal", "Verify a.cs", "--round", "2", "--max-rounds", "3", "--json"],
            )
            self.assertEqual(res_p.returncode, 0, res_p.stdout + res_p.stderr)
            p_data = json.loads(res_p.stdout)
            self.assertEqual(p_data["round"], 2)
            self.assertEqual(p_data["maxRounds"], 3)
            self.assertIn("Round 2/3", p_data["prompt"])
            self.assertIn("VERDICT:", p_data["prompt"])

            res_f = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "qa", "fix-prompt", "--findings", "HIGH: leak", "--scope", "a.cs", "--round", "1", "--json"],
            )
            self.assertEqual(res_f.returncode, 0, res_f.stdout + res_f.stderr)
            f_data = json.loads(res_f.stdout)
            self.assertEqual(f_data["round"], 1)
            self.assertEqual(f_data["scope_files"], ["a.cs"])
            self.assertIn("[MANUAL_SLICE]", f_data["prompt"])
            self.assertIn("HIGH: leak", f_data["prompt"])

            findings_file = repo / "findings.txt"
            findings_file.write_text("CRIT-2: race in a.cs\n", encoding="utf-8")
            res_f_at = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "qa", "fix-prompt", "--findings", f"@{findings_file}", "--scope", "a.cs,b.cs", "--round", "2", "--json"],
            )
            self.assertEqual(res_f_at.returncode, 0, res_f_at.stdout + res_f_at.stderr)
            f_at_data = json.loads(res_f_at.stdout)
            self.assertEqual(f_at_data["scope_files"], ["a.cs", "b.cs"])
            self.assertIn("CRIT-2: race in a.cs", f_at_data["prompt"])

    def test_emit_converging_qa_workflow_ast_cli_and_runtime(self) -> None:
        import ast  # noqa: E402
        import asyncio  # noqa: E402
        import planner_guard_delegation as pgd  # noqa: E402
        import qa_gate  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True, exist_ok=True)
            (repo / ".agents" / "planner_profile.json").write_text(
                json.dumps(
                    {
                        "schema_version": 5,
                        "adversarial_qa": {
                            "enabled": True,
                            "gate_command": "python3 -B .agents/agent/cavern_bug_hunter.py --gate",
                        },
                    }
                ),
                encoding="utf-8",
            )
            wf_out = repo / "scratch" / "qa_loop.py"
            res_cli = run_script(
                "plan_tool.py",
                [
                    "--workspace",
                    str(repo),
                    "qa",
                    "emit-loop",
                    "--out",
                    str(wf_out),
                    "--verify-cmd",
                    "python3 -B verify_universal.py --git-stat",
                    "--verify-cmd",
                    "python3 -B run_plugin_tests.py --fast",
                    "--final-cmd",
                    "python3 -B cavern_bug_hunter.py --gate",
                    "--max-rounds",
                    "3",
                    "--json",
                ],
            )
            self.assertEqual(res_cli.returncode, 0, res_cli.stdout + res_cli.stderr)
            cli_data = json.loads(res_cli.stdout)
            self.assertTrue(cli_data["ok"])
            self.assertEqual(cli_data["maxRounds"], 3)
            self.assertEqual(len(cli_data["verifyCmds"]), 2)
            self.assertEqual(cli_data["finalCmds"], ["python3 -B cavern_bug_hunter.py --gate"])
            self.assertTrue(wf_out.is_file())

            src = wf_out.read_text(encoding="utf-8")
            tree = ast.parse(src)
            deleg_cfg = schema_migrations.resolve_delegation_config({"schema_version": 5})
            self.assertIsNone(pgd._WorkflowAstAuditor(src, cfg=deleg_cfg, repo=repo).audit())

            agent_calls = [
                n for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "agent"
            ]
            self.assertGreaterEqual(len(agent_calls), 4)
            for ac in agent_calls:
                kw_names = {kw.arg for kw in ac.keywords}
                self.assertIn("model", kw_names)
                self.assertIn("role", kw_names)
                self.assertIn("schema", kw_names)
                self.assertNotIn(None, kw_names)

            self.assertIn("[MANUAL_SLICE]", src)
            self.assertIn("FORBIDDEN: weakening", src)
            self.assertIn("QA_LOOP_DONE|converged=", src)
            self.assertIn('"verdict"', src)
            self.assertIn('"crit"', src)
            self.assertIn('"high"', src)
            self.assertIn('"med"', src)
            self.assertIn('"findings"', src)
            self.assertIn('"scope_files"', src)

            # Default verify/final commands CLI path (non-JSON)
            wf_def = repo / "scratch" / "qa_loop_def.py"
            res_def = run_script(
                "plan_tool.py",
                ["--workspace", str(repo), "qa", "emit-loop", "--out", str(wf_def)],
            )
            self.assertEqual(res_def.returncode, 0, res_def.stdout + res_def.stderr)
            self.assertIn("QA_EMIT_LOOP|", res_def.stdout)
            def_src = wf_def.read_text(encoding="utf-8")
            self.assertIsNone(pgd._WorkflowAstAuditor(def_src, cfg=deleg_cfg, repo=repo).audit())
            self.assertIn("cavern_bug_hunter.py --gate", def_src)

            # Runtime execution simulation of emitted script (Round 1 FAIL -> Fixer -> Re-verify -> Round 2 PASS)
            wf_sim = qa_gate.emit_converging_qa_workflow(
                repo,
                repo / "scratch" / "qa_loop_sim.py",
                ["echo v1"],
                ["echo final"],
                max_rounds=3,
                goal="Verify simulated flow",
                scope_files=["a.cs"],
            )
            sim_src = wf_sim.read_text(encoding="utf-8").rsplit("\n_QA_SUMMARY = await main()", 1)[0]
            logs: list[str] = []
            phases: list[str] = []
            calls: list[dict[str, Any]] = []

            async def fake_agent(prompt: str = "", schema: Any = None, role: str = "", type_name: str = "self", workspace: str = "inherit", model: str = "") -> dict[str, Any]:
                calls.append({"role": role, "model": model, "prompt": prompt, "schema": schema})
                if role.startswith("QA Destroyer R1"):
                    return {"verdict": "FAIL", "crit": 1, "high": 0, "med": 0, "findings": "CRIT-1: null deref", "scope_files": ["a.cs"]}
                if role.startswith("QA Destroyer R2"):
                    return {"verdict": "PASS", "crit": 0, "high": 0, "med": 0, "findings": "", "scope_files": ["a.cs"]}
                if role.startswith("QA Fixer") or "Fixer" in role:
                    return {"ok": True, "fixed_ids": ["CRIT-1"], "files_modified": ["a.cs"], "summary": "fixed"}
                return {"ok": True, "failed_cmd": "", "error_summary": "", "touched_files": []}

            ns: dict[str, Any] = {
                "agent": fake_agent,
                "phase": lambda name: phases.append(name),
                "log": lambda *a: logs.append(" ".join(str(x) for x in a)),
            }
            exec(compile(sim_src, str(wf_sim), "exec"), ns)
            summary = asyncio.run(ns["main"]())
            self.assertEqual(summary, "QA_LOOP_DONE|converged=True|rounds=2|crit=0|high=0|final_ok=True")
            roles = [c["role"] for c in calls]
            self.assertEqual(roles, ["Verify Runner", "QA Destroyer R1 [L3]", "QA Fixer R1", "Verify Runner R1", "QA Destroyer R2 [L3]", "Final Verify Gate"])
            models = [c["model"] for c in calls]
            self.assertEqual(models, ["flash", "inherit", "flash", "flash", "inherit", "flash"])

            # Runtime simulation: Phase 1 abort after 2 failed repairs
            p1_calls: list[str] = []

            async def fail_p1_agent(prompt: str = "", schema: Any = None, role: str = "", type_name: str = "self", workspace: str = "inherit", model: str = "") -> dict[str, Any]:
                p1_calls.append(role)
                if "Fixer" in role:
                    return {"ok": True, "fixed_ids": [], "files_modified": [], "summary": "tried"}
                return {"ok": False, "failed_cmd": "echo v1", "error_summary": "boom", "touched_files": []}

            ns_abort: dict[str, Any] = {
                "agent": fail_p1_agent,
                "phase": lambda name: None,
                "log": lambda *a: None,
            }
            exec(compile(sim_src, str(wf_sim), "exec"), ns_abort)
            abort_summary = asyncio.run(ns_abort["main"]())
            self.assertEqual(abort_summary, "QA_LOOP_DONE|converged=False|rounds=0|crit=0|high=0|final_ok=False")
            self.assertEqual(p1_calls, ["Verify Runner", "Verify Fixer #1", "Verify Runner Retry 1", "Verify Fixer #2", "Verify Runner Retry 2"])


class TestV2300SotaOssPartialRatchetShardedQa(unittest.TestCase):
    """v2.30.0: bp_schema=2 OSS_REFS| gate, partial_class_ratchet, sharded incremental QA + --verify-receipt, & file_budget_limits.enabled=false."""

    def test_bp_schema_v2_oss_refs_and_legacy_compat(self) -> None:
        import blueprint_engine  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            legacy_bp = repo / "BP_LEGACY.md"
            legacy_bp.write_text(TestSotaBlueprintEngine._valid_blueprint_text(), encoding="utf-8")
            r_legacy = blueprint_engine.lint_blueprint(legacy_bp, strict=True)
            self.assertEqual(r_legacy["bp_schema"], 1)
            self.assertTrue(r_legacy["passed"], r_legacy)

            meta_v2 = (
                "BP_META|id=BP_OMNISCIENT_SPATIAL|format=full|bp_schema=2|"
                "domain_vec=dsp-hw:1.00,ai-ml:0.85|door=1-way|tier=T3|status=SEED-v1|h1_wave=W0"
            )
            missing_bp = repo / "BP_V2_MISSING.md"
            missing_bp.write_text(
                TestSotaBlueprintEngine._valid_blueprint_text(body_override={"meta": meta_v2}),
                encoding="utf-8",
            )
            r_missing = blueprint_engine.lint_blueprint(missing_bp, strict=True)
            self.assertEqual(r_missing["bp_schema"], 2)
            self.assertFalse(r_missing["passed"])
            self.assertEqual(r_missing["metrics"]["oss_refs_valid"], 0)
            self.assertTrue(any("OSS_REFS|" in b for b in r_missing["blockers"]), r_missing["blockers"])

            bad_lic_bp = repo / "BP_V2_BAD_LIC.md"
            bad_lic_bp.write_text(
                TestSotaBlueprintEngine._valid_blueprint_text(
                    body_override={
                        "meta": meta_v2,
                        "sota": "SOTA_SOURCES|kissfft + fftw\nOSS_REFS|fftw|GPL-3.0|https://github.com/FFTW/fftw3|FFT planner radix schedule",
                    }
                ),
                encoding="utf-8",
            )
            r_bad = blueprint_engine.lint_blueprint(bad_lic_bp, strict=True)
            self.assertFalse(r_bad["passed"])
            self.assertTrue(any("Unapproved" in b and "GPL-3.0" in b for b in r_bad["blockers"]), r_bad["blockers"])

            valid_v2_bp = repo / "BP_V2_VALID.md"
            valid_v2_bp.write_text(
                TestSotaBlueprintEngine._valid_blueprint_text(
                    body_override={
                        "meta": meta_v2,
                        "sota": "SOTA_SOURCES|kissfft\nOSS_REFS|kissfft|BSD-3-Clause|https://github.com/mborgerding/kissfft|Fixed-size FFT radix buffer reuse",
                    }
                ),
                encoding="utf-8",
            )
            r_valid = blueprint_engine.lint_blueprint(valid_v2_bp, strict=True)
            self.assertEqual(r_valid["bp_schema"], 2)
            self.assertTrue(r_valid["passed"], r_valid)
            self.assertEqual(r_valid["metrics"]["oss_refs_valid"], 1)
            self.assertGreaterEqual(r_valid["score"], 90)

    def test_partial_class_ratchet_aggregate_loc_fields_and_baseline(self) -> None:
        import fitness_ratchet  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            src = repo / "src"
            src.mkdir(parents=True)
            p_core = src / "MainActivity.Core.cs"
            p_core.write_text(
                "\n".join([
                    "namespace Demo;",
                    "public partial class MainActivity",
                    "{",
                    "    private int _count;",
                    '    private readonly string _tag = "core";',
                    "    public void Init() { }",
                    "    // pad 1",
                    "    // pad 2",
                    "    // pad 3",
                    "    // pad 4",
                    "    // pad 5",
                    "    // pad 6",
                    "    // pad 7",
                    "    // pad 8",
                    "    // pad 9",
                    "}",
                ]) + "\n",
                encoding="utf-8",
            )
            p_audio = src / "MainActivity.Audio.cs"
            audio_lines = [
                "namespace Demo;",
                "internal sealed partial class MainActivity",
                "{",
                "    private bool _muted;",
                "    public float Gain;",
                "    public void Mute() { _muted = true; }",
                "    // pad a",
                "    // pad b",
                "    // pad c",
                "    // pad d",
                "    // pad e",
                "    // pad f",
                "    // pad g",
                "}",
            ]
            p_audio.write_text("\n".join(audio_lines) + "\n", encoding="utf-8")

            prof_breach = {
                "code_weight_limits": {
                    "partial_class_ratchet": {
                        "enabled": True,
                        "mode": "fail",
                        "max_aggregate_lines": 20,
                        "max_partials": 1,
                        "max_fields": 3,
                    }
                }
            }
            scan = fitness_ratchet.scan_partial_classes(repo, prof_breach)
            rec = scan["types"]["MainActivity"]
            self.assertEqual(rec["partials"], 2)
            self.assertEqual(rec["lines"], 30)
            self.assertEqual(rec["fields"], 4)
            self.assertIn("aggregate_lines(30>20)", rec["breaches"])
            self.assertIn("partials(2>1)", rec["breaches"])
            self.assertIn("fields(4>3)", rec["breaches"])

            fails: list[str] = []
            warns: list[str] = []
            fitness_ratchet.check_partial_class_ratchet(repo, prof_breach, fails, warns)
            self.assertEqual(len(fails), 1)
            self.assertIn("PARTIAL_RATCHET|MainActivity", fails[0])
            self.assertEqual(warns, [])

            prof_base = {
                "code_weight_limits": {
                    "partial_class_ratchet": {
                        "enabled": True,
                        "mode": "fail",
                        "max_aggregate_lines": 20,
                        "max_partials": 4,
                        "max_fields": 10,
                        "baseline": {"MainActivity": {"lines": 30, "partials": 2, "fields": 4}},
                    }
                }
            }
            fails_b: list[str] = []
            warns_b: list[str] = []
            fitness_ratchet.check_partial_class_ratchet(repo, prof_base, fails_b, warns_b)
            self.assertEqual(fails_b, [])

            p_audio.write_text("\n".join(audio_lines + ["    // +1L growth"]) + "\n", encoding="utf-8")
            fails_g: list[str] = []
            warns_g: list[str] = []
            fitness_ratchet.check_partial_class_ratchet(repo, prof_base, fails_g, warns_g)
            self.assertEqual(len(fails_g), 1)
            self.assertIn("baseline_lines(31>30)", fails_g[0])

    def test_qa_gate_sharded_domain_grouping_r2_incremental_and_verify_receipt(self) -> None:
        import qa_gate  # noqa: E402

        files = [
            "Cavern/Spatial/Panning.cs",
            "Cavern/Spatial/Vlb.cs",
            "CavernSamples/CavernizeAndroid/Views/Main.cs",
            "tests/SpatialTest.cs",
        ]
        callers_map = {
            "Cavern/Spatial/Panning.cs": ["Cavern/Remapping/Graph.cs", "CavernSamples/CavernizeAndroid/Views/Main.cs"],
            "CavernSamples/CavernizeAndroid/Views/Main.cs": ["CavernSamples/CavernizeAndroid/MainActivity.cs"],
        }
        shards_r1 = qa_gate.build_qa_shards(files, callers_map=callers_map, max_shards=6, round_num=1)
        self.assertEqual(len(shards_r1), 3)
        by_dom = {s["domain"]: s for s in shards_r1}
        self.assertIn("Cavern/Spatial", by_dom)
        self.assertIn("CavernSamples/CavernizeAndroid/Views", by_dom)
        self.assertIn("tests", by_dom)
        self.assertIn("Cavern/Remapping/Graph.cs", by_dom["Cavern/Spatial"]["caller_files"])

        seen_files: set[str] = set()
        for sh in shards_r1:
            for fp in sh["files"]:
                self.assertNotIn(fp, seen_files)
                seen_files.add(fp)

        shards_r2 = qa_gate.build_qa_shards(
            files,
            callers_map=callers_map,
            max_shards=6,
            delta_files=["Cavern/Spatial/Panning.cs"],
            round_num=2,
        )
        r2_domains = {s["domain"] for s in shards_r2}
        self.assertEqual(r2_domains, {"Cavern/Spatial", "CavernSamples/CavernizeAndroid/Views"})

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            receipt_path = repo / "verify_receipt.json"
            receipt_path.write_text(
                json.dumps({
                    "ok": True,
                    "status": "PASS",
                    "cmds": ["python3 -B scripts/verify_universal.py --git-stat"],
                    "summary": "static checks ok",
                }),
                encoding="utf-8",
            )
            prompt_res = qa_gate.build_cold_context_qa_prompt(
                "Verify Panning R2 delta",
                changed_files=files,
                round_num=2,
                max_rounds=3,
                sharded=True,
                callers_map=callers_map,
                delta_files=["Cavern/Spatial/Panning.cs"],
                verify_receipt=receipt_path,
                ws_root=repo,
            )
            self.assertTrue(prompt_res["sharded"])
            self.assertTrue(prompt_res["incrementalRound"])
            self.assertEqual(len(prompt_res["shards"]), 2)
            self.assertTrue(prompt_res["verifyReceipt"]["ok"])
            self.assertIn("SHARD_PLAN: mode=R2+ incremental delta+callers | shards=2", prompt_res["prompt"])
            self.assertIn("INCREMENTAL_R2_DELTA: Cavern/Spatial/Panning.cs", prompt_res["prompt"])
            self.assertIn("VERIFY_RECEIPT|status=PASS", prompt_res["prompt"])
            self.assertIn("MUST NOT re-run heavy test/build suites", prompt_res["prompt"])

            res_cli = run_script(
                "plan_tool.py",
                [
                    "--workspace", str(repo), "qa", "prompt",
                    "--goal", "Verify Panning R2 delta",
                    "--files", ",".join(files),
                    "--delta-files", "Cavern/Spatial/Panning.cs",
                    "--callers-json", json.dumps(callers_map),
                    "--round", "2",
                    "--sharded",
                    "--verify-receipt", f"@{receipt_path}",
                    "--json",
                ],
            )
            self.assertEqual(res_cli.returncode, 0, res_cli.stdout + res_cli.stderr)
            cli_data = json.loads(res_cli.stdout)
            self.assertTrue(cli_data["sharded"])
            self.assertEqual(cli_data["verifyReceipt"]["status"], "PASS")
            self.assertIn("VERIFY_RECEIPT|status=PASS", cli_data["prompt"])

    def test_meta_governance_file_budget_disabled_passes(self) -> None:
        import coherence_engine  # noqa: E402
        import meta_governance  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            (repo / ".agents" / "docs" / "archive").mkdir(parents=True)
            live_pver = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))["version"]
            prof_disabled = {
                "schema_version": 5,
                "plugin_version": live_pver,
                "file_budget_limits": {
                    "enabled": False,
                    "warn_files": 950,
                    "fail_files": 900,
                    "hard_platform_cap": 800,
                },
            }
            (repo / ".agents" / "planner_profile.json").write_text(json.dumps(prof_disabled), encoding="utf-8")
            coherence_engine.sync_coherence(repo, docs=False, hub=True, local_only=True)

            audit_disabled = meta_governance.run_gov_audit(repo, profile=prof_disabled)
            self.assertTrue(audit_disabled["ok"], audit_disabled)
            self.assertFalse(any("file_budget_limits" in f for f in audit_disabled["fails"]), audit_disabled["fails"])

            prof_enabled = {
                "schema_version": 5,
                "plugin_version": live_pver,
                "file_budget_limits": {
                    "enabled": True,
                    "warn_files": 950,
                    "fail_files": 900,
                    "hard_platform_cap": 800,
                },
            }
            audit_enabled = meta_governance.run_gov_audit(repo, profile=prof_enabled)
            self.assertFalse(audit_enabled["ok"])
            self.assertTrue(any("Invalid file_budget_limits thresholds" in f for f in audit_enabled["fails"]), audit_enabled["fails"])

    def test_no_hydrogen_xhigh_substitute_neon_medium(self) -> None:
        import planner_guard_delegation as gd  # noqa: E402

        cfg = {
            "enabled": True,
            "enforce_google_only": True,
            "require_explicit_model": True,
            "prefer_cheap_models": True,
            "blocked_model_patterns": ["claude", "openai", "gpt-"],
            "exempt_subagent_types": ["image-generator"],
            "sub_subagent": {"allow_nesting": True, "allow_medium_tier": True, "swarm_medium_model": "gemini-4-hydrogen-medium"},
        }
        self.assertTrue(gd._is_hydrogen_xhigh("gemini-4-hydrogen-xhigh"))
        self.assertTrue(gd._is_hydrogen_xhigh("GEMINI-4-HYDROGEN-XHIGH"))
        self.assertFalse(gd._is_hydrogen_xhigh("gemini-4-neon-medium"))
        self.assertFalse(gd._is_hydrogen_xhigh("gemini-4-hydrogen-medium"))

        for fn, args in (
            (gd._check_invoke_subagent, {"TypeName": "self", "Model": "gemini-4-hydrogen-xhigh", "Role": "Worker", "Prompt": "Do task"}),
            (gd._check_swarm, {"action": "add", "name": "w1", "model": "gemini-4-hydrogen-xhigh", "brief": "Do task"}),
            (gd._check_define_subagent, {"Name": "w1", "Model": "gemini-4-hydrogen-xhigh", "SystemPrompt": "hi"}),
            (gd._check_define_subagent, {"Name": "w1", "Model": "flash", "SystemPrompt": 'agent(model="gemini-4-hydrogen-xhigh")'}),
            (gd._check_run_workflow, {"Script": 'async def main():\n    await agent("sub", model="gemini-4-hydrogen-xhigh", prompt="x")\n'}),
        ):
            hit = fn(args, cfg)
            self.assertIsNotNone(hit, (fn.__name__, args))
            self.assertIn("DENY|no_hydrogen_xhigh", hit[0])
            self.assertIn("gemini-4-neon-medium", hit[0])
            self.assertEqual(hit[1], "DENY:no_hydrogen_xhigh")

        self.assertIsNone(gd._check_invoke_subagent({"TypeName": "self", "Model": "gemini-4-neon-medium", "Role": "Worker", "Prompt": "Do task"}, cfg))
        self.assertIsNone(gd._check_swarm({"action": "add", "name": "w1", "model": "gemini-4-neon-medium", "brief": "Do task"}, cfg))
        self.assertIsNone(gd._check_define_subagent({"Name": "w1", "Model": "gemini-4-neon-medium", "SystemPrompt": "hi"}, cfg))
        self.assertIsNone(gd._check_run_workflow({"Script": 'async def main():\n    await agent("sub", model="gemini-4-neon-medium", prompt="x")\n'}, cfg))
        self.assertTrue(gd._is_google_medium_model("gemini-4-neon-medium", cfg["sub_subagent"]))
        self.assertIn("gemini-4-neon-medium", gd._ALLOWED_GOOGLE_MODELS)

    def test_ban_pro_xhigh_alias_keeps_hydrogen_medium(self) -> None:
        import planner_guard_delegation as gd  # noqa: E402
        import schema_migrations as sm  # noqa: E402

        cfg = sm.resolve_delegation_config(None)
        self.assertTrue(cfg.get("ban_pro_xhigh_alias"))
        self.assertEqual(cfg["sub_subagent"]["swarm_medium_model"], "gemini-helium-medium")

        for fn, args in (
            (gd._check_invoke_subagent, {"TypeName": "research", "Role": "Audit [L3]", "Prompt": "audit dsp math", "Model": "pro"}),
            (gd._check_run_workflow, {"Script": 'async def main():\n    await agent("[L3] audit", schema={"type":"string"}, model="pro")\n'}),
        ):
            hit = fn(args, cfg)
            self.assertIsNotNone(hit, (fn.__name__, args))
            self.assertIn("DENY|no_pro_xhigh", hit[0])
            self.assertEqual(hit[1], "DENY:no_pro_xhigh")

        # hydrogen-medium, flash, flash_lite, and annotated inherit stay ALLOWED; hydrogen-xhigh still -> neon-medium
        self.assertIsNone(gd._check_swarm({"action": "add", "name": "w1", "model": "gemini-4-hydrogen-medium", "brief": "work"}, cfg))
        self.assertIsNone(gd._check_invoke_subagent({"TypeName": "self", "Role": "Worker", "Prompt": "work", "Model": "flash"}, cfg))
        self.assertIsNone(gd._check_invoke_subagent({"TypeName": "research", "Role": "Scout", "Prompt": "scan", "Model": "flash_lite"}, cfg))
        self.assertIsNone(gd._check_invoke_subagent({"TypeName": "research", "Role": "Audit [L3]", "Prompt": "audit dsp math", "Model": "inherit"}, cfg))
        xh = gd._check_swarm({"action": "add", "name": "w2", "model": "gemini-4-hydrogen-xhigh", "brief": "work"}, cfg)
        self.assertIsNotNone(xh)
        self.assertEqual(xh[1], "DENY:no_hydrogen_xhigh")
        self.assertIn("gemini-4-neon-medium", xh[0])

    def test_l3_qa_planner_turn_only_blocks_exec_allows_planner(self) -> None:
        import planner_guard_command as gc  # noqa: E402
        import planner_guard_delegation as gd  # noqa: E402
        import planner_post_tool as pt  # noqa: E402
        import planner_pre_invocation as pi  # noqa: E402
        import schema_migrations as sm  # noqa: E402

        cfg = sm.resolve_delegation_config(None)
        self.assertTrue(cfg.get("l3_qa_require_planner_turn"))
        self.assertEqual(cfg.get("l3_planner_model"), "gemini-4-neon-high")
        self.assertEqual(cfg.get("execution_phase_model_patterns"), ["hydrogen", "helium"])

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            art = Path(tmp) / "art"
            (repo / ".git").mkdir(parents=True)
            (art / "scratch").mkdir(parents=True)
            hook_file = art / "scratch" / ".hook_state.json"
            hook_file.write_text(json.dumps({"turn_id": 1, "turn_sig": "1:abc", "plan_phase": "execution"}), encoding="utf-8")

            base_payload = {
                "workspacePaths": [str(repo)],
                "artifactDirectoryPath": str(art),
            }

            # (a) invoke_subagent [L3] / QA Destroyer Model='inherit' on hydrogen-high -> DENY + pending flag
            p_exec = {**base_payload, "modelName": "gemini-4-hydrogen-high"}
            hit_a = gd._check_invoke_subagent(
                {"TypeName": "self", "Role": "QA Destroyer R1 [L3]", "Prompt": "COLD_CONTEXT_ADVERSARIAL_QA_DESTROYER", "Model": "inherit"},
                cfg,
                payload=p_exec,
                repo=repo,
            )
            self.assertIsNotNone(hit_a)
            self.assertEqual(hit_a[1], "DENY:l3_qa_planner_turn_only")
            self.assertTrue(json.loads(hook_file.read_text(encoding="utf-8")).get("pending_l3_planner_handoff"))

            # (b) hook_state.plan_phase=='execution' without modelName -> still DENY
            hit_b = gd._check_invoke_subagent(
                {"TypeName": "research", "Role": "Audit [L3]", "Prompt": "audit concurrency", "Model": "inherit"},
                cfg,
                payload=base_payload,
                repo=repo,
            )
            self.assertIsNotNone(hit_b)
            self.assertEqual(hit_b[1], "DENY:l3_qa_planner_turn_only")

            # (c) modelName='gemini-4-neon-high' overrides stale plan_phase='execution' -> ALLOWED
            p_plan = {**base_payload, "modelName": "gemini-4-neon-high"}
            self.assertIsNone(
                gd._check_invoke_subagent(
                    {"TypeName": "self", "Role": "QA Destroyer R1 [L3]", "Prompt": "COLD_CONTEXT_ADVERSARIAL_QA_DESTROYER", "Model": "inherit"},
                    cfg,
                    payload=p_plan,
                    repo=repo,
                )
            )

            # (d) run_workflow qa emit-loop script -> DENIED on hydrogen-high, ALLOWED on gemini-4-neon-high
            wf_script = (
                'async def main():\n'
                '    await agent("[L3] QA Destroyer Round 1/3", role="QA Destroyer R1 [L3]", type_name="self", workspace="inherit", model="inherit")\n'
            )
            hit_d = gd._check_run_workflow({"Script": wf_script}, cfg, repo=repo, payload=p_exec)
            self.assertIsNotNone(hit_d)
            self.assertEqual(hit_d[1], "DENY:l3_qa_planner_turn_only")
            self.assertIsNone(gd._check_run_workflow({"Script": wf_script}, cfg, repo=repo, payload=p_plan))

            # (e) explicit hydrogen model on [L3]/swarm DENIED; routine non-[L3] swarm hydrogen-medium ALLOWED
            hit_e1 = gd._check_invoke_subagent(
                {"TypeName": "self", "Role": "Audit [L3]", "Prompt": "deep audit", "Model": "gemini-4-hydrogen-high"},
                cfg,
                payload=p_plan,
                repo=repo,
            )
            self.assertIsNotNone(hit_e1)
            self.assertEqual(hit_e1[1], "DENY:l3_qa_planner_turn_only")
            hit_e2 = gd._check_swarm(
                {"action": "add", "name": "qa1", "model": "gemini-4-hydrogen-medium", "brief": "[L3] Cold-Ctx QA audit"},
                cfg,
                payload=p_plan,
                repo=repo,
            )
            self.assertIsNotNone(hit_e2)
            self.assertEqual(hit_e2[1], "DENY:l3_qa_planner_turn_only")
            self.assertIsNone(
                gd._check_swarm(
                    {"action": "add", "name": "w1", "model": "gemini-4-hydrogen-medium", "brief": "implement unit test slice"},
                    cfg,
                    payload=p_exec,
                    repo=repo,
                )
            )

            # (f) ship/push blocked while pending_l3_planner_handoff=True
            hs_ship = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertTrue(hs_ship.get("pending_l3_planner_handoff"))
            ship_res = gc.check_pre_push_flight(["git push origin master"], repo, {}, hs_ship)
            self.assertIsNotNone(ship_res)
            self.assertEqual(ship_res[0], "deny")
            self.assertIn("pending_l3_planner_handoff", ship_res[1])

            # (g) planner_post_tool exit_plan_mode -> execution; enter_plan_mode / PreInvocation [plan review]|neon -> planning & clears pending
            import contextlib  # noqa: E402
            import io  # noqa: E402
            from unittest import mock  # noqa: E402

            def _run_io(fn: Any, arg: Any, text: str) -> None:
                fake_in = io.StringIO(text)
                fake_in.isatty = lambda: False  # type: ignore[method-assign]
                with mock.patch.object(sys, "stdin", fake_in), contextlib.redirect_stdout(io.StringIO()):
                    fn(arg)

            hook_file.write_text(json.dumps({"turn_id": 1, "turn_sig": "1:abc", "plan_phase": "planning", "pending_l3_planner_handoff": False}), encoding="utf-8")
            _run_io(pt._run_post_tool_inner, False, json.dumps({**base_payload, "modelName": "gemini-4-neon-high", "toolCall": {"name": "exit_plan_mode", "args": {"plan": "1. Edit src/a.py"}}}))
            self.assertEqual(json.loads(hook_file.read_text(encoding="utf-8")).get("plan_phase"), "execution")

            hook_file.write_text(json.dumps({"turn_id": 1, "turn_sig": "1:abc", "plan_phase": "execution", "pending_l3_planner_handoff": True, "prompt_hash": "abc", "last_invocation_num": 1, "last_activity_ts": time.time()}), encoding="utf-8")
            _run_io(pi._run_pre_invocation_inner, time.monotonic(), json.dumps({**base_payload, "modelName": "gemini-4-neon-high", "lastUserInput": "[plan review] review", "invocationNum": 2}))
            hs_after_pi = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(hs_after_pi.get("plan_phase"), "planning")
            self.assertFalse(hs_after_pi.get("pending_l3_planner_handoff"))

            hook_file.write_text(json.dumps({"turn_id": 1, "turn_sig": "1:abc", "plan_phase": "execution", "pending_l3_planner_handoff": True}), encoding="utf-8")
            _run_io(pt._run_post_tool_inner, False, json.dumps({**base_payload, "modelName": "gemini-4-hydrogen-high", "toolCall": {"name": "enter_plan_mode", "args": {"reason": "L3 QA handoff"}}}))
            hs_after_epm = json.loads(hook_file.read_text(encoding="utf-8"))
            self.assertEqual(hs_after_epm.get("plan_phase"), "planning")
            self.assertFalse(hs_after_epm.get("pending_l3_planner_handoff"))


class TestV2303ParallelStaticVerify(unittest.TestCase):
    """Regression suite for v2.30.3: parallel deterministic run_static_checks & memoized get_added_lines."""

    def test_parallel_run_static_checks_matches_sequential_order_and_memoizes_added_lines(self) -> None:
        from types import SimpleNamespace  # noqa: E402
        from unittest import mock  # noqa: E402

        vu_lines = (PLUGIN_ROOT / "scripts" / "verify_universal.py").read_text(encoding="utf-8").splitlines()
        self.assertLess(len(vu_lines), 1500)

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / ".agents" / "docs").mkdir(parents=True)
            (repo / "src").mkdir(parents=True)
            (repo / "bad.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
            (repo / "src" / "app.cs").write_text("// ok\nvar x = legacyApi();\n", encoding="utf-8")
            (repo / ".agents" / "docs" / "EXTRA_REQUESTS.md").write_text("- REQ|qa -> verify\n", encoding="utf-8")
            profile: dict[str, Any] = {
                "schema_version": 5,
                "extra_requests_file": ".agents/docs/EXTRA_REQUESTS.md",
                "diff_rules": [
                    {
                        "path_prefix": "src/",
                        "forbid_regex": r"legacyApi\(",
                        "message": "Avoid legacyApi().",
                    }
                ],
                "key_parity_rules": [
                    {
                        "path": "src/app.cs",
                        "target_section_regex": r"(.*)",
                        "added_key_regex": r"missingKey_(\w+)",
                        "ref_regex": r"legacyApi",
                        "ref_path_prefixes": ["src/"],
                        "ref_message": "Ref `{key}` missing.",
                    }
                ],
            }
            changed = ["bad.py", "src/app.cs"]

            with mock.patch.dict(os.environ, {"VERIFY_SEQ": "1"}):
                seq_res = verify_universal.run_static_checks(repo, profile, changed=changed)
            with mock.patch.dict(os.environ, {"VERIFY_SEQ": "0"}):
                par_res = verify_universal.run_static_checks(repo, profile, changed=changed)

            self.assertEqual(seq_res, par_res)
            self.assertGreaterEqual(len(par_res[1]), 2, par_res[1])
            self.assertGreaterEqual(len(par_res[2]), 1, par_res[2])

            (repo / ".git").mkdir()
            diff_calls: list[str] = []
            orig_compute = verify_universal._compute_added_lines

            def _fake_compute(r: Path, rel: str) -> list[tuple[int, str]]:
                diff_calls.append(rel)
                if rel == "src/app.cs":
                    return [(1, "var x = legacyApi();")]
                return orig_compute(r, rel)

            with mock.patch.object(verify_universal, "_compute_added_lines", side_effect=_fake_compute):
                with mock.patch.dict(os.environ, {"VERIFY_SEQ": "0"}):
                    r1 = verify_universal.run_static_checks(repo, profile, changed=["src/app.cs"])
                    self.assertEqual(diff_calls.count("src/app.cs"), 1, diff_calls)
                    r2 = verify_universal.run_static_checks(repo, profile, changed=["src/app.cs"])
                    self.assertEqual(diff_calls.count("src/app.cs"), 2, diff_calls)
                    self.assertEqual(r1, r2)
                    r_ov = verify_universal.run_static_checks(
                        repo,
                        profile,
                        changed=["src/app.cs"],
                        added_lines_override={"src/app.cs": [(77, "var y = okApi();")]},
                    )
                    self.assertEqual(diff_calls.count("src/app.cs"), 2, diff_calls)
                    self.assertFalse(any("Avoid legacyApi" in f for f in r_ov[1]), r_ov[1])

    def test_concurrent_run_static_checks_isolated_scopes(self) -> None:
        import concurrent.futures  # noqa: E402
        import threading  # noqa: E402
        from unittest import mock  # noqa: E402

        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            repo1 = Path(td1)
            repo2 = Path(td2)
            for repo, api in ((repo1, "legacyApi()"), (repo2, "okApi()")):
                (repo / ".git").mkdir()
                (repo / "src").mkdir()
                (repo / "src" / "app.cs").write_text(f"var x = {api};\n", encoding="utf-8")

            prof: dict[str, Any] = {
                "schema_version": 5,
                "diff_rules": [{"path_prefix": "src/", "forbid_regex": r"legacyApi\(", "message": "Avoid legacyApi()."}],
            }
            barrier = threading.Barrier(2)
            lock = threading.Lock()
            seen: dict[str, int] = {}

            def _fake_compute(r: Path, rel: str) -> list[tuple[int, str]]:
                with lock:
                    seen[str(r)] = seen.get(str(r), 0) + 1
                if str(r) == str(repo1):
                    return [(1, "var x = legacyApi();")]
                return [(1, "var x = okApi();")]

            def _worker(r: Path) -> tuple[list[str], list[str], list[str]]:
                barrier.wait(timeout=5)
                return verify_universal.run_static_checks(r, prof, changed=["src/app.cs"])

            with mock.patch.object(verify_universal, "_compute_added_lines", side_effect=_fake_compute):
                with mock.patch.dict(os.environ, {"VERIFY_SEQ": "0"}):
                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                        f1 = pool.submit(_worker, repo1)
                        f2 = pool.submit(_worker, repo2)
                        res1 = f1.result(timeout=10)
                        res2 = f2.result(timeout=10)

            self.assertTrue(any("Avoid legacyApi" in f for f in res1[1]), res1[1])
            self.assertFalse(any("Avoid legacyApi" in f for f in res2[1]), res2[1])
            self.assertEqual(seen.get(str(repo1)), 1, seen)
            self.assertEqual(seen.get(str(repo2)), 1, seen)


def _stamp_plugin_tests_passed() -> None:
    art_dir = (os.environ.get("PLANNER_ARTIFACT_DIR") or os.environ.get("CAVERN_ARTIFACT_DIR") or "").strip()
    if not art_dir or os.environ.get("PLANNER_NO_HOOK_STAMP"):
        return
    hook_file = Path(art_dir) / "scratch" / ".hook_state.json"
    try:
        hook_file.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = json.loads(hook_file.read_text(encoding="utf-8")) if hook_file.is_file() else {}
        now = time.time()
        last_pe = float(data.get("last_plugin_edit_ts") or 0.0)
        data["last_plugin_test_ts"] = max(now, last_pe)
        data["needs_plugin_tests"] = False
        hook_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


class TestV2310CacheAwareModelAdvisor(unittest.TestCase):
    """v2.31.0: Cache-aware Gemini Helium/Neon phase-gate advisor, seeded Helium mode & auto NEXT_MODEL handoff."""

    def test_seeded_helium_and_l3_guard_blocks_helium_exec(self) -> None:
        import model_mode_cache as mmc  # noqa: E402
        import planner_guard_delegation as gd  # noqa: E402
        import schema_migrations as sm  # noqa: E402

        self.assertEqual(mmc.SEEDED_MODEL_MODES["gemini-helium"]["mode"], "lean")
        cfg = sm.resolve_delegation_config(None)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            art = Path(tmp) / "art"
            (repo / ".git").mkdir(parents=True)
            art.mkdir(parents=True)
            p_he = {"workspace": str(repo), "artifactDir": str(art), "modelName": "gemini-helium-high"}
            hit = gd._check_invoke_subagent(
                {"TypeName": "self", "Role": "QA Destroyer [L3]", "Prompt": "cold-ctx QA audit", "Model": "inherit"},
                cfg,
                payload=p_he,
                repo=repo,
            )
            self.assertIsNotNone(hit)
            self.assertEqual(hit[1], "DENY:l3_qa_planner_turn_only")

    def test_phase_gate_and_auto_handoff_next_model(self) -> None:
        import model_advisor as ma  # noqa: E402

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / ".agents" / "docs" / "blueprints").mkdir(parents=True)
            bp = repo / ".agents" / "docs" / "blueprints" / "BP_DEMO.md"
            bp.write_text(
                "BP_META|id=BP_DEMO|status=ACTIVE|h1_wave=W4\n"
                "SLICE|W3|UI polish|a->b|ok\n"
                "SLICE_DAG|W3|deps=none|writes=ui.cs|reads=none|locks=none|tier=L2\n"
                "SLICE|W4|Service worker|a->b|ok\n"
                "SLICE_DAG|W4|deps=W3|writes=svc.cs|reads=none|locks=proot_build,manifest|tier=L3\n"
                "STUB|W6|Future H2 extension -> gate: zero regressions.\n",
                encoding="utf-8",
            )
            ho = repo / ".agents" / "docs" / "HANDOFF.md"

            # 1) W4 (L3 + proot_build) -> exec_neon (Gemini Neon Medium); Helium triggers advise_switch
            ho.write_text("# Session Handoff\nROADMAP|.agents/docs/blueprints/BP_DEMO.md\nWAVE|W4\n", encoding="utf-8")
            adv_w4 = ma.advise_model(repo, current_model="gemini-helium-high", prompt="continua", host_id="antigravity-termux")
            self.assertEqual(adv_w4["phase"], "exec_neon")
            self.assertEqual(adv_w4["recommended_model"], "Gemini Neon (Medium)")
            self.assertEqual(adv_w4["gate_action"], "advise_switch")

            # 2) W3 (L2, no heavy locks) -> exec_helium (Gemini Helium High); Neon High advises switch
            ho.write_text("# Session Handoff\nROADMAP|.agents/docs/blueprints/BP_DEMO.md\nWAVE|W3\n", encoding="utf-8")
            adv_w3 = ma.advise_model(repo, current_model="gemini-4-neon-high", prompt="continua", host_id="antigravity-termux")
            self.assertEqual(adv_w3["phase"], "exec_helium")
            self.assertEqual(adv_w3["recommended_model"], "Gemini Helium (High)")
            self.assertEqual(adv_w3["gate_action"], "advise_switch")

            # 3) W6 (STUB|) on Helium -> planning phase + SWITCH_FIRST hard stop
            ho.write_text("# Session Handoff\nROADMAP|.agents/docs/blueprints/BP_DEMO.md\nWAVE|W6\n", encoding="utf-8")
            adv_w6_he = ma.advise_model(repo, current_model="gemini-helium-high", prompt="continua", host_id="antigravity-termux")
            self.assertEqual(adv_w6_he["phase"], "planning")
            self.assertEqual(adv_w6_he["recommended_model"], "Gemini Neon (High)")
            self.assertEqual(adv_w6_he["gate_action"], "switch_first")
            cues = ma.format_pre_invocation_cues(adv_w6_he)
            self.assertTrue(any("MODEL_PHASE_GATE|SWITCH_FIRST" in c for c in cues))

            # 4) W6 (STUB|) on Neon High -> ok + PLAN_THEN_FRESH_CHAT pause cue
            adv_w6_ne = ma.advise_model(repo, current_model="gemini-4-neon-high", prompt="continua", host_id="antigravity-termux")
            self.assertEqual(adv_w6_ne["gate_action"], "ok")
            self.assertTrue(adv_w6_ne["post_plan_fresh_chat"])
            cues_ne = ma.format_pre_invocation_cues(adv_w6_ne)
            self.assertTrue(any("PLAN_THEN_FRESH_CHAT" in c for c in cues_ne))

            # 5) Explicit user override bypasses switch_first
            adv_ovr = ma.advise_model(repo, current_model="gemini-helium-high", prompt="continua mesmo assim", host_id="antigravity-termux")
            self.assertEqual(adv_ovr["gate_action"], "ok")

            # 6) Orchestrator always triggers switch_first on planning and advise_switch on exec
            adv_orch = ma.advise_model(repo, current_model="gemini-pro-orchestrator-neon", prompt="continua", host_id="antigravity-termux")
            self.assertEqual(adv_orch["gate_action"], "switch_first")

            # 7) infer_next_handoff_model produces expected NEXT_MODEL for W4 vs W3 vs W6
            self.assertEqual(ma.infer_next_handoff_model(repo, roadmap=str(bp), wave="W4", host_id="antigravity-termux")["recommended_model"], "Gemini Neon (Medium)")
            self.assertEqual(ma.infer_next_handoff_model(repo, roadmap=str(bp), wave="W3", host_id="antigravity-termux")["recommended_model"], "Gemini Helium (High)")
            self.assertEqual(ma.infer_next_handoff_model(repo, roadmap=str(bp), wave="W6", host_id="antigravity-termux")["recommended_model"], "Gemini Neon (High)")


class TestV2311AsyncYieldAntiThoughtLeak(unittest.TestCase):
    """Ensure no plugin rule/skill/hook instructs forced `empty reply (0 text)` async yields."""

    def test_v2311_no_empty_reply_directives_and_clean_polling_guidance(self) -> None:
        forbidden = ("empty reply (0 text", "+empty reply", "+ empty reply", "w/ empty reply")
        for rel in (
            "rules/AGENTS.md",
            "skills/dynamic-planner/SKILL.md",
            "hooks/planner_guard_polling.py",
        ):
            text = (PLUGIN_ROOT / rel).read_text(encoding="utf-8")
            low = text.lower()
            for bad in forbidden:
                self.assertNotIn(bad, low, f"{rel} still contains `{bad}` which triggers Neon thought leakage")

        rules_text = (PLUGIN_ROOT / "rules/AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("1 short status line", rules_text)
        self.assertIn("[Background Task Notification]", rules_text)

        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as art:
            repo = Path(td)
            (repo / ".agents").mkdir(parents=True)
            rc, err, deny_sched = run_hook(
                "planner_guard_polling.py",
                {
                    "workspacePaths": [str(repo)],
                    "artifactDirectoryPath": art,
                    "toolCall": {"name": "schedule", "args": {"DurationSeconds": 15, "Prompt": "check build"}},
                },
            )
            self.assertEqual(rc, 0, err)
            self.assertEqual(deny_sched["decision"], "deny")
            self.assertIn("brief 1-line status", deny_sched["reason"])
            self.assertNotIn("w/ empty reply", deny_sched["reason"])


def main() -> int:
    global FAST_MODE
    parser = argparse.ArgumentParser(description="Run Dynamic Fractal Planner regression tests.")
    parser.add_argument("--fast", action="store_true", help="Run in-memory single-process tests (<5s).")
    parser.add_argument("--full", action="store_true", help="Run full subprocess integration tests (default).")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose per-test output (verbosity=2).")
    args, remaining = parser.parse_known_args()
    FAST_MODE = bool(args.fast and not args.full)

    loader = unittest.TestLoader()
    targets = [r for r in remaining if not r.startswith("-")]
    if targets:
        suite = loader.loadTestsFromNames(targets, sys.modules[__name__])
    else:
        suite = loader.loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2 if args.verbose else 1)
    result = runner.run(suite)
    if result.wasSuccessful():
        _stamp_plugin_tests_passed()
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
