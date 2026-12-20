int_cores=$(nproc)
float_idle=$(vmstat 1 2 | tail -1 | awk '{print $15}')
printf 'cores\t%s\n' "$int_cores"
awk -v c="$int_cores" -v i="$float_idle" 'BEGIN {printf "busy_cores\t%.2f\n", c * (100 - i) / 100}'
awk '/MemAvailable/ {printf "free_memory_gb\t%.2f\n", $2 / 1048576} /MemTotal/ {printf "total_memory_gb\t%.2f\n", $2 / 1048576}' /proc/meminfo
df -Pk "$HOME" | tail -1 | awk '{printf "free_disk_gb\t%d\n", $4 / 1048576}'
printf 'now_local\t%s\n' "$(date '+%Y-%m-%d %H:%M:%S')"
for str_queue in $RQ_QUEUE_DIRS
do
    for str_ticket in "$HOME/$str_queue"/*
    do
        if [ -f "$str_ticket" ]
        then
            printf 'ticket\t%s\t%s\t%s\n' "$str_queue" "$(basename "$str_ticket")" "$(head -1 "$str_ticket")"
        fi
    done
done
if [ -n "$RQ_SLOT_ROOT" ]
then
    for str_slot in "$HOME/$RQ_SLOT_ROOT"/*
    do
        if [ -d "$str_slot/lock" ]
        then
            printf 'slot\t%s\t%s\t%s\n' "$(basename "$str_slot")" "$(head -1 "$str_slot/kind" 2>/dev/null)" "$(head -1 "$str_slot/owner" 2>/dev/null)"
        fi
    done
fi
