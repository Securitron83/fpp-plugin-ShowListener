<?php
// GET /api/plugin/fpp-plugin-ShowListener/status
// Asks the listener service (on this FPP) how it is doing, server side, so the
// FPP page needs no cross-port request from the browser.
function getEndpointsfpppluginShowListener() {
	return array(
		array('method' => 'GET', 'endpoint' => 'status', 'callback' => 'fpppluginShowListenerStatus'),
	);
}

function fpppluginShowListenerStatus() {
	global $settings;
	$cfgFile = $settings['configDirectory'] . '/plugin.fpp-plugin-ShowListener';
	$cfg = file_exists($cfgFile) ? custom_parse_ini_file($cfgFile) : array();
	$port = isset($cfg['port']) ? intval($cfg['port']) : 8099;
	if ($port < 1024 || $port > 65535) $port = 8099;
	$url = "http://127.0.0.1:$port/status";
	if (!empty($cfg['listenKey'])) $url .= '?key=' . urlencode($cfg['listenKey']);

	$ctx = stream_context_create(array('http' => array('timeout' => 3)));
	$body = @file_get_contents($url, false, $ctx);
	$out = array('port' => $port, 'running' => false);
	exec('systemctl is-active fpp-showlistener 2>/dev/null', $svc);
	$out['service'] = isset($svc[0]) ? $svc[0] : 'unknown';
	if ($body !== false) {
		$j = json_decode($body, true);
		if (is_array($j)) {
			$out['running'] = true;
			$out['stream'] = isset($j['stream']) ? $j['stream'] : null;
			$out['display'] = isset($j['display']) ? $j['display'] : null;
		}
	}
	return json($out);
}
?>
