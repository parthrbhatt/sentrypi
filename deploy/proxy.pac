// A proxy auto-config (PAC) file for devices on the home network.
// Devices find the Pi as sentrypi.local. A device that can't look up .local names (many
// Android devices) needs a copy with the Pi's reserved address, such as 192.168.4.2, instead:
// without it, it goes DIRECT and nothing is filtered.
// DIRECT after the proxy is used only when the Pi can't be reached, so a Pi that is off
// doesn't cut the device off from the internet. A site SentryPi blocks stays blocked.
function FindProxyForURL(url, host) {
  // Names on the home network and LAN addresses go straight there.
  if (isPlainHostName(host) || shExpMatch(host, "*.local") || shExpMatch(host, "192.168.*")) {
    return "DIRECT";
  }
  return "PROXY sentrypi.local:3128; DIRECT";
}
