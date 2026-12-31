#!/bin/sh
set -e

PUID=${PUID:-1000}
PGID=${PGID:-1000}
UMASK=${UMASK:-002}
umask $UMASK

echo "───────────────────────────────────"
echo "  Comicarr Docker Entrypoint"
echo "───────────────────────────────────"
echo "  PUID:  ${PUID}"
echo "  PGID:  ${PGID}"
echo "  UMASK: ${UMASK}"
echo "  TZ:    ${TZ:-not set}"
if [ -n "${COMICARR_LOG_LEVEL}" ]; then
    echo "  LOG:   level ${COMICARR_LOG_LEVEL} (COMICARR_LOG_LEVEL)"
else
    echo "  LOG:   level from Settings; set COMICARR_LOG_LEVEL to 0, 1 or 2 to override"
fi
echo "───────────────────────────────────"

# Create group — use existing group if GID is already taken
if ! getent group comicarr >/dev/null 2>&1; then
    groupadd -g "${PGID}" comicarr 2>/dev/null || true
fi
# Resolve the actual group name for this GID (may be 'users' on Synology)
GROUPNAME=$(getent group "${PGID}" | cut -d: -f1)
GROUPNAME=${GROUPNAME:-comicarr}

# Create or update user
if ! getent passwd comicarr >/dev/null 2>&1; then
    # -o: the id may belong to an account of the image, such as 0 or 33
    useradd -o -u "${PUID}" -g "${GROUPNAME}" -d /opt/comicarr -s /bin/sh comicarr
else
    usermod -u "${PUID}" -g "${GROUPNAME}" comicarr 2>/dev/null || true
fi

# Handle timezone
if [ -n "${TZ}" ] && [ -f "/usr/share/zoneinfo/${TZ}" ]; then
    ln -sf "/usr/share/zoneinfo/${TZ}" /etc/localtime
    echo "${TZ}" > /etc/timezone
fi

# Ensure config directory structure exists. A share that refuses root lets the
# app user do it.
DATA=/config/comicarr
OWNER="comicarr:${GROUPNAME}"
mkdir -p "${DATA}" 2>/dev/null || gosu comicarr mkdir -p "${DATA}"

# Set ownership on the top level (non-recursive). A network share or a
# read-only mount may refuse this; the check below says when that matters.
chown "${OWNER}" /config "${DATA}" 2>/dev/null || true

# Recursive ownership only on subdirs that need it (e.g. logs)
if [ -d "${DATA}/logs" ]; then
    chown -R "${OWNER}" "${DATA}/logs" 2>/dev/null || true
fi

# After a change of PUID the private files (config.ini, .secure) still belong
# to the old id, and the app cannot start. Hand over the files at the top and
# the folders that Comicarr makes itself, once. Any other folder, and what is
# mounted below, is left alone. config.ini comes last, so a stop half-way is
# made up for at the next start.
foreign() { [ -n "$(find "$@" -maxdepth 0 ! -uid "${PUID}" 2>/dev/null)" ]; }
if foreign "${DATA}/config.ini" "${DATA}/.secure" "${DATA}/comicarr.db" && ! foreign "${DATA}"; then
    echo "Handing the files in ${DATA} over to ${PUID}:${PGID}"
    find "${DATA}" -mindepth 1 -xdev -regextype posix-extended -path "${DATA}/config.ini" -o \
        -type d ! -regex "${DATA}/(\.secure|cache|backups?|chat_attachments|waiting_notifications)(/.*)?" -prune -o \
        -exec chown -h "${OWNER}" {} + 2>/dev/null || true
    chown -h "${OWNER}" "${DATA}/config.ini" 2>/dev/null || true
fi

for path in "${DATA}" "${DATA}/config.ini" "${DATA}/.secure" "${DATA}/comicarr.db"; do
    if [ -e "${path}" ] && ! gosu comicarr test -w "${path}" 2>/dev/null; then
        echo "WARNING: ${path} is not writable by comicarr (PUID=${PUID}/PGID=${PGID}). Comicarr may not start."
        echo "         This container was not allowed to change that. Make the folder mounted at /config"
        echo "         writable on the host, for example: sudo chown -R ${PUID}:${PGID} <that folder>"
        break
    fi
done

# Verify write access to media volumes (warn only, do NOT chown)
for dir in /comics /downloads /manga; do
    if [ -d "$dir" ]; then
        if ! gosu comicarr test -w "$dir" 2>/dev/null; then
            echo "WARNING: ${dir} is not writable by comicarr (PUID=${PUID}/PGID=${PGID}). Fix host permissions."
        fi
    fi
done

# Drop privileges and exec the application.
#
# No verbosity argument here, deliberately: a startup argument outranks both
# COMICARR_LOG_LEVEL and the level saved in Settings, so hardcoding one takes
# the dial away from the operator entirely. That is #610 — the image passed
# --quiet, and no amount of configuration could raise the level past it.
# gosu execs in place and keeps the environment, so COMICARR_LOG_LEVEL reaches
# the app from here.
exec gosu comicarr python /opt/comicarr/Comicarr.py \
    --nolaunch --datadir /config/comicarr "$@"
