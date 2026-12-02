# Brev watchdog

A standalone script that watches the running instances of one or more NVIDIA Brev organizations, measures how busy they are, and raises an alarm when an instance has been idle for too long.

## Contents

- [What it does](#what-it-does)
- [Requirements](#requirements)
- [SSH access requirement and workaround (read this first)](#ssh-access-requirement-and-workaround-read-this-first)
- [Setup](#setup)
- [Usage](#usage)
- [Example output](#example-output)
- [Idle rule](#idle-rule)
- [Config reference](#config-reference)
- [Enforcement (deletes instances)](#enforcement-deletes-instances)
- [Usage history (SQLite)](#usage-history-sqlite)
- [Daily credits report](#daily-credits-report)
- [Alert adapters](#alert-adapters)
- [Estimated cost](#estimated-cost)
- [Known limitations](#known-limitations)

## What it does

Every `interval_seconds` the watchdog:

1. Lists running instances with `brev ls --all --json`, once per org in `orgs` (org name or org-ID).
2. Enriches them via the Brev REST API (creator, created time/age, estimated compute spend, org credit balance), using the token the `brev` CLI stores after login.
3. Collects hardware stats over SSH: CPU, RAM, disk, and GPU utilization / memory. CPU and GPU values are **peaks** over a per-poll sampling window of `probe_seconds` (one sample per second).
4. Decides whether each instance is idle according to the `[idle]` config.
5. Raises alarms through pluggable adapters (`log`, `webhook`, `command`).

The Rich console shows three things: a **Running instances** table, an **Alarms** panel, and an **Alert channels** table. It only alarms; it never stops or deletes anything.

## Requirements

- [`uv`](https://docs.astral.sh/uv/). The script is a single file with PEP 723 inline dependencies (`rich`), so `uv run` handles the environment.
- The `brev` CLI, logged in (`brev login`).
- SSH access to the instances (see the next section; this is the hard part).
- On the instances: Linux with `/proc` and a POSIX `sh`. `nvidia-smi` is used when present.

## SSH access requirement and workaround (read this first)

**The requirement.** To collect stats, the watchdog needs SSH access to every instance in the organization. Brev, however, only grants SSH access to the instance **creator**: the API's `ssh_access` lists only the creator, and `brev exec` cannot reach instances created by other users. Out of the box, the watchdog therefore sees only your own instances; everyone else's show up as `NO METRICS` / `BLIND`.

**The workaround: a Brev Launchable.** An organization admin configures a launchable whose setup script appends the public key(s) of the authorized watchdog machine(s) to the instance user's `authorized_keys` (user is `ubuntu`). All users in the organization **must** launch their instances through that launchable. Create the launchable in the Brev console; see the Brev launchables documentation for how to define a launchable and its setup script.

The example script is `testbed/setup.sh`. It runs at instance boot and is idempotent (the key is only appended if not already present):

```bash
#!/bin/bash
KEY='ssh-ed25519 AAAA... watchdog-host'
install -d -m 700 -o ubuntu -g ubuntu /home/ubuntu/.ssh
touch /home/ubuntu/.ssh/authorized_keys
grep -qF "$KEY" /home/ubuntu/.ssh/authorized_keys || echo "$KEY" >> /home/ubuntu/.ssh/authorized_keys
chown ubuntu:ubuntu /home/ubuntu/.ssh/authorized_keys
chmod 600 /home/ubuntu/.ssh/authorized_keys
```

Replace `KEY` with the public key of your watchdog host (one `KEY` line per authorized host if you have several).

> **Disclaimer.**
> - This is a **workaround, not an official Brev monitoring feature.**
> - Instances launched any other way (CLI `brev create` without the startup script, other launchables, the console) **will not be monitored**; they appear as `NO METRICS` / `BLIND`.
> - It grants the watchdog host(s) **login access to every instance**. Treat that private key as a high-value secret: restrict who can use the host, use a **dedicated key pair** rather than a personal key, and get organization/security approval before rolling it out.
> - Rotating keys requires updating the launchable **and** re-launching or manually patching existing instances.

## Setup

1. Install `uv` and the `brev` CLI.
2. Log in: `brev login`.
3. On the watchdog host, generate a dedicated key (no personal key):
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/brev_watchdog -C brev-watchdog
   ```
4. Put the contents of `~/.ssh/brev_watchdog.pub` into the launchable setup script (see above), and have all users launch through that launchable.
5. Edit `config.toml`: set `ssh_key = "~/.ssh/brev_watchdog"` and `orgs = ["<org name or org-ID>"]`. Adjust the `[idle]` thresholds and `[alerts.*]` tables.
6. Test with a single dry run (collects and prints, sends no alarms):
   ```bash
   uv run watchdog.py -c config.toml --once --dry-run
   ```
7. Run continuously. Under a terminal multiplexer (e.g. `tmux`) or a service manager (e.g. a systemd unit running the command below); when stdout is not a terminal it re-prints the tables each cycle instead of using the live view.

`config.template.toml` has the same content as `config.toml`; keep one as the pristine template.

## Usage

```bash
uv run watchdog.py -c config.toml [--once] [--dry-run] [-v]
```

| Flag | Meaning |
| --- | --- |
| `-o`, `--org` | Org name or ID to monitor (repeatable). Overrides `orgs` in the config. |
| `-c`, `--config` | Path to the TOML config (default `config.toml`). A missing file falls back to defaults with a warning. |
| `--once` | Poll a single time, print the tables, exit. |
| `-p`, `--profile NAME` | Use the API key `BREV_API_KEY_<NAME>` (env or `.env`). Default: `$BREV_PROFILE`, else `BREV_API_KEY`. Switches org, since each key is scoped to one org. Ignores the config's `orgs` unless `-o` is given, and uses its own state/history files (`watchdog_state.<name>.json`, `watchdog.<name>.db`). |
| `--report-now` | Send the credits report right after the first poll. With `--dry-run` it is printed instead of sent. |
| `--dry-run` | Collect and display metrics but never track idleness, send alarms, delete anything or save the ledger. Enforcement only logs `would delete`. |
| `-v`, `--verbose` | Debug logging. |

## Example output

The console is a live view (refreshed every 0.5s, re-polled every `interval_seconds`); with `--once` or a non-TTY it prints a single frame. Status colors: `active` green, `idle N/Mm` yellow (idle for N of the M minutes required), `ALARM` white on red, `NO METRICS` magenta. CPU/GPU values under their idle threshold show yellow, disk at 90% or more shows red.

The frames below are **illustrative renders with mocked data** (names, creators, balance and numbers are invented), produced by the real renderer and shown without colors.

#### All instances active
```text
Brev watchdog  every 60s | idle = cpu<15% gpu_util<5% gpu_mem<5% for 5m | next poll in 40s
credit balance  an-org: $182.40
Running instances
┏━━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━┳━━━━━┳━━━━━┳━━━━━━┳━━━━━┳━━━━━━━━━┳━━━━━━━━┓
┃ Instance    ┃ Org     ┃ Machine               ┃ Creator           ┃   Age ┃ Est. $ ┃ CPU ┃ RAM ┃ Disk ┃ GPU ┃ GPU mem ┃ Status ┃
┡━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━╇━━━━━╇━━━━━╇━━━━━━╇━━━━━╇━━━━━━━━━╇━━━━━━━━┩
│ dev-box     │ an-org  │ m8g.large             │ alice@example.com │ 1d 6h │   1.16 │ 41% │ 55% │  37% │   - │       - │ active │
│ train-a100  │ an-org  │ a2-highgpu-1g (A100)  │ bob@example.com   │ 6h 0m │  22.02 │ 72% │ 61% │  52% │ 96% │     88% │ active │
└─────────────┴─────────┴───────────────────────┴───────────────────┴───────┴────────┴─────┴─────┴──────┴─────┴─────────┴────────┘
╭─ Alarms ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╮
│ no alarms                                                                                                                      │
╰────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Alert channels
┏━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┓
┃ Name              ┃ Type              ┃ Target                   ┃ Sent              ┃ Last              ┃ State               ┃
┡━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━┩
│ log               │ log               │ log                      │ 0                 │ -                 │ ok                  │
└───────────────────┴───────────────────┴──────────────────────────┴───────────────────┴───────────────────┴─────────────────────┘
```

#### Idle instance raised an alarm (sandbox-7 is idle but still inside the 5 min window)
```text
Brev watchdog  every 60s | idle = cpu<15% gpu_util<5% gpu_mem<5% for 5m | next poll in 40s
credit balance  an-org: $182.40
Running instances
┏━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━┳━━━━━━━━┳━━━━━┳━━━━━┳━━━━━━┳━━━━━┳━━━━━━━━━┳━━━━━━━━━━━┓
┃ Instance   ┃ Org    ┃ Machine              ┃ Creator           ┃   Age ┃ Est. $ ┃ CPU ┃ RAM ┃ Disk ┃ GPU ┃ GPU mem ┃ Status    ┃
┡━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━╇━━━━━━━━╇━━━━━╇━━━━━╇━━━━━━╇━━━━━╇━━━━━━━━━╇━━━━━━━━━━━┩
│ train-a100 │ an-org │ a2-highgpu-1g (A100) │ bob@example.com   │ 6h 0m │  22.02 │  3% │ 22% │  52% │  0% │      1% │ ALARM     │
│ dev-box    │ an-org │ m8g.large            │ alice@example.com │ 1d 6h │   1.16 │ 41% │ 55% │  37% │   - │       - │ active    │
│ sandbox-7  │ an-org │ m8g.medium           │ carol@example.com │ 2h 0m │   0.08 │  9% │ 24% │   8% │   - │       - │ idle 3/5m │
└────────────┴────────┴──────────────────────┴───────────────────┴───────┴────────┴─────┴─────┴──────┴─────┴─────────┴───────────┘
╭─ Alarms (1 idle, 0 unmonitored) ───────────────────────────────────────────────────────────────────────────────────────────────╮
│ IDLE  train-a100  idle 18m  last alert 7m ago  check and close                                                                 │
╰────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Alert channels
┏━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━┓
┃ Name           ┃ Type                ┃ Target                                ┃ Sent         ┃ Last             ┃ State         ┃
┡━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━┩
│ log            │ log                 │ log                                   │ 3            │ 7m ago           │ ok            │
│ slack          │ webhook             │ hooks.slack.com                       │ 3            │ 7m ago           │ ok            │
└────────────────┴─────────────────────┴───────────────────────────────────────┴──────────────┴──────────────────┴───────────────┘
```

#### Instance launched outside the launchable (no SSH access)
```text
Brev watchdog  every 60s | idle = cpu<15% gpu_util<5% gpu_mem<5% for 5m | next poll in 40s
credit balance  an-org: $182.40
Running instances
┏━━━━━━━━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━┳━━━━━━┳━━━━━┳━━━━━━┳━━━━━┳━━━━━━━━━┳━━━━━━━━━━━━┓
┃ Instance      ┃ Org     ┃ Machine     ┃ Creator            ┃    Age ┃  Est. $ ┃  CPU ┃ RAM ┃ Disk ┃ GPU ┃ GPU mem ┃ Status     ┃
┡━━━━━━━━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━╇━━━━━━╇━━━━━╇━━━━━━╇━━━━━╇━━━━━━━━━╇━━━━━━━━━━━━┩
│ dev-box       │ an-org  │ m8g.large   │ alice@example.com  │  1d 6h │    1.16 │  41% │ 55% │  37% │   - │       - │ active     │
│ other-launch  │ an-org  │ m8g.medium  │ dave@example.com   │  1h 0m │    0.04 │  n/a │ n/a │  n/a │   - │       - │ NO METRICS │
└───────────────┴─────────┴─────────────┴────────────────────┴────────┴─────────┴──────┴─────┴──────┴─────┴─────────┴────────────┘
╭─ Alarms (0 idle, 1 unmonitored) ───────────────────────────────────────────────────────────────────────────────────────────────╮
│ BLIND  other-launch  Permission denied (publickey); instance not found    metrics unavailable                                  │
╰────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────╯
Alert channels
┏━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━┳━━━━━━━━━━━━━━━━━━━━━┓
┃ Name              ┃ Type              ┃ Target                   ┃ Sent              ┃ Last              ┃ State               ┃
┡━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━╇━━━━━━━━━━━━━━━━━━━━━┩
│ log               │ log               │ log                      │ 0                 │ -                 │ ok                  │
└───────────────────┴───────────────────┴──────────────────────────┴───────────────────┴───────────────────┴─────────────────────┘
```

Columns: `Age` is time since the instance was created, `Est. $` is hourly base price x age (compute only), `-` in a GPU column means a CPU-only instance, `n/a` means the data is unavailable. In the third frame the last row shows `NO METRICS` and the alarms panel lists it as `BLIND` (unmonitored, never alarmed).

## Idle rule

- A poll is **idle** only if **all enabled** thresholds are satisfied by the **peaks** in that poll's sampling window. A threshold set to nothing (commented out) is not checked; if no threshold can be checked, the poll is not idle.
- **Any non-idle poll resets the idle timer.** The alarm fires after `idle_minutes` of consecutive idle polls, and repeats every `realert_minutes` while the instance stays idle.
- **GPU rules are skipped on CPU-only instances.**
- A **GPU instance whose GPU stats failed** (e.g. driver down) is **never judged idle**.
- An **unreachable instance is unknown, not idle**: it is shown as `NO METRICS` in the table and `BLIND` in the alarms panel, its idle state is left untouched, and it is never alarmed.
- Disk is displayed (red at 90% or more) but never used for idle decisions.

Noise baseline: the peak of 1s CPU samples on an **unloaded 1-vCPU instance measured 5-11%** (the probe itself plus Brev agents), which is why the sample config uses `cpu_percent_below = 15`. Lower it on larger machines.

Gap caveat: sampling happens only during each probe window. Spikes that fall between probe windows can be missed. Keep `interval_seconds` small relative to `idle_minutes` and make `probe_seconds` as large as is practical (coverage is roughly `probe_seconds / interval_seconds`).

## Config reference

Top-level keys (defaults from `DEFAULTS` in `watchdog.py`):

| Key | Default | Meaning |
| --- | --- | --- |
| `interval_seconds` | `300` | Time between polls. |
| `orgs` | `[]` | Orgs to watch, by name or org-ID. Empty means the active org only (and then REST enrichment/balance is skipped, since no org-ID is resolved). |
| `probe_seconds` | `1` | Sampling window per poll; CPU/GPU metrics are peaks over it. |
| `exec_timeout_seconds` | `60` | Timeout for brev/SSH calls. Raised to `probe_seconds + 30` if it is within 10s of `probe_seconds`. |
| `ssh_key` | `~/.ssh/id_ed25519` | Private key used for direct SSH when the instance's host/port/user are known from the REST API. If direct SSH is not possible or fails, `brev exec` is tried as a fallback. |
| `api_key` | unset | Brev API key (`bak-...`). Prefer `BREV_API_KEY` in a `.env` file (see [API key](#api-key)) over config. |
| `api_base` | `brevapi2…`, then `brevapi…` (`*.us-west-2-prod.control-plane.brev.dev`) | Brev REST base URL(s): a string or a list, tried in order; the first that answers wins and is preferred afterwards (404/5xx/network errors fall through). Both hosts route `/usage`; `brevapi2` is what the web console uses. Empty = disable. |
| `max_parallel` | `4` | Instances probed concurrently. |
| `ignore` | `[]` | Instance names that are never alarmed (they are also not probed or listed). |

`[idle]` table:

| Key | Default | Meaning |
| --- | --- | --- |
| `idle_minutes` | `30` | How long an instance must stay idle before alarming. |
| `realert_minutes` | `120` | Repeat the alarm this often while still idle. |
| `cpu_percent_below` | `5.0` | Peak CPU must be below this. |
| `ram_percent_below` | unset | Peak RAM used must be below this. Unset means not checked. |
| `gpu_util_percent_below` | `5.0` | Max GPU utilization across GPUs must be below this. Skipped on CPU-only instances. |
| `kill_after_minutes` | unset | Idle warn-then-delete (see [Enforcement](#enforcement-deletes-instances)). Needs `enforce = true`. |
| `gpu_mem_percent_below` | `None` | Max GPU memory used percentage must be below this. Unset means not checked. Skipped on CPU-only instances. |

`[alerts.<name>]` tables: each needs `type` (`log`, `webhook`, `command`) and may set `enabled = false`. Default is a single `[alerts.log]`. See below.

Note that `config.toml` overrides these defaults (for example `interval_seconds = 60`, `probe_seconds = 15`, `idle_minutes = 5`, `cpu_percent_below = 15.0`, `gpu_mem_percent_below = 5.0`), so check it before relying on the values above.

## Enforcement (deletes instances)

**Destructive and off by default.** Set `enforce = true` to let the watchdog run `brev delete -o <org> <id>`. Deletion is irreversible and removes the instance's volumes. `--dry-run` never deletes; with `enforce = false` it only logs/shows `would delete`.

Three rules. Rules 1 and 2 are checked every poll before probing; rule 3 runs on idle instances. Killed instances are also reported through the alert adapters (`kind = "enforce"` in the `command` adapter JSON).

1. **Credit budget per account** (`[credits]`). Account = instance creator. Spend per instance = Brev's **billed** usage (compute + storage, from the org `/usage` API, which includes deleted instances); this is the source of truth per user. The estimated compute $ (price x age, see [Estimated cost](#estimated-cost)) is used only for a running instance that billing does not list yet, or for all instances if the billing call fails (a warning is logged), summed over the account's instances. A persistent ledger (`state_file`, default `watchdog_state.json` next to the config, gitignored) keeps the highest value seen per instance. Billed users whose id cannot be resolved to an email are skipped with a warning. When an account's total reaches its limit, all its running instances are deleted, and so is anything it launches afterwards. It is a lifetime budget; to reset an account, remove its entry from the ledger file.
2. **Designated launchable** (`[launchable]`). Running instances whose launchable id is not in `ids` are deleted. Instances younger than `grace_minutes` are not judged.
3. **Idle instances** (`idle.kill_after_minutes`). The normal idle alarm becomes a warning to all alert channels (e.g. Discord): *"idle for 5 min ... It will be DELETED in 10 min unless it becomes active again."* If the instance stays idle for `kill_after_minutes` after the warning, it is deleted and a result message is sent. Any non-idle poll cancels the countdown. Unreachable instances (`BLIND`) are never deleted by this rule. The Alarms panel shows `deleted in ~Nm`. With `enforce = false` (or `--dry-run`) the alarm keeps the plain "Check and close it" text and nothing is deleted. Total time to deletion is `idle_minutes + kill_after_minutes`.

| Key | Default | Meaning |
| --- | --- | --- |
| `enforce` | `false` | Master switch for deletion. |
| `credits.default_max_usd` | unset | Budget for every account without its own entry. Unset = unlimited. |
| `credits.accounts` | `{}` | Per-account limits, e.g. `"alice@example.com" = 50.0`. |
| `credits.per_instance_max_usd` | unset | Cap on one instance's own spend (billed, else estimated). An instance reaching it is deleted. Unset = off. |
| `profiles.<name>.credits` | `{}` | Overrides of `[credits]` keys when running with `--profile <name>`, e.g. `[profiles.hcis.credits]` `per_instance_max_usd = 50.0`. |
| `credits.use_billing` | `true` | Use billed usage per user as the source of truth. If the call fails, estimates alone are used for that poll. |
| `credits.billing_since` | `2020-01-01T00:00:00Z` | Start of the billed window (budget is lifetime). |
| `report.hide_exempt` | `false` | Leave `credits.exempt` accounts out of the daily report. |
| `credits.exempt` | `[]` | Accounts never deleted (any rule, including the per-instance cap). Instance names in `ignore` are also never deleted. |
| `credits.state_file` | `watchdog_state.json` | Spend ledger. |
| `launchable.ids` | `[]` | Allowed launchable id(s). Empty = rule off. |
| `launchable.fields` | see `DEFAULTS` | Instance JSON keys that may hold the launchable id; first one present is used. |
| `launchable.grace_minutes` | `10` | Minimum instance age before the launchable rule applies. |

Fail-safe behavior: nothing is deleted when listing any org failed that poll, when no creator or cost is known (budget rule), or when none of `launchable.fields` exists in the instance data (launchable rule; logged at `-v`). A failed delete is retried next poll; a successful one is not re-issued for 15 minutes.

> **Unverified:** the Brev field that carries an instance's launchable id was not confirmed against the live API. Before enabling, run `uv run watchdog.py --once --dry-run -v`, look at the instance keys, and set `launchable.fields` accordingly. Budgets inherit the cost caveats below (restarted instances overstate spend; storage and egress are not counted).

## Usage history (SQLite)

`[history]` (on by default) appends to `watchdog.db` (next to the config, gitignored, WAL mode) after every poll. Not written with `--dry-run`; a DB error is logged and never stops polling. Rows older than `retention_days` (default 90, 0 = forever) are pruned.

| Table | Columns |
| --- | --- |
| `samples` (one row per instance per poll) | `ts` (unix UTC), `org`, `instance_id`, `instance`, `creator`, `machine`, `status` (`active`/`idle`/`alarm`/`no_metrics`), `cpu_percent`, `ram_percent`, `disk_percent`, `gpu_util_percent`, `gpu_mem_percent`, `est_cost_usd`, `error`. Metrics are NULL for `no_metrics`. |
| `account_spend` (one row per account per poll) | `ts`, `account`, `spent_usd` (ledger total), `limit_usd` (NULL = unlimited) |

```bash
sqlite3 watchdog.db "select datetime(ts,'unixepoch'), instance, cpu_percent, gpu_util_percent from samples where instance='train-a100' order by ts desc limit 10"
```

The enforcement ledger stays in `watchdog_state.json`; SQLite is for history and analysis only.

## Daily credits report

`[report]` sends one message per day with the credits left per account, through the alert adapters (all of them, or only those in `channels`). Credits left = account limit (`[credits]`) minus ledger spend. Accounts without a limit (or exempt) show spend only. Lines are sorted least-left first; `{flag}` is `LOW` from `low_percent` used and `OVER BUDGET` at 100%.

Sent at `time` (host-local `HH:MM`) once per day; the date is kept in the ledger, so restarts do not resend, and a watchdog started after `time` sends right away. If no channel delivers, it retries next poll. Never sent with `--dry-run`. Text is cut at 1900 characters (Discord limit).

Templates are `str.format` strings in the config (checked at startup):

| Key | Placeholders | Default |
| --- | --- | --- |
| `template` | `{date}` `{lines}` | `## 💳 Nvidia Brev credits left\n-# {date}\n{lines}` |
| `line_template` | `{account}` `{spent}` `{limit}` `{left}` `{percent_used}` `{flag}` `{bar}` | `{flag}**{account}**\n> {bar} **{percent_used:.0f}%** · ${left:,.2f} left of ${limit:,.2f} · spent ${spent:,.2f}` |
| `unlimited_line_template` | `{account}` `{spent}` | `**{account}**\n> spent ${spent:,.2f} · no limit` |

`{bar}` is a 10-block progress bar of the % used. Accounts with only a per-instance cap (`credits.per_instance_max_usd`, no account limit) get a built-in line showing their highest instance against the cap.

Example Discord message (account limits, then per-instance cap):

```text
## 💳 Nvidia Brev credits left
-# 2026-12-02
🚨 OVER BUDGET **zed@example.com**
> ██████████ **110%** · $0.00 left of $10.00 · spent $11.00
⚠ LOW **bob@example.com**
> █████████░ **85%** · $15.00 left of $100.00 · spent $85.00
**alice@example.com**
> ███░░░░░░░ **25%** · $37.50 left of $50.00 · spent $12.50
**carol@example.com**
> █░░░░░░░░░ **8%** · top instance $3.86 of $50.00 cap · total spent $6.97
```

The numbers are only as good as the ledger: they track estimated compute cost of instances the watchdog has seen, not Brev invoices.

## Alert adapters

With `markdown = true` (set it on the Discord adapter) alerts look like this:

```text
### ⚠ Idle Brev instance
**`train-a100`** · org `org-x`
> Idle for **12 min**, still running.
> ⏳ Will be **deleted in 10 min** unless it becomes active again.
-# cpu_percent=1.2
```

```text
### 🗑 Instance deleted
**`train-a100`** · org `org-x`
> **Creator:** alice@example.com
> **Reason:** instance train-a100 spent $50.12, per-instance limit $50.00
> **Result:** deleted
```

| Type | Keys | Behavior |
| --- | --- | --- |
| `log` | none | Logs an `ALARM` line at error level. |
| `webhook` | `url`, `payload_key` (default `text`), `markdown` (default `false`), `headers` (optional table) | POSTs JSON `{payload_key: message}`. With `markdown = true` idle and delete alerts are sent as formatted Discord markdown (see below). The console shows only the host, never the secret path. |
| `command` | `command` | Runs the command in a shell with the alert JSON (`instance`, `org`, `idle_minutes`, `metrics`) on stdin; message in `$WATCHDOG_MESSAGE`, instance name in `$WATCHDOG_INSTANCE`. 60s timeout. |

Example:

```toml
[alerts.slack]
type = "webhook"
url = "https://hooks.slack.com/services/XXX"
payload_key = "text"

[alerts.notify]
type = "command"
command = "notify-send \"$WATCHDOG_MESSAGE\""
```

A failing adapter is logged and shown as `error: ...` in the Alert channels table; other adapters still run.

**Adding a new adapter.** In `watchdog.py`, subclass `AlertAdapter`, decorate it with `@register("type")`, implement `send(self, alert)` (and optionally `target()` for a short secret-free description in the console), then configure it with a TOML table whose `type` is the registered name:

```python
@register("mytype")
class MyAdapter(AlertAdapter):
    def send(self, alert: Alert) -> None:
        do_something(self.cfg["foo"], alert.text())

    def target(self) -> str:
        return "mytype"
```

```toml
[alerts.mine]
type = "mytype"
foo = "bar"
```

An unknown `type` aborts startup with the list of known types.

## Estimated cost

The "Est. $" column is **compute only**: the instance type's hourly base price multiplied by its age. It excludes storage, egress and anything else. "Age" is measured **since creation, not since the last start**, so a stopped-and-restarted instance overstates its spend. Treat it as a rough indicator, not a bill.

## Known limitations

- `api_base` points at an **undocumented endpoint** used by the `brev` CLI and may change without notice. If enrichment fails, a warning is logged and creator/age/cost show as `n/a`.
- The API token is read from `~/.brev/credentials.json` (written by `brev login`). On a 401 the script runs a `brev` command to trigger a token refresh and retries once.
- **Alarm only unless `enforce = true`**: nothing is stopped or deleted; with `enforce = true` the enforcement rules delete (idle instances only if `kill_after_minutes` is set).
- **Idle timers are in memory**: restarting the watchdog resets them (spend ledger and history persist).
- Stats require Linux with `/proc` and a POSIX `sh` on the instance.
- Monitoring coverage depends entirely on SSH access (see the SSH section); instances without it are `BLIND`.

## API key

Set `BREV_API_KEY=bak-...` (or one `BREV_API_KEY_<NAME>` per org and pick with `--profile NAME` / `BREV_PROFILE`; environment or a `.env` file next to the config / in the working directory; `.env` is gitignored, see `.env.example`; real environment variables win). With a key the watchdog:

- exports it so every `brev` subprocess (`ls`, `exec`, `delete`) authenticates with it, no `brev login` needed;
- sends it as the Bearer token for REST calls (creator, billed usage per user, balance);
- derives the org from the key (`GET /api/organizations`). The CLI rejects `--org` and `brev ls orgs` under key auth, so `orgs` in the config only filters the key's orgs.

Without a key the token from `brev login` is used (short-lived).
