#!/usr/bin/env python3
"""cron-map: join live core cron jobs (`teeny pulse`) with cron config entries.

Reads `$TEENY_CLI pulse` and imports `load` and `fire_minutes` from
`bin/lib/cron_policy.py` (no TOML parser of its own) to produce
`state/home/work/cron-map.json` mapping each live job to its file, key,
schedule, timezone, command, consecutive error streak, schedule mismatch flag,
and orphan status.

    bin/box cron-map

Exit codes:
    0: map written cleanly
    1: pulse could not be read or parsed (previous map left untouched)
    2: cron_policy failed to import or a cron file failed to load (still writes map)
    3: work file could not be written (map printed to stdout only)
    4: another run holds state/box/tools/cron-map/lock
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback for local tests
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX hosts
    msvcrt = None  # type: ignore[assignment]

PULSE_TIMEOUT_SECS = 60
SCHEDULE_TOLERANCE_MINS = 10.0
RUN_WINDOW_HOURS = 48


class PulseError(Exception):
    pass


class LockBusyError(Exception):
    pass


def _repo_root(override: Path | None = None) -> Path:
    if override is not None:
        return override
    env_root = os.environ.get("CRON_MAP_ROOT") or os.environ.get("TEENY_ROOT")
    if env_root:
        return Path(env_root)
    return Path(__file__).resolve().parents[3]


def _default_work_file(root: Path, override: Path | None = None) -> Path:
    if override is not None:
        return override
    env_out = os.environ.get("CRON_MAP_OUT")
    if env_out:
        return Path(env_out)
    if os.environ.get("TEENY_CLI") and Path("/h/work").is_dir():
        return Path("/h/work/cron-map.json")
    return root / "state" / "home" / "work" / "cron-map.json"


def _default_box_dir(root: Path, override: Path | None = None) -> Path:
    if override is not None:
        return override
    env_box = os.environ.get("CRON_MAP_STATE_DIR")
    if env_box:
        return Path(env_box)
    if os.environ.get("TEENY_CLI") and Path("/h").is_dir():
        cwd = Path.cwd()
        if "box" in cwd.parts:
            return cwd
    return root / "state" / "box" / "tools" / "cron-map"


@contextlib.contextmanager
def _acquire_lock(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "a+", encoding="utf-8")
    acquired = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except OSError:
                raise LockBusyError(f"lock held: {lock_path}") from None
        elif msvcrt is not None:
            try:
                fh.seek(0)
                if fh.tell() == 0 and lock_path.stat().st_size == 0:
                    fh.write("0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                raise LockBusyError(f"lock held: {lock_path}") from None
        yield
    finally:
        if acquired:
            if fcntl is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                with contextlib.suppress(OSError):
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        fh.close()


def _parse_iso(ts: Any) -> dt.datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None


def _read_pulse_from_cli() -> dict[str, Any]:
    teeny_cli = os.environ.get("TEENY_CLI") or "bin/teeny"
    try:
        done = subprocess.run(
            [teeny_cli, "pulse", json.dumps({"days": 2})],
            capture_output=True,
            text=True,
            timeout=PULSE_TIMEOUT_SECS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PulseError(f"pulse command failed: {exc}") from exc

    if done.returncode != 0:
        raise PulseError(f"pulse exited {done.returncode}: {(done.stderr or done.stdout).strip()[:200]}")

    try:
        data = json.loads(done.stdout)
    except ValueError as exc:
        raise PulseError(f"pulse output is not valid JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise PulseError("pulse output is not a JSON object")
    return data


def _import_cron_policy(root: Path):
    lib_dir = str(root / "bin" / "lib")
    if lib_dir not in sys.path:
        sys.path.insert(0, lib_dir)
    import cron_policy  # type: ignore[import-not-found]

    return cron_policy.load, cron_policy.fire_minutes, getattr(cron_policy, "_field", None)


def _copy_tree_contents_only(src_dir: Path, dst_dir: Path) -> None:
    """Copies directory contents without preserving file or directory metadata (safe under seccomp jail)."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for entry in src_dir.iterdir():
        dest_entry = dst_dir / entry.name
        if entry.is_dir():
            _copy_tree_contents_only(entry, dest_entry)
        elif entry.is_file():
            shutil.copyfile(entry, dest_entry)


def _load_cron_entries(
    load_fn: Any,
    brain_cron: Path,
    pinned_cron: Path,
    root: Path,
) -> tuple[dict[str, dict[str, Any]], set[str], bool]:
    """Loads brain/cron.toml and evals/cron.pinned.toml through cron_policy.load only."""
    entries: dict[str, dict[str, Any]] = {}
    unparsed_files: set[str] = set()
    had_error = False

    brain_names: set[str] = set()
    brain_ok = False
    try:
        brain_jobs = load_fn(brain_cron, None)
        brain_ok = True
        for row in brain_jobs:
            name = str(row.get("name", ""))
            key = name.removeprefix("teeny.")
            brain_names.add(name)
            entries[key] = {
                "file": "brain/cron.toml",
                "key": key,
                "schedule": row.get("expr"),
                "tz": row.get("tz"),
                "command": row.get("command"),
            }
    except Exception:
        unparsed_files.add("brain/cron.toml")
        had_error = True

    if pinned_cron.is_file():
        try:
            if brain_ok:
                all_jobs = load_fn(brain_cron, pinned_cron)
            else:
                tmpdir: tempfile.TemporaryDirectory[str] | None = None
                try:
                    work_dir = root / "state" / "home" / "work"
                    work_dir.mkdir(parents=True, exist_ok=True)
                    tmpdir = tempfile.TemporaryDirectory(prefix=".cron-map-recovery-", dir=work_dir)
                    recovery_dir = Path(tmpdir.name)
                    agents_src = brain_cron.parent / "agents"
                    if agents_src.is_dir():
                        _copy_tree_contents_only(agents_src, recovery_dir / "agents")
                    tmp_empty = recovery_dir / "cron.toml"
                    tmp_empty.write_text("", encoding="utf-8")
                    all_jobs = load_fn(tmp_empty, pinned_cron)
                finally:
                    if tmpdir is not None:
                        tmpdir.cleanup()
            for row in all_jobs:
                name = str(row.get("name", ""))
                if name in brain_names:
                    continue
                key = name.removeprefix("teeny.")
                entries[key] = {
                    "file": "evals/cron.pinned.toml",
                    "key": key,
                    "schedule": row.get("expr"),
                    "tz": row.get("tz"),
                    "command": row.get("command"),
                }
        except Exception:
            unparsed_files.add("evals/cron.pinned.toml")
            had_error = True

    return entries, unparsed_files, had_error


def _load_streaks_file(streaks_path: Path) -> tuple[dict[str, dict[str, Any]], bool]:
    """Reads state/box/tools/cron-map/streaks.json; renames corrupt files to .bad."""
    if not streaks_path.exists():
        return {}, True
    try:
        raw = streaks_path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("streaks state must be a JSON object")
        cleaned: dict[str, dict[str, Any]] = {}
        for k, v in data.items():
            if not isinstance(k, str) or not isinstance(v, dict):
                raise ValueError("invalid streak entry")
            if not isinstance(v.get("streak"), int) or v["streak"] < 0:
                raise ValueError("invalid streak value")
            cleaned[k] = {"last_run_at": v.get("last_run_at"), "streak": v["streak"]}
        return cleaned, False
    except (OSError, ValueError, TypeError):
        bad_path = streaks_path.with_name(streaks_path.name + ".bad")
        with contextlib.suppress(OSError):
            os.replace(streaks_path, bad_path)
        return {}, True


def _write_json_atomic(target: Path, payload: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _count_consecutive_errors_from_runs(runs: list[Any]) -> int | None:
    """Counts consecutive errors backwards from the newest run when pulse gives per-run statuses."""
    if not runs:
        return None
    if all(isinstance(r, dict) for r in runs):
        has_times = any(r.get("at") or r.get("finished_at") for r in runs)
        ordered = (
            sorted(runs, key=lambda r: str(r.get("at") or r.get("finished_at") or ""), reverse=True)
            if has_times
            else list(reversed(runs))
        )
        streak = 0
        for r in ordered:
            status = str(r.get("status") or "").lower()
            if status == "error":
                streak += 1
            elif status:
                break
        return streak
    if all(isinstance(r, str) for r in runs):
        streak = 0
        for status in reversed(runs):
            if status.lower() == "error":
                streak += 1
            else:
                break
        return streak
    return None


def _reconcile_consecutive_errors(
    per_run: Any,
    prev: dict[str, Any] | None,
    last_status: Any,
    last_at: Any,
    streaks_reset: bool,
) -> tuple[int, Any]:
    """Reconciles bounded per-run history against the persisted streak boundary without double-counting."""
    prev_active = prev is not None and not streaks_reset
    prev_streak = int(prev["streak"]) if prev_active else 0
    prev_at = str(prev.get("last_run_at") or "") if prev_active else ""

    if isinstance(per_run, list) and per_run and all(isinstance(r, dict) for r in per_run):
        has_times = any(r.get("at") or r.get("finished_at") for r in per_run)
        if has_times:
            ordered = sorted(per_run, key=lambda r: str(r.get("at") or r.get("finished_at") or ""), reverse=True)
            newest_at = str(ordered[0].get("at") or ordered[0].get("finished_at") or "") or last_at
            if prev_at:
                new_errors = 0
                saw_newer_success = False
                has_newer = False
                for r in ordered:
                    r_at = str(r.get("at") or r.get("finished_at") or "")
                    if not r_at or r_at <= prev_at:
                        break
                    has_newer = True
                    status = str(r.get("status") or "").lower()
                    if status == "error":
                        new_errors += 1
                    elif status:
                        saw_newer_success = True
                        break
                if saw_newer_success:
                    return new_errors, newest_at
                if has_newer:
                    return prev_streak + new_errors, newest_at
                window_streak = _count_consecutive_errors_from_runs(ordered) or 0
                return max(prev_streak, window_streak), prev_at or newest_at
            return _count_consecutive_errors_from_runs(ordered) or 0, newest_at

    streak_from_runs = _count_consecutive_errors_from_runs(per_run) if isinstance(per_run, list) else None
    if streak_from_runs is not None:
        return streak_from_runs, last_at

    if prev_active and last_at and prev.get("last_run_at") == last_at:
        return prev_streak, last_at
    if str(last_status or "").lower() == "error":
        return prev_streak + 1, last_at
    return 0, last_at


def _parse_cron_field(spec: str, low: int, high: int, field_fn: Any, where: str) -> set[int]:
    if field_fn is not None:
        return set(field_fn(spec, low, high, where))
    values: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, step_s = part.split("/", 1)
            if not step_s.isdecimal() or int(step_s) <= 0:
                raise ValueError(f"{where}: bad step in {spec!r}")
            step = int(step_s)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            a, b = part.split("-", 1)
            if not (a.isdecimal() and b.isdecimal()):
                raise ValueError(f"{where}: bad range in {spec!r}")
            start, end = int(a), int(b)
        elif part.isdecimal():
            start = int(part)
            end = high if step > 1 else start
        else:
            raise ValueError(f"{where}: unsupported field {spec!r}")
        if not (low <= start <= end <= high):
            raise ValueError(f"{where}: {spec!r} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return values


def _compute_schedule_mismatch(
    entry: dict[str, Any] | None,
    row: dict[str, Any],
    fire_minutes_fn: Any,
    now_utc: dt.datetime,
    field_fn: Any = None,
) -> bool | None:
    if entry is None or fire_minutes_fn is None:
        return None
    expr = entry.get("schedule")
    tz_name = entry.get("tz") or "UTC"
    if not isinstance(expr, str) or len(expr.split()) != 5:
        return None

    where = str(entry.get("key") or "cron-map")
    parts = expr.split()
    _, _, dom_spec, month_spec, dow_spec = parts
    try:
        tz = ZoneInfo(str(tz_name))
        fire_mins = fire_minutes_fn(expr, where)
        dom_vals = _parse_cron_field(dom_spec, 1, 31, field_fn, where)
        month_vals = _parse_cron_field(month_spec, 1, 12, field_fn, where)
        raw_dow = _parse_cron_field(dow_spec, 0, 7, field_fn, where)
    except (ZoneInfoNotFoundError, Exception):
        return None

    if not fire_mins:
        return None
    dow_vals = {0 if d == 7 else d for d in raw_dow}

    def _day_matches(day_date: dt.date) -> bool:
        if day_date.month not in month_vals:
            return False
        cron_dow = (day_date.weekday() + 1) % 7
        if dom_spec == "*" and dow_spec == "*":
            return True
        if dom_spec != "*" and dow_spec != "*":
            return (day_date.day in dom_vals) or (cron_dow in dow_vals)
        return (dom_spec == "*" or day_date.day in dom_vals) and (dow_spec == "*" or cron_dow in dow_vals)

    cutoff = now_utc - dt.timedelta(hours=RUN_WINDOW_HOURS)
    run_times: list[dt.datetime] = []
    for cand_key in ("recent_runs", "runs_history", "last_failures", "last_beat_failures"):
        items = row.get(cand_key)
        if isinstance(items, list):
            for item in items:
                ts = _parse_iso(item.get("at") if isinstance(item, dict) else item)
                if ts is not None and ts >= cutoff:
                    run_times.append(ts)
    last_at_ts = _parse_iso(row.get("last_at") or row.get("last_run_at"))
    if last_at_ts is not None and last_at_ts >= cutoff:
        run_times.append(last_at_ts)

    for ts in run_times:
        local_ts = ts.astimezone(tz)
        local_date = local_ts.date()
        nearest_mins: float | None = None
        for offset_days in (-1, 0, 1):
            cand_date = local_date + dt.timedelta(days=offset_days)
            if not _day_matches(cand_date):
                continue
            for fm in fire_mins:
                fire_dt = dt.datetime.combine(
                    cand_date, dt.time(fm // 60, fm % 60), tzinfo=tz
                ).astimezone(dt.timezone.utc)
                diff_mins = abs((ts - fire_dt).total_seconds()) / 60.0
                if nearest_mins is None or diff_mins < nearest_mins:
                    nearest_mins = diff_mins
        if nearest_mins is None or nearest_mins > SCHEDULE_TOLERANCE_MINS:
            return True
    return False


def _coerce_nonneg_int(value: Any) -> tuple[int, bool]:
    """Converts pulse run/error counters defensively without failing on NaN/Inf/bad strings."""
    if value is None:
        return 0, False
    if isinstance(value, bool):
        return 0, True
    if isinstance(value, int):
        return (value, False) if value >= 0 else (0, True)
    if isinstance(value, float):
        if math.isfinite(value) and value >= 0.0:
            return int(value), False
        return 0, True
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            return int(s), False
    return 0, True


def _infer_unparsed_file(where: str | None, owner: str | None, unparsed_files: set[str], policy_missing: bool) -> str | None:
    hint = f"{where or ''} {owner or ''}".lower()
    if "evals/cron.pinned.toml" in hint or "pinned" in hint or "frozen:" in hint:
        if policy_missing or "evals/cron.pinned.toml" in unparsed_files:
            return "unparsed:evals/cron.pinned.toml"
    if "brain/cron.toml" in hint or "yours:" in hint:
        if policy_missing or "brain/cron.toml" in unparsed_files:
            return "unparsed:brain/cron.toml"
    return None


def build_cron_map(
    pulse_data: dict[str, Any],
    root: Path,
    streaks_path: Path,
    *,
    now: dt.datetime | None = None,
    import_policy: Callable[[Path], tuple[Any, Any]] | None = None,
) -> tuple[dict[str, Any], int]:
    now_utc = now or dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=dt.timezone.utc)

    policy_exit_error = False
    policy_missing = False
    unparsed_files: set[str] = set()
    entries: dict[str, dict[str, Any]] = {}
    fire_minutes_fn = None
    field_fn = None

    importer = import_policy or _import_cron_policy
    try:
        imported = importer(root)
        if len(imported) == 3:
            load_fn, fire_minutes_fn, field_fn = imported
        else:
            load_fn, fire_minutes_fn = imported
    except Exception:
        policy_missing = True
        policy_exit_error = True
        unparsed_files = {"brain/cron.toml", "evals/cron.pinned.toml"}
    else:
        brain_cron = root / "brain" / "cron.toml"
        pinned_cron = root / "evals" / "cron.pinned.toml"
        entries, unparsed_files, cron_err = _load_cron_entries(load_fn, brain_cron, pinned_cron, root)
        if cron_err:
            policy_exit_error = True

    where_by_name: dict[str, str] = {}
    failing_ids_or_names: list[str] = []
    outcomes = pulse_data.get("outcomes") if isinstance(pulse_data.get("outcomes"), dict) else {}
    for fail_row in outcomes.get("failing") or []:
        if not isinstance(fail_row, dict):
            continue
        f_job = fail_row.get("job")
        f_where = fail_row.get("where")
        if isinstance(f_job, str) and isinstance(f_where, str):
            where_by_name[f_job] = f_where
            where_by_name[f_job.removeprefix("teeny.")] = f_where

    prev_streaks, streaks_reset = _load_streaks_file(streaks_path)
    next_streaks: dict[str, dict[str, Any]] = {}

    pulse_jobs = pulse_data.get("jobs")
    if not isinstance(pulse_jobs, list):
        raise PulseError("pulse output missing 'jobs' list")

    mapped_jobs: list[dict[str, Any]] = []
    matched_keys: set[str] = set()
    orphans: list[str] = []

    for row in pulse_jobs:
        if not isinstance(row, dict):
            continue
        raw_id = row.get("id")
        raw_name = row.get("name") or row.get("job")
        partial = False

        if raw_id is None or str(raw_id).strip() == "":
            job_id = None
            partial = True
        else:
            job_id = str(raw_id)

        if raw_name is None or str(raw_name).strip() == "":
            full_name = None
            key = None
            partial = True
        else:
            raw_name_str = str(raw_name)
            full_name = raw_name_str if raw_name_str.startswith("teeny.") else f"teeny.{raw_name_str}"
            key = raw_name_str.removeprefix("teeny.")

        if key:
            matched_keys.add(key)

        entry = entries.get(key) if key else None
        where = (
            row.get("where")
            or (where_by_name.get(full_name) if full_name else None)
            or (where_by_name.get(key) if key else None)
        )
        owner = row.get("owner")

        unparsed_file = (
            _infer_unparsed_file(where, owner, unparsed_files, policy_missing)
            if (entry is None and (policy_missing or unparsed_files))
            else None
        )

        if unparsed_file is not None:
            file_val: str | None = unparsed_file
            orphan = False
        elif entry is not None:
            file_val = entry["file"]
            orphan = isinstance(where, str) and where.strip().lower().startswith("unknown")
        else:
            file_val = None
            orphan = isinstance(where, str) and where.strip().lower().startswith("unknown")

        if orphan:
            orphans.append(job_id or full_name or key or "unknown")

        last_status = row.get("last_status") if row.get("last_status") is not None else row.get("last")
        last_at = row.get("last_at") or row.get("last_run_at")
        per_run = row.get("run_statuses") or row.get("statuses") or row.get("recent_runs") or row.get("runs_history")

        streak_key = job_id or full_name or ""
        if streaks_reset and not isinstance(per_run, list):
            partial = True
        prev = prev_streaks.get(streak_key) if streak_key else None
        consecutive_errors, next_last_at = _reconcile_consecutive_errors(
            per_run, prev, last_status, last_at, streaks_reset
        )
        if streak_key:
            next_streaks[streak_key] = {"last_run_at": next_last_at, "streak": consecutive_errors}

        sched_mismatch = _compute_schedule_mismatch(entry, row, fire_minutes_fn, now_utc, field_fn=field_fn)
        raw_runs = row.get("runs_48h") if row.get("runs_48h") is not None else row.get("runs")
        raw_errors = row.get("errors_48h") if row.get("errors_48h") is not None else row.get("failed")
        runs_48h_int, runs_bad = _coerce_nonneg_int(raw_runs)
        errors_48h_int, errors_bad = _coerce_nonneg_int(raw_errors)
        if runs_bad or errors_bad:
            partial = True

        mapped_row = {
            "id": job_id,
            "name": full_name,
            "where": where,
            "file": file_val,
            "key": key,
            "schedule": entry["schedule"] if entry else row.get("schedule"),
            "tz": entry["tz"] if entry else row.get("tz"),
            "command": entry["command"] if entry else None,
            "runs_48h": runs_48h_int,
            "errors_48h": errors_48h_int,
            "consecutive_errors": consecutive_errors,
            "last_status": last_status,
            "schedule_mismatch": sched_mismatch,
            "orphan": orphan,
            "partial": partial,
        }
        mapped_jobs.append(mapped_row)

        if (isinstance(where, str) and key in where_by_name or (full_name and full_name in where_by_name)) or str(
            last_status or ""
        ).lower() == "error":
            ident = job_id or full_name or key
            if ident and ident not in failing_ids_or_names:
                failing_ids_or_names.append(ident)

    unscheduled = sorted(k for k in entries if k not in matched_keys)

    with contextlib.suppress(OSError):
        _write_json_atomic(streaks_path, next_streaks)

    result = {
        "generated_at": now_utc.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "jobs": mapped_jobs,
        "orphans": orphans,
        "unscheduled": unscheduled,
        "failing": failing_ids_or_names,
    }
    return result, (2 if policy_exit_error else 0)


def main(
    argv: list[str] | None = None,
    *,
    root: Path | None = None,
    out_file: Path | None = None,
    state_dir: Path | None = None,
    read_pulse: Callable[[], dict[str, Any]] | None = None,
    import_policy: Callable[[Path], tuple[Any, Any]] | None = None,
    now: dt.datetime | None = None,
) -> int:
    _ = sys.argv[1:] if argv is None else argv
    repo_root = _repo_root(root)
    work_path = _default_work_file(repo_root, out_file)
    box_dir = _default_box_dir(repo_root, state_dir)
    lock_path = box_dir / "lock"
    streaks_path = box_dir / "streaks.json"

    try:
        with _acquire_lock(lock_path):
            try:
                pulse_data = (read_pulse or _read_pulse_from_cli)()
            except PulseError as exc:
                print(json.dumps({"error": "pulse", "detail": str(exc)}), file=sys.stderr)
                return 1

            try:
                payload, code = build_cron_map(
                    pulse_data,
                    repo_root,
                    streaks_path,
                    now=now,
                    import_policy=import_policy,
                )
            except PulseError as exc:
                print(json.dumps({"error": "pulse", "detail": str(exc)}), file=sys.stderr)
                return 1

            print(json.dumps(payload))
            try:
                _write_json_atomic(work_path, payload)
            except OSError:
                return 3
            return code
    except LockBusyError as exc:
        print(json.dumps({"error": "locked", "detail": str(exc)}), file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
