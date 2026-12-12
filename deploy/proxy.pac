// A proxy auto-config (PAC) file for devices on the home network.
// Change 192.168.4.2 to the Pi's address.
// DIRECT after the proxy is used only when the Pi can't be reached, so a Pi that is off
// doesn't cut the device off from the internet. A site SentryPi blocks stays blocked.
function FindProxyForURL(url, host) {
  // Names on the home network and LAN addresses go straight there.
  if (isPlainHostName(host) || shExpMatch(host, "*.local") || shExpMatch(host, "192.168.*")) {
    return "DIRECT";
  }
  return "PROXY 192.168.4.2:3128; DIRECT";
}
