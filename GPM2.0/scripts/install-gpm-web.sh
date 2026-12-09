#!/usr/bin/env bash
# GPM 2.0 Linux / HPC Web (gpm-web) one-line installer.
# Priority order (default --source auto):
#   1. 139 Mirror (https://riceome.hzau.edu.cn/cgat/downloads, overridable via --mirror-url / GPM_WEB_MIRROR_URL)
#   2. GitHub Releases (https://github.com/Jianwei-Zhang/CGAT/releases)
#   3. Local pre-downloaded Release archive (--archive /path/to/GPM_Web_*.tar.gz)
#   4. Source build (--from-source [path-or-git-url])

set -euo pipefail

DEFAULT_VERSION="${GPM_WEB_VERSION:-2.0.24}"
MIRROR_URL="${GPM_WEB_MIRROR_URL:-https://riceome.hzau.edu.cn/cgat/downloads}"
GITHUB_REPO="${GPM_WEB_GITHUB_REPO:-Jianwei-Zhang/CGAT}"
PREFIX="${GPM_WEB_PREFIX:-$HOME/bin/GPM_Web}"
BIN_DIR="${GPM_WEB_BIN_DIR:-$HOME/bin}"
SOURCE_MODE="${GPM_WEB_SOURCE:-auto}" # auto | mirror | github | archive | source
ARCHIVE_PATH=""
SHA256_PATH=""
SOURCE_LOCATION=""
WITH_SERVER_ENV="false"
DRY_RUN="false"

usage() {
  cat <<'EOF'
Usage:
  curl -fsSL https://riceome.hzau.edu.cn/cgat/downloads/install-gpm-web.sh | bash
  bash install-gpm-web.sh [options]

Options:
  --version <ver>         Release version to install (default: 2.0.24; accepts v2.0.24 or 2.0.24)
  --prefix <dir>          Install directory (default: ~/bin/GPM_Web)
  --bin-dir <dir>         Launcher symlink/wrapper directory (default: ~/bin)
  --source <mode>         Source priority: auto | mirror | github | archive | source (default: auto)
  --mirror-url <url>      Custom 139 mirror base URL (default: https://riceome.hzau.edu.cn/cgat/downloads)
  --github-repo <o/r>     GitHub repo (default: Jianwei-Zhang/CGAT)
  --archive <file>        Install directly from a pre-downloaded Release .tar.gz archive
  --sha256sums <file>     Optional local SHA256SUMS file for --archive verification
  --from-source [path]    Build from local CGAT checkout or Git URL using cargo
  --with-server-env       Also run server/install.sh to install/verify the cgat-server conda env
  --dry-run               Print resolved platform, URLs, and install plan without modifying files
  -h, --help              Show this help
EOF
}

die() {
  printf '[gpm-web-install] ERROR: %s\n' "$*" >&2
  exit 1
}

log() {
  printf '[gpm-web-install] %s\n' "$*"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      DEFAULT_VERSION="${2:-}"
      shift 2
      ;;
    --prefix)
      PREFIX="${2:-}"
      shift 2
      ;;
    --bin-dir)
      BIN_DIR="${2:-}"
      shift 2
      ;;
    --source)
      SOURCE_MODE="${2:-}"
      shift 2
      ;;
    --mirror-url)
      MIRROR_URL="${2:-}"
      shift 2
      ;;
    --github-repo)
      GITHUB_REPO="${2:-}"
      shift 2
      ;;
    --archive)
      ARCHIVE_PATH="${2:-}"
      SOURCE_MODE="archive"
      shift 2
      ;;
    --sha256sums)
      SHA256_PATH="${2:-}"
      shift 2
      ;;
    --from-source)
      SOURCE_MODE="source"
      if [[ $# -gt 1 && "${2:-}" != --* ]]; then
        SOURCE_LOCATION="$2"
        shift 2
      else
        shift 1
      fi
      ;;
    --with-server-env)
      WITH_SERVER_ENV="true"
      shift 1
      ;;
    --dry-run)
      DRY_RUN="true"
      shift 1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown option: $1 (use --help)"
      ;;
  esac
done

VERSION="${DEFAULT_VERSION#v}"
TAG="v${VERSION}"
MIRROR_URL="${MIRROR_URL%/}"

OS_NAME="$(uname -s)"
ARCH_RAW="$(uname -m)"
[[ "$OS_NAME" == "Linux" ]] || die "gpm-web Linux/HPC installer only supports Linux (detected: $OS_NAME)"

case "$ARCH_RAW" in
  x86_64|amd64) ARCH="x86_64" ;;
  aarch64|arm64) ARCH="aarch64" ;;
  *) die "Unsupported Linux architecture: $ARCH_RAW" ;;
esac

ARCHIVE_NAME="GPM_Web_${VERSION}_linux-${ARCH}.tar.gz"
MIRROR_ARCHIVE_URL="${MIRROR_URL}/${TAG}/${ARCHIVE_NAME}"
MIRROR_SHA_URL="${MIRROR_URL}/${TAG}/SHA256SUMS"
GITHUB_ARCHIVE_URL="https://github.com/${GITHUB_REPO}/releases/download/${TAG}/${ARCHIVE_NAME}"
GITHUB_SHA_URL="https://github.com/${GITHUB_REPO}/releases/download/${TAG}/SHA256SUMS"
GITHUB_GIT_URL="https://github.com/${GITHUB_REPO}.git"

if [[ "$DRY_RUN" == "true" ]]; then
  cat <<EOF
[gpm-web-install] DRY-RUN PLAN
  Platform       : linux-${ARCH}
  Version / Tag  : ${VERSION} (${TAG})
  Source Mode    : ${SOURCE_MODE}
  Install Prefix : ${PREFIX}
  Launcher Path  : ${BIN_DIR}/gpm-web
  139 Mirror URL : ${MIRROR_ARCHIVE_URL}
  GitHub Rel URL : ${GITHUB_ARCHIVE_URL}
  Archive Input  : ${ARCHIVE_PATH:-<none>}
  Source Input   : ${SOURCE_LOCATION:-<auto>}
  Server Env     : ${WITH_SERVER_ENV}
EOF
  exit 0
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/gpm-web-install.XXXXXX")"
cleanup() {
  rm -rf -- "$TMP_DIR"
}
trap cleanup EXIT

download_file() {
  local url="$1"
  local out="$2"
  local max_time="${3:-120}"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --connect-timeout 8 --max-time "$max_time" -o "$out" "$url"
  elif command -v wget >/dev/null 2>&1; then
    wget -q --timeout=15 -O "$out" "$url"
  else
    die "Neither curl nor wget is available."
  fi
}

verify_sha256() {
  local archive_file="$1"
  local sha_file="$2"
  local expected_name
  expected_name="$(basename "$archive_file")"
  local expected_line
  expected_line="$(grep -E "  ${expected_name}\$" "$sha_file" | head -n 1 || true)"
  [[ -n "$expected_line" ]] || die "SHA256SUMS does not contain an entry for ${expected_name}"
  local expected_hash
  expected_hash="$(printf '%s\n' "$expected_line" | awk '{print $1}')"
  local actual_hash
  actual_hash="$(sha256sum "$archive_file" | awk '{print $1}')"
  if [[ "$actual_hash" != "$expected_hash" ]]; then
    die "SHA-256 mismatch for ${expected_name}: expected ${expected_hash}, got ${actual_hash}"
  fi
  log "SHA-256 verified: ${expected_name} (${actual_hash:0:16}...)"
}

try_download_mirror() {
  log "Trying 139 mirror: ${MIRROR_ARCHIVE_URL}"
  if download_file "$MIRROR_ARCHIVE_URL" "$TMP_DIR/$ARCHIVE_NAME" 180 \
    && download_file "$MIRROR_SHA_URL" "$TMP_DIR/SHA256SUMS" 30; then
    verify_sha256 "$TMP_DIR/$ARCHIVE_NAME" "$TMP_DIR/SHA256SUMS"
    return 0
  fi
  log "139 mirror unavailable for ${ARCHIVE_NAME}."
  return 1
}

try_download_github() {
  log "Trying GitHub Releases: ${GITHUB_ARCHIVE_URL}"
  if download_file "$GITHUB_ARCHIVE_URL" "$TMP_DIR/$ARCHIVE_NAME" 240; then
    if download_file "$GITHUB_SHA_URL" "$TMP_DIR/SHA256SUMS" 30; then
      verify_sha256 "$TMP_DIR/$ARCHIVE_NAME" "$TMP_DIR/SHA256SUMS"
    else
      log "WARNING: GitHub SHA256SUMS not found; skipping checksum check."
    fi
    return 0
  fi
  log "GitHub Releases unavailable for ${ARCHIVE_NAME}."
  return 1
}

install_from_archive() {
  local tar_path="$1"
  [[ -f "$tar_path" ]] || die "Archive not found: $tar_path"
  if [[ -n "$SHA256_PATH" ]]; then
    [[ -f "$SHA256_PATH" ]] || die "SHA256SUMS file not found: $SHA256_PATH"
    verify_sha256 "$tar_path" "$SHA256_PATH"
  fi
  local stage_dir="$TMP_DIR/stage"
  mkdir -p "$stage_dir"
  tar -xzf "$tar_path" -C "$stage_dir"

  # Support both top-level root and single nested directory archives
  local payload_root="$stage_dir"
  if [[ ! -f "$stage_dir/bin/gpm-web" ]]; then
    local found_bin
    found_bin="$(find "$stage_dir" -maxdepth 3 -type f -path '*/bin/gpm-web' | head -n 1 || true)"
    [[ -n "$found_bin" ]] || die "Archive does not contain bin/gpm-web"
    payload_root="$(cd "$(dirname "$found_bin")/.." && pwd)"
  fi

  mkdir -p "$PREFIX/bin/linux-${ARCH}"
  cp -f "$payload_root/bin/gpm-web" "$PREFIX/bin/linux-${ARCH}/gpm-web.new"
  chmod +x "$PREFIX/bin/linux-${ARCH}/gpm-web.new"
  mv -f "$PREFIX/bin/linux-${ARCH}/gpm-web.new" "$PREFIX/bin/linux-${ARCH}/gpm-web"
  if [[ -d "$payload_root/server" ]]; then
    rm -rf "$PREFIX/server"
    cp -a "$payload_root/server" "$PREFIX/server"
  fi
  if [[ -d "$payload_root/frontend/dist" ]]; then
    rm -rf "$PREFIX/frontend"
    mkdir -p "$PREFIX/frontend"
    cp -a "$payload_root/frontend/dist" "$PREFIX/frontend/dist"
  fi
}

install_from_source() {
  command -v cargo >/dev/null 2>&1 || die "Source install requires Rust cargo (install via https://rustup.rs)"
  local repo_dir="$SOURCE_LOCATION"
  if [[ -z "$repo_dir" ]]; then
    local script_dir
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
    if [[ -n "$script_dir" && -f "$script_dir/../app/web-server/Cargo.toml" ]]; then
      repo_dir="$(cd "$script_dir/.." && pwd)"
    else
      command -v git >/dev/null 2>&1 || die "git is required to clone source from ${GITHUB_GIT_URL}"
      log "Cloning ${GITHUB_GIT_URL}..."
      git clone --depth 1 "$GITHUB_GIT_URL" "$TMP_DIR/src_repo"
      repo_dir="$TMP_DIR/src_repo/GPM2.0"
    fi
  elif [[ "$repo_dir" == http://* || "$repo_dir" == https://* || "$repo_dir" == git@* ]]; then
    command -v git >/dev/null 2>&1 || die "git is required to clone ${repo_dir}"
    git clone --depth 1 "$repo_dir" "$TMP_DIR/src_repo"
    if [[ -f "$TMP_DIR/src_repo/GPM2.0/app/web-server/Cargo.toml" ]]; then
      repo_dir="$TMP_DIR/src_repo/GPM2.0"
    else
      repo_dir="$TMP_DIR/src_repo"
    fi
  elif [[ -f "$repo_dir/GPM2.0/app/web-server/Cargo.toml" ]]; then
    repo_dir="$repo_dir/GPM2.0"
  fi

  [[ -f "$repo_dir/app/web-server/Cargo.toml" ]] || die "Cannot locate app/web-server/Cargo.toml under ${repo_dir}"
  log "Building gpm-web (release) from ${repo_dir}..."
  cargo build --release --manifest-path "$repo_dir/app/web-server/Cargo.toml"

  local built_bin="$repo_dir/app/web-server/target/release/gpm-web"
  [[ -f "$built_bin" ]] || die "Expected release binary missing: $built_bin"

  mkdir -p "$PREFIX/bin/linux-${ARCH}"
  cp -f "$built_bin" "$PREFIX/bin/linux-${ARCH}/gpm-web"
  chmod +x "$PREFIX/bin/linux-${ARCH}/gpm-web"

  if [[ -d "$repo_dir/server" ]]; then
    rm -rf "$PREFIX/server"
    cp -a "$repo_dir/server" "$PREFIX/server"
  fi
  if [[ -d "$repo_dir/app/frontend/dist" ]]; then
    rm -rf "$PREFIX/frontend"
    mkdir -p "$PREFIX/frontend"
    cp -a "$repo_dir/app/frontend/dist" "$PREFIX/frontend/dist"
  fi
}

write_launcher() {
  mkdir -p "$BIN_DIR"
  cat >"$BIN_DIR/gpm-web" <<EOF
#!/usr/bin/env bash
set -euo pipefail
INSTALL_ROOT="${PREFIX}"
case "\$(uname -m)" in
  x86_64|amd64) RUN_ARCH="x86_64" ;;
  aarch64|arm64) RUN_ARCH="aarch64" ;;
  *) echo "ERROR: unsupported arch \$(uname -m)" >&2; exit 1 ;;
esac
BIN_PATH="\$INSTALL_ROOT/bin/linux-\${RUN_ARCH}/gpm-web"
if [[ ! -x "\$BIN_PATH" && -x "\$INSTALL_ROOT/bin/gpm-web" ]]; then
  BIN_PATH="\$INSTALL_ROOT/bin/gpm-web"
fi
if [[ ! -x "\$BIN_PATH" ]]; then
  echo "ERROR: gpm-web binary for linux-\${RUN_ARCH} is not installed at \$BIN_PATH." >&2
  echo "Hint: run install-gpm-web.sh on a linux-\${RUN_ARCH} node to add this architecture into \$INSTALL_ROOT." >&2
  exit 1
fi
EXTRA_ARGS=()
if [[ -d "\$INSTALL_ROOT/server" ]]; then
  EXTRA_ARGS+=(--server-root "\$INSTALL_ROOT/server")
fi
if [[ -d "\$INSTALL_ROOT/frontend/dist" ]]; then
  EXTRA_ARGS+=(--static-dir "\$INSTALL_ROOT/frontend/dist")
fi
exec "\$BIN_PATH" "\${EXTRA_ARGS[@]}" "\$@"
EOF
  chmod +x "$BIN_DIR/gpm-web"
  ln -sf "$BIN_DIR/gpm-web" "$BIN_DIR/cgat"
}

ensure_path_in_bashrc() {
  local rc_file="$HOME/.bashrc"
  if [[ ":${PATH}:" != *":${BIN_DIR}:"* ]] && [[ -w "$HOME" ]]; then
    if [[ ! -f "$rc_file" ]] || ! grep -q "CGAT gpm-web PATH" "$rc_file" 2>/dev/null; then
      printf '\nexport PATH="%s:$PATH" # CGAT gpm-web PATH\n' "$BIN_DIR" >> "$rc_file"
    fi
  fi
}

case "$SOURCE_MODE" in
  mirror)
    try_download_mirror || die "Failed to download from 139 mirror (${MIRROR_ARCHIVE_URL})"
    install_from_archive "$TMP_DIR/$ARCHIVE_NAME"
    ;;
  github)
    try_download_github || die "Failed to download from GitHub Releases (${GITHUB_ARCHIVE_URL})"
    install_from_archive "$TMP_DIR/$ARCHIVE_NAME"
    ;;
  archive)
    [[ -n "$ARCHIVE_PATH" ]] || die "--archive <path> is required when --source archive"
    install_from_archive "$ARCHIVE_PATH"
    ;;
  source)
    install_from_source
    ;;
  auto)
    if try_download_mirror; then
      install_from_archive "$TMP_DIR/$ARCHIVE_NAME"
    elif try_download_github; then
      install_from_archive "$TMP_DIR/$ARCHIVE_NAME"
    else
      log "Prebuilt release archives unavailable; falling back to source build if cargo is installed..."
      install_from_source
    fi
    ;;
  *)
    die "Invalid --source mode: ${SOURCE_MODE} (expected auto|mirror|github|archive|source)"
    ;;
esac

write_launcher
ensure_path_in_bashrc

if [[ "$WITH_SERVER_ENV" == "true" && -f "$PREFIX/server/install.sh" ]]; then
  log "Installing/verifying cgat-server managed environment..."
  bash "$PREFIX/server/install.sh"
fi

log "Installation complete!"
cat <<EOF
================================================================
 GPM 2.0 Linux / HPC Web installed at: ${PREFIX}
 Commands: ${BIN_DIR}/cgat  (alias: ${BIN_DIR}/gpm-web)
----------------------------------------------------------------
 直接运行（自动输出可复制到浏览器的访问链接）：
   cgat

 （若当前终端未生效，请先执行一次：source ~/.bashrc）
================================================================
EOF
