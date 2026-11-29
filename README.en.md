# Plan Tracker

[简体中文](README.md) · **English**

Plan Tracker is an MCP server and OpenClaw plugin for managing long-term plans. In chat, you can break a learning, project, or fitness goal into milestones, log time and progress, and receive reminders through your messaging channel.

[Installation](#install) · [Quick start](#quick-start) · [Notifications and reminders](#notifications) · [Architecture](#architecture) · [Tools and development](#reference) · [Releases](https://github.com/hinayoung23/plan-tracker/releases)

<a id="install"></a>

## Install the OpenClaw plugin

Complete OpenClaw's initial setup, then choose one of the following two ways to install the plugin. [OpenClaw getting started guide](https://docs.openclaw.ai/start/getting-started)

### Download from GitHub

```bash
release_url=https://github.com/hinayoung23/plan-tracker/releases/download/v2.15.0
curl -fLO "$release_url/plan-tracker-2.15.0.tgz"
openclaw plugins install ./plan-tracker-2.15.0.tgz
```

### Install from ClawHub

```bash
openclaw plugins install clawhub:plan-tracker
```

## Quick start

### Set up the Python service

The plugin supplies the skill and the notification delivery command. Both plugin installation methods use the same separate Python service for planning tools, data storage, and reminder scheduling. You need **Python 3.12 or later**. The commands below work in Bash and Zsh.

Download the matching service source archive from GitHub Releases and extract it where you plan to keep it. The setup script prepares the dependencies, registers the MCP server, and starts the reminder daemon. This example uses v2.15.0.

```bash
release_url=https://github.com/hinayoung23/plan-tracker/releases/download/v2.15.0
curl -fLO "$release_url/plan_tracker-2.15.0.tar.gz"
tar -xzf plan_tracker-2.15.0.tar.gz
cd plan_tracker-2.15.0
python3 -m venv .venv
bash scripts/setup.sh
source .venv/bin/activate

openclaw gateway restart
python -m plan_tracker.cli daemon status
```

For another MCP client, register the virtual environment's Python executable as a stdio server with the arguments `["-m", "plan_tracker.server"]`.

### Use Plan Tracker in chat

Once setup is complete, try these requests in OpenClaw.

- “Create an eight-week Rust learning plan with four milestones and a budget of five hours a week.”
- “Log a check-in. I spent two hours studying today and finished 40% of the first milestone.”
- “Show my progress and the next milestone due. Am I behind schedule?”

You can also list your plans with `python -m plan_tracker.cli plan list`. To receive reminders in chat, set up [webhook delivery](#notifications).

<a id="notifications"></a>

## Notifications and reminders

### Webhook delivery to OpenClaw

On macOS, `webhook-setup` installs and starts the local receiver. Configure a messaging channel in OpenClaw, then create a local `delivery.json` file. This example targets a QQ direct message. Replace `<id>` with your recipient ID. The `agentId` field defaults to `main` and can be set to another agent.

```json
{
  "channel": "qqbot",
  "to": "qqbot:c2c:<id>",
  "agentId": "main"
}
```

```bash
chmod 600 delivery.json
python -m plan_tracker.cli webhook-setup --delivery-config ./delivery.json
openclaw plan-tracker-deliver --help
```

The default chat route is stored in the private `notification-routes.json` file. Existing `webhook_delivery.json` files are accepted during upgrades. The delivery worker defaults to `127.0.0.1:9876` and accepts signed, empty wake-up requests. It claims work directly from the local outbox. On other platforms, run `python -m plan_tracker.cli notification worker`.

Use `notification route-set --route NAME --config PATH` to save another chat route and `notification route-assign --plan PLAN NAME` to assign one or more approved routes. MCP acts as a fallback for an enabled webhook channel with an available chat route. Use `--mirror-to-mcp true` in the local CLI to keep a separate MCP copy.

### Queue and email delivery

Custom delivery programs can consume the queue with the MCP tools `notification_fetch` and `notification_ack`. With the CLI, fetch pending items first and acknowledge each ID after successful delivery.

```bash
python -m plan_tracker.cli notification fetch
python -m plan_tracker.cli notification ack NOTIFICATION_ID
```

`notification_fetch` returns up to 100 records by default. Pass the returned `next_cursor` as `cursor` in MCP or `--cursor` in the CLI to continue. Use `notification_claim` and `notification_settle` for exclusive claims. Automation should acknowledge an item after actual delivery.

For email, save `api_key_id`, `api_secret`, and `recipient` in a private JSON file with mode `0600`, then run the local command below. The worker reads credentials from a private store. On startup, the daemon migrates credentials saved in legacy plans.

```bash
python -m plan_tracker.cli notification email-setup --plan rust-learning --config ./mail.json
```

On macOS, use `webhook-setup` to manage the shared email and chat worker. Use `notification retry --id ID` to retry a failed delivery. Select an approved `--route` to change the destination for that delivery. If the email response is lost, diagnostics show `email_delivery_unknown` so the local operator can check delivery before retrying.

### Reminder schedule

| Reminder | Default behavior |
| --- | --- |
| Morning check-in | At 08:30 local time, shows the current milestone |
| Evening review | Queued at 21:30 local time, with 10 minutes to reply after the first delivery acknowledgment |
| Milestone reminders | Checks for overdue, upcoming, and stalled milestones. Upcoming alerts start 3 days before the due date |
| Weekly review | Summarizes progress at 09:00 local time on Mondays |

An evening review can be confirmed as completed, partial, or incomplete. Use its date or reminder ID to target a specific review. A window that crosses midnight still belongs to the original date. Late manual confirmations correct the original record and appear in the next day's archive.

By default, a check-in after the review's planned delivery time and before its deadline can confirm the review automatically. Set `--checkin-confirmation same_day` to count earlier check-ins, or use `off` to disable automatic confirmation. Use `--paused-until YYYY-MM-DD` for an inclusive end date and `--resume` to clear the pause. Use `--quiet-start HH:MM --quiet-end HH:MM` to defer notifications during quiet hours. The timeout starts once delivery is acknowledged.

On recovery, the daemon groups expired reviews and summarizes daily reminders missed during downtime or system sleep. Set `--missed-summary-enabled false` to disable the missed-reminder summary.

To change these times, replace `rust-learning` with your plan ID in this example.

```bash
python -m plan_tracker.cli reminder configure --plan rust-learning \
  --daily-checkin-time 08:30 --daily-review-time 21:30 \
  --confirmation-timeout-minutes 10
```

## Architecture

| Component | Responsibility |
| --- | --- |
| MCP server | Exposes tools for plans, milestones, check-ins, analysis, and reminder configuration |
| Reminder daemon | Owns the schedule and commits reminder state and outbox items in one transaction |
| Delivery worker | Leases route-specific work from SQLite, reuses a Gateway connection when supported by the local configuration, and settles or retries items individually |
| Local data | Stores plans and check-ins in JSON, and runtime state and the outbox in private `runtime.sqlite3` |

On macOS, the `com.plan-tracker.daemon` LaunchAgent manages the daemon. On other platforms, you can start the daemon manually, and the MCP server also checks for it and attempts to start it when needed. See `python -m plan_tracker.cli daemon --help` for start, stop, and status commands.

The setup above defaults to the `data/` directory in the extracted source. Set `PLAN_TRACKER_DATA_DIR` to override this path and use the same directory for the MCP server, daemon, receiver, and CLI. For troubleshooting, check `daemon.log` for reminder generation and `webhook-stderr.log` for delivery.

To upgrade, point `PLAN_TRACKER_DATA_DIR` to your existing data directory and use the new version's `scripts/setup.sh` and `webhook-setup`. Stop the old daemon and delivery worker before switching the directory to the new version. Migration preserves the legacy JSON snapshots and imports unscoped pending notifications to the MCP queue for review.

Run `python -m plan_tracker.cli diagnose` for the configured plugin path and version, the entry point reported by the delivery worker, heartbeats, the next reminder, the oldest pending item, and recent failures. When OpenClaw stages the plugin in a temporary directory, the loaded entry points to that copy.

<a id="reference"></a>

## Tools and development

| Task | MCP tools |
| --- | --- |
| Manage plans and review progress | `plan_create`, `plan_get`, `plan_list`, `plan_update`, `plan_delete`, `plan_analysis` |
| Manage milestones | `milestone_add`, `milestone_update`, `milestone_current`, `milestone_upcoming` |
| Record and correct check-ins | `checkin_add`, `checkin_history`, `checkin_update`, `checkin_undo` |
| View or confirm today's progress | `daily_status`, `daily_confirm` |
| Configure reminders | `reminder_configure`, `reminder_toggle`, `reminder_check_now` |
| Consume MCP notifications | `notification_claim`, `notification_settle`, `notification_fetch`, `notification_ack` |

Reuse the same `request_id` for retries of a check-in. Look up its record ID in the check-in history before correcting or undoing it. Analysis and weekly reports show hours logged in the last seven days and progress weighted by estimated milestone effort.

A plan has a goal, deadline, and weekly time target. Milestones track status, progress, and estimated hours. Check-ins record progress, time spent, notes, blockers, and morale. For the full data model and conversation workflows, see the [Plan Tracker skill](skill/SKILL.md).

### Build locally

```bash
git clone https://github.com/hinayoung23/plan-tracker.git
cd plan-tracker
python3 scripts/build_openclaw_runtime.py
```

The build command writes the JavaScript entry point, skill, manifests, documentation, and license to `dist/openclaw-runtime/<content-hash>/`.

On macOS, run `./check.sh` for the pre-release checks after setting up the Python service environment and installing Node.js. Report bugs and suggestions in [GitHub Issues](https://github.com/hinayoung23/plan-tracker/issues).

## License

[MIT](LICENSE)
