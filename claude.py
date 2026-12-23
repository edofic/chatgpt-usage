"""Read-only Claude subscription quota collector using the Claude Code CLI."""

from datetime import datetime
import json
import math
import os
from pathlib import Path
import subprocess


DEFAULT_CLAUDE_BIN = "claude"
DEFAULT_ACCOUNT_ID = "claude:default"
CLAUDE_TIMEOUT = 25
WINDOWS = {"five_hour": ("5h", 300), "seven_day": ("week", 10080)}
# Control requests are answered by the CLI itself: no prompt is sent to a model.
# User settings, hooks, MCP servers, and tools are not needed to read usage.
ARGUMENTS = (
    "--print", "--verbose",
    "--input-format", "stream-json", "--output-format", "stream-json",
    "--no-session-persistence", "--setting-sources", "",
    "--strict-mcp-config", "--tools", "",
)
REQUESTS = "".join(
    json.dumps({"type": "control_request", "request_id": subtype,
                "request": {"subtype": subtype}}) + "\n"
    for subtype in ("initialize", "get_usage")
).encode()


class ClaudeError(Exception):
    pass


def _responses(stdout):
    """Map each successful control request to its response body."""
    found = {}
    for line in stdout.splitlines():
        try:
            message = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if not isinstance(message, dict) or message.get("type") != "control_response":
            continue
        reply = message.get("response")
        if (isinstance(reply, dict) and reply.get("subtype") == "success"
                and isinstance(reply.get("request_id"), str)
                and isinstance(reply.get("response"), dict)):
            found[reply["request_id"]] = reply["response"]
    return found


def read_limits(claude_bin=None):
    """Ask the signed-in CLI for plan usage without logging or storing its reply."""
    binary = (claude_bin if claude_bin is not None
              else os.environ.get("CLAUDE_BIN", DEFAULT_CLAUDE_BIN)).strip()
    if not binary:
        raise ClaudeError("claude_unconfigured")
    try:
        completed = subprocess.run(
            [binary, *ARGUMENTS],
            input=REQUESTS,
            capture_output=True,
            timeout=CLAUDE_TIMEOUT,
            check=False,
            cwd=Path(__file__).resolve().parent,
        )
    except subprocess.TimeoutExpired as exc:
        raise ClaudeError("claude_timeout") from exc
    except OSError as exc:
        raise ClaudeError("claude_unavailable") from exc

    replies = _responses(completed.stdout)
    usage = replies.get("get_usage")
    if usage is None:
        raise ClaudeError("claude_usage_unsupported" if "initialize" in replies
                          else "claude_quota_unavailable")
    initialized = replies.get("initialize", {})
    if usage.get("rate_limits_available") is False:
        account = initialized.get("account")
        signed_out = isinstance(account, dict) and account.get("tokenSource") == "none"
        raise ClaudeError("claude_auth_required" if signed_out else "claude_no_subscription")
    organization = initialized.get("stored_login_organization_uuid")
    account_id = (f"claude:{organization}" if isinstance(organization, str) and organization
                  else DEFAULT_ACCOUNT_ID)
    return {"accountId": account_id, "rateLimits": usage.get("rate_limits")}


def _epoch_seconds(value):
    if not isinstance(value, str):
        return 0
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, round(parsed.timestamp())) if parsed.tzinfo else 0


def parsed_samples(result, sampled_at):
    limits = result.get("rateLimits")
    if not isinstance(limits, dict):
        raise ClaudeError("claude_quota_unavailable")
    rows = []
    for key, (window_kind, duration_mins) in WINDOWS.items():
        window = limits.get(key)
        if not isinstance(window, dict):
            continue
        used = window.get("utilization")
        if (isinstance(used, bool) or not isinstance(used, (int, float))
                or not math.isfinite(used) or used < 0):
            continue
        resets_at = _epoch_seconds(window.get("resets_at"))
        # Only an unused window has no reset; its clock starts on first use.
        if resets_at == 0 and used > 0:
            continue
        rows.append((sampled_at, result["accountId"], f"claude:{key}", "claude",
                     "Claude", None, window_kind, duration_mins, resets_at,
                     min(100.0, float(used)), "claude"))
    if not rows:
        raise ClaudeError("claude_no_windows")
    return rows
