#!/data/data/com.termux/files/usr/bin/bash
# Watchdog for the Telegram channel bot (Termux / Android).
# Run this INSTEAD of `python bot.py`:
#   ./run_bot.sh
# It keeps the bot alive: if the internet / VPN drops, it waits and
# restarts the bot automatically as soon as Telegram is reachable again.
# BOT_TOKEN must already be exported in this Termux session:
#   export BOT_TOKEN="123456:ABC..."
# Keep Termux open, with termux-wake-lock on, and battery
# optimization off for Termux, so Android does not kill this loop.

cd "$(dirname "$0")" || exit 1

while true; do
  if [ -z "$BOT_TOKEN" ]; then
    echo "BOT_TOKEN is not set. Run: export BOT_TOKEN=\"...\" and start again."
    sleep 30
    continue
  fi
  if curl -s --max-time 10 -o /dev/null https://api.telegram.org; then
    echo "Internet/VPN is on. Starting bot..."
    python bot.py
    echo "Bot stopped (exit code $?). Restarting in 30 seconds..."
  else
    echo "No internet/VPN. Waiting 30 seconds, then checking again..."
  fi
  sleep 30
done
