#!/usr/bin/env bash
# Build and package a self-contained GPM_Web_<version>_linux-<arch>.tar.gz + SHA256SUMS
# suitable for uploading to the 139 mirror (riceome.hzau.edu.cn/cgat/downloads/v<version>/)
# and GitHub Releases.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GPM_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
OUT_DIR="${1:-$GPM_ROOT/releases/gpm-web}"

VERSION="$(sed -n 's/^version = "\([^"]*\)"/\1/p' "$GPM_ROOT/app/web-server/Cargo.toml" | head -n 1)"
[[ -n "$VERSION" ]] || { echo "ERROR: cannot parse version from Cargo.toml" >&2; exit 1; }

ARCH_RAW="$(uname -m)"
case "$ARCH_RAW" in
  x86_64|amd64) ARCH="x86_64" ;;
  aarch64|arm64) ARCH="aarch64" ;;
  *) echo "ERROR: unsupported arch: $ARCH_RAW" >&2; exit 1 ;;
esac

ARCHIVE_NAME="GPM_Web_${VERSION}_linux-${ARCH}.tar.gz"
STAGE_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/gpm-web-pkg.XXXXXX")"
trap 'rm -rf -- "$STAGE_ROOT"' EXIT

echo "[package-gpm-web] Building release binary for linux-${ARCH} (v${VERSION})..."
cargo build --release --manifest-path "$GPM_ROOT/app/web-server/Cargo.toml"

PKG_DIR="$STAGE_ROOT/GPM_Web_${VERSION}_linux-${ARCH}"
mkdir -p "$PKG_DIR/bin" "$PKG_DIR/frontend"
cp -f "$GPM_ROOT/app/web-server/target/release/gpm-web" "$PKG_DIR/bin/gpm-web"
chmod +x "$PKG_DIR/bin/gpm-web"
cp -f "$SCRIPT_DIR/install-gpm-web.sh" "$PKG_DIR/install-gpm-web.sh"
chmod +x "$PKG_DIR/install-gpm-web.sh"

if [[ -d "$GPM_ROOT/app/frontend/dist" ]]; then
  cp -a "$GPM_ROOT/app/frontend/dist" "$PKG_DIR/frontend/dist"
else
  echo "[package-gpm-web] WARNING: frontend/dist not found; package will run API-only unless built." >&2
fi

if [[ -d "$GPM_ROOT/server" ]]; then
  cp -a "$GPM_ROOT/server" "$PKG_DIR/server"
  rm -rf "$PKG_DIR/server/tests" "$PKG_DIR/server/tools/__pycache__"
fi

mkdir -p "$OUT_DIR"
tar -czf "$OUT_DIR/$ARCHIVE_NAME" -C "$STAGE_ROOT" "GPM_Web_${VERSION}_linux-${ARCH}"
(
  cd "$OUT_DIR"
  sha256sum "$ARCHIVE_NAME" > SHA256SUMS
)
echo "[package-gpm-web] Created: $OUT_DIR/$ARCHIVE_NAME"
cat "$OUT_DIR/SHA256SUMS"
