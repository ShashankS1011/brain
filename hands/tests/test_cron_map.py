"""Tests for home/tools/cron-map/run.py (issue #2392)."""
from __future__ import annotations

import ast
import contextlib
import datetime as dt
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "home" / "tools" / "cron-map" / "run.py"

spec = importlib.util.spec_from_file_location("cron_map", TOOL)
cm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cm)

NOW = dt.datetime(2026, 12, 15, 6, 0, tzinfo=dt.timezone.utc)


def _real_fire_minutes():
    lib_dir = str(REPO / "bin" / "lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import cron_policy

    return cron_policy.fire_minutes


class CronMapPolicyContractTest(unittest.TestCase):
    def test_imports_cron_policy_and_has_no_toml_parser(self):
        src = TOOL.read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertIn("cron_policy", imported)
        self.assertNotIn("tomllib", imported)
        self.assertNotIn("tomli", imported)
        self.assertNotIn("toml", imported)
        self.assertIn("load", src)
        self.assertIn("fire_minutes", src)

    def test_brain_cron_toml_and_docs_present(self):
        cron_doc = tomllib.loads((REPO / "brain" / "cron.toml").read_text(encoding="utf-8"))
        job = cron_doc["jobs"]["cron-map"]
        self.assertEqual(job["command"], "bin/box cron-map")
        self.assertEqual(job["schedule"], "5 */6 * * *")

        docs = (REPO / "docs" / "mind.md").read_text(encoding="utf-8")
        self.assertIn("cron-map", docs)
        self.assertIn("state/home/work/cron-map.json", docs)


class CronMapBehaviorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "brain").mkdir(parents=True)
        (self.root / "brain" / "agents").mkdir(parents=True)
        (self.root / "evals").mkdir(parents=True)
        (self.root / "brain" / "cron.toml").write_text("", encoding="utf-8")
        (self.root / "evals" / "cron.pinned.toml").write_text("", encoding="utf-8")
        self.out_file = self.root / "state" / "home" / "work" / "cron-map.json"
        self.state_dir = self.root / "state" / "box" / "tools" / "cron-map"
        self.fire_minutes = _real_fire_minutes()

        self.brain_entries = [
            {
                "name": "teeny.operator",
                "expr": "*/20 * * * *",
                "tz": "UTC",
                "command": "bin/operator",
            }
        ]
        self.pinned_entries = [
            {
                "name": "teeny.receipts",
                "expr": "30 2,14 * * *",
                "tz": "Asia/Kolkata",
                "command": "bin/receipts",
            },
            {
                "name": "teeny.unscheduled-pinned",
                "expr": "0 4 * * *",
                "tz": "UTC",
                "command": "bin/doctor",
            },
        ]

    def _fake_importer(self, brain_err: Exception | None = None, pinned_err: Exception | None = None):
        brain_entries = self.brain_entries
        pinned_entries = self.pinned_entries

        def _fake_load(cron_toml: Path, pinned_toml: Path | None, **kwargs):
            if pinned_toml is None:
                if brain_err:
                    raise brain_err
                return list(brain_entries)
            if pinned_err:
                raise pinned_err
            return list(brain_entries) + list(pinned_entries)

        def _importer(_root: Path):
            return _fake_load, self.fire_minutes

        return _importer

    def _run(self, pulse_data, *, import_policy=None, seed_streaks=True):
        if seed_streaks and not (self.state_dir / "streaks.json").exists():
            self.state_dir.mkdir(parents=True, exist_ok=True)
            (self.state_dir / "streaks.json").write_text("{}", encoding="utf-8")
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cm.main(
                [],
                root=self.root,
                out_file=self.out_file,
                state_dir=self.state_dir,
                read_pulse=lambda: pulse_data,
                import_policy=import_policy or self._fake_importer(),
                now=NOW,
            )
        parsed = json.loads(out.getvalue().strip()) if out.getvalue().strip() else None
        return code, parsed, err.getvalue()

    def test_joins_brain_and_pinned_jobs_unscheduled_orphan_and_schedule_mismatch(self):
        # 30 2,14 * * * Asia/Kolkata == 21:00Z and 09:00Z, so 16:00Z is 7 hours off -> schedule_mismatch: true
        pulse = {
            "jobs": [
                {
                    "id": "96440d95",
                    "name": "teeny.receipts",
                    "last_status": "error",
                    "last_at": "2026-12-14T16:00:00Z",
                    "runs_48h": 4,
                    "errors_48h": 4,
                    "run_statuses": ["ok", "error", "error", "error"],
                },
                {
                    "id": "op123",
                    "name": "teeny.operator",
                    "last_status": "ok",
                    "last_at": "2026-12-15T05:40:00Z",
                    "runs_48h": 2,
                    "errors_48h": 0,
                },
                {
                    "id": "c5299d36",
                    "name": "teeny.orphan-job",
                    "last_status": "error",
                    "last_at": "2026-12-14T12:00:00Z",
                    "runs_48h": 3,
                    "errors_48h": 3,
                },
            ],
            "outcomes": {
                "failing": [
                    {"job": "teeny.receipts", "where": "frozen: a pinned job (evals/cron.pinned.toml); the operator's to fix"},
                    {"job": "teeny.orphan-job", "where": "unknown: in neither cron file"},
                ]
            },
        }
        code, res, _ = self._run(pulse)
        self.assertEqual(code, 0)
        by_id = {j["id"]: j for j in res["jobs"]}

        rec = by_id["96440d95"]
        self.assertEqual(rec["file"], "evals/cron.pinned.toml")
        self.assertEqual(rec["key"], "receipts")
        self.assertEqual(rec["command"], "bin/receipts")
        self.assertFalse(rec["orphan"])
        self.assertTrue(rec["schedule_mismatch"])
        self.assertEqual(rec["consecutive_errors"], 3)

        op = by_id["op123"]
        self.assertEqual(op["file"], "brain/cron.toml")
        self.assertEqual(op["key"], "operator")
        self.assertEqual(op["command"], "bin/operator")
        self.assertFalse(op["schedule_mismatch"])

        orp = by_id["c5299d36"]
        self.assertIsNone(orp["file"])
        self.assertIsNone(orp["command"])
        self.assertTrue(orp["orphan"])
        self.assertEqual(res["orphans"], ["c5299d36"])
        self.assertIn("unscheduled-pinned", res["unscheduled"])
        self.assertIn("96440d95", res["failing"])
        self.assertIn("c5299d36", res["failing"])
        self.assertTrue(self.out_file.is_file())

    def test_orphan_is_copied_from_pulse_where_and_never_recomputed(self):
        # Job missing from cron files, yet pulse's `where` does not say `unknown` -> orphan stays False
        pulse = {
            "jobs": [{"id": "j1", "name": "teeny.ghost", "last_status": "error"}],
            "outcomes": {"failing": [{"job": "teeny.ghost", "where": "yours: brain/cron.toml"}]},
        }
        code, res, _ = self._run(pulse)
        self.assertEqual(code, 0)
        self.assertFalse(res["jobs"][0]["orphan"])
        self.assertEqual(res["orphans"], [])

    def test_consecutive_errors_state_file_persistence_and_pruning(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "streaks.json").write_text(
            json.dumps({"op123": {"last_run_at": "2026-12-15T05:00:00Z", "streak": 2}, "stale_id": {"last_run_at": "x", "streak": 9}}),
            encoding="utf-8",
        )
        # Same timestamp keeps streak=2; newer error increments to 3; ok resets to 0
        pulse_same = {"jobs": [{"id": "op123", "name": "teeny.operator", "last_status": "error", "last_at": "2026-12-15T05:00:00Z"}]}
        _, res_same, _ = self._run(pulse_same, seed_streaks=False)
        self.assertEqual(res_same["jobs"][0]["consecutive_errors"], 2)

        streaks_saved = json.loads((self.state_dir / "streaks.json").read_text(encoding="utf-8"))
        self.assertNotIn("stale_id", streaks_saved)

        pulse_newer_err = {"jobs": [{"id": "op123", "name": "teeny.operator", "last_status": "error", "last_at": "2026-12-15T05:20:00Z"}]}
        _, res_err, _ = self._run(pulse_newer_err, seed_streaks=False)
        self.assertEqual(res_err["jobs"][0]["consecutive_errors"], 3)

        pulse_ok = {"jobs": [{"id": "op123", "name": "teeny.operator", "last_status": "ok", "last_at": "2026-12-15T05:40:00Z"}]}
        _, res_ok, _ = self._run(pulse_ok, seed_streaks=False)
        self.assertEqual(res_ok["jobs"][0]["consecutive_errors"], 0)

    def test_pulse_cli_failure_timeout_and_invalid_json_exit_1_preserving_previous_map(self):
        self.out_file.parent.mkdir(parents=True, exist_ok=True)
        self.out_file.write_text('{"preserved": true}', encoding="utf-8")

        for fake_run in (
            mock.Mock(return_value=subprocess.CompletedProcess(["teeny", "pulse"], 1, "", "boom")),
            mock.Mock(side_effect=subprocess.TimeoutExpired(["teeny", "pulse"], 60)),
            mock.Mock(return_value=subprocess.CompletedProcess(["teeny", "pulse"], 0, "not-json{", "")),
        ):
            out = io.StringIO()
            err = io.StringIO()
            with mock.patch.object(cm.subprocess, "run", fake_run):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cm.main([], root=self.root, out_file=self.out_file, state_dir=self.state_dir)
            self.assertEqual(code, 1)
            self.assertEqual(self.out_file.read_text(encoding="utf-8"), '{"preserved": true}')

    def test_partial_pulse_rows_missing_id_or_name(self):
        pulse = {
            "jobs": [
                {"name": "teeny.operator", "last_status": "ok"},
                {"id": "only-id-1", "last_status": "error"},
                {"id": "bad-cnt-1", "name": "teeny.operator", "last_status": "ok", "runs_48h": float("inf"), "errors_48h": "many"},
            ]
        }
        code, res, _ = self._run(pulse)
        self.assertEqual(code, 0)
        row_no_id, row_no_name, row_bad_cnt = res["jobs"]
        self.assertIsNone(row_no_id["id"])
        self.assertEqual(row_no_id["key"], "operator")
        self.assertTrue(row_no_id["partial"])
        self.assertEqual(row_no_name["id"], "only-id-1")
        self.assertIsNone(row_no_name["name"])
        self.assertIsNone(row_no_name["key"])
        self.assertTrue(row_no_name["partial"])
        self.assertEqual(row_bad_cnt["runs_48h"], 0)
        self.assertEqual(row_bad_cnt["errors_48h"], 0)
        self.assertTrue(row_bad_cnt["partial"])

    def test_cron_policy_import_error_or_single_file_failure_exits_2(self):
        pulse = {
            "jobs": [{"id": "96440d95", "name": "teeny.receipts", "last_status": "error"}],
            "outcomes": {"failing": [{"job": "teeny.receipts", "where": "frozen: a pinned job (evals/cron.pinned.toml)"}]},
        }

        def _missing_importer(_root: Path):
            raise ImportError("cannot import cron_policy")

        code_imp, res_imp, _ = self._run(pulse, import_policy=_missing_importer)
        self.assertEqual(code_imp, 2)
        self.assertEqual(res_imp["jobs"][0]["file"], "unparsed:evals/cron.pinned.toml")
        self.assertFalse(res_imp["jobs"][0]["orphan"])
        self.assertIn("frozen", res_imp["jobs"][0]["where"])

        code_parse, res_parse, _ = self._run(pulse, import_policy=self._fake_importer(pinned_err=ValueError("bad toml")))
        self.assertEqual(code_parse, 2)
        self.assertEqual(res_parse["jobs"][0]["file"], "unparsed:evals/cron.pinned.toml")
        self.assertFalse(res_parse["jobs"][0]["orphan"])

    def test_unexpandable_expression_or_timezone_sets_schedule_mismatch_null(self):
        self.brain_entries = [
            {"name": "teeny.operator", "expr": "bad-expr * * * *", "tz": "Invalid/Zone", "command": "bin/operator"},
            {"name": "teeny.bad-month", "expr": "0 12 * 99 *", "tz": "UTC", "command": "bin/operator"},
        ]
        pulse = {
            "jobs": [
                {"id": "op123", "name": "teeny.operator", "last_status": "ok", "last_at": "2026-12-15T05:00:00Z"},
                {"id": "bm1", "name": "teeny.bad-month", "last_status": "ok", "last_at": "2026-12-15T12:00:00Z"},
            ]
        }
        code, res, _ = self._run(pulse)
        self.assertEqual(code, 0)
        self.assertIsNone(res["jobs"][0]["schedule_mismatch"])
        self.assertIsNone(res["jobs"][1]["schedule_mismatch"])

    def test_weekly_schedule_mismatch_checks_calendar_day_and_pulse_requests_two_days(self):
        # 2026-12-15 is a Tuesday; a Monday-only job (`0 9 * * 1`) running on Tuesday 09:00Z must mismatch,
        # while running on Monday 2026-12-14 09:05Z matches.
        self.brain_entries = [
            {"name": "teeny.weekly", "expr": "0 9 * * 1", "tz": "UTC", "command": "bin/operator"},
        ]
        pulse_tue = {"jobs": [{"id": "w1", "name": "teeny.weekly", "last_status": "ok", "last_at": "2026-12-15T09:00:00Z"}]}
        _, res_tue, _ = self._run(pulse_tue)
        self.assertTrue(res_tue["jobs"][0]["schedule_mismatch"])

        pulse_mon = {"jobs": [{"id": "w1", "name": "teeny.weekly", "last_status": "ok", "last_at": "2026-12-14T09:05:00Z"}]}
        _, res_mon, _ = self._run(pulse_mon)
        self.assertFalse(res_mon["jobs"][0]["schedule_mismatch"])

        fake_run = mock.Mock(return_value=subprocess.CompletedProcess(["teeny", "pulse"], 0, '{"jobs": []}', ""))
        with mock.patch.object(cm.subprocess, "run", fake_run):
            cm._read_pulse_from_cli()
        called_argv = fake_run.call_args[0][0]
        self.assertEqual(called_argv[1], "pulse")
        self.assertEqual(json.loads(called_argv[2]), {"days": 2})

    def test_pinned_recovery_preserves_brain_dir_for_agent_defs(self):
        seen_parents: list[Path] = []
        seen_agents_dirs: list[bool] = []

        def _fake_load(cron_toml: Path, pinned_toml: Path | None, **kwargs):
            seen_parents.append(cron_toml.parent.resolve())
            seen_agents_dirs.append((cron_toml.parent / "agents").is_dir())
            if pinned_toml is None:
                raise ValueError("broken brain/cron.toml")
            return list(self.pinned_entries)

        pulse = {"jobs": [{"id": "96440d95", "name": "teeny.receipts", "last_status": "ok"}]}
        code, res, _ = self._run(pulse, import_policy=lambda _root: (_fake_load, self.fire_minutes))
        self.assertEqual(code, 2)
        self.assertEqual(res["jobs"][0]["file"], "evals/cron.pinned.toml")
        self.assertIn(".cron-map-recovery-", seen_parents[-1].name)
        self.assertTrue(seen_agents_dirs[-1])

    def test_missing_or_corrupt_streaks_file_renames_bad_and_marks_partial(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        streaks = self.state_dir / "streaks.json"
        streaks.write_text("{broken json", encoding="utf-8")

        pulse = {"jobs": [{"id": "op123", "name": "teeny.operator", "last_status": "error", "last_at": "2026-12-15T05:00:00Z"}]}
        code, res, _ = self._run(pulse, seed_streaks=False)
        self.assertEqual(code, 0)
        self.assertTrue((self.state_dir / "streaks.json.bad").is_file())
        self.assertEqual(res["jobs"][0]["consecutive_errors"], 1)
        self.assertTrue(res["jobs"][0]["partial"])

    def test_concurrent_lock_held_exits_4(self):
        pulse = {"jobs": []}
        with cm._acquire_lock(self.state_dir / "lock"):
            code, res, err = self._run(pulse)
        self.assertEqual(code, 4)
        self.assertIsNone(res)
        self.assertIn("locked", err)

    def test_unwritable_work_file_exits_3_and_prints_stdout(self):
        # Point out_file inside an existing file path so mkdir/mkstemp fails with OSError across OSes
        blocker = self.root / "not_a_dir"
        blocker.write_text("x", encoding="utf-8")
        bad_out = blocker / "cron-map.json"

        out = io.StringIO()
        err = io.StringIO()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "streaks.json").write_text("{}", encoding="utf-8")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cm.main(
                [],
                root=self.root,
                out_file=bad_out,
                state_dir=self.state_dir,
                read_pulse=lambda: {"jobs": []},
                import_policy=self._fake_importer(),
                now=NOW,
            )
        self.assertEqual(code, 3)
        parsed = json.loads(out.getvalue().strip())
        self.assertEqual(parsed["jobs"], [])

    def test_recovery_copy_avoids_copytree_and_copystat(self):
        def _fake_load(cron_toml: Path, pinned_toml: Path | None, **kwargs):
            if pinned_toml is None:
                raise ValueError("broken brain/cron.toml")
            return list(self.pinned_entries)

        pulse = {"jobs": [{"id": "96440d95", "name": "teeny.receipts", "last_status": "ok"}]}
        with (
            mock.patch.object(cm.shutil, "copytree", side_effect=AssertionError("copytree must not be used")),
            mock.patch.object(cm.shutil, "copystat", side_effect=AssertionError("copystat must not be used")),
        ):
            code, res, _ = self._run(pulse, import_policy=lambda _root: (_fake_load, self.fire_minutes))
        self.assertEqual(code, 2)
        self.assertEqual(res["jobs"][0]["file"], "evals/cron.pinned.toml")

    def test_runs_history_reconciles_with_persisted_streak_boundary(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "streaks.json").write_text(
            json.dumps({"op1": {"last_run_at": "2026-12-20T06:00:00Z", "streak": 3}}),
            encoding="utf-8",
        )
        pulse = {
            "jobs": [
                {
                    "id": "op1",
                    "name": "teeny.operator",
                    "last_status": "error",
                    "last_at": "2026-12-21T06:00:00Z",
                    "runs_history": [
                        {"at": "2026-12-21T06:00:00Z", "status": "error"},
                        {"at": "2026-12-20T06:00:00Z", "status": "error"},
                    ],
                }
            ]
        }
        code, res, _ = self._run(pulse, seed_streaks=False)
        self.assertEqual(code, 0)
        self.assertEqual(res["jobs"][0]["consecutive_errors"], 4)

        pulse_ok = {
            "jobs": [
                {
                    "id": "op1",
                    "name": "teeny.operator",
                    "last_status": "ok",
                    "last_at": "2026-12-22T06:00:00Z",
                    "runs_history": [
                        {"at": "2026-12-22T06:00:00Z", "status": "ok"},
                        {"at": "2026-12-21T06:00:00Z", "status": "error"},
                    ],
                }
            ]
        }
        code2, res2, _ = self._run(pulse_ok, seed_streaks=False)
        self.assertEqual(code2, 0)
        self.assertEqual(res2["jobs"][0]["consecutive_errors"], 0)

    def test_pulse_jobs_uses_job_id_for_duplicate_names(self):
        import types

        lib_dir = str(REPO / "bin" / "lib")
        hands_lib = str(REPO / "hands" / "lib")
        for p in (lib_dir, hands_lib):
            if p not in sys.path:
                sys.path.insert(0, p)

        had_fcntl = "fcntl" in sys.modules
        if not had_fcntl:
            sys.modules["fcntl"] = types.SimpleNamespace(flock=lambda *_a: None, LOCK_EX=2, LOCK_NB=4, LOCK_UN=8)
        try:
            import pulse as pulse_mod
        finally:
            if not had_fcntl and "pulse" not in sys.modules:
                sys.modules.pop("fcntl", None)

        fake_jobs = [
            {"id": "j1", "name": "teeny.dup", "job_type": "script", "expression": "0 * * * *", "enabled": True},
            {"id": "j2", "name": "teeny.dup", "job_type": "script", "expression": "0 * * * *", "enabled": True},
        ]
        now_ms = int(NOW.timestamp() * 1000)
        fake_runs = [
            {"job_id": "j1", "status": "ok", "finished_ms": now_ms - 1000},
            {"job_id": "j2", "status": "error", "finished_ms": now_ms - 500},
        ]
        with (
            mock.patch.object(pulse_mod.cron_store, "jobs", return_value=fake_jobs),
            mock.patch.object(pulse_mod.cron_store, "runs", return_value=fake_runs),
            mock.patch.object(
                pulse_mod.cron_store,
                "last_runs",
                return_value={"j1": fake_runs[0], "j2": fake_runs[1]},
            ),
            mock.patch.object(
                pulse_mod, "_tick_failures", return_value={"failed": 0, "last_error": None, "last_failures": []}
            ),
        ):
            out = pulse_mod.jobs(NOW.timestamp() - 3600)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["runs_history"][0]["status"], "ok")
        self.assertEqual(out[1]["runs_history"][0]["status"], "error")


if __name__ == "__main__":
    unittest.main()
