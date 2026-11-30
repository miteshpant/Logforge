#!/bin/sh
# Install the Logforge Collector on a Linux host (docs/fleet.md):
#   sudo LOGFORGE_URL=https://logforge.example.com LOGFORGE_ENROLLMENT_TOKEN=lfenroll_... sh install.sh
# Needs Vector (https://vector.dev/docs/setup/installation/) and python3.
set -eu
: "${LOGFORGE_URL:?set LOGFORGE_URL}"
: "${LOGFORGE_ENROLLMENT_TOKEN:?set LOGFORGE_ENROLLMENT_TOKEN}"
here=$(cd "$(dirname "$0")" && pwd)
command -v vector >/dev/null || { echo "vector is not installed: https://vector.dev/docs/setup/installation/" >&2; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required" >&2; exit 1; }
install -m 0755 "$here/logforge_collector.py" /usr/local/bin/logforge-collector
install -m 0644 "$here/logforge-collector.service" /etc/systemd/system/logforge-collector.service
LOGFORGE_ENROLLMENT_TOKEN="$LOGFORGE_ENROLLMENT_TOKEN" /usr/local/bin/logforge-collector enroll --url "$LOGFORGE_URL" ${LOGFORGE_LABELS:-}
systemctl daemon-reload
systemctl enable --now logforge-collector
echo "Logforge Collector running; see Settings -> Fleet."
