#!/bin/sh
# Пуска приложението с потребителя PUID:PGID (същия като на Lidarr / собственика на музиката),
# за да могат файловете след това да се местят от другите контейнери.
set -e
PUID="${PUID:-${RUN_UID:-1000}}"
PGID="${PGID:-${RUN_GID:-1000}}"
mkdir -p "$DATA_DIR"
chown "$PUID:$PGID" "$DATA_DIR" 2>/dev/null || true
echo "music-fixer $(python -c 'import app; print(app.__version__)') · потребител $PUID:$PGID · музика: $MUSIC_DIR"
exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups env HOME=/tmp \
  uvicorn app.web:app --host 0.0.0.0 --port "${PORT:-8095}"
