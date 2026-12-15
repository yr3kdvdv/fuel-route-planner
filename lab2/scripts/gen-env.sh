#!/bin/sh
# Create lab2/.env from lab2/.env.example with random secrets. Never overwrites.
set -eu
here="$(cd "$(dirname "$0")/.." && pwd)"
target="$here/.env"
if [ -f "$target" ]; then
  echo "lab2/.env already exists: kept as is"
  exit 0
fi
umask 077
: > "$target"
while IFS= read -r line || [ -n "$line" ]; do
  while case "$line" in *CHANGE_ME*) true;; *) false;; esac; do
    secret="$(openssl rand -hex 16)"
    line="$(printf '%s' "$line" | sed "s/CHANGE_ME/$secret/")"
  done
  printf '%s\n' "$line" >> "$target"
done < "$here/.env.example"
echo "lab2/.env created with random secrets (mode 600, ignored by git)"
