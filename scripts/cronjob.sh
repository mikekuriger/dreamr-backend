#!/bin/bash
# Run a cron job and report its exit status to Healthchecks.io.
#   cronjob.sh NAME command [args...]
# The ping URL is HC_<NAME> in /etc/dreamr/alerts.conf. With no URL set, the
# job just runs. A missing ping or a non-zero status raises the alert there.
name=$1
shift
conf=${DREAMR_ALERTS_CONF:-/etc/dreamr/alerts.conf}
url=$(sed -n "s|^HC_${name}=||p" "$conf" 2>/dev/null | tail -1)

"$@"
rc=$?

if [ -n "$url" ]; then
    curl -fsS -m 10 --retry 2 -o /dev/null "$url/$rc" || echo "cronjob.sh: ping for $name failed" >&2
fi
exit $rc
