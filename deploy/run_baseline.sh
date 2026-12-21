#!/usr/bin/env bash
# Builds baselines in the background: the job survives closing the SSH session and logs to logs/.
# The last line of the log says whether it finished successfully.
#
#   ./run_baseline.sh                                   every site, both seasons
#   ./run_baseline.sh --site budongo kalinzu            only these sites
#   ./run_baseline.sh --season dry --index EVI NBR      any option of `envwatch baseline`
#   ./run_baseline.sh --force                           rebuild baselines that already exist
#
# Follow: tail -f logs/baseline.log      Stop: docker stop envwatch-baseline
set -u

dir="$(cd "$(dirname "$0")" && pwd)" || exit 1
cd "$dir" || exit 1
container=envwatch-baseline
lock=/tmp/envwatch.lock          # the same lock as the monthly cron run, so the two never overlap

# ---- the background part: run the job, then record how it ended
if [ "${1:-}" = "--_job" ]; then
    shift
    echo "$(date '+%F %T %z') baseline started: envwatch baseline $*"
    awake=()
    command -v caffeinate >/dev/null && awake=(caffeinate -i)     # macOS: do not sleep meanwhile
    ${awake[@]+"${awake[@]}"} docker compose run --rm -T --name "$container" -e PYTHONUNBUFFERED=1 \
        envwatch baseline "$@"
    rc=$?
    if [ "$rc" -eq 0 ]; then
        echo "$(date '+%F %T %z') baseline FINISHED SUCCESSFULLY"
    else
        echo "$(date '+%F %T %z') baseline FAILED (exit code $rc)"
    fi
    exit "$rc"
fi

# ---- the foreground part: check, then start it detached
case "${1:-}" in
    -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
esac
command -v docker >/dev/null || { echo "docker is not installed or not on PATH" >&2; exit 1; }
docker info >/dev/null 2>&1 || {
    echo "Cannot reach Docker. If it says permission denied, run this script with sudo, or let your user use Docker:" >&2
    echo "  sudo usermod -aG docker \$USER      (then log out and in again)" >&2
    exit 1
}
[ -f docker-compose.yml ] && [ -f .env ] || { echo "docker-compose.yml and .env must be in $dir" >&2; exit 1; }
if [ -n "$(docker ps -q --filter "name=^${container}\$")" ]; then
    echo "A baseline is already running. Follow it: tail -f $dir/logs/baseline.log" >&2
    exit 1
fi
if command -v flock >/dev/null; then
    exec 9>>"$lock" || {
        echo "Cannot open $lock (owned by another user?). Start jobs always the same way, with sudo or without." >&2
        echo "If no envwatch job is running: sudo rm $lock, then start again." >&2
        exit 1
    }
    flock -n 9 || { echo "Another envwatch run holds $lock. Try again when it has finished." >&2; exit 1; }
fi                               # the background job inherits the lock and holds it until it ends

mkdir -p logs || exit 1
log="logs/baseline-$(date '+%Y%m%d-%H%M%S').log"
ln -sfn "$(basename "$log")" logs/baseline.log     # always the newest
detach=()
command -v setsid >/dev/null && detach=(setsid)
nohup ${detach[@]+"${detach[@]}"} bash "$dir/run_baseline.sh" --_job "$@" > "$log" 2>&1 < /dev/null &

echo "Baseline started in the background; you can close this session."
echo "  Log:    tail -f $dir/$log"
echo "  Result: tail -n 1 $dir/$log"
echo "  Stop:   docker stop $container"
