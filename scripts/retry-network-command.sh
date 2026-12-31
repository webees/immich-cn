#!/usr/bin/env bash
set -euo pipefail

max_attempts=3
base_delay="${NETWORK_RETRY_BASE_DELAY_SECONDS:-${DOCKER_RETRY_BASE_DELAY_SECONDS:-5}}"
if ! [[ "$base_delay" =~ ^[0-9]+$ ]]; then
  echo "重试间隔必须是非负整数秒" >&2
  exit 2
fi

tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT
attempt=1

while true; do
  stdout_file="$tmp_dir/stdout"
  stderr_file="$tmp_dir/stderr"
  if "$@" >"$stdout_file" 2>"$stderr_file"; then
    [ ! -s "$stderr_file" ] || cat "$stderr_file" >&2
    cat "$stdout_file"
    exit 0
  else
    status=$?
  fi

  [ ! -s "$stderr_file" ] || cat "$stderr_file" >&2
  if grep -Eqi 'unauthorized|authentication required|forbidden|access denied' "$stderr_file" || ! grep -Eqi \
    '((^|[^[:alnum:]])(429|50[0234])([^[:alnum:]]|$)|too[[:space:]]*many[[:space:]]*requests|bad gateway|gateway timeout|service unavailable|timed out|timeout|connection reset|temporary failure|temporarily unavailable)' \
    "$stderr_file"; then
    exit "$status"
  fi
  if [ "$attempt" -ge "$max_attempts" ]; then
    echo "${1} 连续失败 ${max_attempts} 次" >&2
    exit "$status"
  fi

  delay=$((base_delay * (1 << (attempt - 1))))
  echo "::warning::${1} 瞬时网络错误，${delay} 秒后重试（${attempt}/${max_attempts}）" >&2
  sleep "$delay"
  attempt=$((attempt + 1))
done
