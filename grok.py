"""Read-only Grok subscription quota collector using `grok usage --json`."""

from datetime import datetime
import json
import math
import os
import re
import subprocess


DEFAULT_GROK_BIN = "grok"
DEFAULT_ACCOUNT_ID = "grok:default"
GROK_TIMEOUT = 25
WINDOWS = {
    "weekly": ("week", 10080),
    "week": ("week", 10080),
    "monthly": ("month", 30 * 24 * 60),
    "month": ("month", 30 * 24 * 60),
}
AUTH_MARKERS = ("not signed in", "not logged in", "sign in", "to authenticate")
UNAVAILABLE_MARKERS = (
    "can't show your plan's usage",
    "cannot show your plan's usage",
    "can't report usage",
    "cannot report usage",
    "too old to report usage",
)
STATUS_VARIANTS = {
    "managedByTeam": "grok_managed_by_team",
    "ManagedByTeam": "grok_managed_by_team",
    "noBillingData": "grok_no_billing_data",
    "NoBillingData": "grok_no_billing_data",
    "apiKey": "grok_api_meter",
    "ApiKey": "grok_api_meter",
    "modelEndpoint": "grok_api_meter",
    "ModelEndpoint": "grok_api_meter",
    "selfMetered": "grok_api_meter",
    "SelfMetered": "grok_api_meter",
}
USAGE_KEYS = ("ok", "Ok", "planUsage")


class GrokError(Exception):
    pass


def _text(blob):
    return blob.decode("utf-8", errors="replace").lower()


def _marker(text, markers):
    return any(marker in text for marker in markers)


def _status_error(value):
    if isinstance(value, str):
        return STATUS_VARIANTS.get(value)
    return None


def _epoch_seconds(value):
    if isinstance(value, str):
        text = value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        # Python 3.10 fromisoformat rejects non-3/6 fractional digit counts.
        text = re.sub(r"\.(\d+)", lambda m: "." + m.group(1)[:6].ljust(6, "0"), text)
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return 0
        if parsed.tzinfo is None:
            return 0
        whole = int(round(parsed.timestamp()))
        return whole if whole > 0 else 0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return 0
    # `resetsAtMs` is milliseconds. A small value is already Unix seconds.
    seconds = value / 1000 if value > 10_000_000_000 else value
    whole = int(seconds)
    return whole if whole > 0 else 0


def _usage_body(report):
    if not isinstance(report, dict):
        raise GrokError("grok_quota_unavailable")
    tagged = _status_error(report.get("type")) or _status_error(report.get("status"))
    if tagged:
        raise GrokError(tagged)
    status_value = report.get("status")
    if status_value is not None and status_value != "ok":
        raise GrokError("grok_quota_unavailable")
    if len(report) == 1:
        key, value = next(iter(report.items()))
        status = STATUS_VARIANTS.get(key)
        if status:
            raise GrokError(status)
        if key in USAGE_KEYS and isinstance(value, dict):
            return value
    for key in USAGE_KEYS:
        value = report.get(key)
        if isinstance(value, dict) and "usedPercent" in value:
            return value
    if "usedPercent" in report:
        return report
    raise GrokError("grok_quota_unavailable")


def read_limits(grok_bin=None):
    """Fetch the plan usage limit via `grok usage --json` without logging the reply."""
    binary = (grok_bin if grok_bin is not None else os.environ.get("GROK_BIN", DEFAULT_GROK_BIN)).strip()
    if not binary:
        raise GrokError("grok_unconfigured")
    try:
        completed = subprocess.run(
            [binary, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=GROK_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GrokError("grok_timeout") from exc
    except OSError as exc:
        raise GrokError("grok_unavailable") from exc

    stderr = _text(completed.stderr)
    stdout = completed.stdout.decode("utf-8", errors="replace").strip()
    lowered = stdout.lower()
    if completed.returncode != 0:
        if _marker(stderr, AUTH_MARKERS) or _marker(lowered, AUTH_MARKERS):
            raise GrokError("grok_auth_required")
        if _marker(stderr, UNAVAILABLE_MARKERS) or _marker(lowered, UNAVAILABLE_MARKERS):
            raise GrokError("grok_usage_unavailable")
        raise GrokError("grok_quota_unavailable")
    if "managed by your team" in lowered:
        raise GrokError("grok_managed_by_team")
    if lowered == "no billing data available.":
        raise GrokError("grok_no_billing_data")
    try:
        payload = json.loads(stdout)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise GrokError("grok_quota_unavailable") from exc
    if not isinstance(payload, dict):
        raise GrokError("grok_quota_unavailable")
    return {"accountId": DEFAULT_ACCOUNT_ID, "report": payload}


def parsed_samples(result, sampled_at):
    if not isinstance(result, dict):
        raise GrokError("grok_quota_unavailable")
    account_id = result.get("accountId")
    if not isinstance(account_id, str) or not account_id:
        raise GrokError("grok_missing_account")
    body = _usage_body(result.get("report"))
    used = body.get("usedPercent")
    if (isinstance(used, bool) or not isinstance(used, (int, float))
            or not math.isfinite(used) or not 0 <= used <= 100):
        raise GrokError("grok_quota_unavailable")
    period = body.get("period")
    if not isinstance(period, str):
        raise GrokError("grok_quota_unavailable")
    window = WINDOWS.get(period.strip().lower())
    if window is None:
        raise GrokError("grok_quota_unavailable")
    window_kind, duration_mins = window
    resets_at = _epoch_seconds(body.get("resetsAtMs"))
    if resets_at == 0:
        resets_at = _epoch_seconds(body.get("resetsAt"))
    if resets_at == 0:
        raise GrokError("grok_quota_unavailable")
    limit_name = "Weekly pool" if window_kind == "week" else "Monthly pool"
    description = "Included Grok subscription pool"
    if body.get("partialFailure") is True:
        description += ". The CLI marked this reading as partial."
    return [(
        sampled_at,
        account_id,
        f"grok:included:{window_kind}",
        "included",
        limit_name,
        description,
        window_kind,
        duration_mins,
        resets_at,
        round(float(used), 6),
        "grok",
    )]
