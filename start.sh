#!/data/data/com.termux/files/usr/bin/bash
# Starts the router panel (if not already running) and opens it in the browser.
# Usage: start.sh [--no-open]
cd "$(dirname "$0")" || exit 1
PORT=$(python -c 'import json; print(json.load(open("config.json")).get("listen_port", 8088))')
URL="http://127.0.0.1:$PORT/"

termux-wake-lock 2>/dev/null   # keeps Android from pausing the server in the background

if ! curl -s -o /dev/null --max-time 1 "$URL"; then
  setsid nohup python server.py > server.log 2>&1 < /dev/null &
  echo $! > server.pid
  for _ in 1 2 3 4 5 6 7 8; do
    sleep 0.5
    curl -s -o /dev/null --max-time 1 "$URL" && break
  done
fi

if curl -s -o /dev/null --max-time 1 "$URL"; then
  echo "Router panel running at $URL"
  LAN=$(python -c 'import server; print(server.lan_ip() or "")' 2>/dev/null)
  [ -n "$LAN" ] && echo "From other devices on the Wi-Fi: http://$LAN:$PORT/"
  [ "$1" = "--no-open" ] || termux-open-url "$URL" 2>/dev/null || echo "Open $URL in your browser."
else
  echo "Server failed to start. Last log lines:"
  tail -20 server.log
fi
