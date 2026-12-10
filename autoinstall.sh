#!/bin/bash
# gpumon installer for AWS EC2 — (c) Paul Seifer, Autobrains LTD
# Idempotent: re-running is safe.  Remove /var/log/gpumon.finished to reinstall.
set -euo pipefail

# Suppress needrestart prompts on Ubuntu 24.04+ (no-op on older distros).
export NEEDRESTART_MODE=a

REPO_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
SENTINEL="/var/log/gpumon.finished"
HALT_HOST="/usr/local/sbin/halt_it.sh"
UPDATE_SCRIPT="/usr/local/sbin/gpumon-update.sh"
BOOT_SCRIPT="/usr/local/sbin/gpumon-boot.sh"

# ── De-root: repo lives at /opt/gpumon, owned by the unprivileged gpumon user ─
# The hourly updater's git fetch/reset used to run as root inside /root/gpumon,
# which GuardDuty Runtime Monitoring flags as PrivilegeEscalation:Runtime/
# ElevationToRoot on every tick, fleet-wide (2,671 findings in one week).
# Git — the network-facing step — now runs as a dedicated system user; docker,
# systemd, and apt steps stay root. /root is 0700, so the repo must live
# outside it for a non-root owner to reach it. Migration is self-applying: the
# updater re-runs this installer on every repo change, so each host moves its
# own copy on the first post-merge tick (stopped hosts on their next boot).
TARGET_DIR="/opt/gpumon"
SVC_USER="gpumon"

if ! id -u "${SVC_USER}" &>/dev/null; then
    useradd --system -M --home-dir "${TARGET_DIR}" --shell /usr/sbin/nologin "${SVC_USER}"
    echo "[autoinstall] created system user ${SVC_USER}"
fi

if [ "${REPO_DIR}" != "${TARGET_DIR}" ]; then
    echo "[autoinstall] migrating repo ${REPO_DIR} -> ${TARGET_DIR}"
    if [ ! -d "${TARGET_DIR}/.git" ]; then
        rm -rf "${TARGET_DIR}"
        cp -a "${REPO_DIR}" "${TARGET_DIR}"
    fi
    chown -R "${SVC_USER}:${SVC_USER}" "${TARGET_DIR}"
    # Re-exec from the new location so every REPO_DIR baked into the generated
    # scripts points at /opt/gpumon. The old copy is deliberately left behind:
    # the pre-migration updater that invoked us cds into it once more after we
    # return. It is stale and unused from the next tick on (safe to rm later).
    exec bash "${TARGET_DIR}/autoinstall.sh"
fi
chown -R "${SVC_USER}:${SVC_USER}" "${REPO_DIR}"

# ── Service/script files (always refreshed, even on re-runs) ─────────────────
# These run before the sentinel check so every Lambda-triggered re-run updates
# halt_it.sh, gpumon-boot.sh, and gpumon-update.sh regardless of install state.
# Fixes: old installs (sentinel exists) kept stale gpumon-boot.sh and missed the
# NVML OCI-hook fix that was added after their initial installation.

cp "${REPO_DIR}/halt_it.sh" "${HALT_HOST}"
chmod +x "${HALT_HOST}"

CRON_JOB="*/10 * * * * ${HALT_HOST} >> /var/log/halt_it.log 2>&1"
if ! crontab -l 2>/dev/null | grep -q "halt_it.sh"; then
    ( crontab -l 2>/dev/null; echo "$CRON_JOB" ) | crontab -
    echo "[autoinstall] halt_it.sh cron job installed"
else
    echo "[autoinstall] halt_it.sh already in crontab"
fi

# ── AWS CLI (halt_it.sh runs on the HOST via cron and needs it) ──────────────
# The GPU Deep Learning AMI ships the aws CLI, but plain-Ubuntu CPU boxes do NOT,
# so halt_it.sh's `aws ec2 describe-tags` failed every cycle (127 "aws: not
# found") and those boxes never idle-stopped. Install it here, idempotently.
# This lives in the always-refreshed section (before the sentinel early-exit) so
# boxes imaged WITH the sentinel also self-heal on their next gpumon-update.
if ! command -v aws &>/dev/null; then
    echo "[autoinstall] aws CLI missing on host — installing v2..."
    systemctl stop unattended-upgrades apt-daily.service apt-daily-upgrade.service 2>/dev/null || true
    while fuser /var/lib/apt/lists/lock /var/lib/dpkg/lock /var/lib/dpkg/lock-frontend /var/cache/apt/archives/lock >/dev/null 2>&1; do
        echo "[autoinstall] waiting for apt lock (aws CLI prereqs)..."; sleep 5
    done
    apt-get -o DPkg::Lock::Timeout=120 install -y curl unzip >/dev/null 2>&1 \
        || { apt-get -o DPkg::Lock::Timeout=120 update -q; apt-get -o DPkg::Lock::Timeout=120 install -y curl unzip; }
    case "$(dpkg --print-architecture)" in
        arm64) _awszip="https://awscli.amazonaws.com/awscli-exe-linux-aarch64.zip" ;;
        *)     _awszip="https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" ;;
    esac
    _awstmp="$(mktemp -d)"
    if curl -fsSL "$_awszip" -o "$_awstmp/awscliv2.zip" \
            && unzip -q "$_awstmp/awscliv2.zip" -d "$_awstmp" \
            && "$_awstmp/aws/install" --update --bin-dir /usr/local/bin; then
        ln -sf /usr/local/bin/aws /usr/bin/aws   # cron's minimal PATH (/usr/bin:/bin) must find it
        echo "[autoinstall] aws CLI installed: $(/usr/local/bin/aws --version 2>&1)"
    else
        echo "[autoinstall] aws v2 installer failed — falling back to apt awscli (v1)"
        apt-get -o DPkg::Lock::Timeout=120 install -y awscli || true
    fi
    rm -rf "$_awstmp"
else
    echo "[autoinstall] aws CLI present: $(aws --version 2>&1)"
fi

# ── Auto-update script ────────────────────────────────────────────────────────
cat > "${UPDATE_SCRIPT}" << UPDATESCRIPT
#!/bin/bash
set -euo pipefail
REPO_DIR="${REPO_DIR}"

# Bring the gpumon container to the desired state (GPU vs CPU compose) and, on
# GPU hosts, verify NVML. Idempotent: a no-op when the current image is already
# running; builds/recreates when the container or image is missing.
ensure_container_up() {
    local build="\${1:-}"   # pass "--build" to force an image rebuild
    cd "\$REPO_DIR"
    # Guarantee .env before ANY compose up — env_file: .env is required, and a
    # pruned/fresh repo may lack the gitignored file. Idempotent (keeps an existing one).
    runuser -u ${SVC_USER} -- bash "\$REPO_DIR/ensure_env.sh"
    if command -v nvidia-smi &>/dev/null \\
            && nvidia-smi --list-gpus >/dev/null 2>&1 \\
            && [ "\$(nvidia-smi --list-gpus | wc -l)" -gt 0 ]; then
        docker compose up -d \$build
        sleep 8
        _nvml_out=\$(docker exec gpumon-gpumon-1 nvidia-smi --list-gpus 2>&1 || true)
        if echo "\$_nvml_out" | grep -qi "failed\|error\|unknown"; then
            echo "[\$(date)] gpumon-update: NVML not ready (\${_nvml_out}) — recreating container..."
            docker compose down && docker compose up -d
            sleep 5
        fi
    else
        docker compose -f docker-compose.cpu.yml up -d \$build
    fi
}

BEFORE=\$(runuser -u ${SVC_USER} -- git -C "\$REPO_DIR" rev-parse HEAD)
runuser -u ${SVC_USER} -- git -C "\$REPO_DIR" fetch origin --quiet
runuser -u ${SVC_USER} -- git -C "\$REPO_DIR" reset --hard @{upstream} --quiet
AFTER=\$(runuser -u ${SVC_USER} -- git -C "\$REPO_DIR" rev-parse HEAD)

if [ "\$BEFORE" = "\$AFTER" ]; then
    # Hourly host heal for earlyoom (install retry after an apt-lock miss, and
    # GPUMON_EARLYOOM tag/.env changes). No-op when nothing changed; never fatal.
    # Bounded: a dead apt mirror must not delay the container heal below.
    timeout 240 bash "\$REPO_DIR/ensure_earlyoom.sh" || true
    # No repo change — but self-heal if the container was removed or stopped (e.g.
    # a co-tenant "docker system prune" on a shared box nuked it). Previously this
    # path just exited, so a pruned container stayed down until the next reboot.
    if [ "\$(docker inspect -f '{{.State.Running}}' gpumon-gpumon-1 2>/dev/null || echo false)" = "true" ]; then
        echo "[\$(date)] gpumon-update: no changes, container running — nothing to do"
        exit 0
    fi
    echo "[\$(date)] gpumon-update: no repo changes but container is down — reconciling"
    ensure_container_up
    echo "[\$(date)] gpumon-update: reconcile done"
    exit 0
fi

echo "[\$(date)] gpumon-update: \$BEFORE -> \$AFTER — rebuilding container"

# Re-run autoinstall.sh so service-file regeneration (gpumon-boot.sh, gpumon-update.sh,
# halt_it.sh, systemd units) picks up any changes in the new commit.  The sentinel at
# /var/log/gpumon.finished short-circuits the heavy apt/docker install part.
bash "\${REPO_DIR}/autoinstall.sh"

ensure_container_up --build
echo "[\$(date)] gpumon-update: done"
UPDATESCRIPT
chmod +x "${UPDATE_SCRIPT}"

# ── Boot reconciliation service ───────────────────────────────────────────────
# Runs once after Docker starts on every boot.  Detects GPU presence and calls
# docker compose up -d with the correct config so the container is always right
# regardless of instance type changes (GPU ↔ CPU).  No image rebuild — fast.
cat > "${BOOT_SCRIPT}" << BOOTSCRIPT
#!/bin/bash
set -euo pipefail
REPO_DIR="${REPO_DIR}"
cd "\$REPO_DIR"

# The legacy gpumon.service (pre-Docker) runs early at boot before Docker is ready.
# Stop and disable it so it doesn't run alongside the Docker container.
systemctl stop gpumon.service 2>/dev/null || true
systemctl disable gpumon.service 2>/dev/null || true
pkill -f "python3 /root/gpumon/gpumon.py" 2>/dev/null || true
pkill -f "python3 /root/gpumon/cpumon.py" 2>/dev/null || true
pkill -f "python3 /root/gpumon/hostmon.py" 2>/dev/null || true

# Ensure .env exists so docker compose can satisfy env_file: .env. Idempotent —
# an existing .env (incl. manual edits) is preserved. Needed at boot because the
# gitignored .env is never tracked, so a fresh clone or new SPOT launch arrives
# without one. Single source of truth for the defaults: ensure_env.sh.
runuser -u ${SVC_USER} -- bash "\$REPO_DIR/ensure_env.sh"

if command -v nvidia-smi &>/dev/null \\
        && nvidia-smi --list-gpus >/dev/null 2>&1 \\
        && [ "\$(nvidia-smi --list-gpus | wc -l)" -gt 0 ]; then
    echo "[\$(date)] gpumon-boot: GPU detected"
    # Install NVIDIA Container Toolkit if missing (handles CPU→GPU instance type change).
    if ! dpkg -l nvidia-container-toolkit >/dev/null 2>&1; then
        echo "[\$(date)] gpumon-boot: NVIDIA Container Toolkit missing — installing..."
        systemctl stop unattended-upgrades apt-daily.service apt-daily-upgrade.service 2>/dev/null || true
        while fuser /var/lib/apt/lists/lock /var/lib/dpkg/lock /var/lib/dpkg/lock-frontend /var/cache/apt/archives/lock >/dev/null 2>&1; do
            echo "[\$(date)] gpumon-boot: waiting for apt lock..."
            sleep 5
        done
        curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \\
            | gpg --batch --no-tty --yes --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
        curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \\
            | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \\
            | tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
        apt-get -o DPkg::Lock::Timeout=120 update -q
        apt-get -o DPkg::Lock::Timeout=120 install -y nvidia-container-toolkit
        nvidia-ctk runtime configure --runtime=docker
        systemctl restart docker
        timeout 30 bash -c 'until docker info >/dev/null 2>&1; do sleep 1; done'
    fi
    echo "[\$(date)] gpumon-boot: ensuring GPU compose"
    docker compose up -d
    sleep 8
    _nvml_out=\$(docker exec gpumon-gpumon-1 nvidia-smi --list-gpus 2>&1 || true)
    if echo "\$_nvml_out" | grep -qi "failed\|error\|unknown"; then
        echo "[\$(date)] gpumon-boot: NVML not ready (\${_nvml_out}) — recreating container..."
        docker compose down && docker compose up -d
        sleep 5
    fi
else
    echo "[\$(date)] gpumon-boot: no GPU — ensuring CPU compose"
    docker compose -f docker-compose.cpu.yml up -d
fi
BOOTSCRIPT
chmod +x "${BOOT_SCRIPT}"

cat > /etc/systemd/system/gpumon-boot.service << 'EOF'
[Unit]
Description=gpumon boot-time container reconciliation
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/gpumon-boot.sh
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/gpumon-update.service << 'EOF'
[Unit]
Description=gpumon auto-update
After=network-online.target gpumon-boot.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/gpumon-update.sh
StandardOutput=journal
StandardError=journal
EOF

cat > /etc/systemd/system/gpumon-update.timer << 'EOF'
[Unit]
Description=gpumon auto-update timer

[Timer]
OnBootSec=5min
OnUnitActiveSec=1h
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable gpumon-boot.service
systemctl enable --now gpumon-update.timer
echo "[autoinstall] Service files refreshed"

# ── Guarantee .env BEFORE the sentinel early-exit ────────────────────────────
# Runs on EVERY invocation (like the service-file refresh above), so a re-run on
# a box imaged WITH the sentinel (a resurrected / AMI clone) — or any box whose
# gitignored .env never landed — gets one before the early-exit returns. Without
# this the .env generation sat only in the main install body below, which the
# sentinel skips, so `docker compose up` (in the caller, or gpumon-update.sh)
# then failed on the missing env_file. Idempotent — keeps an existing .env.
runuser -u "${SVC_USER}" -- bash "${REPO_DIR}/ensure_env.sh"

# ── earlyoom: keep the box reachable when RAM runs out ────────────────────────
# Without swap, a box that fills its RAM thrashes page cache instead of OOM-
# killing: sshd and the SSM agent stop answering for 30+ min and only a hard
# reboot recovers it. earlyoom stops the biggest process first. Always-refreshed
# section (like the aws CLI above) so sentinel'd boxes get it on their next
# gpumon-update; gpumon-update.sh also re-runs it hourly. Idempotent, honours
# the per-box GPUMON_EARLYOOM knob, and NEVER fails the install.
timeout 240 bash "${REPO_DIR}/ensure_earlyoom.sh" || echo "[autoinstall] earlyoom setup failed or timed out (non-fatal)"

# ── Early exit if already fully installed ────────────────────────────────────
if [ -f "$SENTINEL" ]; then
    echo "[autoinstall] Already installed (service files refreshed above). Remove $SENTINEL to reinstall."
    exit 0
fi

echo "[autoinstall] Starting gpumon installation from $REPO_DIR"

# ── Stop automatic update services so they don't hold the apt lock ───────────
systemctl stop unattended-upgrades apt-daily.service apt-daily-upgrade.service 2>/dev/null || true
while fuser /var/lib/apt/lists/lock /var/lib/dpkg/lock /var/lib/dpkg/lock-frontend /var/cache/apt/archives/lock >/dev/null 2>&1; do
    echo "[autoinstall] waiting for apt lock..."
    sleep 5
done

# ── Remove stale third-party repos that poison apt-get update ────────────────
# GHA runner AMIs ship a kubic/libcontainers repo whose GPG key expires, causing
# "unable to locate package docker-compose-plugin" even when the repo is reachable.
rm -f /etc/apt/sources.list.d/*kubic* /etc/apt/sources.list.d/*libcontainers* 2>/dev/null || true

# ── System packages ───────────────────────────────────────────────────────────
apt-get -o DPkg::Lock::Timeout=120 update -q
apt-get -o DPkg::Lock::Timeout=120 install -y git cron curl gnupg ca-certificates

# ── Docker ────────────────────────────────────────────────────────────────────
if ! command -v docker &>/dev/null; then
    echo "[autoinstall] Installing Docker..."
    curl -fsSL https://get.docker.com | sh
    systemctl enable --now docker
fi

# GHA runner AMIs ship Docker from the Ubuntu universe repo without adding
# Docker's official apt repo.  docker-compose-plugin only exists in Docker's
# repo, so add it if it isn't already present.
if ! grep -rq "download.docker.com" /etc/apt/sources.list /etc/apt/sources.list.d/ 2>/dev/null; then
    echo "[autoinstall] Adding Docker official apt repo..."
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
        | gpg --batch --no-tty --dearmor -o /etc/apt/keyrings/docker.gpg
    chmod a+r /etc/apt/keyrings/docker.gpg
    _arch=$(dpkg --print-architecture)
    _codename=$(. /etc/os-release && echo "$VERSION_CODENAME")
    echo "deb [arch=${_arch} signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${_codename} stable" \
        | tee /etc/apt/sources.list.d/docker.list > /dev/null
    apt-get -o DPkg::Lock::Timeout=120 update -q
fi

if ! docker compose version &>/dev/null; then
    echo "[autoinstall] Installing docker compose plugin..."
    apt-get -o DPkg::Lock::Timeout=120 install -y docker-compose-plugin
fi

# Wait up to 30 s for Docker daemon
timeout 30 bash -c 'until docker info &>/dev/null 2>&1; do sleep 1; done' \
    || { echo "[autoinstall] Docker daemon did not start"; exit 1; }

# ── NVIDIA Container Toolkit (GPU instances only) ─────────────────────────────
HAS_GPU=false
if command -v nvidia-smi &>/dev/null \
    && nvidia-smi --list-gpus >/dev/null 2>&1 \
    && [ "$(nvidia-smi --list-gpus | wc -l)" -gt 0 ]; then
    HAS_GPU=true
fi

if $HAS_GPU && ! dpkg -l nvidia-container-toolkit &>/dev/null 2>&1; then
    echo "[autoinstall] GPU detected — installing NVIDIA Container Toolkit..."
    curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey \
        | gpg --batch --no-tty --yes --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg
    curl -fsSL https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list \
        | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' \
        | tee /etc/apt/sources.list.d/nvidia-container-toolkit.list
    apt-get -o DPkg::Lock::Timeout=120 update -q
    apt-get -o DPkg::Lock::Timeout=120 install -y nvidia-container-toolkit
    nvidia-ctk runtime configure --runtime=docker
    systemctl restart docker
    timeout 30 bash -c 'until docker info &>/dev/null 2>&1; do sleep 1; done'
elif $HAS_GPU; then
    echo "[autoinstall] NVIDIA Container Toolkit already installed"
    # Re-run configure if the nvidia runtime is missing from Docker.
    # This handles a partial prior run that installed the toolkit but was
    # interrupted before nvidia-ctk runtime configure / docker restart.
    if ! docker info --format '{{range $k, $v := .Runtimes}}{{$k}} {{end}}' 2>/dev/null | grep -qw nvidia; then
        echo "[autoinstall] Registering nvidia Docker runtime..."
        nvidia-ctk runtime configure --runtime=docker
        systemctl restart docker
        timeout 30 bash -c 'until docker info &>/dev/null 2>&1; do sleep 1; done'
    fi
fi

# ── .env already guaranteed above ─────────────────────────────────────────────
# ensure_env.sh ran in the "always refreshed" section (before the sentinel
# early-exit), so .env is present here regardless of install state. The default
# set + override knobs (GPUMON_SLACK_SECRET_ID, GPUMON_SECRET_ID, …) now live in
# exactly one place — ensure_env.sh — rather than being duplicated per script.

# ── Build and start container ─────────────────────────────────────────────────
# Use up --build rather than separate build + up: standalone "docker compose build"
# exits non-zero on some Compose v5 hosts (getwd bug) even when the image is built.
cd "$REPO_DIR"
if $HAS_GPU; then
    docker compose up -d --build
    # nvidia-container-runtime can take a moment to fully initialize after Docker
    # restarts; NVML fails inside the container on first start if the OCI prestart
    # hook fires before the runtime is ready.  One restart always resolves it.
    sleep 8
    _nvml_out=$(docker exec gpumon-gpumon-1 nvidia-smi --list-gpus 2>&1 || true)
    if echo "$_nvml_out" | grep -qi "failed\|error\|unknown"; then
        echo "[autoinstall] NVML not ready (${_nvml_out}) — recreating container to re-run OCI prestart hook..."
        docker compose down && docker compose up -d
        sleep 5
    fi
else
    docker compose -f docker-compose.cpu.yml up -d --build
fi

echo "[autoinstall] Container started:"
docker ps --filter "name=gpumon" --format "  {{.Names}}  {{.Status}}"

# Fresh install: the earlyoom attempt in the always-refreshed section above ran
# before apt was unlocked/updated and may have missed — retry now, bypassing its
# 6 h retry throttle. No-op if it already succeeded. Never fatal.
GPUMON_EARLYOOM_RETRY_NOW=1 timeout 240 bash "${REPO_DIR}/ensure_earlyoom.sh" \
    || echo "[autoinstall] earlyoom setup failed or timed out (non-fatal)"

echo "[autoinstall] Auto-update timer enabled (fires 5 min post-boot, then every 1 h)"
echo "[autoinstall] Installation complete."
touch "$SENTINEL"
