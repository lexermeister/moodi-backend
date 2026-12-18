#!/bin/sh
set -eu

: "${RAILWAY_VOLUME_MOUNT_PATH:?Attach the private volume}"
: "${PRIVATE_DATA_DIR:?Set the private data directory}"
test "$PRIVATE_DATA_DIR" = "$RAILWAY_VOLUME_MOUNT_PATH/moodi"
test -d "$RAILWAY_VOLUME_MOUNT_PATH"
mkdir -p "$PRIVATE_DATA_DIR"
chmod 700 "$PRIVATE_DATA_DIR"

exec uvicorn app.main:create_private_app --factory --workers 1 --host 0.0.0.0 --port "${PORT:-8000}" --no-access-log
