#!/usr/bin/env bash
# Prints the version (vX.Y.Z) that a push adds release notes for, or nothing.
# Usage: new-release.sh <before-sha> <after-sha>
# Reads existing versions from git tags, so the checkout needs full history.
set -euo pipefail

mapfile -t added < <(git diff --name-only --no-renames --diff-filter=A "$1" "$2" -- releases/ \
  | grep -v '^releases/README\.md$' || true)

((${#added[@]})) || exit 0
if ((${#added[@]} > 1)); then
  echo "One release per push, found: ${added[*]}" >&2
  exit 1
fi
if ! [[ "${added[0]}" =~ ^releases/(v[0-9]+\.[0-9]+\.[0-9]+)\.md$ ]]; then
  echo "Expected releases/vX.Y.Z.md, found: ${added[0]}" >&2
  exit 1
fi
version="${BASH_REMATCH[1]}"

# `latest` follows whatever is released last, so never go backwards. The same
# version is fine: that's a re-run of a release that stopped halfway.
newest="$(git tag --list 'v[0-9]*.[0-9]*.[0-9]*' | { grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' || true; } \
  | cat - <(echo "$version") | sort -V | tail -n 1)"
if [[ "$newest" != "$version" ]]; then
  echo "$version is older than $newest" >&2
  exit 1
fi
echo "$version"
