#!/data/data/com.termux/files/usr/bin/bash
# Stops the router panel server started by start.sh.
cd "$(dirname "$0")" || exit 1
if [ -f server.pid ] && kill "$(cat server.pid)" 2>/dev/null; then
  echo "Stopped."
else
  echo "Not running."
fi
rm -f server.pid
termux-wake-unlock 2>/dev/null
