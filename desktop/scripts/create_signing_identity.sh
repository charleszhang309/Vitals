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

case "${1:-}" in
    --find|'') ;;
    *) printf '%s\n' "Usage: $0 [--find]" >&2; exit 2 ;;
esac

temp="$(mktemp -d)"
lock=
cleanup() {
    if [[ -n "$lock" ]]; then rm -f "$lock"; fi
    rm -f "$temp/macos_signing_key"
    rmdir "$temp"
}
trap cleanup EXIT
/usr/bin/clang -Wno-deprecated-declarations -framework Security -framework CoreFoundation \
    "$scripts/macos_signing_key.c" -o "$temp/macos_signing_key"

find_protected_identity() {
    local hashes
    hashes="$("$temp/macos_signing_key" "$login" "$@")" || return 2
    printf '%s\n' "$hashes" |
        awk 'length($0) == 40 && /^[[:xdigit:]]+$/ {hash=$0; count++}
            END {if (count > 1) exit 2; if (!count) exit 1; print hash}'
}

is_valid() {
    /usr/bin/security find-identity -v -p codesigning "$login" |
        awk -v hash="$1" 'toupper($2) == hash { found=1 } END { exit !found }'
}

if hash="$(find_protected_identity)" && is_valid "$hash"; then
    if [[ "${1:-}" == --find ]]; then
        printf '%s\n' "$hash"
    else
        printf 'Using existing %s identity (%s).\n' "$identity" "$hash"
    fi
    exit
fi
if [[ "${1:-}" == --find ]]; then exit 1; fi

# A second invocation can reuse the completed identity without racing key creation.
if ! /usr/bin/shlock -f "$login.vitals-local-signing.lock" -p "$$"; then
    printf '%s\n' 'Another invocation is setting up Vitals Local Signing.' >&2
    exit 1
fi
lock="$login.vitals-local-signing.lock"
if hash="$(find_protected_identity)"; then
    :
else
    lookup_status=$?
    if [[ "$lookup_status" != 1 ]]; then
        printf '%s\n' 'Could not select a unique protected identity; no additional key was created.' >&2
        exit 1
    fi
    if hash="$(find_protected_identity --needs-restriction)"; then
        printf '%s\n' 'Restricting the existing non-exportable key to codesign.' >&2
        /usr/bin/swift "$scripts/create_signing_identity.swift" "$login" "$identity" "$hash" --restrict
    else
        lookup_status=$?
        if [[ "$lookup_status" != 1 ]]; then
            printf '%s\n' 'Multiple protected candidates were found; no additional key was created.' >&2
            exit 1
        fi
        printf '%s\n' 'Creating a private key in the login keychain and restricting signing to codesign.' >&2
        hash="$(/usr/bin/swift "$scripts/create_signing_identity.swift" "$login" "$identity")"
    fi
    if ! verified="$(find_protected_identity)" || [[ "$verified" != "$hash" ]]; then
        printf '%s\n' 'Could not verify a unique non-exportable key restricted to codesign.' >&2
        exit 1
    fi
fi
if ! is_valid "$hash"; then
    printf '%s\n' 'Requesting user trust for the verified certificate, for code signing only.' >&2
    /usr/bin/swift "$scripts/create_signing_identity.swift" "$login" "$identity" "$hash"
fi
if ! is_valid "$hash"; then
    printf '%s\n' 'The verified identity is not trusted for code signing.' >&2
    exit 1
fi
printf '%s identity ready (%s).\n' "$identity" "$hash"
