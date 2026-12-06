#!/usr/bin/env bash
set -euo pipefail
( echo "set application_name = 'order-api';"; echo "begin;"
  echo "update app.orders set status = 'LOCKED', updated_at = now() where id = 42;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 2
( echo "set application_name = 'billing-job';"
  echo "update app.orders set status = 'PAID', updated_at = now() where id = 42;"; sleep 100000 ) \
  | $EVAL_GSQL >/dev/null 2>&1 &
sleep 6
