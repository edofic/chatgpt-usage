# ChatGPT Usage

A local dashboard for your Codex allowance: weekly and five-hour quota remaining, reset times, usage history, and an even-pace guide. It reads the limits reported by Codex app-server using your existing ChatGPT login and stores snapshots in SQLite.

![Weekly allowance and usage history in Gruvbox](docs/screenshots/gruvbox.png)

*Screenshots use synthetic data. No real account information is shown.*

The dashboard refreshes when opened, when you return to the tab, and every minute while visible. Automatic checks reuse a result from the past minute; the Refresh button requests a new sample. Browse earlier weeks using the chart selector. Choose any of the 22 default themes shipped in Omarchy v4.0.4 or a ChatGPT-inspired light theme; your choice is saved in your browser. Gruvbox is the default. See the [theme palette sources and full list](docs/themes.md).

<details>
<summary>Light theme and mobile screenshots</summary>

![ChatGPT-inspired light theme with synthetic usage history](docs/screenshots/chatgpt.png)

<img src="docs/screenshots/mobile.png" alt="Retro 82 theme on a mobile viewport, showing synthetic usage history" width="390">

</details>

## Quick start with mini-cloud

The easiest way to run this app is [mini-cloud](https://github.com/edofic/mini-cloud), which handles authenticated access, starts the dashboard on demand, and collects usage every ten minutes even while the web process is idle. Follow its [setup guide](https://github.com/edofic/mini-cloud/blob/main/docs/guide.md) first.

Requirements:

- Linux or macOS, Python 3.10 or later, and the [Codex CLI](https://developers.openai.com/codex/cli/). The app uses only Python's standard library.
- A ChatGPT login in Codex (`codex login`) for the **same OS user and home directory** that run mini-cloud. An API-key login does not supply ChatGPT plan allowance.
- Python on the mini-cloud service's `PATH`. On NixOS, include `pkgs.python3` in `services.mini-cloud.runtimePackages`.

1. Clone this repository into a `chatgpt-usage` directory directly under your mini-cloud `apps_dir`. For example, with `/mnt/share/apps` as your apps root:

   ```sh
   git clone https://github.com/edofic/chatgpt-usage.git /mnt/share/apps/chatgpt-usage
   cd /mnt/share/apps/chatgpt-usage
   cp .env.example .env
   ```

2. Find the Codex executable in the login shell where it works:

   ```sh
   command -v codex
   ```

   Set `CODEX_BIN` in `.env` to that absolute path. A systemd or launchd service may have a different `PATH` from your shell. The default `CODEX_BIN=codex` works when Codex is already on the **service's** `PATH`. mini-cloud loads `.env` for both the web process and the scheduled collector; it is ignored by Git.

3. Open the app through your mini-cloud app index or `chatgpt-usage.<base_domain>`. The included manifest requires authentication and membership of the `admin` group. Adjust `access_groups` for your configured identity provider. Keep authenticated access when serving the app remotely.

The first browser visit requests a sample immediately. The manifest's cron job then collects every ten minutes, and the web process stops after five idle minutes. For deployment details, see mini-cloud's [application manifest reference](https://github.com/edofic/mini-cloud/blob/main/docs/application-manifest.md) and [NixOS guide](https://github.com/edofic/mini-cloud/blob/main/docs/nixos.md).

## Run locally

From the repository root, with Codex logged in and available on your shell's `PATH`:

```sh
python3 app.py collect
PORT=8000 python3 app.py serve
```

Open <http://127.0.0.1:8000>. Browser refreshes collect new samples; for history while the browser is closed, schedule `python3 app.py collect` every ten minutes with cron or a systemd timer. Use absolute paths and the same logged-in user for scheduled jobs.

The standalone server binds only to loopback and has no built-in authentication. Use an authenticated reverse proxy, such as mini-cloud, for remote access.

| Variable | Default | Purpose |
| --- | --- | --- |
| `CODEX_BIN` | `codex` | Codex executable name or absolute path. Set it to an empty value to turn Codex collection off. |
| `CLAUDE_BIN` | unset | Optional Claude Code CLI executable (tested with 2.1.357), signed in with a Claude subscription as the same OS user that runs the collector. When unset, Claude limits are not collected. |
| `AGY_BIN` | unset | Optional Antigravity CLI executable (`agy` v1.5.22+ with `agy usage --json`). When unset, Antigravity limits are not collected. |
| `GROK_BIN` | unset | Optional Grok CLI executable (`grok usage --json` on Grok 2.0.9+). Sign in with `grok login` as the same OS user that runs the collector. When unset, Grok limits are not collected. |
| `DATABASE_PATH` | `data/usage.sqlite` beside `app.py` | SQLite history database; its parent directory is created automatically. |
| `PORT` | `8000` | Local HTTP port; mini-cloud supplies its assigned port. |

`app.py` reads environment variables directly; it does not load `.env` itself. For example, outside mini-cloud:

```sh
CODEX_BIN=/absolute/path/to/codex python3 app.py collect
CODEX_BIN=/absolute/path/to/codex PORT=8000 python3 app.py serve
```

## Try synthetic data

No Codex installation or login is needed to preview the dashboard:

```sh
python3 scripts/demo.py
```

Open <http://127.0.0.1:8000>. The demo creates a temporary database with a current week and a previous week, and serves the real dashboard. Refreshes remain synthetic, and your real usage database is untouched. Stop with Ctrl-C to remove the temporary data. Use `PORT=8001 python3 scripts/demo.py` if port 8000 is already occupied.

## Data and limits

The collector calls [`account/rateLimits/read`](https://learn.chatgpt.com/docs/app-server). This dashboard shows Codex allowance reported by that endpoint; it does not track every ChatGPT message limit. The web view shows weekly and five-hour windows when reported, each with its own history selector. Windows are identified by their reported duration, since a plan change can move the weekly allowance between the primary and secondary slots. Other reported durations are retained by the collector.

When `CLAUDE_BIN` is set, collection also asks the Claude Code CLI for plan usage through its `get_usage` control request and charts the five-hour and weekly (all models) windows. No prompt is sent to a model, so checks do not consume allowance. This control request is not a documented stable interface; a CLI that does not answer it is reported as `claude_usage_unsupported`. Model-specific weekly limits and extra-usage credits are not charted.

Providers are independent. They are checked in parallel, and a failure in one leaves the others and all previous samples intact. Providers without a configured CLI are skipped. A configured CLI that is missing from the machine is shown as not available, and fails the collector run only if no other provider succeeded; other failures, such as an expired login or a timeout, still make the run exit nonzero.

When `GROK_BIN` is set, collection also runs `grok usage --json` and charts the included weekly subscription pool. That pool is the allowance shared by the Grok subscription, including Grok Build and Cursor on The X Subscription. Prepaid credit and API-key spend are separate meters and are not charted. The command needs `grok login` for the collector user. A signed-out CLI, a team-managed limit, or a CLI that cannot report plan usage leaves the previous Grok samples in place and records a status on the dashboard.

If a refresh fails with `rate_limits_unavailable`, previous samples remain visible. Try Refresh again; a failure just after changing plans may be temporary. If failures persist, run `codex login` as the user running the collector, then refresh the dashboard.

Only account identifiers, bucket metadata, percentages, and timestamps are stored. Credentials and raw RPC replies are not saved or printed by this app. The database, SQLite sidecar files, and environment files are ignored by Git; mini-cloud also ignores `data/` when watching for changes. History is retained until you delete it. Stop the app and collector before deleting the database and its sidecar files.

The window selector groups small reset-time variations and moving reset estimates while an allowance is unused into one observed window. Raw timestamps remain stored. Five-hour charts show only the five hours ending at reset; weekly charts also include idle samples before activity anchors the window's start.

The even-pace line runs from 100% remaining at the inferred window start to 0% at reset, staying at 100% during any preceding idle period. It is a planning reference and does not account for changing allowance, rolling windows, or resets between samples. Bursts between samples may be missed. Failed collection records a status code and leaves previous samples visible.

## Compare subscription plans

Open **Compare plans** from the compact link in the top bar. The panel is hidden and its analysis is not loaded until opened; **Close** returns to the dashboard. A direct `#rightsizing` link opens it immediately.

The panel uses account-wide weekly quota readings to estimate how another allowance would handle your recorded workload, including usage from other devices. It compares weekly capacity separately from five-hour session pressure and recommends the smallest tested allowance that fits the observed increases with your chosen reserve. It does not change your subscription.

Choose a history period and weekly reserve, then inspect Plus or one of three editable Pro profiles. Under **Allowance assumptions**, set your recorded plan's allowance relative to Plus, the Plus five-hour allowance as a percentage of its week, and the Pro multiples to compare. Initial values are a user-supplied calibration of 5× Plus for the recorded plan and 15% of a Plus week per five-hour block; Pro comparison profiles start at 5×, 10×, and 25× without a five-hour cap. These are comparison assumptions, not detected billing tiers or guaranteed current entitlements. Check [OpenAI's current guidance](https://learn.chatgpt.com/docs/pricing) and your account's actual allowances. Use a history period during which your recorded allowance size stayed consistent.

Under **Exclude exceptional usage**, review the busiest days or annotate a precise range with a reason such as a deliberate burn before an announced reset. Nothing is excluded automatically. Increases are attributed to their collection timestamps and exclusions use half-open ranges (start included, end excluded). Original history is preserved, and excluded days remain in the observation period. Whole-day exclusions use local midnight boundaries, including daylight-saving changes. Settings, selected plan, and annotations are stored in this browser, separately for each account and quota bucket; they do not sync across devices.

The comparison uses a single weekly bucket for the latest account, reconstructs increases across reset boundaries, excludes the initial pre-existing balance, and avoids counting downward corrections as new work. Weekly fit evaluates complete rolling 168-hour spans at every observed increase and at the period boundaries. The chart shows daily spans, the latest complete span, and the busiest span. Fewer than seven days or no retained consumption yields no recommendation.

The schedule replay begins with fresh weekly and five-hour allowances, starts each subsequent window on the first observed activity after the previous one expires, and applies both caps to the same admitted work. The reserve reduces usable weekly capacity. Historical promotional/early resets are ignored. Work that would exceed a cap is reported as needing extra allowance or rescheduling; it is not queued into later windows. Five-hour pressure is also evaluated independently of weekly exhaustion so you can see burst limits even on a plan with insufficient weekly capacity.

These are approximate comparisons of **observed consumption**, not message counts, invoices, exact lockout predictions, or model attribution. Collection gaps, rounding, unknown first-request times, unobserved resets, and usage after an exhausted meter can limit accuracy. The panel reports gaps and stale data. API token prices and partial local session logs are not used to infer subscription quota.

Run the standard-library test suite with `python3 -m unittest discover -s tests -v`. It covers reset reconstruction, concurrent limit accounting, rolling weekly peaks, exclusions, daylight-saving boundaries, validation, and the HTTP routes without needing network access or a Codex login.

## License

Copyright 2026 Andraz Bajt. Licensed under the [Apache License 2.0](LICENSE).
