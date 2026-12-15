#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
cp "$DIR/outbox.luau" "$TMP/"
trap 'rm -rf "$TMP"' EXIT
{
  cat "$DIR/tests/tern_stub.luau"
  printf '\n'
  cat "$DIR/host.luau"
  printf '\n'
  cat "$DIR/tests/test_host_fold.luau"
} > "$TMP/test.luau"
mise x github:luau-lang/luau@0.750 -- luau "$TMP/test.luau"
