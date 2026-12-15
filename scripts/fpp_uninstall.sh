#!/bin/bash
# Show Listener uninstall: stops and removes the service. Safe to run twice.
systemctl disable --now fpp-showlistener.service 2> /dev/null || true
rm -f /etc/systemd/system/fpp-showlistener.service
systemctl daemon-reload 2> /dev/null || true
# Settings in config/plugin.fpp-plugin-ShowListener are kept on reinstall
# (FPP_PLUGIN_REINSTALL=1) and removed on a real uninstall.
if [ "${FPP_PLUGIN_REINSTALL:-0}" != "1" ]; then
	: "${MEDIADIR:=/home/fpp/media}"
	rm -f "${MEDIADIR}/config/plugin.fpp-plugin-ShowListener"
fi
exit 0
