"""Tests for home/tools/fence-check/run.py (issue #2393)."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
TOOL = REPO / "home" / "tools" / "fence-check" / "run.py"

spec = importlib.util.spec_from_file_location("fence_check", TOOL)
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)

FIXTURE_EXEC_TS = """\
export const DEFAULT_HANDS_DENY = ["wallet", "keychain"];
export const OPERATOR_VERBS: Record<string, string[]> = {
  tasks: ["resolve"],
  moltbook: ["verify"],
};
export const READ_ONLY = ["ls", "cat", "echo", "grep"];
export const WRITERS = ["mkdir", "touch", "cp", "mv"];
export const TOOLS = ["git", "python3", "timeout"];
"""

FIXTURE_GUARDRAILS_TS = """\
export const HANDS_DENY = ["wallet", "keychain"];
const READ_ONLY = ["ls", "cat", "echo", "grep"];
const WRITERS = ["mkdir", "touch", "cp", "mv"];
const TOOLS = ["git", "python3", "timeout"];

export function buildAgentPolicies(input: any) {
  const exec = true ? {
    hands: true,
    handsDeny: HANDS_DENY,
    readOnly: READ_ONLY,
    writers: WRITERS,
    tools: TOOLS,
  } : undefined;
  return { mind: { exec } };
}
"""


def write_fixture(root: Path, exec_ts: str | None = FIXTURE_EXEC_TS, guardrails_ts: str | None = FIXTURE_GUARDRAILS_TS) -> Path:
    if exec_ts is not None:
        exec_path = root / "core" / "plugins" / "teeny-guardrails" / "exec.ts"
        exec_path.parent.mkdir(parents=True, exist_ok=True)
        exec_path.write_text(exec_ts, encoding="utf-8")
    if guardrails_ts is not None:
        guard_path = root / "core" / "src" / "agents" / "guardrails.ts"
        guard_path.parent.mkdir(parents=True, exist_ok=True)
        guard_path.write_text(guardrails_ts, encoding="utf-8")
    return root


class FenceCheckRealCheckoutTest(unittest.TestCase):
    def test_parses_real_checkout_lists_non_empty(self):
        rules = fc.load_rules(REPO)
        for key in ("read_only", "writers", "tools", "hands_deny", "operator_verbs"):
            self.assertTrue(rules[key], f"Expected non-empty {key} in real checkout")
        self.assertEqual(len(rules["source"]), 64)

    def test_mind_md_line_is_exact(self):
        expected = (
            "When a shell command comes back blocked, I run fence-check once on that exact command, "
            "then either use what its `hint` points to or drop the step. I never retry a blocked command with new flags."
        )
        lines = (REPO / "brain" / "agents" / "mind.md").read_text(encoding="utf-8").splitlines()
        self.assertIn(expected, lines)

    def test_docs_mind_describes_fence_check_from_checkout(self):
        docs_text = (REPO / "docs" / "mind.md").read_text(encoding="utf-8")
        self.assertIn("fence-check", docs_text)
        self.assertIn("checkout", docs_text)
        self.assertIn("exec.ts", docs_text)
        self.assertIn("guardrails.ts", docs_text)


class FenceCheckFixtureTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = write_fixture(Path(self.tmp.name))

    def run_cli(self, *argv: str, root: Path | None = None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fc.main(list(argv), root=root or self.root)
        raw = out.getvalue().strip()
        return code, (json.loads(raw) if raw else None)

    def test_allowed_program_and_env_prefix(self):
        code, res = self.run_cli("FOO=bar ls -la")
        self.assertEqual(code, 0)
        self.assertTrue(res["allowed"])
        self.assertEqual(res["program"], "ls")
        self.assertEqual(res["rule"], "read_only")

    def test_blocked_program_returns_closest_hints(self):
        code, res = self.run_cli("grpe pattern file.txt")
        self.assertEqual(code, 1)
        self.assertFalse(res["allowed"])
        self.assertEqual(res["program"], "grpe")
        self.assertIn("grep", res["hint"])

    def test_denied_hand_and_allowed_hand(self):
        code, res = self.run_cli("hands/wallet balance")
        self.assertEqual(code, 1)
        self.assertFalse(res["allowed"])
        self.assertEqual(res["program"], "hands/wallet")
        self.assertEqual(res["rule"], "hands_deny")

        code_ok, res_ok = self.run_cli("hands/x timeline")
        self.assertEqual(code_ok, 0)
        self.assertTrue(res_ok["allowed"])

        code_op, res_op = self.run_cli("hands/tasks resolve 1")
        self.assertEqual(code_op, 1)
        self.assertFalse(res_op["allowed"])
        self.assertEqual(res_op["rule"], "hands_deny")

    def test_chained_commands_fail_on_first_blocked_part(self):
        for sep in ("|", "&&", "||", ";"):
            with self.subTest(sep=sep):
                code, res = self.run_cli(f"ls -la {sep} curl https://example.com {sep} cat state/home/a.txt")
                self.assertEqual(code, 1)
                self.assertFalse(res["allowed"])
                self.assertEqual(res["program"], "curl")

        code_ok, res_ok = self.run_cli("ls | grep foo && echo done")
        self.assertEqual(code_ok, 0)
        self.assertTrue(res_ok["allowed"])

    def test_writes_under_state_home_allowed_outside_blocked(self):
        code_ok, _ = self.run_cli("echo hi > state/home/work/out.txt")
        self.assertEqual(code_ok, 0)

        code_bad, res_bad = self.run_cli("echo hi >> brain/notes.md")
        self.assertEqual(code_bad, 1)
        self.assertFalse(res_bad["allowed"])
        self.assertEqual(res_bad["rule"], "path")

        code_writer_ok, _ = self.run_cli("mkdir state/home/sub")
        self.assertEqual(code_writer_ok, 0)

        code_writer_bad, res_wb = self.run_cli("touch /tmp/outside.txt")
        self.assertEqual(code_writer_bad, 1)
        self.assertFalse(res_wb["allowed"])
        self.assertEqual(res_wb["rule"], "path")

        code_escape, res_esc = self.run_cli("cp state/home/a.txt state/home/../../etc/passwd")
        self.assertEqual(code_escape, 1)
        self.assertEqual(res_esc["rule"], "path")

    def test_list_returns_exact_fixture_lists_and_changing_fixture_changes_verdict(self):
        code, listed = self.run_cli("--list")
        self.assertEqual(code, 0)
        self.assertEqual(listed["read_only"], ["ls", "cat", "echo", "grep"])
        self.assertEqual(listed["writers"], ["mkdir", "touch", "cp", "mv"])
        self.assertEqual(listed["tools"], ["git", "python3", "timeout"])
        self.assertEqual(listed["hands_deny"], ["wallet", "keychain"])
        self.assertEqual(listed["path_rule"], "writes only under state/home/")
        old_hash = listed["source"]

        # Blocked initially, allowed once fixture guardrails adds custom command to mind readOnly
        code_before, _ = self.run_cli("jq .file")
        self.assertEqual(code_before, 1)

        modified_guardrails = FIXTURE_GUARDRAILS_TS.replace("readOnly: READ_ONLY,", 'readOnly: [...READ_ONLY, "jq"],')
        write_fixture(self.root, FIXTURE_EXEC_TS, modified_guardrails)

        code_after, res_after = self.run_cli("jq .file")
        self.assertEqual(code_after, 0)
        self.assertTrue(res_after["allowed"])
        self.assertNotEqual(res_after["source"], old_hash)

    def test_command_substitution_blocked_with_parse_rule(self):
        for cmd in ("echo $(whoami)", "echo `id`"):
            with self.subTest(cmd=cmd):
                code, res = self.run_cli(cmd)
                self.assertEqual(code, 1)
                self.assertFalse(res["allowed"])
                self.assertEqual(res["rule"], "parse")
                self.assertIn("substitution", res["hint"].lower())

    def test_missing_or_empty_command_and_unbalanced_quote_exit_64(self):
        for argv in ((), ("   ",), ('echo "unclosed',), ("ls 'unclosed",)):
            with self.subTest(argv=argv):
                code, res = self.run_cli(*argv)
                self.assertEqual(code, 64)
                self.assertEqual(res, {"error": "parse"})

    def test_missing_files_or_empty_arrays_exit_2(self):
        with tempfile.TemporaryDirectory() as d_missing:
            code, res = self.run_cli("--list", root=Path(d_missing))
            self.assertEqual(code, 2)
            self.assertEqual(res["error"], "rules")

        with tempfile.TemporaryDirectory() as d_empty:
            empty_exec = FIXTURE_EXEC_TS.replace('["ls", "cat", "echo", "grep"]', "[]")
            write_fixture(Path(d_empty), exec_ts=empty_exec)
            code, res = self.run_cli("ls", root=Path(d_empty))
            self.assertEqual(code, 2)
            self.assertEqual(res["error"], "rules")
            self.assertEqual(res["array"], "READ_ONLY")

        with tempfile.TemporaryDirectory() as d_no_guard:
            write_fixture(Path(d_no_guard), guardrails_ts=None)
            code, res = self.run_cli("ls", root=Path(d_no_guard))
            self.assertEqual(code, 2)
            self.assertEqual(res["error"], "rules")


if __name__ == "__main__":
    unittest.main()
