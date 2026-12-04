#!/bin/sh
set -e
# The server folder lives on the app's data volume, so worlds, jars, mods
# and backups survive app updates.
mkdir -p /data/server /data/backups /data/trash
# First-run hint when the folder is still empty.
if [ ! -f /data/server/server.jar ] && [ ! -f /data/server/README.txt ]; then
  cp /app/server-readme.txt /data/server/README.txt
fi
exec uvicorn backend.app:app --host 0.0.0.0 --port "${PORT:-8000}"
