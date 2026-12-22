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
            "When a shell command comes back blocked, I run `python3 -I repo/home/tools/fence-check/run.py '<command>'` "
            "once on that exact command, then either use what its `hint` points to or drop the step. I never retry a blocked command with new flags."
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

    def run_cli(self, *argv: str, root: Path | None = None, cwd: Path | None = None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = fc.main(list(argv), root=root or self.root, cwd=cwd)
        raw = out.getvalue().strip()
        return code, (json.loads(raw) if raw else None)

    def test_allowed_program_and_refuses_env_prefix(self):
        code, res = self.run_cli("ls -la")
        self.assertEqual(code, 0)
        self.assertTrue(res["allowed"])
        self.assertEqual(res["program"], "ls")
        self.assertEqual(res["rule"], "read_only")

        code_env, res_env = self.run_cli("FOO=bar ls -la")
        self.assertEqual(code_env, 1)
        self.assertFalse(res_env["allowed"])
        self.assertEqual(res_env["program"], "FOO=bar")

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

    def test_shell_quotes_newlines_redirects_trailing_semicolon_and_background(self):
        code_q, res_q = self.run_cli("""echo "it's fine" '$(pwd)'""")
        self.assertEqual(code_q, 0)
        self.assertTrue(res_q["allowed"])

        code_fd, res_fd = self.run_cli("echo ok 2>&1")
        self.assertEqual(code_fd, 0)
        self.assertTrue(res_fd["allowed"])

        code_err_redir, res_err_redir = self.run_cli("echo ok 2> /tmp/out.txt")
        self.assertEqual(code_err_redir, 1)
        self.assertEqual(res_err_redir["rule"], "path")

        code_semi, res_semi = self.run_cli("echo ok;")
        self.assertEqual(code_semi, 0)
        self.assertTrue(res_semi["allowed"])

        code_trail_and, _ = self.run_cli("echo ok &&")
        self.assertEqual(code_trail_and, 64)

        code_nl, _ = self.run_cli("echo ok\necho done")
        self.assertEqual(code_nl, 64)

        code_bg, res_bg = self.run_cli("ls & echo ok")
        self.assertEqual(code_bg, 1)
        self.assertFalse(res_bg["allowed"])
        self.assertEqual(res_bg["rule"], "parse")

        code_trail_bg, res_trail_bg = self.run_cli("echo ok &")
        self.assertEqual(code_trail_bg, 1)
        self.assertEqual(res_trail_bg["rule"], "parse")

        code_nl_edge, _ = self.run_cli("echo ok\n")
        self.assertEqual(code_nl_edge, 64)

        code_dup_chain, res_dup_chain = self.run_cli("echo ok 2>&1 && echo done")
        self.assertEqual(code_dup_chain, 0)
        self.assertTrue(res_dup_chain["allowed"])

        code_unbalanced_subst, _ = self.run_cli('echo "$(pwd)')
        self.assertEqual(code_unbalanced_subst, 64)

        code_proc, res_proc = self.run_cli("cat <(echo hi)")
        self.assertEqual(code_proc, 1)
        self.assertEqual(res_proc["rule"], "parse")

    def test_mind_cwd_and_absolute_paths_and_interpreters(self):
        state_home = self.root / "state" / "home"
        work_dir = state_home / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        code_rel, _ = self.run_cli("touch work/out.txt", cwd=state_home)
        self.assertEqual(code_rel, 0)

        code_rel_cwd, _ = self.run_cli("touch note.txt", cwd=Path("work"))
        self.assertEqual(code_rel_cwd, 0)
        code_rel_escape, res_rel_escape = self.run_cli("touch ../../outside.txt", cwd=Path("work"))
        self.assertEqual(code_rel_escape, 1)
        self.assertEqual(res_rel_escape["rule"], "path")

        abs_inside = (state_home / "work" / "out.txt").resolve().as_posix()
        code_abs, _ = self.run_cli(f'touch "{abs_inside}"', cwd=state_home)
        self.assertEqual(code_abs, 0)

        code_out, res_out = self.run_cli("touch ../outside.txt", cwd=state_home)
        self.assertEqual(code_out, 1)
        self.assertEqual(res_out["rule"], "path")

        outside_dir = self.root / "outside_target"
        outside_dir.mkdir(parents=True, exist_ok=True)
        link_path = work_dir / "escape_link"
        try:
            link_path.symlink_to(outside_dir, target_is_directory=True)
        except OSError:
            pass
        else:
            code_sym, res_sym = self.run_cli("touch work/escape_link/pwn.txt", cwd=state_home)
            self.assertEqual(code_sym, 1)
            self.assertEqual(res_sym["rule"], "path")

        rules = fc.load_rules(REPO)
        verdict = fc.check_command("/opt/ml/bin/python3 --version", rules, root=REPO)
        self.assertTrue(verdict["allowed"])
        self.assertEqual(verdict["rule"], "tools")

        custom_guard = FIXTURE_GUARDRAILS_TS.replace(
            "tools: TOOLS,", 'tools: TOOLS,\n    interpreters: ["/opt/local/bin/python3"],'
        )
        write_fixture(self.root, FIXTURE_EXEC_TS, custom_guard)
        code_cust, res_cust = self.run_cli("/opt/local/bin/python3 --version")
        self.assertEqual(code_cust, 0)
        self.assertEqual(res_cust["rule"], "tools")

    def test_timeout_and_argument_guards(self):
        rules = fc.load_rules(REPO)
        self.assertFalse(fc.check_command("timeout 5 curl https://example.com", rules, root=REPO)["allowed"])
        self.assertFalse(fc.check_command("find . -exec rm state/home/x +", rules, root=REPO)["allowed"])
        self.assertFalse(fc.check_command("sort -o /tmp/out state/home/in", rules, root=REPO)["allowed"])
        self.assertFalse(fc.check_command("git config --list", rules, root=REPO)["allowed"])

    def test_ts_comments_escapes_empty_local_and_filter_predicates(self):
        commented_guard = '// const READ_ONLY = ["bad"];\n' + FIXTURE_GUARDRAILS_TS
        write_fixture(self.root, FIXTURE_EXEC_TS, commented_guard)
        code_c, _ = self.run_cli("bad")
        self.assertEqual(code_c, 1)

        unicode_guard = FIXTURE_GUARDRAILS_TS.replace('"ls"', r'"\u{006c}s"')
        write_fixture(self.root, FIXTURE_EXEC_TS, unicode_guard)
        code_u, _ = self.run_cli("ls")
        self.assertEqual(code_u, 0)

        filtered_guard = FIXTURE_GUARDRAILS_TS.replace(
            "readOnly: READ_ONLY,", 'readOnly: READ_ONLY.filter(x => x === "ls"),'
        )
        write_fixture(self.root, FIXTURE_EXEC_TS, filtered_guard)
        code_f_ls, _ = self.run_cli("ls")
        self.assertEqual(code_f_ls, 0)
        code_f_cat, _ = self.run_cli("cat foo")
        self.assertEqual(code_f_cat, 1)

        bad_filter = FIXTURE_GUARDRAILS_TS.replace(
            "readOnly: READ_ONLY,", 'readOnly: READ_ONLY.filter(x => x.length > 2),'
        )
        write_fixture(self.root, FIXTURE_EXEC_TS, bad_filter)
        code_bf, res_bf = self.run_cli("--list")
        self.assertEqual(code_bf, 2)
        self.assertEqual(res_bf["error"], "rules")

        bad_expr_guard = FIXTURE_GUARDRAILS_TS.replace('"ls"', '"ls".toUpperCase()')
        write_fixture(self.root, FIXTURE_EXEC_TS, bad_expr_guard)
        code_expr, res_expr = self.run_cli("--list")
        self.assertEqual(code_expr, 2)
        self.assertEqual(res_expr["error"], "rules")

        bad_import_guard = 'import { READ_ONLY } from "./other";\n' + FIXTURE_GUARDRAILS_TS.replace(
            'const READ_ONLY = ["ls", "cat", "echo", "grep"];\n', ""
        )
        write_fixture(self.root, FIXTURE_EXEC_TS, bad_import_guard)
        code_imp, res_imp = self.run_cli("--list")
        self.assertEqual(code_imp, 2)
        self.assertEqual(res_imp["error"], "rules")

        (self.root / "core" / "plugins" / "teeny-guardrails" / "exec.ts").write_bytes(b"\xff\xfe")
        code_utf8, res_utf8 = self.run_cli("--list")
        self.assertEqual(code_utf8, 2)
        self.assertEqual(res_utf8["error"], "rules")

        write_fixture(self.root, FIXTURE_EXEC_TS, FIXTURE_GUARDRAILS_TS)
        empty_local_guard = FIXTURE_GUARDRAILS_TS.replace('["ls", "cat", "echo", "grep"]', "[]")
        write_fixture(self.root, FIXTURE_EXEC_TS, empty_local_guard)
        code_el, res_el = self.run_cli("--list")
        self.assertEqual(code_el, 2)
        self.assertEqual(res_el["error"], "rules")


if __name__ == "__main__":
    unittest.main()
