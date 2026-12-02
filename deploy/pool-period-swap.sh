#!/usr/bin/env bash
# Install the next credit-pool period file on its start date, from a systemd timer, so the
# swap doesn't depend on a custodian session being open that day.
#   pool-period-swap.sh <dir> <expected-current-period_start> <next-file> <backup-name>
# Swaps only while the live file's top-level period_start is still the expected one, so a
# second run (or a run after a manual swap) does nothing. The next file must load with
# hamutay.credit_pool.load_credit_pool before the timer is armed.
set -euo pipefail
dir="$1" expect="$2" next="$3" backup="$4"
cd "$dir"
cur="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["period_start"])' anthropic-pool.json)"
if [ "$cur" != "$expect" ]; then
  echo "pool-period-swap: live period_start is $cur, not $expect; nothing to do"
  exit 0
fi
cp -p anthropic-pool.json "$backup"
cp -p "$next" anthropic-pool.json
echo "pool-period-swap: installed $next (was period_start $cur, kept as $backup)"
