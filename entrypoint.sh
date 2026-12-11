#!/bin/sh
set -e

# Fix ownership of mounted volumes at startup. This handles two cases:
#   1. An existing volume previously created when the container ran as root
#   2. A host bind-mount for /downloads whose UID doesn't match the app user
#
# This script runs as root, fixes permissions, then drops to the castcharm
# user (uid 1000) before exec'ing the application.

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

# Update the castcharm group and user.
groupmod -o -g "$PGID" castcharm
usermod -o -u "$PUID" -g "$PGID" castcharm

# Fix ownership of mounted volumes.
chown -R "$PUID:$PGID" /data /downloads 2>/dev/null || true

# Drop privileges and start the application.
exec gosu "$PUID:$PGID" "$@"
