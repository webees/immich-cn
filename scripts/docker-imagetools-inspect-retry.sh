#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "用法：docker-imagetools-inspect-retry.sh <image> <format>" >&2
  exit 2
fi

image="$1"
format="$2"
exec bash "$(dirname "$0")/retry-network-command.sh" docker buildx imagetools inspect "$image" --format "$format"
