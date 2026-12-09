#!/bin/sh
# Copies the Mesh PTT protocol core (desktop/mesh_ptt/mesh in johnmeissner/ptt-custom) to ./mesh.
# The Docker build does the same; run this for local development and tests.
#   scripts/fetch-mesh-core.sh [git ref]   (default: main)
set -eu
ref="${1:-${MESH_REF:-main}}"
repo="${MESH_REPO:-https://github.com/johnmeissner/ptt-custom}"
dir="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
git clone --quiet --depth 1 --branch "$ref" "$repo" "$tmp/src"
rm -rf "$dir/mesh"
cp -r "$tmp/src/desktop/mesh_ptt/mesh" "$dir/mesh"
find "$dir/mesh" -name __pycache__ -prune -exec rm -rf {} +
git -C "$tmp/src" rev-parse HEAD > "$dir/mesh/SOURCE_COMMIT"
echo "mesh core from $repo @ $ref ($(cut -c1-12 "$dir/mesh/SOURCE_COMMIT"))"
