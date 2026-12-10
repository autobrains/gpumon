#!/bin/bash
# gpumon earlyoom event shipper — runs on the HOST every minute
# (gpumon-earlyoom-events.timer, as the unprivileged gpumon user).
#
# earlyoom logs every kill to the journal ("sending SIGTERM to process ..."),
# preceded by a "mem avail: ..." line. The gpumon container cannot read the
# host journal, but it shares /tmp, so this copies the relevant lines to
# /tmp/gpumon-earlyoom/events.log, where hostmon.py drains them and DMs the box
# owner. A journal cursor (persistent, /var/lib/gpumon-earlyoom) means nothing
# is shipped twice and kills that happen while the container is down simply
# wait in the spool until hostmon starts again.
#
# We read the journal rather than using earlyoom's -N notify hook because the
# earlyoom shipped by Ubuntu 22.04 (1.6.2) has no -N, and the packaged unit's
# sandbox (DynamicUser, private /tmp, read-only FS) would hide its output from
# the container anyway. The log format is stable from earlyoom 1.3 to 1.9.
set -euo pipefail

SPOOL_DIR="${GPUMON_EARLYOOM_SPOOL_DIR:-/tmp/gpumon-earlyoom}"
STATE_DIR="${STATE_DIRECTORY:-/var/lib/gpumon-earlyoom}"
CURSOR="${STATE_DIR}/journal.cursor"

mkdir -p "$SPOOL_DIR" "$STATE_DIR"
# /tmp is world-writable: refuse a spool dir someone else pre-created (it could
# be used to feed fake kill reports to the owner).
if [ ! -O "$SPOOL_DIR" ] || [ -L "$SPOOL_DIR" ]; then
    echo "earlyoom_events: ${SPOOL_DIR} is not a directory owned by $(id -un) — refusing" >&2
    exit 1
fi
# Not world-writable on purpose: fs.protected_regular would otherwise stop the
# container's root from opening files this user created.
chmod 0755 "$SPOOL_DIR"

# --cursor-file: first run (no cursor) returns the whole earlyoom history;
# hostmon ignores events older than its max-age, so that is harmless.
lines=$(journalctl --unit=earlyoom.service --cursor-file="$CURSOR" \
            --output=short-unix --no-pager --quiet \
        | grep -E 'sending SIG[A-Z]+ to process|mem avail:' || true)

[ -n "$lines" ] || exit 0

# hostmon opens events.lock read-only and never creates it, so this user always
# owns it (a root-owned lock in this dir would lock US out).
(
    flock -w 30 9
    printf '%s\n' "$lines" >> "${SPOOL_DIR}/events.log"
) 9>>"${SPOOL_DIR}/events.lock"
