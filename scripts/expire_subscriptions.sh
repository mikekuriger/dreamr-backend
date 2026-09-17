#!/bin/bash

# Flip lapsed subscriptions (status active/trial/grace_period, end_date
# already passed) to status='expired'.
#
# This is a backstop for the admin panel only - it doesn't change who
# actually has pro access, since SubscriptionService.get_user_subscription_
# status() already checks end_date directly regardless of what `status`
# says. This just keeps the status label accurate for anyone reading the
# DB or admin panel. Real-time updates are supposed to come from Apple/
# Google's server notification webhooks; this catches anything they miss
# (a missed delivery, a subscription with no real store transaction behind
# it, etc.) - see apple_notifications.py.
#
# Run via cron, e.g. hourly (this is just a backstop, so there's no need to
# run it more often than that):
#   0 * * * * /home/mk7193/dreamr/scripts/expire_subscriptions.sh >> /var/log/dreamr/expire_subscriptions.log 2>&1

LOG_PREFIX="[expire_subscriptions $(date '+%Y-%m-%d %H:%M:%S')]"

count=$(mysql -u root -ppay4mysql dreamr -N -e "
  SELECT COUNT(*) FROM user_subscriptions
  WHERE status IN ('active','trial','grace_period')
    AND end_date IS NOT NULL
    AND end_date <= NOW();
")

if [ "$count" -eq 0 ]; then
  echo "$LOG_PREFIX No lapsed subscriptions found."
  exit 0
fi

echo "$LOG_PREFIX Expiring $count lapsed subscription(s)."

mysql -u root -ppay4mysql dreamr -e "
  UPDATE user_subscriptions
  SET status = 'expired'
  WHERE status IN ('active','trial','grace_period')
    AND end_date IS NOT NULL
    AND end_date <= NOW();
"

echo "$LOG_PREFIX Done."
