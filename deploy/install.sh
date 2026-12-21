#!/usr/bin/env bash
# Download, verify, and run a role-specific cc-remote release installer.
set -euo pipefail

VERSION="${CC_REMOTE_VERSION:-6.0.20}"
REPOSITORY="${CC_REMOTE_GITHUB_REPOSITORY:-muggle-stack/cc-remote}"
BASE_URL="${CC_REMOTE_RELEASE_BASE_URL:-https://github.com/$REPOSITORY/releases/download/v$VERSION}"

die() {
  echo "ERROR: $*" >&2
  exit 1
}

[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || \
  die "CC_REMOTE_VERSION must be an exact semantic version such as 4.0.0"

usage() {
  cat <<'EOF'
cc-remote 安装向导
  bash install.sh                              交互式安装
  bash install.sh relay --domain remote.example.com [--allow-private-origins]
  bash install.sh wrapper --relay https://remote.example.com [--name LABEL] [--dsh-handoff]
  bash install.sh wrapper                      复用已配对设备的凭据
  bash install.sh local                        本机体验，仅监听 127.0.0.1
  bash install.sh local --prepare DIR          为本机准备离线体验目录
  bash DIR/install.sh local --offline          从该目录启动

服务器需要 Ubuntu 22.04+ / Debian 12+、域名和 80/443 端口。
设备支持 macOS、glibc Linux。配对码在依赖准备好后输入，自动安装可传 --pair CODE。
macOS 可选 --dsh-handoff 启用本机 DSH 桌面共享和 Web 自动接管。后续更新保留选择。
缺少兼容 CLI 时将从 nodejs.org 和 registry.npmjs.org 单独安装所需依赖。
已有安装建议使用 cc-remote update。迁移和 Supervisor 部署见安装指南。
EOF
}

ask() {
  [ -t 0 ] || die "此步骤需要交互式终端。使用 bash install.sh --help 查看非交互参数。"
  printf '%s' "$1" >&2
  IFS= read -r answer || die "已取消安装。"
  [ -n "$answer" ] || die "已取消安装。"
}

role="${1:-}"
case "$role" in
  --help|-h) usage; exit 0 ;;
  "")
    usage
    ask "选择此机器的用途 [1] 部署服务器  [2] 接入电脑  [3] 本机体验  [回车] 退出 > "
    case "$answer" in
      1) role=relay ;;
      2) role=wrapper
         ask "服务器网址（例如 https://remote.example.com）> "
         set -- --relay "$answer" ;;
      3) role=local ;;
      *) die "请选择 1、2 或 3。" ;;
    esac ;;
  relay|wrapper|local) shift ;;
  *) usage >&2; exit 2 ;;
esac
if [ "${1:-}" = --help ] || [ "${1:-}" = -h ]; then usage; exit 0; fi

raw_os="${CC_REMOTE_TEST_OS:-$(uname -s)}"
case "$(printf '%s' "$raw_os" | tr '[:upper:]' '[:lower:]')" in
  linux) system=linux ;;
  darwin) system=darwin ;;
  *) die "unsupported operating system: $raw_os" ;;
esac

raw_arch="${CC_REMOTE_TEST_ARCH:-$(uname -m)}"
case "$(printf '%s' "$raw_arch" | tr '[:upper:]' '[:lower:]')" in
  x86_64|amd64) machine=x86_64 ;;
  arm64|aarch64) machine=arm64 ;;
  *) die "unsupported architecture: $raw_arch" ;;
esac

if [ "$role" = relay ] && [ "$system" != linux ]; then
  die "relay requires Linux (Ubuntu 22.04+ or Debian 12+)"
fi

# Validate the interactive path before downloading a bundle or asking for sudo.
# Role installers remain authoritative for unattended upgrades and custom layouts.
prepare_dir=""
asset_dir="${CC_REMOTE_ASSET_DIR:-}"
if [ "$role" = local ]; then
  [ "$(id -u)" -ne 0 ] || die "本机体验请使用普通用户，不要使用 sudo。"
  case "${1:-}" in
    --prepare)
      [ "$#" -eq 2 ] && [ -n "$2" ] || die "请指定新的离线体验目录。"
      umask 077
      mkdir -m 700 -- "$2" || die "请指定尚不存在的目录，避免覆盖文件。"
      prepare_dir="$(cd "$2" && pwd -P)"
      export UV_PYTHON_INSTALL_DIR="$prepare_dir/python" UV_CACHE_DIR="$prepare_dir/cache"
      ;;
    --offline)
      [ "$#" -eq 1 ] || die "请查看 --help。"
      asset_dir="$(cd "$(dirname "$0")" && pwd -P)"
      export UV_PYTHON_INSTALL_DIR="$asset_dir/python" UV_CACHE_DIR="$asset_dir/cache" UV_OFFLINE=1
      ;;
    "") ;;
    *) die "未知本机体验参数，请查看 --help。" ;;
  esac
  if [ -z "$prepare_dir" ] && [ ! -t 1 ]; then die "本机体验需要在终端中显示临时登录口令。"; fi
elif [ "$role" = relay ]; then
  if [ "$#" -eq 0 ] || { [ "$#" -eq 1 ] && [ "$1" = --allow-private-origins ]; }; then
    echo "请先把域名解析到这台服务器，并允许访问 80 和 443 端口。"
    ask "公网域名（例如 remote.example.com，不带 https://）> "
    set -- --domain "$answer" "$@"
  fi
  domain=""
  args=("$@")
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --domain) domain="${2:-}"; [ -n "$domain" ] || die "--domain 需要域名"; shift 2 ;;
      --allow-private-origins) shift ;;
      *) die "未知服务器参数 $1，请查看 --help。" ;;
    esac
  done
  set -- "${args[@]}"
  [[ "$domain" =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9-]*[a-zA-Z0-9])?)+$ ]] ||
    die "请输入完整域名，例如 remote.example.com，不要包含 https://、端口或路径。"
  for tool in systemctl openssl python3 flock; do
    command -v "$tool" >/dev/null 2>&1 || die "服务器缺少 $tool，请先安装。"
  done
  python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 10))' || die "服务器需要 Python 3.10 或更新版本。"
  if ! command -v caddy >/dev/null && command -v ss >/dev/null &&
      [ -n "$(ss -H -ltn 'sport = :80 or sport = :443' 2>/dev/null)" ]; then
    echo "提示：80 或 443 端口已被占用。请先检查现有反向代理配置，避免与 Caddy 冲突。" >&2
    if [ -t 0 ]; then
      ask "确认继续在本机安装 Caddy？输入 yes 继续，回车退出 > "
      [ "$answer" = yes ] || die "已取消安装。"
    fi
  fi
  if command -v getent >/dev/null 2>&1 && ! getent hosts "$domain" >/dev/null; then
    echo "提示：本机暂时无法解析 $domain，请核对 DNS，否则 HTTPS 证书可能申请失败。" >&2
  fi
elif [ "${1:-}" = --relay ]; then
  url="${2:-}"
  [[ "$url" =~ ^https://([a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(:[0-9]+)?/?$ ||
     "$url" =~ ^http://(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?/?$ ]] ||
    die "请输入服务器网址，例如 https://remote.example.com，不要带路径、账号或配对码。"
  if [ "$#" -eq 2 ]; then
    [ -t 0 ] || die "请在交互式终端输入配对码。自动安装请传 --pair CODE。"
    if [ "$system" = linux ]; then
      command -v systemctl >/dev/null 2>&1 || die "默认安装需要 systemd。已有 Supervisor 请按安装指南指定服务配置。"
      getconf GNU_LIBC_VERSION >/dev/null 2>&1 || die "设备端安装包需要使用 glibc 的 Linux。"
    fi
    if [ "$system" = linux ] && [ "$(id -u)" -eq 0 ] && [ -z "${SUDO_USER:-}" ]; then
      ask "输入运行 Codex 或 Claude 的普通用户名 > "
      if ! [[ "$answer" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$ ]] || ! id "$answer" >/dev/null 2>&1 ||
          [ "$(id -u "$answer")" -eq 0 ]; then
        die "需要已存在的普通用户。"
      fi
      set -- "$@" --user "$answer"
    fi
  fi
  echo "请先等待安装器提示，再在设备中心生成配对码。"
fi
if [ "$role" != local ] && [ "$system" = linux ] && [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null 2>&1 || die "sudo is required for Linux installation"
fi
if [ -z "$asset_dir" ]; then command -v curl >/dev/null 2>&1 || die "curl is required"; fi
command -v tar >/dev/null 2>&1 || die "tar is required"

temporary="$(mktemp -d "${TMPDIR:-/tmp}/cc-remote-install.XXXXXX")"
cleanup() {
  rm -rf -- "$temporary"
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

echo "==> cc-remote v$VERSION · $role · $system/$machine"
download() {
  local file="$1"
  if [ -n "$asset_dir" ]; then
    cp "$asset_dir/$file" "$temporary/$file" || die "本地目录缺少 $file"
    return
  fi
  curl --fail --location --proto '=https,file' --tlsv1.2 --retry 2 --connect-timeout 15 \
    --output "$temporary/$file" "$BASE_URL/$file" ||
    die "下载 $file 失败，请检查网络和版本后重试。尚未运行安装器。"
}

verify_checksum() {
  local asset="$1"
  expected="$(awk -v wanted="$asset" '
    $2 == wanted || $2 == ("*" wanted) ||
    $2 == ("./" wanted) || $2 == ("*./" wanted) {
      print $1
      found=1
    }
    END { if (!found) exit 1 }
  ' "$temporary/SHA256SUMS")" || die "release checksum is missing for $asset"
  case "$expected" in
    ""|*[!0-9a-fA-F]*) die "release checksum has an invalid format" ;;
  esac
  [ "${#expected}" -eq 64 ] || die "release checksum has an invalid length"
  expected="$(printf '%s' "$expected" | tr '[:upper:]' '[:lower:]')"
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "$temporary/$asset" | awk '{print $1}')"
  elif command -v shasum >/dev/null 2>&1; then
    actual="$(shasum -a 256 "$temporary/$asset" | awk '{print $1}')"
  elif command -v openssl >/dev/null 2>&1; then
    actual="$(openssl dgst -sha256 "$temporary/$asset" | awk '{print $NF}')"
  else
    die "sha256sum, shasum, or openssl is required"
  fi
  [ "$actual" = "$expected" ] || die "SHA256 verification failed for $asset"
}

archive_is_safe() {
  local asset="$1" prefix="$2"
  while IFS= read -r entry; do
    case "$entry" in
      "$prefix"|"$prefix"/*) ;;
      *) return 1 ;;
    esac
    case "/$entry/" in
      */../*|*/./*) return 1 ;;
    esac
  done < <(tar -tzf "$temporary/$asset")
  while IFS= read -r entry; do
    case "$entry" in
      -*|d*) ;;
      *) return 1 ;;
    esac
  done < <(tar -tvzf "$temporary/$asset")
}

extract_bundle() {
  local prefix="cc-remote-$1-v$VERSION" asset="cc-remote-$1-v$VERSION-$2-$machine.tar.gz"
  download "$asset"
  verify_checksum "$asset"
  echo "==> $asset 校验通过，正在检查文件。"
  archive_is_safe "$asset" "$prefix" || die "release archive contains an unsafe path"
  tar -xzf "$temporary/$asset" -C "$temporary"
}

download SHA256SUMS
if [ "$role" = local ]; then
  # The Relay package contributes static Web assets and a universal lock only.
  # Run exclusively the native Wrapper Python, uv and package code.
  extract_bundle wrapper "$system"
  extract_bundle relay linux
  wrapper="$temporary/cc-remote-wrapper-v$VERSION"
  relay="$temporary/cc-remote-relay-v$VERSION"
  runtime="$(sed -n 's/.*"python":"\([0-9.]*\)".*/\1/p' "$wrapper/release-manifest.json")"
  [[ "$runtime" =~ ^3\.13\.[0-9]+$ ]] || die "invalid Python runtime"
  echo "==> 准备本机体验环境。无需管理员权限，不安装常驻服务。"
  "$wrapper/bin/uv" venv --no-project --managed-python --python "$runtime" "$wrapper/.venv"
  "$wrapper/bin/uv" pip sync --python "$wrapper/.venv/bin/python" \
    --require-hashes --only-binary=:all: --no-binary=http-ece \
    "$wrapper/requirements-wrapper.lock" "$relay/requirements-relay.lock"
  if [ -n "$prepare_dir" ]; then
    "$wrapper/.venv/bin/python" -I -B "$wrapper/deploy/local_preview.py" "$relay" --check
    cp "$temporary/"*.tar.gz "$temporary/SHA256SUMS" "$prepare_dir/"
    cp "$0" "$prepare_dir/install.sh"
    printf '离线体验环境已就绪，启动命令为 bash %q/install.sh local --offline\n' "$prepare_dir"
  else
    "$wrapper/.venv/bin/python" -I -B "$wrapper/deploy/local_preview.py" "$relay"
  fi
  exit 0
fi

extract_bundle "$role" "$system"
bundle="$temporary/cc-remote-$role-v$VERSION"
installer="$bundle/deploy/install-$role.sh"
[ -x "$installer" ] || die "release installer is missing: install-$role.sh"

if [ "$system" = linux ] && [ "$(id -u)" -ne 0 ]; then
  install_user="$(id -un)"
  sudo_env=(CC_REMOTE_INSTALL_USER="$install_user")
  if [ -n "${CC_REMOTE_LOGIN_PASSWORD_FILE:-}" ]; then
    sudo_env+=(CC_REMOTE_LOGIN_PASSWORD_FILE="$CC_REMOTE_LOGIN_PASSWORD_FILE")
  fi
  # Preserve mirror-acceleration variables for the bundled uv across sudo.
  # Without this, `export UV_DEFAULT_INDEX=... ./install.sh wrapper ...` on
  # Linux silently loses the mirror because sudo filters the environment.
  for uv_var in UV_DEFAULT_INDEX UV_PYTHON_INSTALL_MIRROR; do
    if [ -n "${!uv_var:-}" ]; then
      sudo_env+=("$uv_var=${!uv_var}")
    fi
  done
  sudo env "${sudo_env[@]}" \
    "$installer" "$bundle" "$@"
else
  "$installer" "$bundle" "$@"
fi
