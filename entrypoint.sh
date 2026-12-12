#!/bin/sh
set -e

# Runs as root just long enough to fix ownership of the mounted volumes, then
# runs the app as PUID:PGID (default 1000:1000) so it never runs as root.
# Ownership is fixed for two cases:
#   1. An existing volume previously created when the container ran as root
#   2. A host bind-mount for /downloads whose UID doesn't match the app user

# Use supplied IDs, defaulting independently to 1000.
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

# Validate IDs.
case "$PUID" in
    ''|*[!0-9]*) echo "Error: PUID must be numeric" >&2; exit 1 ;;
esac

case "$PGID" in
    ''|*[!0-9]*) echo "Error: PGID must be numeric" >&2; exit 1 ;;
esac

# Never root: that would undo the point of dropping privileges. Compared as
# numbers, so "000" is caught too.
if [ "$PUID" -eq 0 ] || [ "$PGID" -eq 0 ]; then
    echo "Error: PUID and PGID can't be 0 (root)" >&2; exit 1
fi

# Point the castcharm user and group at those IDs, if they aren't already.
if [ "$(id -g castcharm)" != "$PGID" ]; then
    groupmod -o -g "$PGID" castcharm
fi
if [ "$(id -u castcharm)" != "$PUID" ] || [ "$(id -g castcharm)" != "$PGID" ]; then
    usermod -o -u "$PUID" -g "$PGID" castcharm
fi

# Fix ownership of mounted volumes.
chown -R "$PUID:$PGID" /data /downloads 2>/dev/null || true

# Drop privileges and start the application.
exec gosu "$PUID:$PGID" "$@"
