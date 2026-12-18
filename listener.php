<?php
// Show Listener: settings and status inside FPP. The player itself is served by
// the listener service on its own port (FPP's Content-Security-Policy would
// block audio from another port inside this page, so it opens in its own tab).
$pluginName = 'fpp-plugin-ShowListener';
$cfgFile = $settings['configDirectory'] . '/plugin.' . $pluginName;
$cfg = file_exists($cfgFile) ? custom_parse_ini_file($cfgFile) : array();
function slGet($cfg, $k, $d) { return isset($cfg[$k]) && $cfg[$k] !== '' ? $cfg[$k] : $d; }
$port = intval(slGet($cfg, 'port', 8099));
$bitrate = intval(slGet($cfg, 'bitrate', 128));
$listenKey = slGet($cfg, 'listenKey', '');
$captureTarget = slGet($cfg, 'captureTarget', '');
$defaultView = slGet($cfg, 'defaultView', '2d');
if (!in_array($defaultView, array('2d', '3d', 'none'))) $defaultView = '2d';
?>
<style>
	.slGrid { display:grid; grid-template-columns:max-content 1fr; gap:.6em 1em; align-items:center; max-width:760px; }
	.slGrid input, .slGrid select { max-width:22em; }
	.slHint { color:#888; font-size:.9em; }
	.slOk { color:#2a2; font-weight:bold; }
	.slBad { color:#c33; font-weight:bold; }
	#slUrl { font-family:monospace; font-size:1.05em; }
</style>

<div class="backdrop">
	<h2>Listen</h2>
	<p>Opens the player served by this FPP on port <b id="slPortShow"><?php echo $port; ?></b>. Works on a phone too.</p>
	<p><a id="slOpen" class="buttons btn-success" target="_blank" rel="noopener" href="#">Open listener</a>
	   <a id="slOpen2D" class="buttons" target="_blank" rel="noopener" href="#" style="display:none">Open 2D display + audio</a>
	   <a id="slOpen3D" class="buttons" target="_blank" rel="noopener" href="#" style="display:none">Open 3D display + audio</a>
	   <span id="slUrl" style="margin-left:1em"></span>
	   <button class="buttons" onclick="slCopy()">Copy link</button></p>
	<p>Service: <span id="slSvc">checking&hellip;</span></p>
	<p>Lights: <span id="slVD">checking&hellip;</span></p>
</div>

<div class="backdrop">
	<h2>Settings</h2>
	<div class="slGrid">
		<label for="slPort">Listener port</label>
		<div><input id="slPort" class="form-control" type="number" min="1024" max="65535" value="<?php echo $port; ?>">
			<span class="slHint">Its own port, so forwarding it exposes only the audio, not FPP's UI.</span></div>

		<label for="slBitrate">MP3 bitrate</label>
		<div><select id="slBitrate" class="form-select">
			<?php foreach (array(64, 96, 128, 160, 192, 256) as $b) {
				printf("<option value='%d'%s>%d kbps</option>", $b, $b == $bitrate ? ' selected' : '', $b);
			} ?>
		</select> <span class="slHint">96 is plenty over cellular; 128+ on Wi-Fi.</span></div>

		<label for="slKey">Listen key</label>
		<div><input id="slKey" class="form-control" value="<?php echo htmlspecialchars($listenKey); ?>" placeholder="(none: anyone who can reach the port)">
			<button class="buttons" onclick="slGenKey()">Generate</button>
			<div class="slHint">If set, the link needs <code>?key=&hellip;</code>. Set one before you forward the port to the internet.</div></div>

		<label for="slView">Lights view</label>
		<div><select id="slView" class="form-select">
			<?php foreach (array('2d' => '2D (FPP Virtual Display)', '3d' => '3D (FPP 3D Virtual Display)', 'none' => 'Audio only (no lights)') as $v => $t) {
				printf("<option value='%s'%s>%s</option>", $v, $v == $defaultView ? ' selected' : '', $t);
			} ?>
		</select>
			<div class="slHint">Which view the display page opens with. Viewers can still switch between 2D and 3D when both outputs are set up. If the chosen output isn't set up and enabled, the other one is used; with neither, listeners get audio only.</div></div>

		<label for="slTarget">Capture from</label>
		<div><input id="slTarget" class="form-control" value="<?php echo htmlspecialchars($captureTarget); ?>" placeholder="(FPP's default audio output)">
			<div class="slHint">Advanced: a PipeWire node name, e.g. one audio group's sink. Leave blank to hear what FPP plays.</div></div>
	</div>
	<p style="margin-top:1em"><button class="buttons btn-success" onclick="slSave()">Save</button>
	   <span id="slMsg" style="margin-left:.5em"></span></p>
</div>

<script>
var slPlugin = '<?php echo $pluginName; ?>';

function slUrl() {
	var key = $('#slKey').val().trim();
	return location.protocol.replace('https:', 'http:') + '//' + location.hostname + ':' + $('#slPort').val() + '/' +
		(key ? '?key=' + encodeURIComponent(key) : '');
}
var slAvail = { '2d': false, '3d': false };
function slShowUrl() { var u = slUrl(); $('#slOpen').attr('href', u);
	var key = $('#slKey').val().trim();
	var d = u.replace(/\/(\?.*)?$/, '/display') + '?' + (key ? 'key=' + encodeURIComponent(key) + '&' : '');
	$('#slOpen2D').attr('href', d + 'view=2d').toggle(!!slAvail['2d'] && $('#slView').val() !== 'none');
	$('#slOpen3D').attr('href', d + 'view=3d').toggle(!!slAvail['3d'] && $('#slView').val() !== 'none');
	$('#slUrl').text(u); $('#slPortShow').text($('#slPort').val()); }
function slCopy() {
	var u = slUrl();
	if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(u);
	else { var t = $('<textarea>').val(u).appendTo('body').select(); document.execCommand('copy'); t.remove(); }
	$('#slMsg').text('Link copied').css('color', 'green');
}
function slGenKey() {
	var a = new Uint8Array(9); (window.crypto || window.msCrypto).getRandomValues(a);
	$('#slKey').val(Array.from(a, function (b) { return ('0' + b.toString(36)).slice(-2); }).join('').slice(0, 12));
	slShowUrl();
}
function slSet(k, v) {
	return $.ajax({ url: '/api/plugin/' + slPlugin + '/settings/' + k, type: 'POST', contentType: 'text/plain', data: String(v) });
}
function slSave() {
	var port = parseInt($('#slPort').val(), 10);
	if (!(port >= 1024 && port <= 65535)) { $('#slMsg').text('Port must be 1024-65535').css('color', 'red'); return; }
	var key = $('#slKey').val().trim();
	if (/[^A-Za-z0-9_-]/.test(key)) { $('#slMsg').text('Key: letters, numbers, - and _ only').css('color', 'red'); return; }
	var target = $('#slTarget').val().trim();
	if (/[^A-Za-z0-9_.:-]/.test(target)) { $('#slMsg').text('Capture node name has odd characters').css('color', 'red'); return; }
	$.when(slSet('port', port), slSet('bitrate', $('#slBitrate').val()), slSet('listenKey', key), slSet('captureTarget', target),
	       slSet('defaultView', $('#slView').val()))
		.done(function () { $('#slMsg').text('Saved. The listener restarts in a few seconds.').css('color', 'green'); slShowUrl(); setTimeout(slStatus, 5000); })
		.fail(function () { $('#slMsg').text('Save failed').css('color', 'red'); });
}
function slStatus() {
	$.get('/api/plugin/' + slPlugin + '/status').done(function (s) {
		if (s.running) {
			var st = s.stream || {};
			$('#slSvc').html('<span class="slOk">running</span> on port ' + s.port + ' &middot; ' + (st.listeners || 0) + ' listening' +
				(st.encoderRunning ? ' &middot; encoder on' : ' &middot; encoder idle (starts when someone listens)') +
				(s.display && s.display.viewers ? ' &middot; ' + s.display.viewers + ' watching the display' : '') +
				(st.lastError ? ' &middot; <span class="slBad">' + $('<div>').text(st.lastError).html() + '</span>' : ''));
		} else {
			$('#slSvc').html('<span class="slBad">not answering</span> (service: ' + $('<div>').text(s.service).html() +
				'). Check Logs &rarr; plugin-' + slPlugin + '.log');
		}
		slShowVD(s.display);
	}).fail(function () { $('#slSvc').html('<span class="slBad">status unavailable</span>'); });
}
function slShowVD(d) {
	if (!d || !d.outputs) { $('#slVD').text('unknown (service not answering)'); return; }
	slAvail = d.available || {};
	var names = { '2d': 'HTTP Virtual Display', '3d': 'HTTP Virtual Display 3D' };
	var parts = ['2d', '3d'].map(function (v) {
		var o = d.outputs[v] || {}, f = (d.feeds || {})[v] || {};
		var st = slAvail[v] ? '<span class="slOk">ready</span>' :
			(!o.configured ? 'not set up' : (!o.enabled ? '<span class="slBad">disabled</span>' : '<span class="slBad">no layout (virtualdisplaymap)</span>'));
		if (f.error) st += ' &middot; <span class="slBad">' + $('<div>').text(f.error).html() + '</span>';
		return v.toUpperCase() + ' (' + names[v] + '): ' + st;
	});
	var none = !slAvail['2d'] && !slAvail['3d'];
	$('#slVD').html(parts.join(' &middot; ') + (none || d['default'] === 'none' ? ' &rarr; <b>listeners get audio only</b>' :
		' &rarr; opens in <b>' + d['default'].toUpperCase() + '</b>') +
		(none ? '<div class="slHint">To show lights, add an HTTP Virtual Display (2D) and/or HTTP Virtual Display 3D output under Input/Output Setup &rarr; Channel Outputs &rarr; Other, enable it, and upload the layout from xLights.</div>' : ''));
	slShowUrl();
}
$('#slView').on('change', slShowUrl);
$('#slPort, #slKey').on('input', slShowUrl);
slShowUrl();
slStatus();
setInterval(slStatus, 5000);
</script>
