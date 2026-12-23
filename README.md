# gpumon — AWS EC2 GPU/CPU Fleet Monitor

Containerised CloudWatch metrics, idle-shutdown automation, and Slack alerting for GPU and CPU EC2 instances. Deployed and managed entirely through EC2 tags — no SSH required.

---

## Overview

gpumon runs as a Docker container on each monitored EC2 instance. It continuously publishes custom CloudWatch metrics, watches for idle conditions, and pages the responsible employee via Slack DM when intervention is needed. The host-side `halt_it.sh` script, driven by those metrics, stops or terminates the instance after a sustained idle period.

A Lambda function acts as a fleet manager: it reads the `GPUMON` tag on every EC2 instance and installs, health-checks, fixes, migrates, or removes gpumon entirely — all without operator SSH access.

```
┌───────────────────────────────────────────────────────────────────────┐
│  EC2 Instance                                                         │
│                                                                       │
│  ┌─────────────────────────────────────────────────┐                  │
│  │  Docker Container (gpumon)                      │                  │
│  │                                                 │                  │
│  │  docker-entrypoint.sh                           │                  │
│  │    ├── gpumon.py  (GPU instances)  ─────────────┼──► CloudWatch   │
│  │    │   or cpumon.py (CPU only)    ─────────────┼──► GPU/CPU-metrics│
│  │    └── hostmon.py (always)        ─────────────┼──► Host-metrics  │
│  │                                                 │                  │
│  │  /tmp:/tmp  bind-mount ◄────────────────────────┼─ shared logs     │
│  └─────────────────────────────────────────────────┘                  │
│                                                                       │
│  Host crontab (every 10 min)                                          │
│    └── halt_it.sh  ──► reads /tmp/GPU_TEMP_* or CPUMON_LOGS_*        │
│                    ──► if idle 2 h: stop/terminate instance           │
│                                                                       │
│  Systemd timer (5 min post-boot, then hourly)                         │
│    └── gpumon-update.sh  ──► git pull + docker compose up -d --build  │
│                                                                       │
│  earlyoom.service  ──► stops the biggest process when RAM is ~full    │
│    └── gpumon-earlyoom-events.timer (1 min) ──► /tmp/gpumon-earlyoom  │
│                         ──► hostmon.py DMs the owner (with backoff)   │
└───────────────────────────────────────────────────────────────────────┘

       Lambda (scheduled, all regions)
         └── reads GPUMON tag ──► install / check / fix / migrate / delete
```

---

## Quick Start — single instance

```bash
# 1. Clone the repo (Lambda does this automatically for managed fleets)
git clone https://github.com/autobrains/gpumon.git /root/gpumon

# 2. (Optional) configure Slack and alert thresholds
cp /root/gpumon/.env.example /root/gpumon/.env
$EDITOR /root/gpumon/.env

# 3. Run the idempotent installer
sudo bash /root/gpumon/autoinstall.sh
```

`autoinstall.sh` installs Docker, the NVIDIA Container Toolkit (GPU instances only), builds the image, starts the container, installs `halt_it.sh` to the host crontab, installs and configures [earlyoom](#host-oom-guard--earlyoom) on the host, and registers a systemd timer for hourly auto-updates. Re-running it is safe — remove `/var/log/gpumon.finished` to force a full reinstall.

---

## EC2 Tags Reference

| Tag | Required | Values / Default | Purpose |
|-----|----------|-----------------|---------|
| `GPUMON` | **Yes** | see state machine below | Drives Lambda fleet actions |
| `GPUMON_BRANCH` | No | default: `main` | Branch to clone during install or migrate |
| `GPUMON_POLICY` | No | `STANDARD` *(default)* | Idle-shutdown sensitivity |
| `Team` | No | e.g. `ML_TEAM` | CloudWatch dimension |
| `Employee` | No | Name or `user@email.com` | Slack DM recipient for personal alerts |
| `PAGE_EMPLOYEE` | No | `True` *(default)* / `False` | Set to `False` to suppress employee DMs |
| `GPUMON_EARLYOOM` | No | `on` *(default)* / `off` | Host OOM guard. `off` stops + disables earlyoom on the box within an hour (next heal). Wins over `.env` |
| `Name` | No | human-readable name | Used in Slack alert messages instead of instance ID |

### GPUMON tag state machine

```
                  ┌─────────┐
  (set manually)  │ install │──────────────────────────────────┐
                  └─────────┘                                  │
                                                               ▼
  (set manually)  ┌─────────┐     install OK?     ┌────────────────┐
                  │PENDING_ │──── Docker running ─►│    ACTIVE      │◄──┐
                  │   SSM   │                      └────────────────┘   │
                  └─────────┘                             │ check fails  │
                                                          ▼             │
                  ┌─────────┐     fix succeeds     ┌────────────────┐  │
                  │ FAILED  │◄────────────────────  │    FAILED      │  │
                  └─────────┘     step 1 or 2 OK──►│                │  │
                       │                            └────────────────┘  │
                       │ no Docker (legacy)                 │ fix OK     │
                       ▼                                    └───────────┘
                  ┌─────────┐
                  │NOT_FIXED│  (manual attention required)
                  └─────────┘

  (set manually)  ┌─────────┐     migration OK    ┌────────────────┐
                  │ MIGRATE │────────────────────►│    ACTIVE      │
                  └─────────┘                      └────────────────┘

  (set manually)  ┌─────────┐     always clears
                  │ DELETE  │────────────────────► tag = ""
                  └─────────┘

  instance not running ──► INACTIVE (any non-empty tag)
```

**Lambda sweep actions by tag value:**

| Tag value | Lambda action |
|-----------|--------------|
| `install` | Clone `GPUMON_BRANCH` (default `main`), run `autoinstall.sh` |
| `PENDING_SSM` | Retry install (SSM agent was absent on first attempt) |
| `ACTIVE` | Health-check; set `FAILED` if not running. Docker boxes also get a staleness check: the clone must sit on `main` at the fetched origin head — a stale box is refreshed in place (`checkout -B` + `autoinstall.sh` + image rebuild). Boxes with a `GPUMON_BRANCH` tag are treated as deliberately pinned and are **exempt** from auto-refresh (plain health-check only). Per-box cooldown 1 h (`/var/log/gpumon-refresh.stamp`), max 3 refreshes per sweep |
| `INACTIVE` | Health-check when instance comes back up (same staleness check, so a box that slept through updates converges on wake) |
| `FAILED` | Progressive fix: step 1 = `git pull` + rebuild; step 2 = full reinstall |
| `NOT_FIXED` | Skipped — requires manual investigation |
| `MIGRATE` | Stop legacy processes/units, clone Docker branch, run `autoinstall.sh` |
| `DELETE` | `docker compose down`, remove timers (incl. the earlyoom event shipper), crontab entry, and repo. The earlyoom package/service is left in place as a safety net |
| *(empty)* | Ignored |

---

## GPUMON_POLICY Tag

Controls idle-detection sensitivity in `halt_it.sh` and the Python monitors.

| Policy | Restart backoff | CPU threshold | GPU threshold | Network threshold |
|--------|----------------|--------------|--------------|------------------|
| `STANDARD` | 1 h | 10 % | 10 % | 15 000 pkts |
| `RELAXED` | 2 h | 5 % | 10 % | 10 000 pkts |
| `SEVERE` | 0 | 20 % | 2 % | 15 000 pkts |
| `SPOT` | 0 | 20 % | 10 % | 30 000 pkts |
| `SUSPEND` | 10 days | 10 % | 10 % | 15 000 pkts |
| `MONITOR` | 0 | 20 % | 10 % | 30 000 pkts |

`SPOT` additionally suppresses all employee Slack DMs regardless of the `PAGE_EMPLOYEE` tag.

`MONITOR` is **metrics-only**: the container agent keeps publishing utilization and
the Alarm-Pilot idle signal, but `halt_it.sh` **never halts** a MONITOR box — an
external owner (e.g. the buffet spot lifecycle) reads that signal and stops/images
the box itself. Use it for instances whose stop/terminate is managed elsewhere
(notably one-time Spot Instances, which can't be stopped and must be imaged before
terminate). Employee shutdown DMs are suppressed (it never shuts the box down).

---

## Environment Variables (`.env`)

Copy `.env.example` to `.env` in the repo directory before starting the container.

| Variable | Default | Description |
|----------|---------|-------------|
| `GPUMON_SLACK_SECRET_ID` | `IT/SLACK_BOT_TOKEN` | Secrets Manager secret for the Slack Bot token |
| `GPUMON_SLACK_SECRET_REGION` | `eu-west-1` | Region where the Slack secret lives |
| `GPUMON_SECRET_ID` | `AB/InstanceRole` | Secrets Manager secret for stop/terminate credentials |
| `GPUMON_SECRET_REGION` | `eu-west-1` | Region where the stop-credential secret lives |
| `DISK_ALERT_FREE_PCT` | `10` | DM employee when free space on `/`, or on Docker's disk when that is a separate disk, falls below this % |
| `HOSTMON_ROOT_PROBE` | `/hostfs/root-probe` | Path of the host file (bind-mounted read-only by the compose files) through which hostmon reads the host's `/` |
| `MEMORY_ALERT_USED_PCT` | *off* | Legacy instantaneous RAM-used DM — **off by default** (memory alerting moved to Buffet). Set a % (e.g. `90`) to re-enable it |
| `ALERT_COOLDOWN_HOURS` | `12` | Minimum hours between repeat disk/memory DMs |
| `SHUTDOWN_ALERT_COOLDOWN_HOURS` | `4` | Minimum hours between repeat idle-shutdown DMs |
| `GPUMON_CPU_BUSY_CORE_FRACTION` | `0.10` | Share of cores that must exceed the policy's `cpu_threshold` at the same time before the box counts as CPU-busy (rounded up, minimum 1 core). Boxes with 10 or fewer cores are unaffected; a 48-vCPU box needs 5. Values outside (0, 1] are ignored with a warning and the default is used |
| `GPUMON_EARLYOOM` | `on` | `off` = don't run earlyoom on this box (the `GPUMON_EARLYOOM` EC2 tag wins if set). Read on the host by `ensure_earlyoom.sh` |
| `GPUMON_EARLYOOM_ARGS` | *see below* | Replace the default earlyoom arguments for this box (no double quotes) |
| `GPUMON_EARLYOOM_DM` | `on` | `off` = log earlyoom kills in the container log only, no owner DM |
| `GPUMON_EARLYOOM_DM_BACKOFF_MINUTES` | `15,60,240` | Wait after the 1st, 2nd, 3rd+ earlyoom DM before the next summary DM |
| `GPUMON_EARLYOOM_DM_RESET_HOURS` | `24` | Backoff resets after this long with no kills |

---

## Slack Notifications

### Setup — Slack Bot (recommended)

1. Create a Slack app at [api.slack.com/apps](https://api.slack.com/apps).
2. Grant OAuth scopes: `users:read`, `users:read.email`, `im:write`, `chat:write`.
3. Install to workspace; copy the **Bot User OAuth Token** (`xoxb-…`).
4. Store it in AWS Secrets Manager as a plaintext secret in `eu-west-1` (or the region set by `GPUMON_SLACK_SECRET_REGION`).

The `Employee` EC2 tag can be an email address (`user@company.com`) for exact lookup, or a display name for fuzzy match. Email is recommended — it's unambiguous and faster.

### Alert types and routing

| Event | Recipient | Cooldown |
|-------|-----------|---------|
| Alarm pilot light ON (instance idle, will stop) | Employee DM | 4 h |
| Disk free < `DISK_ALERT_FREE_PCT` on `/` | Employee DM | 12 h |
| Disk free < `DISK_ALERT_FREE_PCT` on Docker's disk (only when it is not `/`, e.g. `/data/docker`) | Employee DM | 12 h |
| earlyoom stopped a process (RAM nearly full) | Employee DM | first kill at once; then one summary per 15 min → 1 h → 4 h (capped), reset after 24 h without kills |
| ~~Memory used > `MEMORY_ALERT_USED_PCT`~~ | — | **Off by default** — sustained memory pressure is now alerted by Buffet from the `Host Memory Used Percent` metric. Re-enable with `MEMORY_ALERT_USED_PCT=90` |

Employee DMs are suppressed when `GPUMON_POLICY=SPOT` or `PAGE_EMPLOYEE=False` (for `SPOT`, the idle-shutdown DM; the host DMs — disk, earlyoom — follow `PAGE_EMPLOYEE` only).

---

## CloudWatch Metrics

### GPU instances — namespace `GPU-metrics-with-team-tag`

| Metric | Unit | Notes |
|--------|------|-------|
| GPU Usage | Percent | Per-GPU utilisation |
| Memory Usage | Percent | GPU VRAM utilisation |
| Power Usage (Watts) | None | Via NVML |
| Temperature (C) | None | Via NVML |
| Average GPU Utilization | Percent | Mean across all GPUs |
| Alarm Pilot Light (1/0) | None | 1 = idle threshold crossed |
| CPU Utilization Low Tripped | None | 1 = CPU below threshold |
| Network Tripped | None | 1 = network below threshold |

Dimensions: `InstanceId`, `ImageId`, `InstanceType`, `GPUNumber`, `InstanceTag`, `EmployeeTag`

### CPU-only instances — namespace `CPU-metrics`

| Metric | Unit |
|--------|------|
| Alarm Pilot Light (1/0) | None |
| CPU Utilization Low Tripped | None |
| Network Tripped | None |

Dimensions: `InstanceId`, `ImageId`, `InstanceType`, `InstanceTag`, `EmployeeTag`

### All instances — namespace `Host-metrics`

| Metric | Unit |
|--------|------|
| Host Disk Free Bytes | Bytes |
| Host Disk Free Percent | Percent |

The two disk metrics are the **host's `/`**. The container's own `/` is Docker's storage, which on a box with Docker's data-root on a data disk (`/data/docker`) is that disk, so hostmon reads `/` through `/etc/hostname`, bind-mounted read-only at `/hostfs/root-probe` (`/etc` is always on the root filesystem, and nothing else of the host is exposed). A container from an older compose file without the mount falls back to its own `/`. Buffet's EC2 root auto-grow and live disk bar read these metrics as `/`.
| Host Memory Used Percent | Percent |
| Host Top Memory Process Percent | Percent |
| Host Top CPU Process Percent | Percent |

`Host Top Memory Process Percent` includes a `TopMemoryProcessName` dimension; `Host Top CPU Process Percent` includes `TopCPUProcessName`. Dimensions also include `InstanceId`, `InstanceType`, `InstanceTag`, `EmployeeTag`.

`Host Memory Used Percent` (dimensions `InstanceId`, `InstanceType`, `InstanceTag`, `EmployeeTag`; 60 s resolution) is the input to Buffet's sustained-memory-pressure alert — keep its name and dimensions stable.

---

## Host OOM guard — earlyoom

**Why.** Most fleet boxes have no swap. When a job fills RAM, the kernel OOM killer often does *not* fire: the kernel keeps evicting page cache — including the code pages of `sshd` and the SSM agent — so disk reads pin at the EBS IOPS cap and the box locks up for tens of minutes. SSH and SSM stop answering, only a hard reboot recovers it, and the job is lost anyway. [earlyoom](https://github.com/rfjakob/earlyoom) watches `MemAvailable` from userspace and stops the biggest process *before* that point, so the box stays reachable.

**How it gets installed.** `ensure_earlyoom.sh`, called from the always-refreshed part of `autoinstall.sh` (so every install, every Lambda refresh, every `gpumon-update` after a new commit) and again on each hourly `gpumon-update.sh` tick. It is idempotent (no apt call, no restart when nothing changed) and never fails the gpumon install:

- Ubuntu/Debian: `apt-get install earlyoom` (Ubuntu 22.04 ships 1.6.2, 24.04 ships 1.7).
- Amazon Linux / other RPM distros: installed only if a configured repo has the package (AL2023 has none; AL2 only via EPEL, which we don't add) — otherwise skipped with a log line.
- A failed install is retried at most every 6 h.

**Default config** (`/etc/default/gpumon-earlyoom`, rewritten by gpumon and loaded by the drop-in `/etc/systemd/system/earlyoom.service.d/gpumon.conf` after the package's own `/etc/default/earlyoom`, which gpumon never edits — so package upgrades stay prompt-free):

```
EARLYOOM_ARGS="-r 3600 -m 4,2 --avoid ^(sshd.*|systemd.*|amazon-ssm-agen|ssm-agent-worke|ssm-session-wor|dockerd|containerd.*|snapd|cron|dbus-daemon|chronyd|nvidia-persiste)$ --prefer ^(python[0-9.]*|pt_main_thread|torchrun|jupyter.*|ipykernel.*)$"
```

gpumon's drop-in wins over any hand-edited `/etc/default/earlyoom`: to keep your own settings on a box, put them in `GPUMON_EARLYOOM_ARGS` (no double quotes or backslashes; such a value is refused) or turn the guard off with `GPUMON_EARLYOOM=off`.

The regexes are deliberately unquoted: they contain no whitespace, so systemd's split of `$EARLYOOM_ARGS` passes each one intact without relying on its quote handling. Keep any `GPUMON_EARLYOOM_ARGS` override free of spaces inside a regex for the same reason.

| Arg | Meaning |
|-----|---------|
| `-m 4,2` | SIGTERM the top process when available memory ≤ 4 % (≈ 2.6 GiB on a 64 GiB box), SIGKILL at ≤ 2 %. earlyoom only acts when *both* memory and swap are low; with **no swap** it counts free swap as 0 %, so the memory threshold alone triggers. Boxes with swap keep the default `-s 10`. |
| `-r 3600` | One memory report per hour in the journal instead of one per second. |
| `--avoid` | −300 badness for processes that keep the box reachable/monitored. Regexes match `/proc/PID/comm`, which is **truncated to 15 chars** (`amazon-ssm-agen`, `ssm-agent-worke`, …). |
| `--prefer` | +300 badness for typical user workloads, so the job that ate the RAM is picked over a large daemon. |

The gpumon container's own processes are plain `python3` and can't be told apart by `comm`, so both compose files set `oom_score_adj: -500` on the container instead.

**Per-box knobs.**

- Disable: EC2 tag `GPUMON_EARLYOOM=off` (or `GPUMON_EARLYOOM=off` in the repo `.env`). Takes effect on the next hourly `gpumon-update` tick: the service and event timer are stopped and disabled (package left installed). A manual `systemctl disable earlyoom` would be undone by the next heal — use the knob.
- Different thresholds: `GPUMON_EARLYOOM_ARGS=...` in `.env`.

**Owner DM on a kill.** earlyoom logs each kill to the journal. The `gpumon-earlyoom-events.timer` (every minute, runs as the unprivileged `gpumon` user in the `systemd-journal` group) copies those lines, from a persistent journal cursor, into `/tmp/gpumon-earlyoom/events.log`; `hostmon.py` drains that spool every 60 s and DMs the `Employee`:

> earlyoom stopped *python3* (pid 4242, 56.8 GiB RSS) on *my-box* at 2026-12-09 14:02 UTC because RAM was nearly full (3.8% available), to keep the box reachable.

Further kills are batched behind an escalating backoff (15 min → 1 h → 4 h, capped) into one summary ("3 more processes stopped since the last message: python3 ×2, jupyter-lab ×1"); the backoff resets after 24 h without kills. State lives under the `earlyoom` key of `/tmp/gpumon_alert_state.json`, so it survives container restarts, and kills that happen while the container is down wait in the spool and are reported when it comes back (events older than 24 h are dropped). The journal is used rather than earlyoom's `-N` hook because Ubuntu 22.04's earlyoom 1.6.2 has no `-N`, and the packaged unit's sandbox would hide the hook's output from the container anyway.

---

## Idle-Shutdown — `halt_it.sh`

`halt_it.sh` runs on the **host** crontab every 10 minutes. It parses the monitor log files in `/tmp` and evaluates all log lines timestamped within the policy window. **Shutdown requires both conditions:**

1. **No activity spike** — every sample in the window shows `Alarm_Pilot_value:1` (GPU/CPU and network all below threshold for the entire window).
2. **≥ 90% sample coverage** — at least 90% of the expected 10-second samples exist in the window, preventing a brief monitoring gap or a 1-hour-idle / 1-hour-active pattern from triggering a false shutdown.

The policy window is 2 hours for STANDARD / RELAXED / SUSPEND and 15 minutes for SPOT / SEVERE.

If both conditions are met, `halt_it.sh`:

1. Writes a wall message to the terminal.
2. Fetches stop/terminate credentials from Secrets Manager (`GPUMON_SECRET_ID`).
3. Calls `aws ec2 stop-instances` or `terminate-instances` depending on policy.

To cancel a pending shutdown, run `/root/gpumon/kill_halt.sh` on the instance — it writes a backoff timestamp that `halt_it.sh` respects for 2 hours.

Log files written by the container are shared with the host via the `/tmp:/tmp` bind-mount, so `halt_it.sh` can read them without entering the container.

---

## Lambda Fleet Manager

`lambda_manager.py` is deployed as an AWS Lambda function (Python 3.12, recommended schedule: every 5–10 minutes via EventBridge).

**IAM permissions required:**

```json
{
  "Action": [
    "ec2:DescribeInstances",
    "ec2:DescribeTags",
    "ec2:CreateTags",
    "ec2:DescribeIamInstanceProfileAssociations",
    "ec2:AssociateIamInstanceProfile",
    "ec2:DisassociateIamInstanceProfile",
    "ssm:SendCommand",
    "ssm:GetCommandInvocation"
  ],
  "Resource": "*"
}
```

**SSM timeouts by operation:**

| Operation | `poll_timeout` | `execution_timeout` |
|-----------|--------------|-------------------|
| Health check | 30 s | 30 s |
| Fix (pull + rebuild) | 180 s | 180 s |
| Install (full Docker) | 900 s | 900 s |
| Migrate (stop legacy + full Docker) | 1200 s | 1200 s |

**Branch control:**

Set `GPUMON_BRANCH` on an instance to override which git branch is cloned. Defaults:

| Action | Default branch |
|--------|---------------|
| `install` | `main` |
| `MIGRATE` | `main` |

---

## Migration — Legacy to Docker

Instances that ran gpumon directly via systemd (without Docker) continue to work unchanged. When you are ready to migrate a specific instance:

1. Set the `GPUMON` tag to `MIGRATE` (optionally set `GPUMON_BRANCH` if you want a non-default branch).
2. The Lambda fleet manager will, on the next sweep:
   - Stop all legacy `gpumon`/`cpumon`/`gpumon-monitor` systemd units.
   - Kill any directly-running `gpumon.py` / `cpumon.py` / `hostmon.py` processes.
   - Strip legacy crontab entries.
   - Re-clone the repo at the target branch.
   - Run `autoinstall.sh` to install Docker and start the container.
   - Tag the instance `ACTIVE` on success, `FAILED` on failure.

The `/tmp:/tmp` bind-mount means alert state (`gpumon_alert_state.json`) and log files survive the migration — cooldown timers are preserved.

---

## File Reference

| File | Purpose |
|------|---------|
| `gpumon.py` | GPU metrics loop (pynvml → CloudWatch) |
| `cpumon.py` | CPU-only metrics loop (psutil → CloudWatch) |
| `hostmon.py` | Host disk/memory metrics + process top (psutil → CloudWatch); disk DM; earlyoom kill DMs |
| `earlyoom_alerts.py` | Parses shipped earlyoom kill reports; DM backoff/summary state machine |
| `ensure_earlyoom.sh` | Host: idempotent earlyoom install/config + event-shipper timer (called by `autoinstall.sh` / `gpumon-update.sh`) |
| `earlyoom_events.sh` | Host: copies earlyoom kill lines from the journal to `/tmp/gpumon-earlyoom/` (systemd timer, every minute) |
| `tests/` | pytest suite (`python3 -m pytest tests/`) |
| `mon_utils.py` | Shared utilities: IMDS v2, tags, Slack, network stats, crontab, alerting |
| `slack_dm.py` | Slack Bot DM client (user lookup, channel open, message send) |
| `halt_it.sh` | Host crontab script: parses logs, stops/terminates idle instances |
| `kill_halt.sh` | Writes a 2-hour backoff timestamp to cancel a pending shutdown |
| `autoinstall.sh` | Idempotent Docker installer + halt_it.sh + systemd update timer |
| `docker-entrypoint.sh` | Detects GPU, launches gpumon.py or cpumon.py + hostmon.py |
| `Dockerfile` | `nvidia/cuda:12.2.0-base-ubuntu22.04` base, Python 3, boto3, pynvml |
| `docker-compose.yml` | GPU variant: `network_mode: host`, `pid: host`, `/tmp:/tmp`, all GPUs |
| `docker-compose.cpu.yml` | CPU standalone compose: no GPU config, forces `runtime: runc` |
| `lambda_manager.py` | AWS Lambda fleet manager (SSM, EC2 tags, IAM) |
| `requirements.txt` | Pinned Python dependencies |
| `.env.example` | Template for all configurable environment variables |

---

## Development

### Manual Docker commands

```bash
# GPU instance
docker compose up -d

# CPU-only instance
docker compose -f docker-compose.cpu.yml up -d

# Rebuild after code change
docker compose up -d --build

# Logs
docker logs gpumon-gpumon-1 -f

# Force full reinstall
sudo rm /var/log/gpumon.finished && sudo bash /root/gpumon/autoinstall.sh
```

### Tests

```bash
pip install -r requirements-dev.txt   # pytest only; no AWS/Slack access needed
python3 -m pytest tests/
shellcheck ensure_earlyoom.sh earlyoom_events.sh
```

`tests/test_ensure_earlyoom.py` runs `ensure_earlyoom.sh` for real against stubbed `systemctl`/`apt-get`/`aws`, under a throwaway root.

### Branch strategy

- `main` — canonical Docker deployment branch; all new installs and migrations use it (`DOCKER_BRANCH = "main"`).
- `feature/dockerize` — the Docker rollout branch, merged into `main` on 2026-07-21. Retained only until the running fleet is re-pointed to `main`, then deleted.

Remaining rollout cleanup:

1. Redeploy the Lambda so the updated `DOCKER_BRANCH = "main"` takes effect for new installs.
2. Retag existing Docker instances (`GPUMON_BRANCH=main`, `GPUMON=MIGRATE`) so they re-clone from `main`.
3. Delete the `feature/dockerize` branch once every box tracks `origin/main`.

Auto-updates (`gpumon-update.sh`, fired by the systemd timer) pull from whichever branch the instance was cloned at. No special logic is required — git tracks the upstream automatically.

---

## License

Apache License 2.0 — originally from Amazon Web Services, extended by Paul Seifer, Autobrains LTD.
