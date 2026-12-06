#!/bin/bash
# Install the cat-pol dataset updaters as launchd jobs: the three the Mac runs.
#
#   com.catpol.dataset-updater          Sundays, plist 18:00: every weekly source but Truth Social, San Diego
#                                       County, Berkeley and Bakersfield (update_datasets.py --exclude ts sdco ber bak)
#   com.catpol.truthsocial-updater      daily, plist 17:30: Truth Social (update_datasets.py --city ts)
#   com.catpol.california-bills-updater Sundays, plist 18:30: update_california_bills.py
#
# On this Mac launchd fires 3 hours before the plist's hour in Pacific time, so these land after the cloud
# routines, which share the Claude subscription's 5-hour limit with the labelling in these jobs (CLAUDE.md).
#
# Rewritten 2026-12-05 to reproduce the installed jobs exactly (plutil -p ~/Library/LaunchAgents/com.catpol.*.plist).
# The old script still installed com.catpol.federal-bills-updater, which the cloud routine replaced on 2026-10-09
# (docs/cloud_routine.md): run again, it would have put back a second writer of federal-bills-active. It also wrote
# the logs to scripts/logs/, where they stopped in May, and took whichever python3 the calling shell found first.
#
# Run it from the main checkout: every path is taken from where this script is.
#
# Usage:
#   bash install_launchd.sh          # Install and load the three (a job already loaded is reloaded)
#   bash install_launchd.sh --remove # Unload and remove the three

set -euo pipefail

LABEL_WEEKLY="com.catpol.dataset-updater"
LABEL_DAILY_TS="com.catpol.truthsocial-updater"
LABEL_CA_BILLS="com.catpol.california-bills-updater"
# Retired: the federal bills pull is a cloud routine. Installing unloads and removes it if it is still here.
LABEL_RETIRED_FED_BILLS="com.catpol.federal-bills-updater"
AGENTS="$HOME/Library/LaunchAgents"
PLIST_WEEKLY="${AGENTS}/${LABEL_WEEKLY}.plist"
PLIST_DAILY_TS="${AGENTS}/${LABEL_DAILY_TS}.plist"
PLIST_CA_BILLS="${AGENTS}/${LABEL_CA_BILLS}.plist"
PLIST_RETIRED_FED_BILLS="${AGENTS}/${LABEL_RETIRED_FED_BILLS}.plist"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
# Outside Documents: the launchd jobs that logged to scripts/logs/ stopped launching after 2026-05-18 (exit 78).
LOG_DIR="$HOME/Library/Logs/catpol"
# The jobs run Anaconda's python3, which has the packages (pandas, datasets, cat_pol). `which python3` gives a different
# one from zsh, bash and a login shell on this Mac, so it is named; set PYTHON to use another.
PYTHON="${PYTHON:-$HOME/anaconda3/bin/python3}"

unload() {  # plist
    launchctl bootout "gui/$(id -u)" "$1" 2>/dev/null || true
    rm -f "$1"
}

if [ "${1:-}" = "--remove" ]; then
    for plist in "$PLIST_WEEKLY" "$PLIST_DAILY_TS" "$PLIST_CA_BILLS"; do
        echo "Unloading $(basename "$plist" .plist)..."
        unload "$plist"
    done
    echo "Removed all."
    exit 0
fi

if [ ! -x "$PYTHON" ]; then
    echo "No python3 at $PYTHON; set PYTHON to the interpreter the jobs should run." >&2
    exit 1
fi

mkdir -p "$LOG_DIR" "$AGENTS"

if [ -f "$PLIST_RETIRED_FED_BILLS" ]; then
    echo "Unloading the retired ${LABEL_RETIRED_FED_BILLS} (the cloud routine writes federal-bills-active)..."
    unload "$PLIST_RETIRED_FED_BILLS"
fi

# ---- Weekly job: every source but Truth Social, and those the cloud routines write ----
# San Diego County and Berkeley are the cloud's daily routines (one writer each). Bakersfield's only source,
# bakersfield.municipal.codes, answers with a bot check, which is not to be got around.

cat > "$PLIST_WEEKLY" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL_WEEKLY}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYTHON}</string>
        <string>${SCRIPT_DIR}/update_datasets.py</string>
        <string>--exclude</string>
        <string>ts</string>
        <string>sdco</string>
        <string>ber</string>
        <string>bak</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${PROJECT_DIR}</string>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Weekday</key>
        <integer>0</integer>
        <key>Hour</key>
        <integer>18</integer>
        <key>Minute</key>
        <integer>0</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/launchd.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/launchd.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin</string>
    </dict>
</dict>
</plist>
EOF

echo "Installed weekly plist at: $PLIST_WEEKLY"
echo "  Schedule: Sundays, plist 18:00 (fires about 15:00 PT)"

# ---- Daily job: Truth Social only ----

cat > "$PLIST_DAILY_TS" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL_DAILY_TS}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYTHON}</string>
        <string>${SCRIPT_DIR}/update_datasets.py</string>
        <string>--city</string>
        <string>ts</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${PROJECT_DIR}</string>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Hour</key>
        <integer>17</integer>
        <key>Minute</key>
        <integer>30</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/launchd_truthsocial.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/launchd_truthsocial.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin</string>
    </dict>
</dict>
</plist>
EOF

echo "Installed daily plist at: $PLIST_DAILY_TS"
echo "  Schedule: every day, plist 17:30 (fires about 14:30 PT)"

# ---- Sunday job: California state bills (a second copy of the cloud's daily step) ----

cat > "$PLIST_CA_BILLS" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL_CA_BILLS}</string>
    <key>ProgramArguments</key>
    <array>
        <string>${PYTHON}</string>
        <string>${SCRIPT_DIR}/update_california_bills.py</string>
    </array>
    <key>WorkingDirectory</key>
    <string>${PROJECT_DIR}</string>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Weekday</key>
        <integer>0</integer>
        <key>Hour</key>
        <integer>18</integer>
        <key>Minute</key>
        <integer>30</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>${LOG_DIR}/launchd_ca_bills.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/launchd_ca_bills.log</string>
    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>/usr/local/bin:/usr/bin:/bin</string>
    </dict>
</dict>
</plist>
EOF

echo "Installed CA bills plist at: $PLIST_CA_BILLS"
echo "  Schedule: Sundays, plist 18:30 (fires about 15:30 PT)"

# Load the three. A job already loaded is unloaded first: bootstrap refuses one that is (error 5), and with set -e
# the old script stopped at the first.
for plist in "$PLIST_WEEKLY" "$PLIST_DAILY_TS" "$PLIST_CA_BILLS"; do
    launchctl bootout "gui/$(id -u)" "$plist" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$plist"
done
echo ""
echo "All jobs loaded."
echo "  Python:  $PYTHON"
echo "  Logs:    $LOG_DIR/launchd.log (weekly), $LOG_DIR/launchd_truthsocial.log (daily TS), $LOG_DIR/launchd_ca_bills.log (Sunday)"
echo ""
echo "To test immediately:"
echo "  python update_datasets.py --dry-run --exclude ts sdco ber bak   # weekly sources"
echo "  python update_datasets.py --dry-run --city ts                   # Truth Social"
echo "To remove:  bash install_launchd.sh --remove"
