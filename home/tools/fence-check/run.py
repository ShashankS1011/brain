#!/usr/bin/env python3
"""fence-check: check a shell command against the guard's own TypeScript allowlists.

Reads the specified checkout's `core/plugins/teeny-guardrails/exec.ts` and
`core/src/agents/guardrails.ts` (read-only) and embeds the SHA-256 `source` hash
of the files it read. Note that the checkout's policy can differ from a deployed
image if the checkout has local edits or lags the live revision.

    python3 -I home/tools/fence-check/run.py '<command line>'
    python3 -I home/tools/fence-check/run.py --list

Exit codes:
    0: allowed, or --list succeeded
    1: blocked
    2: missing source file, missing/empty named rules array, or unsupported rules syntax
    64: missing command or unparseable syntax (e.g. unbalanced quote or newline)
"""
from __future__ import annotations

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
_CHAIN_OPS = {"|", "&&", "||", ";", "&"}
_WRITE_REDIRECTS = {">", ">>", "1>", "1>>", "2>", "2>>", "&>", "&>>"}
_READ_REDIRECTS = {"<"}
_FD_DUP_RE = re.compile(r"^[0-9]?>&[0-9]")

_GIT_GLOBAL_OK = {"--no-pager", "-P", "--no-replace-objects", "--literal-pathspecs", "--no-optional-locks", "--bare"}
_GIT_DENIED_OPTS = (
    "--upload-pack",
    "--receive-pack",
    "--exec",
    "--exec-path",
    "--ext-diff",
    "--textconv",
    "--open-files-in-pager",
    "--output",
    "--output-directory",
    "--template",
    "--config",
    "--config-env",
    "--git-dir",
    "--work-tree",
    "--paginate",
    "--pager",
    "--run",
    "--sshCommand",
    "--recurse-submodules",
    "--ext-cmd",
    "--separate-git-dir",
    "--bundle-uri",
)
_GIT_ABBREV_OK = {"--text"}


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


def _mask_ts_comments(text: str) -> str:
    """Replaces TS comments with spaces of identical length while respecting string literals."""
    out = list(text)
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in ('"', "'", "`"):
            try:
                i = _skip_string(text, i)
            except ValueError:
                return "".join(out)
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                out[i] = " "
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            limit = n if end < 0 else end + 2
            for j in range(i, limit):
                if out[j] != "\n":
                    out[j] = " "
            i = limit
            continue
        i += 1
    return "".join(out)


def _decode_ts_string(literal: str, rel_path: str, symbol: str) -> str:
    """Decodes a TypeScript single- or double-quoted literal using ES string escape rules."""
    if len(literal) < 2 or literal[0] not in ('"', "'") or literal[-1] != literal[0]:
        raise RulesError(rel_path, symbol, f"invalid string literal: {literal}")
    quote = literal[0]
    inner = literal[1:-1]
    simple = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "\\": "\\", "'": "'", '"': '"', "0": "\0"}
    out: list[str] = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == quote:
            raise RulesError(rel_path, symbol, f"unescaped quote inside string literal: {literal}")
        if ch != "\\":
            out.append(ch)
            i += 1
            continue
        i += 1
        if i >= n:
            raise RulesError(rel_path, symbol, f"dangling backslash in string literal: {literal}")
        esc = inner[i]
        if esc in simple and not (esc == "0" and i + 1 < n and inner[i + 1].isdigit()):
            out.append(simple[esc])
            i += 1
        elif esc in ("\n", "\r"):
            if esc == "\r" and i + 1 < n and inner[i + 1] == "\n":
                i += 2
            else:
                i += 1
        elif esc == "x":
            hex_part = inner[i + 1 : i + 3]
            if len(hex_part) != 2 or not re.fullmatch(r"[0-9a-fA-F]{2}", hex_part):
                raise RulesError(rel_path, symbol, f"invalid \\x escape in {literal}")
            out.append(chr(int(hex_part, 16)))
            i += 3
        elif esc == "u":
            if i + 1 < n and inner[i + 1] == "{":
                close = inner.find("}", i + 2)
                if close < 0:
                    raise RulesError(rel_path, symbol, f"unterminated \\u{{...}} escape in {literal}")
                hex_part = inner[i + 2 : close]
                if not hex_part or not re.fullmatch(r"[0-9a-fA-F]+", hex_part):
                    raise RulesError(rel_path, symbol, f"invalid \\u{{...}} escape in {literal}")
                cp = int(hex_part, 16)
                if cp > 0x10FFFF:
                    raise RulesError(rel_path, symbol, f"code point out of range in {literal}")
                out.append(chr(cp))
                i = close + 1
            else:
                hex_part = inner[i + 1 : i + 5]
                if len(hex_part) != 4 or not re.fullmatch(r"[0-9a-fA-F]{4}", hex_part):
                    raise RulesError(rel_path, symbol, f"invalid \\u escape in {literal}")
                out.append(chr(int(hex_part, 16)))
                i += 5
        elif esc in "01234567":
            raise RulesError(rel_path, symbol, f"unsupported octal escape in {literal}")
        else:
            out.append(esc)
            i += 1
    return "".join(out)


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


def _extract_strings(
    fragment: str,
    rel_path: str = "",
    symbol: str = "",
    *,
    strict_array: bool = False,
) -> list[str]:
    out: list[str] = []
    i = 0
    expect_comma = False
    while i < len(fragment):
        ch = fragment[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "/" and i + 1 < len(fragment) and fragment[i + 1] == "/":
            nl = fragment.find("\n", i + 2)
            i = len(fragment) if nl < 0 else nl + 1
            continue
        if ch == "/" and i + 1 < len(fragment) and fragment[i + 1] == "*":
            end = fragment.find("*/", i + 2)
            i = len(fragment) if end < 0 else end + 2
            continue
        if ch == ",":
            if strict_array and not expect_comma:
                raise RulesError(rel_path, symbol, f"unexpected comma in array {symbol}")
            expect_comma = False
            i += 1
            continue
        if ch in ('"', "'"):
            if strict_array and expect_comma:
                raise RulesError(rel_path, symbol, f"unexpected expression in array {symbol}")
            try:
                end = _skip_string(fragment, i)
            except ValueError as exc:
                raise RulesError(rel_path, symbol, str(exc)) from None
            out.append(_decode_ts_string(fragment[i:end], rel_path, symbol))
            expect_comma = True
            i = end
            continue
        if strict_array:
            raise RulesError(rel_path, symbol, f"unsupported non-literal expression in {symbol}")
        i += 1
    return out


def _find_ts_array(text: str, masked: str, name: str, rel_path: str, *, allow_empty: bool = False) -> list[str]:
    pat = re.compile(rf"\b(?:export\s+)?const\s+{re.escape(name)}\b[^=]*=\s*(?:new\s+Set\s*\(\s*)?\[", re.MULTILINE)
    match = pat.search(masked)
    if not match:
        raise RulesError(rel_path, name)
    bracket_pos = match.end() - 1
    try:
        block = _extract_balanced(text, bracket_pos, "[", "]")
    except ValueError as exc:
        raise RulesError(rel_path, name, str(exc)) from None
    items = _extract_strings(block[1:-1], rel_path, name, strict_array=True)
    if not items and not allow_empty:
        raise RulesError(rel_path, name)
    return items


def _find_operator_verbs(text: str, masked: str, rel_path: str) -> dict[str, list[str]]:
    pat = re.compile(r"\b(?:export\s+)?const\s+OPERATOR_VERBS\b[^=]*=\s*\{", re.MULTILINE)
    match = pat.search(masked)
    if not match:
        raise RulesError(rel_path, "OPERATOR_VERBS")
    brace_pos = match.end() - 1
    try:
        block = _extract_balanced(text, brace_pos, "{", "}")
    except ValueError as exc:
        raise RulesError(rel_path, "OPERATOR_VERBS", str(exc)) from None

    verbs: dict[str, list[str]] = {}
    body = block[1:-1]
    masked_body = _mask_ts_comments(body)
    i = 0
    entry_re = re.compile(r"""((?:"(?:\\.|[^"\\])+"|'(?:\\.|[^'\\])+'|[A-Za-z0-9_-]+))\s*:\s*\[""")
    while i < len(body):
        m = entry_re.search(masked_body, i)
        if not m:
            break
        raw_token = m.group(1)
        if raw_token[0] in ('"', "'"):
            raw_key = _decode_ts_string(raw_token, rel_path, "OPERATOR_VERBS")
        else:
            raw_key = raw_token
        arr_start = m.end() - 1
        try:
            arr_block = _extract_balanced(body, arr_start, "[", "]")
        except ValueError as exc:
            raise RulesError(rel_path, "OPERATOR_VERBS", str(exc)) from None
        items = _extract_strings(arr_block[1:-1], rel_path, "OPERATOR_VERBS", strict_array=True)
        if items:
            verbs[raw_key] = items
        i = arr_start + len(arr_block)
    if not verbs:
        raise RulesError(rel_path, "OPERATOR_VERBS")
    return verbs


def _extract_mind_exec_block(guardrails_text: str, masked: str, rel_path: str) -> str:
    fn_match = re.search(r"\bexport\s+function\s+buildAgentPolicies\b[^{]*\{", masked)
    if not fn_match:
        raise RulesError(rel_path, "buildAgentPolicies")
    try:
        fn_block = _extract_balanced(guardrails_text, fn_match.end() - 1, "{", "}")
    except ValueError as exc:
        raise RulesError(rel_path, "buildAgentPolicies", str(exc)) from None
    fn_masked = _mask_ts_comments(fn_block)

    exec_pat = re.compile(r"\bconst\s+exec\b[^=]*=\s*[^?]*\?\s*\{")
    for m in exec_pat.finditer(fn_masked):
        try:
            obj_block = _extract_balanced(fn_block, m.end() - 1, "{", "}")
        except ValueError:
            continue
        obj_masked = _mask_ts_comments(obj_block)
        if re.search(r"\breadOnly\s*:", obj_masked) and re.search(r"\bhandsDeny\s*:", obj_masked):
            return obj_block

    mind_pat = re.compile(r"\breadOnly\s*:")
    for m in mind_pat.finditer(fn_masked):
        brace_before = fn_masked.rfind("{", 0, m.start() + 1)
        if brace_before >= 0:
            try:
                obj_block = _extract_balanced(fn_block, brace_before, "{", "}")
            except ValueError:
                continue
            obj_masked = _mask_ts_comments(obj_block)
            if all(re.search(rf"\b{k}\s*:", obj_masked) for k in ("readOnly", "writers", "tools", "handsDeny")):
                return obj_block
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


def _split_csv_top_level(text: str) -> list[str]:
    items: list[str] = []
    start = 0
    depth_sq = 0
    depth_par = 0
    depth_cur = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch in ('"', "'", "`"):
            i = _skip_string(text, i)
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
            depth_cur = max(0, depth_cur - 1)
        elif ch == "," and depth_sq == 0 and depth_par == 0 and depth_cur == 0:
            part = text[start:i].strip()
            if part:
                items.append(part)
            start = i + 1
        i += 1
    tail = text[start:].strip()
    if tail:
        items.append(tail)
    return items


def _resolve_interpreters(
    exec_obj: str,
    base_lists: dict[str, list[str]],
    rel_path: str,
) -> list[str]:
    exec_masked = _mask_ts_comments(exec_obj)
    prop_match = re.search(r"\binterpreters\s*:\s*", exec_masked)
    if not prop_match:
        return []
    expr = _split_top_level_expr(exec_obj[prop_match.end() :])
    if not expr.startswith("["):
        raise RulesError(rel_path, "interpreters")
    arr_text = _extract_balanced(expr, 0, "[", "]")[1:-1]
    resolved: list[str] = []
    for raw_item in _split_csv_top_level(arr_text):
        item = _mask_ts_comments(raw_item).strip()
        if not item:
            continue
        m_spread = re.fullmatch(r"\.\.\.([A-Za-z_][A-Za-z0-9_]*)", item)
        if m_spread:
            name = m_spread.group(1)
            if name not in base_lists:
                raise RulesError(rel_path, name)
            for entry in base_lists[name]:
                if entry not in resolved:
                    resolved.append(entry)
            continue
        if (raw_item.startswith('"') and raw_item.endswith('"')) or (
            raw_item.startswith("'") and raw_item.endswith("'")
        ):
            lit = _decode_ts_string(raw_item, rel_path, "interpreters")
            if lit not in resolved:
                resolved.append(lit)
            continue
        m_join = re.fullmatch(r"(?:path\.)?join\(\s*[A-Za-z_][A-Za-z0-9_.]*\.home\s*,\s*(.+)\)", raw_item, re.DOTALL)
        if m_join:
            parts = _extract_strings(m_join.group(1), rel_path, "interpreters", strict_array=True)
            if not parts:
                raise RulesError(rel_path, "interpreters")
            joined = "/".join(p.strip("/") for p in parts if p)
            if joined and joined not in resolved:
                resolved.append(joined)
            continue
        raise RulesError(rel_path, "interpreters", f"unsupported interpreter expression: {raw_item}")
    return resolved


def _apply_filter_expr(result: list[str], filter_expr: str, rel_path: str, prop_name: str) -> list[str]:
    """Evaluates supported `.filter(...)` predicates and fails closed on unknown predicates."""
    rest = filter_expr.strip()
    while rest:
        if not rest.startswith(".filter("):
            raise RulesError(rel_path, prop_name, f"unsupported chained filter suffix: {rest}")
        try:
            call_block = _extract_balanced(rest, len(".filter"), "(", ")")
        except ValueError as exc:
            raise RulesError(rel_path, prop_name, str(exc)) from None
        body = _mask_ts_comments(call_block[1:-1])
        m_arrow = re.fullmatch(r"\s*\(?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)?\s*=>\s*(.+?)\s*", body, re.DOTALL)
        if not m_arrow:
            raise RulesError(rel_path, prop_name, f"unsupported filter callback: {call_block}")
        var = re.escape(m_arrow.group(1))
        pred_raw = call_block[1:-1].split("=>", 1)[1].strip()
        str_lit = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""

        m_neq = re.fullmatch(rf"{var}\s*!==?\s*({str_lit})|({str_lit})\s*!==?\s*{var}", pred_raw)
        m_eq = re.fullmatch(rf"{var}\s*===?\s*({str_lit})|({str_lit})\s*===?\s*{var}", pred_raw)
        m_not_inc = re.fullmatch(rf"!\s*\[([^\]]*)\]\s*\.includes\(\s*{var}\s*\)", pred_raw, re.DOTALL)
        m_inc = re.fullmatch(rf"\[([^\]]*)\]\s*\.includes\(\s*{var}\s*\)", pred_raw, re.DOTALL)

        if m_neq:
            lit = m_neq.group(1) or m_neq.group(2)
            excluded = _decode_ts_string(lit, rel_path, prop_name)
            result = [x for x in result if x != excluded]
        elif m_eq:
            lit = m_eq.group(1) or m_eq.group(2)
            wanted = _decode_ts_string(lit, rel_path, prop_name)
            result = [x for x in result if x == wanted]
        elif m_not_inc:
            excluded_set = set(_extract_strings(m_not_inc.group(1), rel_path, prop_name, strict_array=True))
            if not excluded_set:
                raise RulesError(rel_path, prop_name, f"empty exclusion set in {call_block}")
            result = [x for x in result if x not in excluded_set]
        elif m_inc:
            wanted_set = set(_extract_strings(m_inc.group(1), rel_path, prop_name, strict_array=True))
            if not wanted_set:
                raise RulesError(rel_path, prop_name, f"empty inclusion set in {call_block}")
            result = [x for x in result if x in wanted_set]
        else:
            raise RulesError(rel_path, prop_name, f"unsupported filter predicate: {pred_raw}")
        rest = rest[len(".filter") + len(call_block) :].strip()
    return result


def _resolve_mind_list(
    exec_obj: str,
    prop_name: str,
    base_lists: dict[str, list[str]],
    rel_path: str,
) -> list[str]:
    exec_masked = _mask_ts_comments(exec_obj)
    prop_match = re.search(rf"\b{re.escape(prop_name)}\s*:\s*", exec_masked)
    if not prop_match:
        raise RulesError(rel_path, prop_name)
    expr = _split_top_level_expr(exec_obj[prop_match.end() :])
    if not expr:
        raise RulesError(rel_path, prop_name)

    expr_masked = _mask_ts_comments(expr)
    filter_idx = expr_masked.find(".filter(")
    main_expr = expr[:filter_idx].strip() if filter_idx >= 0 else expr
    filter_expr = expr[filter_idx:] if filter_idx >= 0 else ""

    result: list[str] = []
    if main_expr.startswith("["):
        arr_text = _extract_balanced(main_expr, 0, "[", "]")[1:-1]
        arr_masked = _mask_ts_comments(arr_text)
        for spread_name in re.findall(r"\.\.\.([A-Za-z_][A-Za-z0-9_]*)", arr_masked):
            if spread_name not in base_lists:
                raise RulesError(rel_path, spread_name)
            for item in base_lists[spread_name]:
                if item not in result:
                    result.append(item)
        cleaned_arr = re.sub(r"\.\.\.[A-Za-z_][A-Za-z0-9_]*", "", arr_text)
        cleaned_arr = re.sub(r",\s*,", ",", cleaned_arr).strip().strip(",")
        for lit in _extract_strings(cleaned_arr, rel_path, prop_name, strict_array=True):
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
        result = _apply_filter_expr(result, filter_expr, rel_path, prop_name)

    if not result:
        raise RulesError(rel_path, prop_name)
    return result


def _try_optional_array(text: str, masked: str, name: str, rel_path: str) -> list[str]:
    if not re.search(rf"\b(?:export\s+)?const\s+{re.escape(name)}\b", masked):
        return []
    return _find_ts_array(text, masked, name, rel_path)


def _has_import(text: str, name: str) -> bool:
    pat = re.compile(
        rf"""\bimport\s*\{{[^}}]*\b{re.escape(name)}\b[^}}]*\}}\s*from\s*["'][^"']*(?:/exec|teeny-guardrails/exec)(?:\.[tj]s)?["']""",
        re.DOTALL,
    )
    return bool(pat.search(text))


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

    try:
        exec_text = exec_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RulesError(exec_rel, "READ_ONLY", f"invalid UTF-8: {exc}") from None
    try:
        guard_text = guard_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RulesError(guard_rel, "readOnly", f"invalid UTF-8: {exc}") from None
    exec_masked = _mask_ts_comments(exec_text)
    guard_masked = _mask_ts_comments(guard_text)

    exec_lists = {
        "READ_ONLY": _find_ts_array(exec_text, exec_masked, "READ_ONLY", exec_rel),
        "WRITERS": _find_ts_array(exec_text, exec_masked, "WRITERS", exec_rel),
        "TOOLS": _find_ts_array(exec_text, exec_masked, "TOOLS", exec_rel),
        "HANDS_DENY": _find_ts_array(exec_text, exec_masked, "DEFAULT_HANDS_DENY", exec_rel),
    }
    operator_verbs = _find_operator_verbs(exec_text, exec_masked, exec_rel)
    find_denied = _try_optional_array(exec_text, exec_masked, "FIND_DENIED", exec_rel)
    git_subcommands = _try_optional_array(exec_text, exec_masked, "GIT_SUBCOMMANDS", exec_rel)
    git_denied_opts = _try_optional_array(exec_text, exec_masked, "GIT_DENIED_OPTS", exec_rel) or list(_GIT_DENIED_OPTS)
    ml_pythons = _try_optional_array(guard_text, guard_masked, "ML_PYTHONS", guard_rel)

    guard_base: dict[str, list[str]] = {}
    for g_name, fallback_key in (
        ("READ_ONLY", "READ_ONLY"),
        ("WRITERS", "WRITERS"),
        ("TOOLS", "TOOLS"),
        ("HANDS_DENY", "HANDS_DENY"),
    ):
        has_local_decl = bool(re.search(rf"\b(?:export\s+)?const\s+{re.escape(g_name)}\b", guard_masked))
        if has_local_decl:
            # Fail closed on empty or invalid local declarations rather than substituting exec.ts lists.
            guard_base[g_name] = _find_ts_array(guard_text, guard_masked, g_name, guard_rel)
        elif _has_import(guard_masked, g_name):
            guard_base[g_name] = list(exec_lists[fallback_key])
        else:
            raise RulesError(guard_rel, g_name)

    mind_exec = _extract_mind_exec_block(guard_text, guard_masked, guard_rel)
    read_only = _resolve_mind_list(mind_exec, "readOnly", guard_base, guard_rel)
    writers = _resolve_mind_list(mind_exec, "writers", guard_base, guard_rel)
    tools = _resolve_mind_list(mind_exec, "tools", guard_base, guard_rel)
    hands_deny = _resolve_mind_list(mind_exec, "handsDeny", guard_base, guard_rel)

    interpreters: list[str] = []
    if re.search(r"\binterpreters\s*:", _mask_ts_comments(mind_exec)):
        interp_base = {**guard_base, "ML_PYTHONS": ml_pythons}
        interpreters = _resolve_interpreters(mind_exec, interp_base, guard_rel)
    else:
        interpreters = list(ml_pythons)

    return {
        "read_only": read_only,
        "writers": writers,
        "tools": tools,
        "hands_deny": hands_deny,
        "operator_verbs": operator_verbs,
        "interpreters": list(dict.fromkeys(interpreters)),
        "find_denied": find_denied,
        "git_subcommands": git_subcommands,
        "git_denied_opts": git_denied_opts,
        "path_rule": "writes only under state/home/",
        "source": source_sha,
        "policy_root": str(root.resolve()),
    }


# --- Shell command parser & policy checker ---------------------------------------------------------------


def _tokenize_shell(command_line: str) -> tuple[list[tuple[str, bool, bool]], bool, str]:
    """Single-pass POSIX-like shell tokenizer aligned with shell.ts.

    Returns ``(tokens, saw_substitution, subst_program_guess)`` where each token is
    ``(value, is_operator, is_quoted)``. Raises ``ParseError`` on unbalanced quotes,
    trailing backslashes, or unquoted/double-quoted newlines.
    """
    tokens: list[tuple[str, bool, bool]] = []
    n = len(command_line)
    i = 0
    saw_subst = False
    subst_prog = ""

    def first_prog_guess() -> str:
        for tok, is_op, _ in tokens:
            if not is_op:
                return tok
        return ""

    def record_subst(local_hint: str = "") -> None:
        nonlocal saw_subst, subst_prog
        if not saw_subst:
            saw_subst = True
            subst_prog = first_prog_guess() or local_hint

    while i < n:
        ch = command_line[i]
        if ch in ("\n", "\r"):
            raise ParseError("newline is not allowed")
        if ch in (" ", "\t") or ch.isspace():
            i += 1
            continue

        # Check fd duplication (`2>&1`, `>&2`, etc.) before redirect operators.
        m_fd = _FD_DUP_RE.match(command_line[i:])
        if m_fd and (
            i + m_fd.end() >= n or command_line[i + m_fd.end()] in (" ", "\t", ";", "&", "|", ">", "<", "\n", "\r")
        ):
            tokens.append((m_fd.group(0), True, False))
            i += m_fd.end()
            continue

        # Process substitution `<(` / `>(` cannot be checked statically.
        if command_line[i : i + 2] in ("<(", ">("):
            record_subst()
            i += 2
            continue

        # Three-char and two-char operators
        three = command_line[i : i + 3]
        two = command_line[i : i + 2]
        if three in ("1>>", "2>>", "&>>"):
            tokens.append((three, True, False))
            i += 3
            continue
        if two in ("&&", "||", ">>", "1>", "2>", "&>"):
            tokens.append((two, True, False))
            i += 2
            continue
        if ch in ("|", ";", ">", "<", "&"):
            tokens.append((ch, True, False))
            i += 1
            continue

        # Attach trailing fd digit right before redirect (`2>file` / `2>&1`) as part of redirect operator.
        buf: list[str] = []
        word_quoted = False
        while i < n and not command_line[i].isspace():
            c2 = command_line[i]
            if c2 in ("\n", "\r"):
                raise ParseError("newline is not allowed")
            if c2 in ("|", ";", "&"):
                break
            if command_line[i : i + 2] in ("<(", ">("):
                record_subst("".join(buf))
                i += 2
                continue
            if c2 in (">", "<"):
                # Stop so the redirect token is emitted separately (`2` handled above only when adjacent).
                break
            if c2 == "`":
                record_subst("".join(buf))
                i += 1
                continue
            if c2 == "$" and i + 1 < n and command_line[i + 1] == "(":
                record_subst("".join(buf))
                i += 2
                continue
            if c2 == "'":
                word_quoted = True
                end = command_line.find("'", i + 1)
                if end < 0:
                    raise ParseError("unbalanced single quote")
                buf.append(command_line[i + 1 : end])
                i = end + 1
                continue
            if c2 == '"':
                word_quoted = True
                i += 1
                closed = False
                while i < n:
                    dq = command_line[i]
                    if dq in ("\n", "\r"):
                        raise ParseError("newline is not allowed")
                    if dq == "`":
                        record_subst("".join(buf))
                        i += 1
                        continue
                    if dq == "$" and i + 1 < n and command_line[i + 1] == "(":
                        record_subst("".join(buf))
                        i += 2
                        continue
                    if dq == "\\":
                        if i + 1 >= n:
                            raise ParseError("dangling escape inside quotes")
                        nxt = command_line[i + 1]
                        if nxt in ("\n", "\r"):
                            raise ParseError("newline is not allowed")
                        buf.append(nxt)
                        i += 2
                        continue
                    if dq == '"':
                        closed = True
                        i += 1
                        break
                    buf.append(dq)
                    i += 1
                if not closed:
                    raise ParseError("unbalanced double quote")
                continue
            if c2 == "\\":
                if i + 1 >= n:
                    raise ParseError("dangling escape at end of line")
                nxt = command_line[i + 1]
                if nxt in ("\n", "\r"):
                    raise ParseError("newline is not allowed")
                word_quoted = True
                buf.append(nxt)
                i += 2
                continue
            buf.append(c2)
            i += 1

        word_str = "".join(buf)
        # If an unquoted single digit stopped right before `>` or `>&N`, emit redirect as one operator token.
        if (
            not word_quoted
            and len(word_str) == 1
            and word_str.isdigit()
            and i < n
            and command_line[i] == ">"
        ):
            m_fd = _FD_DUP_RE.match(word_str + command_line[i:])
            if m_fd and (
                i - 1 + m_fd.end() >= n
                or command_line[i - 1 + m_fd.end()] in (" ", "\t", ";", "&", "|", ">", "<", "\n", "\r")
            ):
                tokens.append((m_fd.group(0), True, False))
                i = (i - 1) + m_fd.end()
                continue
            if command_line[i : i + 2] == ">>":
                tokens.append((word_str + ">>", True, False))
                i += 2
                continue
            tokens.append((word_str + ">", True, False))
            i += 1
            continue

        tokens.append((word_str, False, word_quoted))

    return tokens, saw_subst, subst_prog


def _split_segments(tokens: list[tuple[str, bool, bool]]) -> tuple[list[tuple[list[tuple[str, bool]], list[str]]], bool]:
    """Splits tokenized shell into segments of ``(words_with_quoted, write_redirect_targets)`` and whether `&` was seen."""
    if not tokens:
        raise ParseError("empty command")

    segments: list[tuple[list[tuple[str, bool]], list[str]]] = []
    words: list[tuple[str, bool]] = []
    write_targets: list[str] = []
    last_sep = ""
    saw_background = False
    i = 0

    while i < len(tokens):
        tok, is_op, is_quoted = tokens[i]
        if is_op and tok in _CHAIN_OPS:
            if not words and not write_targets:
                raise ParseError("empty command segment")
            if tok == "&":
                saw_background = True
            segments.append((words, write_targets))
            words, write_targets = [], []
            last_sep = tok
            i += 1
            continue
        if is_op and _FD_DUP_RE.fullmatch(tok):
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
        words.append((tok, is_quoted))
        last_sep = ""
        i += 1

    if not words and not write_targets:
        if last_sep in (";", "&") and segments:
            return segments, saw_background
        raise ParseError("trailing command separator")
    segments.append((words, write_targets))
    return segments, saw_background


def _writable_root(repo_root: Path) -> Path:
    resolved = repo_root.resolve()
    if resolved.name == "repo" and resolved.parent.name == "home" and resolved.parent.parent.name == "state":
        return resolved.parent
    return resolved / "state" / "home"


def _is_under_posix(candidate: str, root: str) -> bool:
    return candidate == root or candidate.startswith(root + "/")


def _is_under_state_home(raw_path: str, writable_root: Path, cwd: Path) -> bool:
    if not raw_path or raw_path == "/dev/null":
        return raw_path == "/dev/null"
    if raw_path.startswith("~"):
        return False

    writable_posix = posixpath.normpath(writable_root.resolve().as_posix())
    cwd_posix = posixpath.normpath(cwd.resolve().as_posix())
    raw_posix = raw_path.replace("\\", "/")

    if raw_posix.startswith("/") or re.match(r"^[A-Za-z]:/", raw_posix):
        lexical = posixpath.normpath(raw_posix)
        candidate_fs = Path(raw_path)
    else:
        lexical = posixpath.normpath(posixpath.join(cwd_posix, raw_posix))
        candidate_fs = cwd / raw_path

    if not _is_under_posix(lexical, writable_posix):
        return False

    resolved_real = posixpath.normpath(candidate_fs.resolve(strict=False).as_posix())
    return _is_under_posix(resolved_real, writable_posix)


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


def _matches_interpreter(prog: str, interpreters: list[str], writable_root: Path, cwd: Path) -> bool:
    if not interpreters or "/" not in prog.replace("\\", "/"):
        return False
    raw_posix = prog.replace("\\", "/")
    asked = posixpath.normpath(
        raw_posix if raw_posix.startswith("/") else posixpath.join(cwd.resolve().as_posix(), raw_posix)
    )
    writable_posix = posixpath.normpath(writable_root.resolve().as_posix())
    for interp in interpreters:
        cand = interp if interp.startswith("/") else posixpath.normpath(posixpath.join(writable_posix, interp))
        if asked == cand:
            return True
    return False


def _check_program_args(prog: str, args: list[str], rules: dict[str, Any]) -> tuple[str, str] | None:
    """Returns ``(rule, hint)`` if arguments violate guardrails rules, else None."""
    if prog == "find":
        for a in args:
            if a in rules["find_denied"]:
                return "read_only", f"find {a} is blocked by the guard"
    elif prog == "sort":
        for a in args:
            if not (a.startswith("-") and len(a) > 1):
                continue
            if re.match(r"^-[a-zA-Z]*o|^--output(?:=|$)", a):
                return "read_only", "sort -o writes a file"
            if a.startswith("--compress-program"):
                return "read_only", "sort --compress-program runs a program"
            if re.match(r"^-[a-zA-Z]*T|^--temporary-directory(?:=|$)", a):
                return "read_only", "sort -T writes temporary files"
    elif prog == "git" and rules["git_subcommands"]:
        i = 0
        while i < len(args):
            a = args[i]
            if a == "-C":
                i += 2
                continue
            if a in _GIT_GLOBAL_OK:
                i += 1
                continue
            if a.startswith("-"):
                return "tools", f"git {a.split('=')[0]} before subcommand is blocked"
            break
        if i >= len(args):
            return "tools", "git needs a subcommand"
        sub = args[i]
        if sub not in rules["git_subcommands"]:
            return "tools", f"git {sub} is not in git allowed subcommands"
        for opt in args[i + 1 :]:
            if not (opt.startswith("-") and len(opt) > 1):
                continue
            opt_name = opt.split("=", 1)[0]
            if any(opt_name == d or opt_name.startswith(f"{d}=") for d in rules["git_denied_opts"]):
                return "tools", f"git {sub} {opt_name} is blocked by the guard"
            if (
                len(opt_name) >= 3
                and opt_name.startswith("--")
                and opt_name not in _GIT_ABBREV_OK
                and any(d.startswith(opt_name) for d in rules["git_denied_opts"])
            ):
                return "tools", f"git {sub} {opt_name} abbreviates a blocked option"
            if sub == "clone" and not opt_name.startswith("--") and "c" in opt_name[1:]:
                return "tools", "git clone -c is blocked by the guard"
    return None


def check_command(
    command_line: str,
    rules: dict[str, Any],
    *,
    root: Path | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    raw = (command_line or "").strip(" \t")
    if not raw:
        raise ParseError("empty command")

    tokens, saw_subst, subst_prog = _tokenize_shell(raw)
    if saw_subst:
        return {
            "allowed": False,
            "program": subst_prog,
            "rule": "parse",
            "hint": "command or process substitution is not checked",
            "source": rules["source"],
        }

    segments, saw_background = _split_segments(tokens)
    repo_root = (root or Path(rules["policy_root"])).resolve()
    writable_root = _writable_root(repo_root)
    if cwd is not None:
        effective_cwd = cwd if cwd.is_absolute() else (writable_root / cwd)
    elif Path.cwd().resolve() == writable_root or _is_under_posix(
        posixpath.normpath(Path.cwd().resolve().as_posix()),
        posixpath.normpath(writable_root.resolve().as_posix()),
    ):
        effective_cwd = Path.cwd().resolve()
    elif writable_root.is_dir():
        effective_cwd = writable_root
    else:
        effective_cwd = repo_root

    first_program = ""
    first_rule = "read_only"

    for seg_words, write_redirects in segments:
        words = list(seg_words)
        if not words:
            raise ParseError("missing program in command segment")

        first_tok, first_quoted = words[0]
        if _ENV_ASSIGN.fullmatch(first_tok) and not first_quoted:
            return {
                "allowed": False,
                "program": first_tok,
                "rule": "tools",
                "hint": "VAR=value prefixes are refused by the guard; run the program directly",
                "source": rules["source"],
            }

        # Unwrap `timeout [flags] duration prog ...` recursively just like exec.ts.
        while words and words[0][0] == "timeout" and not words[0][1] and (
            "timeout" in rules["tools"] or "timeout" in rules["read_only"] or "timeout" in rules["writers"]
        ):
            k = 1
            while k < len(words) and not words[k][1] and words[k][0].startswith("-") and len(words[k][0]) > 1:
                k += 1
            if k >= len(words) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[smhd]?", words[k][0]):
                return {
                    "allowed": False,
                    "program": "timeout",
                    "rule": "tools",
                    "hint": "timeout needs a duration then a program",
                    "source": rules["source"],
                }
            words = words[k + 1 :]
            if not words:
                return {
                    "allowed": False,
                    "program": "timeout",
                    "rule": "tools",
                    "hint": "timeout has no wrapped program",
                    "source": rules["source"],
                }

        prog = words[0][0]
        prog_quoted = words[0][1]
        args = [w for w, _ in words[1:]]
        if not first_program:
            first_program = prog

        hand_name = _normalize_hand(prog)
        if hand_name is not None and not prog_quoted:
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
        elif not prog_quoted and _matches_interpreter(prog, rules["interpreters"], writable_root, effective_cwd):
            seg_rule = "tools"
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

        arg_issue = _check_program_args(prog, args, rules)
        if arg_issue is not None:
            bad_rule, bad_hint = arg_issue
            return {
                "allowed": False,
                "program": prog,
                "rule": bad_rule,
                "hint": bad_hint,
                "source": rules["source"],
            }

        all_writes = list(write_redirects)
        if seg_rule == "writers":
            all_writes.extend(_extract_writer_targets(prog, args))
        for target in all_writes:
            if not _is_under_state_home(target, writable_root, effective_cwd):
                return {
                    "allowed": False,
                    "program": prog,
                    "rule": "path",
                    "hint": rules["path_rule"],
                    "source": rules["source"],
                }

    if saw_background:
        return {
            "allowed": False,
            "program": first_program,
            "rule": "parse",
            "hint": "background jobs (&) are blocked by the guard",
            "source": rules["source"],
        }

    return {
        "allowed": True,
        "program": first_program,
        "rule": first_rule,
        "hint": "",
        "source": rules["source"],
    }


def main(argv: list[str] | None = None, *, root: Path | None = None, cwd: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    resolved_root = root
    resolved_cwd = cwd or (Path(os.environ["FENCE_CHECK_CWD"]) if os.environ.get("FENCE_CHECK_CWD") else None)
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
        elif arg == "--cwd":
            if i + 1 >= len(args):
                print(json.dumps({"error": "parse"}))
                return 64
            resolved_cwd = Path(args[i + 1])
            i += 2
        elif arg.startswith("--cwd="):
            resolved_cwd = Path(arg.split("=", 1)[1])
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
        verdict = check_command(cmd_line, rules, root=repo_root, cwd=resolved_cwd)
    except ParseError:
        print(json.dumps({"error": "parse"}))
        return 64

    print(json.dumps(verdict))
    return 0 if verdict["allowed"] else 1


if __name__ == "__main__":
    sys.exit(main())
