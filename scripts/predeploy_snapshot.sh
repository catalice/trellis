#!/usr/bin/env bash
# Before a release: a database dump that NOTHING later will overwrite.
#
# The nightly backup names its file by date, so another successful run the same
# day replaces it — it is not a release snapshot. This writes a timestamped dump
# into its own folder, outside the nightly rotation, and prints where it is.
#
#   scripts/predeploy_snapshot.sh            # -> ~/trellis-snapshots/<time>-<revision>/
#   SNAPSHOT_ROOT=/some/where scripts/predeploy_snapshot.sh
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

STAMP="$(date +%Y%m%d-%H%M%S)"
REVISION="$(git rev-parse --short HEAD 2>/dev/null || echo unknown)"
DEST="${SNAPSHOT_ROOT:-$HOME/trellis-snapshots}/$STAMP-$REVISION"
if [[ -e "$DEST" ]]; then
    echo "snapshot: $DEST already exists — refusing to overwrite it" >&2
    exit 1
fi
mkdir -p "$DEST"

DUMP="$DEST/trellis-$STAMP.sql.gz"
docker compose exec -T postgres pg_dump -U trellis trellis | gzip > "$DUMP.partial"
if ! gzip -dc "$DUMP.partial" | tail -5 | grep -q "PostgreSQL database dump complete"; then
    echo "snapshot failed: the database dump is incomplete" >&2
    rm -f "$DUMP.partial"
    exit 1
fi
mv "$DUMP.partial" "$DUMP"

{
    echo "taken:    $STAMP"
    echo "revision: $REVISION ($(git log -1 --format=%s 2>/dev/null || true))"
    echo "database: $(basename "$DUMP")"
} > "$DEST/README.txt"
chmod -R a-w "$DEST"          # a snapshot is read-only: nothing replaces it by accident

echo "snapshot: $DEST"
ls -lh "$DEST" | tail -n +2 | awk '{print "  " $5 "  " $9}'
