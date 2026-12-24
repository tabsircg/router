#!/data/data/com.termux/files/usr/bin/bash
# Waits for the phone to join the router's Wi-Fi, finds the router, and saves
# its public (no-login) pages so the router model and API can be identified.
# Read-only: sends GET requests only, never logs in or changes anything.
# Exits when the capture is done AND internet is back, or after 15 minutes.

OUT="$HOME/router-tool/capture"
mkdir -p "$OUT"
LOG="$OUT/log.txt"
: > "$LOG"
deadline=$((SECONDS + 900))
router=""
captured=0

wifi_ip() {
  ifconfig wlan0 2>/dev/null | grep -oE 'inet [0-9.]+' | cut -d' ' -f2
}

find_router() {
  local wip base ip
  wip=$(wifi_ip)
  [ -z "$wip" ] && return 1
  base=${wip%.*}
  for ip in "$base.1" "$base.254" 192.168.8.1 192.168.0.1 192.168.1.1 \
            192.168.100.1 192.168.32.1 10.0.0.1; do
    if [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://$ip/")" != "000" ]; then
      router=$ip
      return 0
    fi
  done
  return 1
}

capture() {
  local ip=$1 p name
  curl -s -i -L --max-time 6 "http://$ip/" > "$OUT/root.html" 2>&1
  grep -oiE '(src|href)="[^"]+\.(js|html)[^"]*"' "$OUT/root.html" | head -60 > "$OUT/linked-files.txt"

  # Huawei-style API (many 4G/5G CPEs)
  for p in /api/device/basic_information /api/webserver/SesTokInfo \
           /api/monitoring/status /api/net/current-plmn /api/device/signal \
           /api/net/net-mode /api/dialup/profiles; do
    name=$(echo "$p" | tr '/' '_')
    curl -s --max-time 4 "http://$ip$p" > "$OUT/huawei$name.xml" 2>&1
  done

  # ZTE-style API (MC801A, MC888, MF286 etc.)
  curl -s --max-time 4 -H "Referer: http://$ip/index.html" \
    "http://$ip/goform/goform_get_cmd_process?isTest=false&multi_data=1&cmd=wa_inner_version%2Ccr_version%2Chardware_version%2Cnetwork_type%2Cnetwork_provider%2Cmodem_main_state%2Cppp_status%2Clte_band%2Cnr5g_action_band%2Clte_rsrp%2Clte_snr%2Clte_band_lock%2Cnr5g_band_lock" \
    > "$OUT/zte.json" 2>&1

  # Netgear / Sierra style
  curl -s --max-time 4 "http://$ip/api/model.json" > "$OUT/model.json" 2>&1
}

echo "$(date +%T) started, waiting for Wi-Fi" >> "$LOG"
while [ $SECONDS -lt $deadline ]; do
  inet=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://connectivitycheck.gstatic.com/generate_204)
  [ "$inet" = "204" ] && inet_s="yes" || inet_s="no"

  if [ $captured -eq 0 ] && find_router; then
    capture "$router"
    captured=1
    echo "$(date +%T) CAPTURED router=$router internet_at_same_time=$inet_s" >> "$LOG"
  fi

  echo "$(date +%T) wifi_ip=$(wifi_ip || true) router=${router:-not-reachable} internet=$inet_s" >> "$LOG"

  if [ $captured -eq 1 ] && [ "$inet_s" = "yes" ]; then
    echo "$(date +%T) done" >> "$LOG"
    exit 0
  fi
  sleep 3
done
echo "$(date +%T) timeout (captured=$captured)" >> "$LOG"
