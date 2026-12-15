#!/usr/bin/env bash
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp "$DIR"/{editor,history,outbox}.luau "$TMP/"
{
  cat "$DIR/tests/tern_stub.luau"
  printf '\n'
  cat "$DIR/host.luau"
  printf '\n'
  cat "$DIR/tests/test_host.luau"
} > "$TMP/test.luau"
cat "$DIR/tests/window_stub.luau" "$DIR/window.luau" "$DIR/tests/test_window.luau" > "$TMP/window_test.luau"
mise x github:luau-lang/luau@0.750 -- luau "$TMP/test.luau" "$TMP/window_test.luau"
