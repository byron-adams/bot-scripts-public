#!/usr/bin/env bash
# Runs every script twice and logs wall time. Safe: read-only, uses temp state for xai check, temp copy for manual hash mutation test.
cd "$(dirname "$0")"; mkdir -p test-logs; L=test-logs/run_tests_$(date +%Y%m%d-%H%M%S).log
t(){ local s=$(date +%s%N); "$@" >/dev/null 2>&1; local rc=$?; echo "$(( ($(date +%s%N)-s)/1000000 ))ms rc=$rc :: $*"; }
{
echo "== $(date)"
for i in 1 2; do t python3 brief_fetch.py --json; done
rm -f /tmp/xai_t.json; t python3 xai_news_check.py --state /tmp/xai_t.json --seed; t python3 xai_news_check.py --state /tmp/xai_t.json
for i in 1 2; do t python3 manual_hash_check.py; done
for i in 1 2; do t python3 site_heartbeat.py; done
} | tee "$L"
