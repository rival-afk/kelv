#!/data/data/com.termux/files/usr/bin/bash
# kelv watchdog: каждые 5 минут проверяет код и процесс бота.
# Если код изменился или бот/run.sh не живы — перезапускает бота.
PREFIX=/data/data/com.termux/files/usr
export PATH="$PREFIX/bin:/system/bin:/system/xbin:$PATH"
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR" || exit 1
LOG="$DIR/watchdog.log"
INTERVAL="${KELV_WATCH_INTERVAL:-300}"
PIDFILE="$DIR/.watchdog-run.pid"
SUMFILE="$DIR/.code.sum"

log(){ printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$LOG"; }

code_sum(){
    "$PREFIX/bin/md5sum" bot.py banners.py 2>/dev/null | md5sum | cut -d' ' -f1
}

# Ищем только процессы с cwd = каталог бота, чтобы не трогать чужих ботов.
bot_pids(){
    for p in $(ps -A -o pid,args 2>/dev/null | awk '$2 ~ /python3$/ && $3 ~ /bot[.]py$/ {print $1}'); do
        [ "$(readlink "/proc/$p/cwd" 2>/dev/null)" = "$DIR" ] && echo "$p"
    done
}

runner_pids(){
    for p in $(ps -A -o pid,args 2>/dev/null | awk '$2 ~ /bash$/ && $3 ~ /run[.]sh$/ {print $1}'); do
        [ "$(readlink "/proc/$p/cwd" 2>/dev/null)" = "$DIR" ] && echo "$p"
    done
}

count(){ echo "$#" ; }

stop_bot(){
    local pids="$(bot_pids) $(runner_pids)"
    for p in $pids; do kill "$p" 2>/dev/null; done
    sleep 2
    pids="$(bot_pids) $(runner_pids)"
    for p in $pids; do kill -9 "$p" 2>/dev/null; done
    sleep 1
}

start_bot(){
    nohup ./run.sh >> "$LOG" 2>&1 &
    echo $! > "$PIDFILE"
}

log "watchdog старт: interval=${INTERVAL}s dir=$DIR"
while true; do
    sum="$(code_sum)"
    old="$(cat "$SUMFILE" 2>/dev/null)"
    [ -z "$old" ] && { echo "$sum" > "$SUMFILE"; old="$sum"; }
    bots="$(bot_pids)"
    runners="$(runner_pids)"
    reason=""
    if [ "$sum" != "$old" ]; then reason="код изменился"
    elif [ -z "$runners" ]; then reason="run.sh не жив"
    elif [ -z "$bots" ]; then reason="bot.py не жив"
    fi
    if [ -n "$reason" ]; then
        log "перезапуск: $reason"
        stop_bot
        echo "$sum" > "$SUMFILE"
        start_bot
        log "запущено: run.sh pid $(cat "$PIDFILE")"
    fi
    sleep "$INTERVAL"
done
