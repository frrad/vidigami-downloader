#!/bin/sh
set -eu
umask 077

repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
venv="$repo_dir/.venv/bin/vidigami"
if [ ! -x "$venv" ]; then
  echo "missing executable: $venv (create the virtualenv and install the project first)" >&2
  exit 1
fi

cd "$repo_dir"
echo "Vidigami scheduled sync started: $(date -Iseconds)"
trap 'result=$?; echo "Vidigami scheduled sync finished: $(date -Iseconds) exit=$result"' 0
"$venv" sync
"$venv" report --format both
