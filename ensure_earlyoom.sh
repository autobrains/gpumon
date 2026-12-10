#!/bin/bash
# gpumon earlyoom guard — idempotent, safe to run on every install/heal.
#
# Why: a box with no swap that runs out of RAM does not get a timely kernel OOM
# kill. The kernel keeps reclaiming page cache (including the code pages of sshd
# and the SSM agent), disk reads pin at the EBS IOPS cap, and the box locks up
# for tens of minutes: no SSH, no SSM, hard reboot, job lost. earlyoom watches
# MemAvailable in userspace and stops the biggest process BEFORE that happens,
# so the box stays reachable.
#
# What this does (Debian/Ubuntu via apt; RPM distros only if a package exists):
#   1. resolves the per-box on/off knob (EC2 tag GPUMON_EARLYOOM, then
#      GPUMON_EARLYOOM in the repo .env, default ON);
#   2. installs the earlyoom package if missing;
#   3. writes its args to /etc/default/gpumon-earlyoom plus a systemd drop-in
#      (earlyoom.service.d/gpumon.conf) that loads that file after the package's
#      /etc/default/earlyoom, so it wins — only when either differs. The package's
#      own conffile is never edited, so package upgrades stay prompt-free;
#   4. enables the service and restarts it only when the config changed;
#   5. installs the gpumon-earlyoom-events timer, which copies earlyoom's kill
#      reports from the host journal into /tmp/gpumon-earlyoom/ so hostmon (in
#      the container) can DM the box owner.
#
# It NEVER fails the gpumon install: every problem is logged and we exit 0.
# Re-running with nothing to change is a no-op (no restart, no apt call).
set -uo pipefail

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
# Append (not prepend) the system dirs: cron/systemd PATHs get what they lack,
# and tests can still shadow commands with stubs.
export PATH="${PATH:-}:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"

REPO_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="${REPO_DIR}/.env"
SVC_USER="${GPUMON_SVC_USER:-gpumon}"
# Test hook only: prefix for every host path written below. Empty in production.
ROOT="${GPUMON_EARLYOOM_TEST_ROOT:-}"

EARLYOOM_ENV_HOST="/etc/default/gpumon-earlyoom"           # path baked into the drop-in
EARLYOOM_ENV="${ROOT}${EARLYOOM_ENV_HOST}"
EARLYOOM_DROPIN="${ROOT}/etc/systemd/system/earlyoom.service.d/gpumon.conf"
EVENTS_SCRIPT_SRC="${REPO_DIR}/earlyoom_events.sh"
EVENTS_SCRIPT="/usr/local/sbin/gpumon-earlyoom-events.sh"   # path baked into the unit
EVENTS_UNIT="${ROOT}/etc/systemd/system/gpumon-earlyoom-events.service"
EVENTS_TIMER="${ROOT}/etc/systemd/system/gpumon-earlyoom-events.timer"
# After a failed package install, don't retry (apt-get update etc.) on every
# hourly heal — wait this long.
INSTALL_FAIL_STAMP="${ROOT}/var/lib/gpumon-earlyoom-install-failed.stamp"
INSTALL_RETRY_MIN=360

# ── Default earlyoom arguments ───────────────────────────────────────────────
# -m 4,2   SIGTERM the top process when MemAvailable <= 4 % of RAM, SIGKILL at
#          <= 2 %. With NO swap (most of the fleet) earlyoom treats free swap as
#          0 %, which is always under the -s threshold, so the memory threshold
#          alone triggers. Boxes WITH swap keep earlyoom's default -s 10 (kill
#          only once swap is also nearly full).
# -r 3600  one memory report per hour instead of one per second (quiet journal).
# --avoid  -300 oom_score for the processes that keep the box reachable and
#          monitored. Matched (POSIX ERE) against /proc/PID/comm, which the
#          kernel truncates to 15 chars: amazon-ssm-agen, ssm-agent-worke,
#          ssm-session-wor, nvidia-persiste. Note: the gpumon container's own
#          processes are plain "python3" and cannot be told apart by comm; they
#          are protected by oom_score_adj in docker-compose*.yml instead.
# --prefer +300 oom_score for typical user workloads, so the job that ate the
#          RAM is chosen over a large-but-innocent daemon.
EARLYOOM_AVOID='^(sshd.*|systemd.*|amazon-ssm-agen|ssm-agent-worke|ssm-session-wor|dockerd|containerd.*|snapd|cron|dbus-daemon|chronyd|nvidia-persiste)$'
EARLYOOM_PREFER='^(python[0-9.]*|pt_main_thread|torchrun|jupyter.*|ipykernel.*)$'
# The regexes contain no whitespace, so they are passed UNQUOTED: systemd splits
# $EARLYOOM_ARGS at whitespace, and no quote handling is relied on (with quotes, a
# systemd that kept them literally would make both lists silently match nothing).
# EnvironmentFile does no $-expansion, so the anchors are safe as-is.
DEFAULT_EARLYOOM_ARGS="-r 3600 -m 4,2 --avoid ${EARLYOOM_AVOID} --prefer ${EARLYOOM_PREFER}"

log() { echo "[earlyoom] $*"; }

# Last value of KEY in the repo .env (no sourcing — .env is not shell-safe).
env_file_value() {
    [ -f "$ENV_FILE" ] || return 0
    grep -E "^[[:space:]]*$1=" "$ENV_FILE" 2>/dev/null | tail -n 1 | cut -d= -f2- \
        | sed -e 's/[[:space:]]#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
              -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

# Value of EC2 tag GPUMON_EARLYOOM, or empty when unset/unreadable. Best effort:
# a failed IMDS/describe-tags call means "no tag", never an install failure.
tag_value() {
    command -v aws >/dev/null 2>&1 || return 0
    local token region iid val
    token=$(curl -s --max-time 3 -X PUT "http://169.254.169.254/latest/api/token" \
        -H "X-aws-ec2-metadata-token-ttl-seconds: 300" 2>/dev/null) || return 0
    region=$(curl -s --max-time 3 -H "X-aws-ec2-metadata-token: $token" \
        http://169.254.169.254/latest/meta-data/placement/region 2>/dev/null) || return 0
    iid=$(curl -s --max-time 3 -H "X-aws-ec2-metadata-token: $token" \
        http://169.254.169.254/latest/meta-data/instance-id 2>/dev/null) || return 0
    [ -n "$region" ] && [ -n "$iid" ] || return 0
    val=$(aws ec2 describe-tags --region "$region" --cli-connect-timeout 5 --cli-read-timeout 10 \
        --filters "Name=resource-id,Values=${iid}" "Name=key,Values=GPUMON_EARLYOOM" \
        --query "Tags[0].Value" --output text 2>/dev/null) || return 0
    [ "$val" = "None" ] || echo "$val"
}

is_off() {
    case "$(echo "${1:-}" | tr '[:upper:]' '[:lower:]')" in
        off|false|0|no|disable|disabled) return 0 ;;
        *) return 1 ;;
    esac
}

unit_exists() { systemctl list-unit-files "$1" --no-legend 2>/dev/null | grep -q "^$1"; }

disable_all() {
    if unit_exists earlyoom.service; then
        systemctl disable --now earlyoom.service >/dev/null 2>&1 || true
    fi
    if unit_exists gpumon-earlyoom-events.timer; then
        systemctl disable --now gpumon-earlyoom-events.timer >/dev/null 2>&1 || true
    fi
    log "disabled by $1 — earlyoom service and event shipper stopped (package left installed)"
}

install_package() {
    command -v earlyoom >/dev/null 2>&1 && { rm -f "$INSTALL_FAIL_STAMP"; return 0; }
    if [ -z "${GPUMON_EARLYOOM_RETRY_NOW:-}" ] \
            && [ -n "$(find "$INSTALL_FAIL_STAMP" -mmin -"$INSTALL_RETRY_MIN" 2>/dev/null)" ]; then
        log "earlyoom not installed; last attempt failed < ${INSTALL_RETRY_MIN} min ago — skipping"
        return 1
    fi
    if try_install; then
        rm -f "$INSTALL_FAIL_STAMP"
        return 0
    fi
    touch "$INSTALL_FAIL_STAMP" 2>/dev/null || true
    return 1
}

try_install() {
    if command -v apt-get >/dev/null 2>&1; then
        log "installing earlyoom via apt..."
        if apt-get -o DPkg::Lock::Timeout=60 install -y -q earlyoom >/dev/null \
            || { apt-get -o DPkg::Lock::Timeout=60 update -q >/dev/null \
                 && apt-get -o DPkg::Lock::Timeout=60 install -y -q earlyoom >/dev/null; }; then
            log "installed $(earlyoom -v 2>&1 | head -n 1)"
            return 0
        fi
        log "apt could not install earlyoom (universe repo missing? apt lock held?) — skipping, retry in ${INSTALL_RETRY_MIN} min"
        return 1
    fi
    local pm=""
    command -v dnf >/dev/null 2>&1 && pm=dnf
    [ -z "$pm" ] && command -v yum >/dev/null 2>&1 && pm=yum
    if [ -n "$pm" ]; then
        # Amazon Linux 2023 has no earlyoom package and AL2 only has it via EPEL,
        # which we deliberately do not add. Install only if a configured repo has it.
        if "$pm" -q list available earlyoom >/dev/null 2>&1 && "$pm" -y -q install earlyoom >/dev/null 2>&1; then
            log "installed earlyoom via $pm"
            return 0
        fi
        log "no earlyoom package in the configured $pm repos (expected on Amazon Linux) — skipping"
        return 1
    fi
    log "no supported package manager — skipping"
    return 1
}

# Write $2 to $1 only if it differs. Returns 0 if the file changed.
write_if_changed() {
    if [ -f "$1" ] && [ "$(cat "$1")" = "$2" ]; then
        return 1
    fi
    printf '%s\n' "$2" > "$1.gpumon.tmp" && mv -f "$1.gpumon.tmp" "$1"
}

configure_earlyoom() {
    local args="$1" changed=1
    mkdir -p "$(dirname "$EARLYOOM_ENV")" "$(dirname "$EARLYOOM_DROPIN")"
    if write_if_changed "$EARLYOOM_ENV" "# Managed by gpumon (ensure_earlyoom.sh) — rewritten on every gpumon heal.
# Loaded by earlyoom.service.d/gpumon.conf AFTER /etc/default/earlyoom, so it wins.
# Per-box override: GPUMON_EARLYOOM_ARGS=... in ${ENV_FILE}
# Disable: EC2 tag GPUMON_EARLYOOM=off, or GPUMON_EARLYOOM=off in ${ENV_FILE}
EARLYOOM_ARGS=\"${args}\""; then
        changed=0
        log "wrote ${EARLYOOM_ENV}: EARLYOOM_ARGS=\"${args}\""
    fi
    # EnvironmentFile= is a list; files later in the list override earlier ones.
    if write_if_changed "$EARLYOOM_DROPIN" "# Managed by gpumon (ensure_earlyoom.sh).
[Service]
EnvironmentFile=-${EARLYOOM_ENV_HOST}"; then
        changed=0
        systemctl daemon-reload
    fi
    systemctl enable earlyoom.service >/dev/null 2>&1 || log "WARN: could not enable earlyoom.service"
    if [ "$changed" -eq 0 ] || ! systemctl is-active --quiet earlyoom.service; then
        if systemctl restart earlyoom.service; then
            log "earlyoom.service (re)started"
        else
            log "WARN: earlyoom.service failed to start — check 'journalctl -u earlyoom'"
            return 1
        fi
    else
        log "earlyoom already configured and running — nothing to do"
    fi
}

install_event_shipper() {
    [ -f "$EVENTS_SCRIPT_SRC" ] || { log "WARN: ${EVENTS_SCRIPT_SRC} missing — owner DMs for kills disabled"; return 1; }
    local changed=1
    if ! cmp -s "$EVENTS_SCRIPT_SRC" "${ROOT}${EVENTS_SCRIPT}"; then
        install -m 0755 "$EVENTS_SCRIPT_SRC" "${ROOT}${EVENTS_SCRIPT}" && changed=0
    fi
    # Runs as the unprivileged gpumon user; journal access via systemd-journal.
    write_if_changed "$EVENTS_UNIT" "[Unit]
Description=gpumon: ship earlyoom kill reports to the gpumon container
After=earlyoom.service

[Service]
Type=oneshot
User=${SVC_USER}
Group=${SVC_USER}
SupplementaryGroups=systemd-journal
StateDirectory=gpumon-earlyoom
ExecStart=${EVENTS_SCRIPT}
Nice=10" && changed=0
    write_if_changed "$EVENTS_TIMER" "[Unit]
Description=gpumon: ship earlyoom kill reports every minute

[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=10s

[Install]
WantedBy=timers.target" && changed=0
    [ "$changed" -eq 0 ] && systemctl daemon-reload
    if ! systemctl is-enabled --quiet gpumon-earlyoom-events.timer 2>/dev/null \
            || ! systemctl is-active --quiet gpumon-earlyoom-events.timer; then
        if systemctl enable --now gpumon-earlyoom-events.timer >/dev/null 2>&1; then
            log "gpumon-earlyoom-events.timer enabled"
        else
            log "WARN: could not enable gpumon-earlyoom-events.timer"
        fi
    fi
}

main() {
    if ! command -v systemctl >/dev/null 2>&1; then
        log "no systemd — skipping"
        return 0
    fi

    local knob_src="default" knob="on" v
    v="$(env_file_value GPUMON_EARLYOOM)"
    if [ -n "$v" ]; then knob="$v"; knob_src=".env GPUMON_EARLYOOM=${v}"; fi
    v="$(tag_value)"
    if [ -n "$v" ]; then knob="$v"; knob_src="EC2 tag GPUMON_EARLYOOM=${v}"; fi
    if is_off "$knob"; then
        disable_all "$knob_src"
        return 0
    fi

    install_package || return 0

    local args
    args="$(env_file_value GPUMON_EARLYOOM_ARGS)"
    # The value is written inside EARLYOOM_ARGS="..."; a quote or backslash would
    # corrupt that file, so such an override is refused (defaults used instead).
    case "$args" in
        *'"'*|*\\*)
            log "WARN: GPUMON_EARLYOOM_ARGS contains a double quote or backslash — ignored, using defaults"
            args="" ;;
    esac
    [ -n "$args" ] || args="$DEFAULT_EARLYOOM_ARGS"
    configure_earlyoom "$args" || return 0
    install_event_shipper || true
}

main "$@"
exit 0
