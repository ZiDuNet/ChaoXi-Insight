#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FILES="${ROOT}/FILES.txt"
CDN_BASE="https://cdn.jsdelivr.net/gh/cosmo-wander-ai/cosmo-edge@main/src/web"
RAW_BASE="https://raw.githubusercontent.com/cosmo-wander-ai/cosmo-edge/main/src/web"

download() {
  local path="$1"
  local dest="${ROOT}/${path}"
  local tmp="${dest}.part"
  local url

  mkdir -p "$(dirname "$dest")"

  for url in "${CDN_BASE}/${path}" "${RAW_BASE}/${path}"; do
    for attempt in 1 2 3; do
      if curl --fail --silent --show-error --location \
        --connect-timeout 20 --max-time 180 \
        --output "$tmp" "$url"; then
        mv "$tmp" "$dest"
        return 0
      fi
      printf 'retry %d/3: %s\n' "$attempt" "$url" >&2
      sleep 1
    done
  done

  rm -f "$tmp"
  printf 'failed: %s\n' "$path" >&2
  return 1
}

count=0
downloaded=0
skipped=0
while IFS= read -r path || [[ -n "$path" ]]; do
  [[ -z "$path" || "$path" == \#* ]] && continue
  [[ "$path" == "package-lock.json" ]] && continue
  count=$((count + 1))
  if [[ -f "${ROOT}/${path}" && "${FORCE:-0}" != "1" ]]; then
    skipped=$((skipped + 1))
    printf '[%03d] skip %s\n' "$count" "$path"
    continue
  fi
  download "$path"
  downloaded=$((downloaded + 1))
  printf '[%03d] fetch %s\n' "$count" "$path"
done < "$FILES"

printf 'ready %d files (%d downloaded, %d already present)\n' "$count" "$downloaded" "$skipped"
