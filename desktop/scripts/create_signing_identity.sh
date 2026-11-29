#!/bin/bash
set -euo pipefail

if [[ "$(uname -s)" != Darwin ]]; then
    printf '%s\n' 'Vitals Local Signing requires macOS.' >&2
    exit 1
fi

scripts="$(cd "$(dirname "$0")" && pwd)"
identity='Vitals Local Signing'
login="$(/usr/bin/security login-keychain | sed -n 's/^[[:space:]]*"\(.*\)"[[:space:]]*$/\1/p')"
if [[ -z "$login" ]]; then
    printf '%s\n' 'Could not locate your login keychain.' >&2
    exit 1
fi

find_identity() {
    /usr/bin/security find-identity -v -p codesigning "$login" |
        awk -F '"' -v name="$identity" '$2 == name {
                hash = $1
                sub(/^[[:space:]]*[0-9]+\)[[:space:]]+/, "", hash)
                sub(/[[:space:]]+$/, "", hash)
                if (length(hash) == 40 && hash ~ /^[[:xdigit:]]+$/) count++
            }
            END {if (count != 1) exit 1; print hash}'
}

case "${1:-}" in
    --find) find_identity; exit ;;
    '') ;;
    *) printf '%s\n' "Usage: $0 [--find]" >&2; exit 2 ;;
esac

if hash="$(find_identity)"; then
    printf 'Using existing %s identity (%s).\n' "$identity" "$hash"
    exit
fi

# A second invocation can reuse the completed identity without racing key creation.
lock="$login.vitals-local-signing.lock"
if ! /usr/bin/shlock -f "$lock" -p "$$"; then
    printf '%s\n' 'Another invocation is setting up Vitals Local Signing.' >&2
    exit 1
fi
trap 'rm -f "$lock"' EXIT
if ! find_identity >/dev/null; then
    /usr/bin/swift "$scripts/create_signing_identity.swift" "$login" "$identity"
fi
hash="$(find_identity)" || {
    printf '%s\n' 'No unique, valid Vitals Local Signing identity found in the login keychain.' >&2
    exit 1
}
printf '%s identity ready (%s).\n' "$identity" "$hash"
