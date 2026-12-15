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
import os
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
            [teeny_cli, "pulse"],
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

    return cron_policy.load, cron_policy.fire_minutes


def _load_cron_entries(
    load_fn: Any,
    brain_cron: Path,
    pinned_cron: Path,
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
                with tempfile.TemporaryDirectory() as tmpdir:
                    empty_cron = Path(tmpdir) / "empty.toml"
                    empty_cron.write_text("", encoding="utf-8")
                    all_jobs = load_fn(empty_cron, pinned_cron)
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


def _compute_schedule_mismatch(
    entry: dict[str, Any] | None,
    row: dict[str, Any],
    fire_minutes_fn: Any,
    now_utc: dt.datetime,
) -> bool | None:
    if entry is None or fire_minutes_fn is None:
        return None
    expr = entry.get("schedule")
    tz_name = entry.get("tz") or "UTC"
    if not isinstance(expr, str) or len(expr.split()) != 5:
        return None

    try:
        tz = ZoneInfo(str(tz_name))
        fire_mins = fire_minutes_fn(expr, entry.get("key") or "cron-map")
    except (ZoneInfoNotFoundError, Exception):
        return None

    if not fire_mins:
        return None

    cutoff = now_utc - dt.timedelta(hours=RUN_WINDOW_HOURS)
    run_times: list[dt.datetime] = []
    for cand_key in ("recent_runs", "runs_history", "last_failures"):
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
        run_min = local_ts.hour * 60 + local_ts.minute + (local_ts.second / 60.0)
        nearest = min(min(abs(run_min - fm), 1440.0 - abs(run_min - fm)) for fm in fire_mins)
        if nearest > SCHEDULE_TOLERANCE_MINS:
            return True
    return False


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

    importer = import_policy or _import_cron_policy
    try:
        load_fn, fire_minutes_fn = importer(root)
    except Exception:
        policy_missing = True
        policy_exit_error = True
        unparsed_files = {"brain/cron.toml", "evals/cron.pinned.toml"}
    else:
        brain_cron = root / "brain" / "cron.toml"
        pinned_cron = root / "evals" / "cron.pinned.toml"
        entries, unparsed_files, cron_err = _load_cron_entries(load_fn, brain_cron, pinned_cron)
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

        streak_from_runs = _count_consecutive_errors_from_runs(per_run) if isinstance(per_run, list) else None
        streak_key = job_id or full_name or ""

        if streak_from_runs is not None:
            consecutive_errors = streak_from_runs
            if streak_key:
                next_streaks[streak_key] = {"last_run_at": last_at, "streak": consecutive_errors}
        else:
            if streaks_reset:
                partial = True
            prev = prev_streaks.get(streak_key) if streak_key else None
            if prev is not None and not streaks_reset and last_at and prev.get("last_run_at") == last_at:
                consecutive_errors = int(prev["streak"])
            elif str(last_status or "").lower() == "error":
                base = int(prev["streak"]) if (prev is not None and not streaks_reset) else 0
                consecutive_errors = base + 1
            elif last_status is not None:
                consecutive_errors = 0
            else:
                consecutive_errors = 0
            if streak_key:
                next_streaks[streak_key] = {"last_run_at": last_at, "streak": consecutive_errors}

        sched_mismatch = _compute_schedule_mismatch(entry, row, fire_minutes_fn, now_utc)
        runs_48h = row.get("runs_48h") if row.get("runs_48h") is not None else row.get("runs", 0)
        errors_48h = row.get("errors_48h") if row.get("errors_48h") is not None else row.get("failed", 0)

        mapped_row = {
            "id": job_id,
            "name": full_name,
            "where": where,
            "file": file_val,
            "key": key,
            "schedule": entry["schedule"] if entry else row.get("schedule"),
            "tz": entry["tz"] if entry else row.get("tz"),
            "command": entry["command"] if entry else None,
            "runs_48h": int(runs_48h or 0),
            "errors_48h": int(errors_48h or 0),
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
