#!/usr/bin/env python3
"""fence-check: check a shell command against the guard's own TypeScript allowlists.

Reads the checkout's `core/plugins/teeny-guardrails/exec.ts` and
`core/src/agents/guardrails.ts` directly (read-only) so its verdicts cannot
drift from the real fence.

    fence-check '<command line>'
    fence-check --list

Exit codes:
    0: allowed, or --list succeeded
    1: blocked
    2: missing source file or missing/empty named rules array
    64: missing command or unparseable syntax (e.g. unbalanced quote)
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import json
import os
import posixpath
import re
import sys
from pathlib import Path
from typing import Any

_ENV_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")
_CHAIN_OPS = {"|", "&&", "||", ";"}
_WRITE_REDIRECTS = {">", ">>", "1>", "1>>", "2>", "2>>", "&>", "&>>"}
_READ_REDIRECTS = {"<"}


class RulesError(Exception):
    def __init__(self, path: str, array: str, message: str = ""):
        super().__init__(message or f"{path}: missing or empty rules for {array}")
        self.path = path
        self.array = array


class ParseError(Exception):
    pass


def _default_root() -> Path:
    env_root = os.environ.get("FENCE_CHECK_ROOT") or os.environ.get("TEENY_ROOT")
    if env_root:
        return Path(env_root)
    return Path(__file__).resolve().parents[3]


# --- TypeScript literal extraction (never executes JS/TS) ------------------------------------------------


def _skip_string(text: str, pos: int) -> int:
    quote = text[pos]
    i = pos + 1
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == quote:
            return i + 1
        i += 1
    raise ValueError("unclosed string literal")


def _extract_balanced(text: str, open_pos: int, open_ch: str, close_ch: str) -> str:
    depth = 0
    i = open_pos
    while i < len(text):
        ch = text[i]
        if ch in ('"', "'", "`"):
            i = _skip_string(text, i)
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "/":
            nl = text.find("\n", i + 2)
            i = len(text) if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < len(text) and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = len(text) if end < 0 else end + 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[open_pos : i + 1]
        i += 1
    raise ValueError(f"unbalanced {open_ch}...{close_ch}")


def _extract_strings(fragment: str) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(fragment):
        ch = fragment[i]
        if ch == "/" and i + 1 < len(fragment) and fragment[i + 1] == "/":
            nl = fragment.find("\n", i + 2)
            i = len(fragment) if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < len(fragment) and fragment[i + 1] == "*":
            end = fragment.find("*/", i + 2)
            i = len(fragment) if end < 0 else end + 2
            continue
        if ch in ('"', "'"):
            end = _skip_string(fragment, i)
            out.append(str(ast.literal_eval(fragment[i:end])))
            i = end
            continue
        i += 1
    return out


def _find_ts_array(text: str, name: str, rel_path: str) -> list[str]:
    pat = re.compile(rf"\b(?:export\s+)?const\s+{re.escape(name)}\b[^=]*=\s*\[", re.MULTILINE)
    match = pat.search(text)
    if not match:
        raise RulesError(rel_path, name)
    bracket_pos = match.end() - 1
    try:
        block = _extract_balanced(text, bracket_pos, "[", "]")
        items = _extract_strings(block[1:-1])
    except ValueError as exc:
        raise RulesError(rel_path, name, str(exc)) from None
    if not items:
        raise RulesError(rel_path, name)
    return items


def _find_operator_verbs(text: str, rel_path: str) -> dict[str, list[str]]:
    pat = re.compile(r"\b(?:export\s+)?const\s+OPERATOR_VERBS\b[^=]*=\s*\{", re.MULTILINE)
    match = pat.search(text)
    if not match:
        raise RulesError(rel_path, "OPERATOR_VERBS")
    brace_pos = match.end() - 1
    try:
        block = _extract_balanced(text, brace_pos, "{", "}")
    except ValueError as exc:
        raise RulesError(rel_path, "OPERATOR_VERBS", str(exc)) from None

    verbs: dict[str, list[str]] = {}
    body = block[1:-1]
    i = 0
    entry_re = re.compile(r'(["\']?[A-Za-z0-9_-]+["\']?)\s*:\s*\[')
    while i < len(body):
        m = entry_re.search(body, i)
        if not m:
            break
        raw_key = m.group(1).strip("'\"")
        arr_start = m.end() - 1
        try:
            arr_block = _extract_balanced(body, arr_start, "[", "]")
        except ValueError as exc:
            raise RulesError(rel_path, "OPERATOR_VERBS", str(exc)) from None
        items = _extract_strings(arr_block[1:-1])
        if items:
            verbs[raw_key] = items
        i = arr_start + len(arr_block)
    if not verbs:
        raise RulesError(rel_path, "OPERATOR_VERBS")
    return verbs


def _extract_mind_exec_block(guardrails_text: str, rel_path: str) -> str:
    fn_match = re.search(r"\bexport\s+function\s+buildAgentPolicies\b[^{]*\{", guardrails_text)
    if not fn_match:
        raise RulesError(rel_path, "buildAgentPolicies")
    try:
        fn_block = _extract_balanced(guardrails_text, fn_match.end() - 1, "{", "}")
    except ValueError as exc:
        raise RulesError(rel_path, "buildAgentPolicies", str(exc)) from None

    # Prefer explicit `exec = ... { ... }` assignment in buildAgentPolicies containing `handsDeny` & `readOnly`
    exec_pat = re.compile(r"\bconst\s+exec\b[^=]*=\s*[^?]*\?\s*\{")
    for m in exec_pat.finditer(fn_block):
        obj_block = _extract_balanced(fn_block, m.end() - 1, "{", "}")
        if "readOnly" in obj_block and "handsDeny" in obj_block:
            return obj_block

    # Fallback: look for any mind block or object with readOnly + writers + tools + handsDeny
    mind_pat = re.compile(r"(?:mind\b|readOnly\s*:)")
    for m in mind_pat.finditer(fn_block):
        brace_before = fn_block.rfind("{", 0, m.start() + 1)
        if brace_before >= 0:
            try:
                obj_block = _extract_balanced(fn_block, brace_before, "{", "}")
                if all(k in obj_block for k in ("readOnly", "writers", "tools", "handsDeny")):
                    return obj_block
            except ValueError:
                continue
    raise RulesError(rel_path, "readOnly")


def _split_top_level_expr(expr: str) -> str:
    """Stops reading an object property expression at the top-level comma or closing brace."""
    depth_sq = 0
    depth_par = 0
    depth_cur = 0
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch in ('"', "'", "`"):
            i = _skip_string(expr, i)
            continue
        if ch == "[":
            depth_sq += 1
        elif ch == "]":
            depth_sq = max(0, depth_sq - 1)
        elif ch == "(":
            depth_par += 1
        elif ch == ")":
            depth_par = max(0, depth_par - 1)
        elif ch == "{":
            depth_cur += 1
        elif ch == "}":
            if depth_sq == 0 and depth_par == 0 and depth_cur == 0:
                return expr[:i].strip()
            depth_cur = max(0, depth_cur - 1)
        elif ch == "," and depth_sq == 0 and depth_par == 0 and depth_cur == 0:
            return expr[:i].strip()
        i += 1
    return expr.strip()


def _resolve_mind_list(
    exec_obj: str,
    prop_name: str,
    base_name: str,
    base_lists: dict[str, list[str]],
    rel_path: str,
) -> list[str]:
    prop_match = re.search(rf"\b{re.escape(prop_name)}\s*:\s*", exec_obj)
    if not prop_match:
        raise RulesError(rel_path, prop_name)
    expr = _split_top_level_expr(exec_obj[prop_match.end() :])
    if not expr:
        raise RulesError(rel_path, prop_name)

    # Split optional chained `.filter(...)` clause
    filter_idx = expr.find(".filter(")
    main_expr = expr[:filter_idx].strip() if filter_idx >= 0 else expr
    filter_expr = expr[filter_idx:] if filter_idx >= 0 else ""

    result: list[str] = []
    if main_expr.startswith("["):
        arr_text = _extract_balanced(main_expr, 0, "[", "]")[1:-1]
        for spread_name in re.findall(r"\.\.\.([A-Za-z_][A-Za-z0-9_]*)", arr_text):
            if spread_name not in base_lists:
                raise RulesError(rel_path, spread_name)
            for item in base_lists[spread_name]:
                if item not in result:
                    result.append(item)
        # Strip spreads before reading additional literal strings
        cleaned_arr = re.sub(r"\.\.\.[A-Za-z_][A-Za-z0-9_]*", "", arr_text)
        for lit in _extract_strings(cleaned_arr):
            if lit not in result:
                result.append(lit)
    elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", main_expr):
        ref_name = main_expr
        if ref_name not in base_lists:
            raise RulesError(rel_path, ref_name)
        result = list(base_lists[ref_name])
    else:
        raise RulesError(rel_path, prop_name)

    if filter_expr:
        removed: set[str] = set()
        # Handle patterns like `!== "foo"` or `!= "foo"` or `![...].includes(x)`
        for m in re.finditer(r"""!==?\s*(["'][^"']+["'])""", filter_expr):
            removed.add(str(ast.literal_eval(m.group(1))))
        for m in re.finditer(r"""!\s*\[([^\]]+)\]\.includes\(""", filter_expr):
            removed.update(_extract_strings(m.group(1)))
        if removed:
            result = [x for x in result if x not in removed]

    if not result:
        raise RulesError(rel_path, prop_name)
    return result


def load_rules(root: Path) -> dict[str, Any]:
    exec_rel = "core/plugins/teeny-guardrails/exec.ts"
    guard_rel = "core/src/agents/guardrails.ts"
    exec_file = root / exec_rel
    guard_file = root / guard_rel

    if not exec_file.is_file():
        raise RulesError(exec_rel, "READ_ONLY", f"missing source file: {exec_file}")
    if not guard_file.is_file():
        raise RulesError(guard_rel, "readOnly", f"missing source file: {guard_file}")

    exec_bytes = exec_file.read_bytes()
    guard_bytes = guard_file.read_bytes()
    source_sha = hashlib.sha256(exec_bytes + b"\0" + guard_bytes).hexdigest()

    exec_text = exec_bytes.decode("utf-8")
    guard_text = guard_bytes.decode("utf-8")

    # Verify required arrays in exec.ts
    exec_lists = {
        "READ_ONLY": _find_ts_array(exec_text, "READ_ONLY", exec_rel),
        "WRITERS": _find_ts_array(exec_text, "WRITERS", exec_rel),
        "TOOLS": _find_ts_array(exec_text, "TOOLS", exec_rel),
        "HANDS_DENY": _find_ts_array(exec_text, "DEFAULT_HANDS_DENY", exec_rel),
    }
    operator_verbs = _find_operator_verbs(exec_text, exec_rel)

    # Read guardrails.ts base lists (defaulting if guardrails.ts imports them from exec.ts)
    guard_base: dict[str, list[str]] = {}
    for g_name, fallback_key in (
        ("READ_ONLY", "READ_ONLY"),
        ("WRITERS", "WRITERS"),
        ("TOOLS", "TOOLS"),
        ("HANDS_DENY", "HANDS_DENY"),
    ):
        try:
            guard_base[g_name] = _find_ts_array(guard_text, g_name, guard_rel)
        except RulesError:
            guard_base[g_name] = list(exec_lists[fallback_key])

    mind_exec = _extract_mind_exec_block(guard_text, guard_rel)
    read_only = _resolve_mind_list(mind_exec, "readOnly", "READ_ONLY", guard_base, guard_rel)
    writers = _resolve_mind_list(mind_exec, "writers", "WRITERS", guard_base, guard_rel)
    tools = _resolve_mind_list(mind_exec, "tools", "TOOLS", guard_base, guard_rel)
    hands_deny = _resolve_mind_list(mind_exec, "handsDeny", "HANDS_DENY", guard_base, guard_rel)

    return {
        "read_only": read_only,
        "writers": writers,
        "tools": tools,
        "hands_deny": hands_deny,
        "operator_verbs": operator_verbs,
        "path_rule": "writes only under state/home/",
        "source": source_sha,
    }


# --- Shell command parser & policy checker ---------------------------------------------------------------


def _has_command_substitution(command_line: str) -> bool:
    in_single = False
    i = 0
    while i < len(command_line):
        ch = command_line[i]
        if ch == "\\" and not in_single:
            i += 2
            continue
        if ch == "'" and not in_single:
            in_single = True
            i += 1
            continue
        if ch == "'" and in_single:
            in_single = False
            i += 1
            continue
        if not in_single:
            if ch == "`":
                return True
            if ch == "$" and i + 1 < len(command_line) and command_line[i + 1] == "(":
                return True
        i += 1
    return False


def _tokenize_shell(command_line: str) -> list[tuple[str, bool]]:
    """Tokenizes a POSIX shell line into (token, is_operator) pairs; raises ParseError on unbalanced quotes."""
    tokens: list[tuple[str, bool]] = []
    n = len(command_line)
    i = 0

    while i < n:
        while i < n and command_line[i].isspace():
            i += 1
        if i >= n:
            break

        # Two-char chain/redirect operators
        two = command_line[i : i + 2]
        three = command_line[i : i + 3]
        if three in ("1>>", "2>>", "&>>"):
            tokens.append((three, True))
            i += 3
            continue
        if two in ("&&", "||", ">>", "1>", "2>", "&>"):
            tokens.append((two, True))
            i += 2
            continue
        if command_line[i] in ("|", ";", ">", "<"):
            tokens.append((command_line[i], True))
            i += 1
            continue

        buf: list[str] = []
        while i < n and not command_line[i].isspace():
            ch = command_line[i]
            if ch in ("|", ";", ">", "<") or command_line[i : i + 2] in ("&&", "||"):
                break
            if ch == "'":
                end = command_line.find("'", i + 1)
                if end < 0:
                    raise ParseError("unbalanced single quote")
                buf.append(command_line[i + 1 : end])
                i = end + 1
                continue
            if ch == '"':
                i += 1
                closed = False
                while i < n:
                    c2 = command_line[i]
                    if c2 == "\\":
                        if i + 1 >= n:
                            raise ParseError("dangling escape inside quotes")
                        buf.append(command_line[i + 1])
                        i += 2
                        continue
                    if c2 == '"':
                        closed = True
                        i += 1
                        break
                    buf.append(c2)
                    i += 1
                if not closed:
                    raise ParseError("unbalanced double quote")
                continue
            if ch == "\\":
                if i + 1 >= n:
                    raise ParseError("dangling escape at end of line")
                buf.append(command_line[i + 1])
                i += 2
                continue
            buf.append(ch)
            i += 1
        tokens.append(("".join(buf), False))

    return tokens


def _split_segments(tokens: list[tuple[str, bool]]) -> list[tuple[list[str], list[str]]]:
    """Splits tokenized shell into segments of (words, write_redirect_targets)."""
    if not tokens:
        raise ParseError("empty command")

    segments: list[tuple[list[str], list[str]]] = []
    words: list[str] = []
    write_targets: list[str] = []
    i = 0
    while i < len(tokens):
        tok, is_op = tokens[i]
        if is_op and tok in _CHAIN_OPS:
            if not words and not write_targets:
                raise ParseError("empty command segment")
            segments.append((words, write_targets))
            words, write_targets = [], []
            i += 1
            continue
        if is_op and tok in _WRITE_REDIRECTS:
            if i + 1 >= len(tokens) or tokens[i + 1][1]:
                raise ParseError("missing redirect target")
            write_targets.append(tokens[i + 1][0])
            i += 2
            continue
        if is_op and tok in _READ_REDIRECTS:
            if i + 1 >= len(tokens) or tokens[i + 1][1]:
                raise ParseError("missing redirect target")
            i += 2
            continue
        words.append(tok)
        i += 1

    if not words and not write_targets:
        raise ParseError("trailing command separator")
    segments.append((words, write_targets))
    return segments


def _is_under_state_home(raw_path: str) -> bool:
    if not raw_path or raw_path == "/dev/null":
        return raw_path == "/dev/null"
    if raw_path.startswith("~") or raw_path.startswith("/"):
        return False
    normalized = posixpath.normpath(raw_path.replace("\\", "/"))
    return normalized == "state/home" or normalized.startswith("state/home/")


def _extract_writer_targets(prog: str, args: list[str]) -> list[str]:
    positional: list[str] = []
    targets: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":
            positional.extend(args[i + 1 :])
            break
        if a.startswith("--target-directory="):
            targets.append(a.split("=", 1)[1])
        elif a in ("-t", "--target-directory") and i + 1 < len(args):
            targets.append(args[i + 1])
            i += 1
        elif a.startswith("-") and len(a) > 1:
            pass
        else:
            positional.append(a)
        i += 1

    if prog in ("cp", "ln"):
        if targets:
            return targets
        return positional[-1:] if len(positional) >= 2 else positional
    return targets + positional


def _closest_programs(program: str, rules: dict[str, Any], limit: int = 5) -> str:
    pool = list(dict.fromkeys(rules["read_only"] + rules["writers"] + rules["tools"]))
    stem = program.rsplit("/", 1)[-1]
    scored = sorted(
        pool,
        key=lambda cand: (
            difflib.SequenceMatcher(None, stem.lower(), cand.lower()).ratio(),
            cand.lower().startswith(stem[:1].lower()),
        ),
        reverse=True,
    )
    return ", ".join(scored[:limit])


def _normalize_hand(program: str) -> str | None:
    norm = posixpath.normpath(program.replace("\\", "/"))
    if norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith("hands/") and norm.count("/") == 1:
        return norm[len("hands/") :]
    m = re.search(r"(?:^|/)hands/([^/]+)$", norm)
    if m and (norm.startswith("hands/") or "/hands/" in f"/{norm}"):
        return m.group(1)
    return None


def check_command(command_line: str, rules: dict[str, Any]) -> dict[str, Any]:
    raw = (command_line or "").strip()
    if not raw:
        raise ParseError("empty command")

    if _has_command_substitution(raw):
        first_word = ""
        for part in raw.split():
            if not _ENV_ASSIGN.fullmatch(part):
                first_word = part
                break
        return {
            "allowed": False,
            "program": first_word,
            "rule": "parse",
            "hint": "command substitution ($(...) or backticks) is not checked",
            "source": rules["source"],
        }

    tokens = _tokenize_shell(raw)
    segments = _split_segments(tokens)

    first_program = ""
    first_rule = "read_only"

    for seg_words, write_redirects in segments:
        words = list(seg_words)
        while words and _ENV_ASSIGN.fullmatch(words[0]):
            words.pop(0)
        if not words:
            raise ParseError("missing program in command segment")

        prog = words[0]
        args = words[1:]
        if not first_program:
            first_program = prog

        hand_name = _normalize_hand(prog)
        if hand_name is not None:
            seg_rule = "hands_deny"
            if hand_name in rules["hands_deny"]:
                return {
                    "allowed": False,
                    "program": f"hands/{hand_name}",
                    "rule": "hands_deny",
                    "hint": f"hands/{hand_name} is in hands_deny",
                    "source": rules["source"],
                }
            op_verbs = rules["operator_verbs"].get(hand_name, [])
            verb = next((a for a in args if not a.startswith("-")), None)
            if verb and verb in op_verbs:
                return {
                    "allowed": False,
                    "program": f"hands/{hand_name}",
                    "rule": "hands_deny",
                    "hint": f"hands/{hand_name} {verb} is an operator-only verb",
                    "source": rules["source"],
                }
        elif prog in rules["read_only"]:
            seg_rule = "read_only"
        elif prog in rules["writers"]:
            seg_rule = "writers"
        elif prog in rules["tools"]:
            seg_rule = "tools"
        elif prog == "bin/teeny" or prog.endswith("/bin/teeny"):
            seg_rule = "tools"
        else:
            return {
                "allowed": False,
                "program": prog,
                "rule": "tools",
                "hint": _closest_programs(prog, rules),
                "source": rules["source"],
            }

        if first_program == prog:
            first_rule = seg_rule

        all_writes = list(write_redirects)
        if seg_rule == "writers":
            all_writes.extend(_extract_writer_targets(prog, args))
        for target in all_writes:
            if not _is_under_state_home(target):
                return {
                    "allowed": False,
                    "program": prog,
                    "rule": "path",
                    "hint": rules["path_rule"],
                    "source": rules["source"],
                }

    return {
        "allowed": True,
        "program": first_program,
        "rule": first_rule,
        "hint": "",
        "source": rules["source"],
    }


def main(argv: list[str] | None = None, *, root: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    resolved_root = root
    list_mode = False
    remaining: list[str] = []

    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--list":
            list_mode = True
            i += 1
        elif arg == "--root":
            if i + 1 >= len(args):
                print(json.dumps({"error": "parse"}))
                return 64
            resolved_root = Path(args[i + 1])
            i += 2
        elif arg.startswith("--root="):
            resolved_root = Path(arg.split("=", 1)[1])
            i += 1
        else:
            remaining.extend(args[i:])
            break

    repo_root = resolved_root or _default_root()
    try:
        rules = load_rules(repo_root)
    except RulesError as exc:
        print(json.dumps({"error": "rules", "path": exc.path, "array": exc.array}))
        return 2

    if list_mode and not remaining:
        payload = {
            "read_only": rules["read_only"],
            "writers": rules["writers"],
            "tools": rules["tools"],
            "hands_deny": rules["hands_deny"],
            "path_rule": rules["path_rule"],
            "source": rules["source"],
        }
        print(json.dumps(payload))
        return 0

    if not remaining:
        print(json.dumps({"error": "parse"}))
        return 64

    cmd_line = remaining[0] if len(remaining) == 1 else " ".join(remaining)
    try:
        verdict = check_command(cmd_line, rules)
    except ParseError:
        print(json.dumps({"error": "parse"}))
        return 64

    print(json.dumps(verdict))
    return 0 if verdict["allowed"] else 1


if __name__ == "__main__":
    sys.exit(main())
