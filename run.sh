#!/data/data/com.termux/files/usr/bin/bash
# Запуск noxc-bot на телефоне (Termux). Перезапуск при падении.
# ВАЖНО: PATH в Termux у пользователя сломан — используем абсолютные пути.
PREFIX=/data/data/com.termux/files/usr
export PATH="$PREFIX/bin:/system/bin:/system/xbin:$PATH"
cd "$(dirname "$0")" || exit 1
$PREFIX/bin/termux-wake-lock 2>/dev/null
if [ -f .env ]; then
  set -a; . ./.env; set +a
fi
while true; do
  "$PREFIX/bin/python3" bot.py >> bot.log 2>&1
  echo "[run.sh] бот упал ($?), перезапуск через 10с…" >> bot.log
  sleep 10
done
