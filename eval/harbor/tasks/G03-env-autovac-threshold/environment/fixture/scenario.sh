#!/usr/bin/env bash
set -euo pipefail
echo "select count(*) from app.orders;" | $EVAL_GSQL >/dev/null 2>&1 || true
