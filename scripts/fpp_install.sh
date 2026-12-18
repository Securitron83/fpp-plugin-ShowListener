#!/bin/bash
set -e
# Show Listener install: (re)writes and starts the fpp-showlistener service.
# Safe to run more than once. Runs as root (no sudo needed).
: "${FPPDIR:=/opt/fpp}"
. "${FPPDIR}/scripts/common"

PLUGINDIR_SELF="$(cd "$(dirname "$0")/.." && pwd)"
LOG="${LOGDIR}/plugin-fpp-plugin-ShowListener.log"
UNIT=/etc/systemd/system/fpp-showlistener.service

echo "$(date '+%Y-%m-%d %H:%M:%S') installing from ${PLUGINDIR_SELF}" >> "$LOG"

for tool in python3 gst-launch-1.0; do
	if ! command -v "$tool" > /dev/null; then
		echo "Show Listener needs $tool, which this FPP does not have (FPP 10 or newer is required)."
		exit 1
	fi
done
if ! gst-inspect-1.0 lamemp3enc > /dev/null 2>&1 || ! gst-inspect-1.0 pipewiresrc > /dev/null 2>&1; then
	echo "Warning: GStreamer's lamemp3enc or pipewiresrc element is missing; the stream will not start." | tee -a "$LOG"
fi

chmod +x "${PLUGINDIR_SELF}/listener.py"

cat > "$UNIT" <<UNITEOF
[Unit]
Description=FPP Show Listener (browser audio stream)
After=network-online.target fpp-pipewire.service

[Service]
Type=simple
Environment=MEDIADIR=${MEDIADIR}
Environment=LOGDIR=${LOGDIR}
ExecStart=/usr/bin/python3 ${PLUGINDIR_SELF}/listener.py
Restart=always
RestartSec=2
Nice=5

[Install]
WantedBy=multi-user.target
UNITEOF

systemctl daemon-reload
systemctl enable fpp-showlistener.service > /dev/null 2>&1
systemctl restart fpp-showlistener.service
echo "Show Listener installed. Open Status/Control > Show Listener."
exit 0
