<?php
// Adds "Show Listener" under the Status/Control menu.
if ($menu == 'status') {
	printf("<li><a href='plugin.php?plugin=%s&page=listener.php'>Show Listener</a></li>\n", $plugin);
}
?>
