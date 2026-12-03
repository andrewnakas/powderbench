#!/usr/bin/env bash
# The loop behind keeper.yml: see that file for why this exists.
set -uo pipefail
LOOP_MIN="${LOOP_MINUTES:-325}"
SLEEP_S="${SLEEP_SECONDS:-300}"
BASELINE_EVERY_S="${BASELINE_EVERY_SECONDS:-1800}"
OPEN_EVERY_S="${OPEN_EVERY_SECONDS:-3600}"
end=$(( $(date +%s) + LOOP_MIN * 60 ))
last_baselines=0
last_open=0

# UTC slot start (HHMM) and the hemisphere scraped then; a slot can still be
# started up to 3 h late (the morning reports it reads are still the newest)
SLOTS="1300:S 1630:N 2030:all"
SLOT_GRACE_MIN=180

# Scoring: resolve.yml's 16:00 cron is dropped too (the 11-30 one fired 12-01 06:29,
# the 12-01 one 12-02 13:36), which held every leaderboard a day behind. From 16:10 UTC
# on, start it here if no resolve run has been created since 16:00 today.
RESOLVE_AFTER="1610"

scrape_started() {  # scrape_started <hemisphere> <slot start, ISO UTC>
  gh run list -w scrape-resorts.yml --created ">=$2" -L 20 --json displayTitle \
    -q "[.[] | select(.displayTitle | endswith(\"[$1]\"))] | length" 2>/dev/null
}

while :; do
  now=$(date +%s)
  if [ $(( now - last_baselines )) -ge "$BASELINE_EVERY_S" ]; then
    gh workflow run baselines.yml -f league=due && last_baselines=$now && echo "$(date -u +%H:%MZ) baselines dispatched"
  fi
  if [ $(( now - last_open )) -ge "$OPEN_EVERY_S" ]; then
    # a round whose scheduled open was dropped or cancelled gets opened here
    gh workflow run open-round.yml -f league=missing && last_open=$now && echo "$(date -u +%H:%MZ) open-round [missing] dispatched"
  fi
  today=$(date -u +%Y-%m-%d)
  for slot in $SLOTS; do
    hhmm=${slot%%:*}; hemi=${slot##*:}
    start_iso="${today}T${hhmm:0:2}:${hhmm:2:2}:00Z"
    start=$(date -u -d "$start_iso" +%s)
    [ "$now" -ge "$start" ] && [ "$now" -lt $(( start + SLOT_GRACE_MIN * 60 )) ] || continue
    n=$(scrape_started "$hemi" "$start_iso")
    if [ "${n:-}" = "0" ]; then  # an API error leaves n empty: try again next pass rather than scrape twice
      gh workflow run scrape-resorts.yml -f hemisphere="$hemi" && echo "$(date -u +%H:%MZ) scrape [$hemi] dispatched"
      sleep 20  # let the run appear in the listing before the next pass
    fi
  done
  r_iso="${today}T${RESOLVE_AFTER:0:2}:${RESOLVE_AFTER:2:2}:00Z"
  if [ "$now" -ge "$(date -u -d "$r_iso" +%s)" ]; then
    n=$(gh run list -w resolve.yml --created ">=${today}T16:00:00Z" -L 5 --json databaseId -q 'length' 2>/dev/null)
    if [ "${n:-}" = "0" ]; then  # empty = API error: try again next pass
      gh workflow run resolve.yml && echo "$(date -u +%H:%MZ) resolve dispatched"
      sleep 20  # let the run appear in the listing before the next pass
    fi
  fi
  [ $(( $(date +%s) + SLEEP_S )) -ge "$end" ] && break
  sleep "$SLEEP_S"
done
