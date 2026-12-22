"""Contract tests for the live memory promise report (issue #3383)."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
TOOL = Path("home/tools/promises-due/run.py")
SPEC = importlib.util.spec_from_file_location("promises_due", REPO / TOOL)
promises_due = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(promises_due)

TODAY = "2026-12-17"
HEADING = "## promises and open threads\n"
M67 = "- [m67] Private promise details, due dec 15, kept when it posts.\n"
BIN_LIB = str(REPO / "bin/lib")
HANDS_LIB = str(REPO / "hands/lib")


class PromisesDueTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.memory = self.root / "brain/MEMORY.md"
        self.memory.parent.mkdir()
        self.work = self.root / "state/home/work"
        self.work.mkdir(parents=True)
        self.output = self.work / "promises-due.json"
        self.env = os.environ.copy()
        self.env.pop("TEENY_CLI", None)

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(promises_due, "__file__", str(self.root / TOOL)),
            mock.patch.dict(os.environ, self.env, clear=True),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = promises_due.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def report(self, text, today=TODAY):
        self.memory.write_text(text, encoding="utf-8")
        code, stdout, stderr = self.call("--today", today)
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(stdout, self.output.read_text())
        return json.loads(stdout)

    def test_conditional_kept_is_overdue_until_dated_kept_is_added(self):
        recorded = self.report(HEADING + M67)
        self.assertEqual(recorded, {
            "checked_at": TODAY,
            "overdue": 1,
            "items": [{"id": "m67", "line": 2, "due": "2026-12-15",
                       "status": "overdue", "days_over": 2}],
        })
        kept = self.report(HEADING + M67.rstrip() + " KePt Dec 16.\n")
        self.assertEqual(kept["overdue"], 0)
        self.assertEqual(kept["items"], [
            {"id": "m67", "line": 2, "due": "2026-12-15", "status": "kept"},
        ])

    def test_kept_must_be_a_word_or_a_dated_marker(self):
        report = self.report(HEADING + """\
- [m1] KEPT.
- [m2] kept.
- [m3] UNKEPT.
- [m4] KEPT WHEN it posts.
- [m5] kept dec 32.
""")
        self.assertEqual([item["status"] for item in report["items"]],
                         ["kept", "open", "open", "open", "open"])

    def test_january_due_date_rolls_forward_from_december(self):
        item, = self.report(HEADING + "- [m8] DUE JAN 3.\n")["items"]
        self.assertEqual((item["due"], item["status"]), ("2027-01-03", "open"))

    def test_rollover_cutoffs_in_both_directions(self):
        cases = [
            ("2026-01-01", "jun 30", "2026-06-30"),
            ("2026-01-01", "jul 1", "2025-07-01"),
            ("2026-12-17", "jun 20", "2026-06-20"),
            ("2026-12-17", "jun 19", "2027-06-19"),
            ("2027-01-01", "dec 31", "2026-12-31"),
        ]
        for today, due, expected in cases:
            with self.subTest(today=today, due=due):
                item, = self.report(HEADING + f"- due {due}.\n", today)["items"]
                self.assertEqual(item["due"], expected)

    def test_due_window_includes_today_and_the_next_two_days(self):
        items = self.report(HEADING + """\
- due dec 16
- due dec 17
- due dec 18
- due dec 19
- due dec 20
- undated
""")["items"]
        self.assertEqual([item["status"] for item in items],
                         ["overdue", "due", "due", "due", "open", "open"])

    def test_malformed_first_date_is_open_and_later_matches_are_listed(self):
        item, = self.report(
            HEADING + "- [m2] Private details: due dec 32, or due jan 4.\n"
        )["items"]
        self.assertEqual(item, {"id": "m2", "line": 2, "due": None, "status": "open",
                                "date_error": "due dec 32", "extra_dates": ["due jan 4"]})
        self.assertNotIn("Private details", self.output.read_text())

    def test_kept_takes_precedence_over_a_malformed_due_date(self):
        report = self.report(HEADING + "- [m2] due dec 32. KEPT.\n")
        self.assertEqual(report["overdue"], 0)
        self.assertEqual(report["items"], [
            {"id": "m2", "line": 2, "due": None, "status": "kept", "date_error": "due dec 32"},
        ])

    def test_first_due_date_wins_across_continuation_lines(self):
        item, = self.report(HEADING + """\
- [m2] due DEC 15 by one account.
  Then due dec 20 and due Jan 06.
""")["items"]
        self.assertEqual((item["due"], item["days_over"], item["extra_dates"]),
                         ("2026-12-15", 2, ["due dec 20", "due Jan 06"]))

    def test_leap_day_is_validated_in_the_resolved_year(self):
        for today, expected in [("2026-12-17", None), ("2027-12-17", "2028-02-29")]:
            with self.subTest(today=today):
                item, = self.report(HEADING + "- due feb 29.\n", today)["items"]
                self.assertEqual(item["due"], expected)
                self.assertEqual(item.get("date_error"), None if expected else "due feb 29")

    def test_parser_matches_reflect_and_keeps_untagged_items_and_line_numbers(self):
        # Compare with the real parser here; the jailed tool does not import it.
        with mock.patch.object(sys, "path", [BIN_LIB, HANDS_LIB, *sys.path]):
            import reflect

        page = """\
# MEMORY.md
- [m90] outside
## people
- [m91] outside, due dec 1
##\tPromises and Open Threads \t
* [M007] tagged
+ untagged, due dec 19
  continuation with [m92] in the prose

[m8] tagged paragraph
its continuation, due dec 20

untagged paragraph

- [m99]
## what i am in the middle of
- [m93] outside
## promises and open threads
- [m9] another tagged item
"""
        expected = [item.id for section, item in reflect.read_page(page).items()
                    if section.name.casefold() == "promises and open threads"]
        items = self.report(page)["items"]
        self.assertEqual([item["id"] for item in items], expected)
        self.assertEqual([(item["id"], item["line"]) for item in items],
                         [("m7", 6), (None, 7), ("m8", 10), (None, 13), ("m9", 19)])
        trimmed = "\n\n  ## promises and open threads\n- [m1] tagged\n\n- "
        items = self.report(trimmed)["items"]
        self.assertEqual([item["id"] for item in items],
                         [item.id for _, item in reflect.read_page(trimmed).items()])
        self.assertEqual([item["line"] for item in items], [4, 6])

    def test_missing_live_page_or_heading_leaves_last_report_untouched(self):
        self.output.write_text("last report\n")
        (self.memory.parent / "MEMORY.seed.md").write_text(HEADING + M67)
        for page in [None, "## people\n" + M67, "### promises and open threads\n" + M67]:
            with self.subTest(page=page):
                if page is not None:
                    self.memory.write_text(page)
                code, stdout, stderr = self.call("--today", TODAY)
                self.assertEqual((code, stdout), (2, ""))
                self.assertIn("cannot read brain/MEMORY.md", stderr)
                self.assertEqual(self.output.read_text(), "last report\n")
                self.assertEqual(list(self.work.iterdir()), [self.output])

    def test_present_but_empty_section_writes_zero_items(self):
        self.assertEqual(self.report(HEADING), {"checked_at": TODAY, "overdue": 0, "items": []})

    def test_utc_today_is_the_default(self):
        self.memory.write_text(HEADING + M67)
        with mock.patch.object(promises_due, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 16, 23, 55, tzinfo=timezone.utc)
            code, out, error = self.call()
        clock.now.assert_called_once_with(timezone.utc)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(out)["checked_at"], "2026-12-16")

    def test_replace_failure_cleans_temp_and_preserves_old_report(self):
        self.memory.write_text(HEADING + M67)
        self.output.write_text("last report\n")
        with mock.patch.object(promises_due.os, "replace", side_effect=PermissionError("blocked")):
            code, stdout, stderr = self.call("--today", TODAY)
        self.assertEqual((code, stdout), (3, ""))
        self.assertIn("cannot write report", stderr)
        self.assertEqual(self.output.read_text(), "last report\n")
        self.assertEqual(list(self.work.iterdir()), [self.output])

    def test_linked_work_directory_cannot_redirect_report(self):
        self.memory.write_text(HEADING + M67)
        outside = self.root / "outside"
        self.work.rename(outside)
        self.work.symlink_to(outside, target_is_directory=True)
        code, stdout, stderr = self.call("--today", TODAY)
        self.assertEqual((code, stdout), (3, ""))
        self.assertIn("work directory must not be a symlink", stderr)
        self.assertEqual(list(outside.iterdir()), [])

    def test_overlapping_writers_replace_with_one_complete_report(self):
        reports = [
            json.dumps(self.report(HEADING + M67, today))
            for today in (TODAY, "2026-12-15")
        ]
        before = '{"checked_at":"2026-12-14","overdue":0,"items":[]}'
        self.output.write_text(before)
        ready = threading.Barrier(3)
        replace = os.replace

        def wait_to_replace(source, dest):
            ready.wait(timeout=5)
            ready.wait(timeout=5)
            replace(source, dest)

        with mock.patch.object(promises_due.os, "replace", side_effect=wait_to_replace):
            with ThreadPoolExecutor(max_workers=2) as pool:
                runs = [pool.submit(promises_due.write_report, self.output, report)
                        for report in reports]
                ready.wait(timeout=5)
                self.assertEqual(self.output.read_text(), before)
                self.assertCountEqual([path.read_text() for path in self.work.glob("*.tmp")], reports)
                ready.wait(timeout=5)
                for run in runs:
                    run.result(timeout=5)
        self.assertIn(self.output.read_text(), reports)
        self.assertEqual(list(self.work.iterdir()), [self.output])

    def test_cli_uses_checkout_and_box_paths_from_another_working_directory(self):
        tool = self.root / TOOL
        tool.parent.mkdir(parents=True)
        shutil.copyfile(REPO / TOOL, tool)
        self.memory.write_text(HEADING + M67)
        box = self.root / "state/box/tools/promises-due"
        box.mkdir(parents=True)
        self.env["TEENY_CLI"] = str(self.work.parent / "bin/teeny")
        before = set(self.root.rglob("*"))
        result = subprocess.run(
            [sys.executable, "-I", str(tool), "--today", TODAY],
            cwd=box, env=self.env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout, self.output.read_text())
        self.assertEqual(json.loads(result.stdout)["overdue"], 1)
        self.assertNotIn("Private promise details", result.stdout)
        self.assertEqual(set(self.root.rglob("*")) - before, {self.output})
        self.assertEqual(self.memory.read_text(), HEADING + M67)


class WiringTest(unittest.TestCase):
    def test_cron_loads_the_0630_utc_tool_job(self):
        with mock.patch.object(sys, "path", [BIN_LIB, HANDS_LIB, *sys.path]):
            import cron_policy

            jobs = cron_policy.load(REPO / "brain/cron.toml", REPO / "evals/cron.pinned.toml")
        job = next(job for job in jobs if job["name"] == "teeny.promises-due")
        self.assertEqual((job["command"], job["expr"], job["tz"]),
                         ("bin/box promises-due", "30 6 * * *", "UTC"))

    def test_mind_routes_deferrals_to_reflection_via_the_operator_outbox(self):
        prompt = (REPO / "brain/agents/mind.md").read_text(encoding="utf-8")
        instruction = next(line for line in prompt.splitlines() if "work/promises-due.json" in line)
        for detail in ("digest", "notes/outbox/", "reflection", "ID, reason, new date", "pending"):
            self.assertIn(detail, instruction)


if __name__ == "__main__":
    unittest.main()
