"""Read-only Google Antigravity quota collector using the official `agy` CLI."""

from datetime import datetime
import json
import math
import os
import re
import subprocess


DEFAULT_AGY_BIN = "agy"
DEFAULT_ACCOUNT_ID = "ag:default"
WINDOWS = {"5h": ("5h", 300), "weekly": ("week", 10080)}
AGY_TIMEOUT = 25
AUTH_ERROR_MARKERS = ("sign in", "log in", "login", "not authenticated", "authentication required")


class AntigravityError(Exception):
    pass


def _is_auth_error(stdout, stderr):
    text = (stderr + b"\n" + stdout).decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in AUTH_ERROR_MARKERS)


def read_limits(agy_bin=None):
    """Fetch live Antigravity quota summary via `agy usage --json` without logging raw output."""
    binary = (agy_bin if agy_bin is not None else os.environ.get("AGY_BIN", DEFAULT_AGY_BIN)).strip()
    if not binary:
        raise AntigravityError("antigravity_unconfigured")
    try:
        completed = subprocess.run(
            [binary, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=AGY_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AntigravityError("antigravity_timeout") from exc
    except OSError as exc:
        raise AntigravityError("antigravity_unavailable") from exc

    if completed.returncode != 0:
        if _is_auth_error(completed.stdout, completed.stderr):
            raise AntigravityError("antigravity_auth_required")
        raise AntigravityError("antigravity_quota_unavailable")

    try:
        payload = json.loads(completed.stdout.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise AntigravityError("antigravity_quota_unavailable") from exc

    if not isinstance(payload, dict):
        raise AntigravityError("antigravity_quota_unavailable")
    status = payload.get("status")
    if status is not None and status != "SUCCESS":
        raise AntigravityError("antigravity_quota_unavailable")
    command = payload.get("command")
    if not isinstance(command, dict):
        raise AntigravityError("antigravity_quota_unavailable")
    command_name = command.get("name")
    if command_name is not None and command_name != "usage":
        raise AntigravityError("antigravity_quota_unavailable")
    summary = command.get("data")
    if not isinstance(summary, dict):
        raise AntigravityError("antigravity_quota_unavailable")
    return {"accountId": DEFAULT_ACCOUNT_ID, "summary": summary}


def bucket_limit_id(bucket_id):
    if bucket_id.startswith("gemini-argon"):
        return "gemini-argon"
    if bucket_id.startswith("gemini-"):
        return "gemini"
    if bucket_id.startswith("3p-"):
        return "3p"
    for suffix in ("-weekly", "-5h"):
        if bucket_id.endswith(suffix) and len(bucket_id) > len(suffix):
            return bucket_id[:-len(suffix)]
    return bucket_id


def parse_reset_time(value):
    if not isinstance(value, str) or not value.strip():
        return 0
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python 3.10 fromisoformat rejects non-3/6 fractional digit counts (e.g. Go RFC3339Nano).
    text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return 0
    if dt.tzinfo is None:
        return 0
    ts = int(round(dt.timestamp()))
    return ts if ts > 0 else 0


def parsed_samples(result, sampled_at):
    if not isinstance(result, dict):
        raise AntigravityError("antigravity_quota_unavailable")
    account_id = result.get("accountId")
    if not isinstance(account_id, str) or not account_id:
        raise AntigravityError("antigravity_missing_account")
    summary = result.get("summary")
    if not isinstance(summary, dict):
        raise AntigravityError("antigravity_quota_unavailable")
    groups = summary.get("groups")
    if not isinstance(groups, list):
        raise AntigravityError("antigravity_no_windows")

    rows = []
    seen_sources = set()
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_name = group.get("name")
        if not isinstance(group_name, str) or not group_name.strip():
            group_name = None
        else:
            group_name = group_name.strip()
        group_desc = group.get("description")
        if not isinstance(group_desc, str) or not group_desc.strip():
            group_desc = None
        else:
            group_desc = group_desc.strip()
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bucket_id = bucket.get("id")
            if not isinstance(bucket_id, str) or not bucket_id.strip():
                continue
            bucket_id = bucket_id.strip()
            window_spec = WINDOWS.get(bucket.get("window"))
            if window_spec is None:
                continue
            window_kind, duration_mins = window_spec
            remaining = bucket.get("remaining_fraction")
            if (isinstance(remaining, bool) or not isinstance(remaining, (int, float))
                    or not math.isfinite(remaining) or not 0.0 <= remaining <= 1.0):
                continue
            source_key = f"antigravity:{bucket_id}"
            if source_key in seen_sources:
                continue
            seen_sources.add(source_key)
            limit_id = bucket_limit_id(bucket_id)
            bucket_name = bucket.get("name")
            if not isinstance(bucket_name, str) or not bucket_name.strip():
                bucket_name = None
            else:
                bucket_name = bucket_name.strip()
            limit_name = group_name or bucket_name
            resets_at = parse_reset_time(bucket.get("reset_time"))
            used_percent = round(max(0.0, min(100.0, (1.0 - float(remaining)) * 100.0)), 6)
            rows.append((
                sampled_at,
                account_id,
                source_key,
                limit_id,
                limit_name,
                group_desc,
                window_kind,
                duration_mins,
                resets_at,
                used_percent,
                "antigravity",
            ))
    if not rows:
        raise AntigravityError("antigravity_no_windows")
    return rows
