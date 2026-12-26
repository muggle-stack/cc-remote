#!/usr/bin/env bash
# First-install/update entrypoint for a role-scoped wrapper release bundle.
set -euo pipefail
installer_args=("$@")

die() {
  echo "ERROR: $*" >&2
  exit 1
}

usage() {
  cat >&2 <<'EOF'
Usage:
  install-wrapper.sh BUNDLE --relay https://remote.example.com [--pair PAIR-CODE] [--name LABEL]
  install-wrapper.sh BUNDLE [--user USER] [--relay-ssh USER@HOST] [--allow-protocol-change] [--dsh-handoff]
  install-wrapper.sh BUNDLE --user USER --adopt-root /absolute/legacy/installation
  install-wrapper.sh BUNDLE --user USER --service-manager supervisor \
    --supervisor-config /etc/supervisor/supervisord.conf --service-name wrapper \
    --service-file /etc/supervisor/conf.d/wrapper.conf --env-file /etc/cc-remote/wrapper.env \
    [--install-root /srv/cc-remote] [--home /root] [--device-file /root/.cc-remote/device.json] \
    [--adopt-supervisor]

Use --relay for first install. Without --pair, enter the code at the prompt
after dependencies are ready. Omit both to reuse an existing credential. Linux installs
need --user when the invoking account cannot be inferred from sudo.
On macOS, --dsh-handoff enables DSH sharing and Web handoff. Missing CLI
dependencies are installed privately from nodejs.org and registry.npmjs.org.
EOF
  exit 2
}

bundle="${1:-}"
[ -n "$bundle" ] || usage
shift

relay=""
pair_code=""
device_name=""
target_user="${CC_REMOTE_INSTALL_USER:-}"
install_root=""
adopt_root=""
installed_service_label=""
relay_ssh=""
allow_protocol_change=0
replace_pair=0
service_manager=systemd
supervisor_config=""
supervisor_name=cc-remote-wrapper
supervisor_file=""
service_home=""
wrapper_env_file=""
paired_file=""
adopt_supervisor=0
dsh_handoff=0
dsh_backup=""
linux_profile=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --relay)
      [ "$#" -ge 2 ] || usage
      [ -n "$2" ] || usage
      relay="$2"
      shift 2
      ;;
    --pair)
      [ "$#" -ge 2 ] || usage
      [ -n "$2" ] || usage
      pair_code="$2"
      shift 2
      ;;
    --name)
      [ "$#" -ge 2 ] || usage
      device_name="$2"
      shift 2
      ;;
    --user)
      [ "$#" -ge 2 ] || usage
      target_user="$2"
      shift 2
      ;;
    --replace-pair)
      replace_pair=1
      shift
      ;;
    --install-root)
      [ "$#" -ge 2 ] || usage
      install_root="$2"
      shift 2
      ;;
    --adopt-root)
      [ "$#" -ge 2 ] || usage
      adopt_root="$2"
      shift 2
      ;;
    --service-label)
      [ "$#" -ge 2 ] || usage
      installed_service_label="$2"
      shift 2
      ;;
    --service-manager|--supervisor-config|--service-name|--service-file|--home|--env-file|--device-file)
      [ "$#" -ge 2 ] || usage
      case "$1" in
        --service-manager) service_manager="$2" ;;
        --supervisor-config) supervisor_config="$2" ;;
        --service-name) supervisor_name="$2" ;;
        --service-file) supervisor_file="$2" ;;
        --home) service_home="$2" ;;
        --env-file) wrapper_env_file="$2" ;;
        --device-file) paired_file="$2" ;;
      esac
      shift 2
      ;;
    --adopt-supervisor) adopt_supervisor=1; shift ;;
    --dsh-handoff) dsh_handoff=1; shift ;;
    --relay-ssh)
      [ "$#" -ge 2 ] || usage
      relay_ssh="$2"
      shift 2
      ;;
    --allow-protocol-change)
      allow_protocol_change=1
      shift
      ;;
    *) die "unknown wrapper installer argument: $1" ;;
  esac
done

if [ -n "$relay" ]; then
  if [ -z "$pair_code" ] && [ ! -t 0 ]; then
    die "请在交互式终端运行以输入配对码，自动安装请提供 --pair。"
  fi
elif [ -n "$pair_code$device_name" ] || [ "$replace_pair" -eq 1 ]; then
  die "--pair, --name and --replace-pair require --relay"
fi

raw_system="$(uname -s)"
case "$raw_system" in
  Darwin) system=darwin ;;
  Linux)
    system=linux
    [ "$dsh_handoff" -eq 0 ] || die "--dsh-handoff requires macOS"
    command -v getconf >/dev/null 2>&1 || \
      die "published Linux wrapper bundles require glibc"
    getconf GNU_LIBC_VERSION >/dev/null 2>&1 || \
      die "published Linux wrapper bundles require glibc"
    ;;
  *) die "wrapper installation does not support $raw_system" ;;
esac
case "$(uname -m)" in
  x86_64|amd64) machine=x86_64 ;;
  arm64|aarch64) machine=arm64 ;;
  *) die "unsupported architecture: $(uname -m)" ;;
esac

bundle="$(cd "$bundle" && pwd -P)"
[ -x "$bundle/bin/uv" ] || die "bundled uv executable is missing"
[ -f "$bundle/requirements-wrapper.lock" ] || \
  die "requirements-wrapper.lock is missing"
manifest="$bundle/release-manifest.json"
[ -f "$manifest" ] || die "release-manifest.json is missing"
python_runtime="$(
  sed -n 's/.*"python":"\([0-9.]*\)".*/\1/p' "$manifest"
)"
[[ "$python_runtime" =~ ^3\.13\.[0-9]+$ ]] || \
  die "release manifest has an invalid Python runtime"

# The bundled uv supplies the only bootstrap runtime we need. This validation
# imports no cc-remote code and does not contact a model.
(
  cd "$bundle"
  "$bundle/bin/uv" run --no-project --no-env-file --managed-python \
    --python "$python_runtime" \
    python -m deploy.release_manifest \
    "$bundle" --role wrapper --os "$system" --arch "$machine"
)

version="$(sed -n 's/.*"product_version":"\([^"]*\)".*/\1/p' "$manifest")"
git_sha="$(sed -n 's/.*"git_sha":"\([0-9a-f]*\)".*/\1/p' "$manifest")"
case "$version" in
  [0-9]*.[0-9]*.[0-9]*) ;;
  *) die "release manifest has an invalid product version" ;;
esac
[ "${#git_sha}" -eq 40 ] || die "release manifest has an invalid git SHA"
release_name="release-v${version}-${git_sha:0:12}"

if [ "$system" = darwin ]; then
  if [ "$service_manager" != systemd ] || [ -n "$supervisor_config$supervisor_file$service_home$wrapper_env_file$paired_file" ] || [ "$adopt_supervisor" -ne 0 ]; then die "Linux service options require Linux"; fi
  [ -z "$adopt_root" ] || die "--adopt-root is only for an existing Linux system service"
  [ "$(id -u)" -ne 0 ] || \
    die "macOS wrapper installation must run as the logged-in user, not root"
  target_user="$(id -un)"
  target_home="${HOME:-}"
  if [ -z "$target_home" ] || [ ! -d "$target_home" ]; then
    die "HOME is invalid"
  fi
  appdir="${install_root:-$target_home/Library/Application Support/cc-remote}"
  config_dir="$target_home/.cc-remote"
  device_file="$config_dir/device.json"
  service_label="${installed_service_label:-com.muggle.cc-remote.wrapper}"
  case "$service_label" in
    *[!A-Za-z0-9.-]*|""|[.-]*) die "invalid macOS service label" ;;
  esac
  case "$appdir" in
    /*) ;;
    *) die "macOS install root must be absolute" ;;
  esac
  if [ -n "$install_root" ] || [ -n "$installed_service_label" ]; then
    [ -L "$appdir/current" ] || die "custom root must already have an immutable current release"
    [ -f "$target_home/Library/LaunchAgents/$service_label.plist" ] || die "custom LaunchAgent does not exist"
  fi
  service_file="$target_home/Library/LaunchAgents/$service_label.plist"
  log_dir="$target_home/Library/Logs/cc-remote"
  cli_path="$target_home/.local/bin/cc-remote"
else
  [ -z "$installed_service_label" ] || die "--service-label is only supported on macOS"
  case "$service_manager" in systemd|supervisor) ;; *) die "unsupported Linux service manager" ;; esac
  if [ "$service_manager" = systemd ]; then
    if [ -n "$install_root$supervisor_config$supervisor_file$service_home$wrapper_env_file$paired_file" ] || [ "$adopt_supervisor" -ne 0 ]; then die "custom Linux service options currently require Supervisor"; fi
  else
    if [ -z "$supervisor_config" ] || [ -z "$supervisor_file" ]; then die "Supervisor needs --supervisor-config and --service-file"; fi
    [ -z "$adopt_root" ] || die "use --install-root and --adopt-supervisor for Supervisor"
  fi
  [ "$(id -u)" -eq 0 ] || die "Linux wrapper installation must run as root"
  if [ "$service_manager" = systemd ]; then
    command -v systemctl >/dev/null 2>&1 || die "systemd is unavailable; select an existing Supervisor with --service-manager supervisor"
  fi
  command -v getent >/dev/null 2>&1 || die "getent is required"
  if [ -z "$target_user" ] || { [ "$target_user" = root ] && [ "$service_manager" != supervisor ]; }; then
    target_user="${SUDO_USER:-}"
  fi
  if [ -z "$target_user" ] || { [ "$target_user" = root ] && [ "$service_manager" != supervisor ]; }; then
    die "Linux wrapper installation needs --user USER"
  fi
  case "$target_user" in
    *[!A-Za-z0-9_.-]*|"") die "Linux service user has an invalid name" ;;
  esac
  id "$target_user" >/dev/null 2>&1 || die "Linux service user does not exist"
  target_home="${service_home:-$(getent passwd "$target_user" | awk -F: '{print $6}')}"
  if [ -z "$target_home" ] || [ ! -d "$target_home" ]; then
    die "Linux service user has no usable home directory"
  fi
  case "$target_home" in
    *["	 \"'\\"]*) die "Linux service user home contains unsupported characters" ;;
  esac
  appdir="${install_root:-/opt/cc-remote-wrapper}"
  config_dir=/etc/cc-remote
  device_file="$config_dir/device.env"
  service_file=/etc/systemd/system/cc-remote-wrapper.service
  service_label=cc-remote-wrapper
  log_dir=""
  cli_path=/usr/local/bin/cc-remote
  if [ "$service_manager" = supervisor ]; then
    service_file="$supervisor_file"
    service_label="$supervisor_name"
    device_file="${paired_file:-$config_dir/device.env}"
    # Before even creating the lock directory, reject writable/symlink roots.
    "$bundle/bin/uv" run --no-project --no-env-file --managed-python \
      --python "$python_runtime" python - "$bundle" "$appdir" <<'PY_CHECK'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from deploy.linux_service import absolute, trusted
trusted(absolute(sys.argv[2]))
PY_CHECK
  fi
fi
wrapper_env_file="${wrapper_env_file:-$config_dir/wrapper.env}"


# Lock before reading rollback state, staging releases or changing credentials.
# Managed updates pass their open lock; direct installs acquire it and re-enter.
if [ -z "${CC_REMOTE_INSTALL_LOCK_FD:-}" ]; then
  exec "$bundle/bin/uv" run --no-project --no-env-file --managed-python \
    --python "$python_runtime" python "$bundle/deploy/install_lock.py" \
    "$appdir" bash "$bundle/deploy/install-wrapper.sh" "${installer_args[@]}"
fi
"$bundle/bin/uv" run --no-project --no-env-file --managed-python \
  --python "$python_runtime" python "$bundle/deploy/install_lock.py" \
  --verify-fd "$CC_REMOTE_INSTALL_LOCK_FD" "$appdir"

if [ "$system" = darwin ] && { [ -n "$install_root" ] || [ -n "$installed_service_label" ]; }; then
  "$bundle/bin/uv" run --no-project --no-env-file --managed-python \
    --python "$python_runtime" python - "$appdir" "$service_file" "$service_label" <<'PY'
from pathlib import Path
import plistlib
import sys

root, service = map(Path, sys.argv[1:3])
with service.open("rb") as stream:
    payload = plistlib.load(stream)
arguments = payload.get("ProgramArguments", [])
if (payload.get("Label") != sys.argv[3] or len(arguments) < 3
        or arguments[1:] not in (["-m", "cc_remote.wrapper"],
                                ["-I", "-B", str(root / "current/deploy/wrapper_main.py")])
        or Path(arguments[0]).resolve() != (root / "current/.venv/bin/python").resolve()
        or Path(payload.get("WorkingDirectory", "")).resolve() != (root / "current").resolve()):
    raise SystemExit("custom root and LaunchAgent do not identify the same Wrapper")
PY
fi

"$bundle/bin/uv" run --no-project --no-env-file --managed-python \
  --python "$python_runtime" python "$bundle/deploy/install_cli.py" \
  --destination "$cli_path" --check

# Each engine checks its own CLI at use time. Do not execute user binaries as root.
if [ -n "$relay" ] && [ "$service_manager" != supervisor ]; then
  echo "==> 为 $target_user 准备设备端。只使用 Codex 时无需安装 Claude Code。"
  if [ ! -x "$target_home/.local/bin/claude" ]; then
    echo "    默认路径未发现 Claude Code。需要使用时再安装，或在服务配置中指定 CLAUDE_BIN。"
  fi
fi

releases="$appdir/releases"
current="$appdir/current"
runtimes="$appdir/runtimes"
target="$releases/$release_name"
rollback_root="$appdir/rollback-data"
stage=""
previous=""
switched=0
service_had_file=0
service_backup=""
service_changed=0
device_had_file=0
device_backup=""
device_changed=0
unit_verify_dir=""
rollback_snapshot=""
snapshot_created=0
service_stopped=0
codex_stop_receipt=""
service_was_running=0
activation_committed=0
retention_generation=""

mkdir -p "$releases" "$runtimes" "$rollback_root"
if [ "$system" = darwin ]; then
  mkdir -p "$config_dir" "$(dirname "$service_file")" "$log_dir"
  chmod 0700 "$config_dir" "$rollback_root"
else
  install -d -o root -g root -m 0755 "$appdir" "$releases" "$runtimes"
  install -d -o root -g root -m 0700 "$config_dir"
  install -d -o root -g root -m 0700 "$rollback_root"
fi

if [ -L "$current" ]; then
  previous="$(readlink "$current")"
  case "$previous" in
    "$releases"/*) [ -d "$previous" ] || die "current points to a missing release" ;;
    *) die "current must point inside $releases" ;;
  esac
elif [ -e "$current" ]; then
  die "current must be a symlink"
fi
if [ -n "$adopt_root" ]; then
  [ -z "$relay" ] || die "migration preserves pairing; do not supply --relay or --pair"
  previous="$(
    "$bundle/bin/uv" run --no-project --no-env-file --managed-python \
      --python "$python_runtime" python "$bundle/deploy/adopt_wrapper.py" \
      --root "$adopt_root" --destination "$appdir" --user "$target_user"
  )"
fi
if [ "$system" = linux ] && [ -f "$service_file" ] && [ -z "$previous" ]; then
  die "existing Wrapper service is not registered here; use --adopt-root with its immutable root"
fi

linux_service() {
  "$target/.venv/bin/python" "$target/deploy/linux_service.py" "$1" \
    --profile "$linux_profile" --root "$appdir" "${@:2}"
}

restart_after_rollback() {
  if [ "$system" = darwin ]; then
    domain="gui/$(id -u)"
    launchctl bootout "$domain/$service_label" >/dev/null 2>&1 || true
    if [ "$service_was_running" -eq 1 ] && [ -n "$previous" ] && \
       [ -f "$service_file" ]; then
      launchctl bootstrap "$domain" "$service_file" >/dev/null 2>&1 &&
        launchctl kickstart -k "$domain/$service_label" >/dev/null 2>&1
    fi
  elif [ "${service_manager:-systemd}" = supervisor ]; then
    if [ "$service_was_running" -eq 1 ] && [ -n "$previous" ] && [ -f "$service_file" ]; then
      linux_service start || return 1
      for _attempt in $(seq 1 20); do
        if wrapper_service_active; then return 0; fi
        sleep 1
      done
      return 1
    else
      linux_service stop || return 1
      if [ "$service_had_file" -eq 0 ] && [ ! -e "$service_file" ]; then
        # Fresh rollback removed the definition; stop alone leaves a stale
        # group loaded in Supervisor. Forget only this transaction's group.
        linux_service remove || return 1
      fi
    fi
  else
    systemctl daemon-reload >/dev/null 2>&1 || return 1
    if [ "$service_was_running" -eq 1 ] && [ -n "$previous" ] && \
       [ -f "$service_file" ]; then
      systemctl restart "$service_label" >/dev/null 2>&1
    else
      systemctl stop "$service_label" >/dev/null 2>&1 || true
    fi
  fi
}

stop_wrapper_service() {
  if [ "$system" = darwin ]; then
    domain="gui/$(id -u)"
    launchctl bootout "$domain/$service_label" >/dev/null 2>&1 || true
  elif [ "${service_manager:-systemd}" = supervisor ]; then
    linux_service stop || return 1
  else
    systemctl stop "$service_label" >/dev/null 2>&1 || true
  fi
  for _attempt in $(seq 1 10); do
    if ! wrapper_service_active; then
      return 0
    fi
    sleep 1
  done
  return 1
}

wrapper_service_active() {
  if [ "$system" = darwin ]; then
    domain="gui/$(id -u)"
    launchctl print "$domain/$service_label" >/dev/null 2>&1
  elif [ "${service_manager:-systemd}" = supervisor ]; then
    linux_service state
  else
    systemctl is-active --quiet "$service_label"
  fi
}

cleanup() {
  status=$?
  trap - EXIT HUP INT TERM
  if [ -n "${codex_stop_receipt:-}" ] && [ -f "$codex_stop_receipt" ]; then
    service_stopped=1
    service_was_running=1
  fi
  if [ "$status" -ne 0 ] && [ "$activation_committed" -eq 0 ]; then
    rollback_ready=1
    if [ "$snapshot_created" -eq 1 ]; then
      # Never start old code against data migrated by the failed new release.
      # Stop the new process first, then restore the SQLite images and every
      # participant in the matching private profile-migration transaction.
      if ! stop_wrapper_service; then
        rollback_ready=0
        echo "ERROR: new wrapper could not be stopped; data was not restored" >&2
      elif ! "$target/.venv/bin/python" \
          "$target/deploy/work_registry_snapshot.py" restore \
          --snapshot "$rollback_snapshot"; then
        rollback_ready=0
        echo "ERROR: wrapper data restore failed; wrapper remains stopped" >&2
      fi
    fi
    if [ -n "${dsh_backup:-}" ] && [ -f "$dsh_backup/changes.json" ]; then
      "$target/.venv/bin/python" -IB "$target/deploy/install_dsh_handoff.py" \
        --wrapper-plist "$service_file" --backup "$dsh_backup" --restore || rollback_ready=0
    fi
    if [ "$switched" -eq 1 ]; then
      if [ -n "$adopt_root" ]; then
        # The original root/current was never modified. Restore the absent
        # managed link so a failed migration cannot masquerade as registration.
        rm -f -- "$current" || rollback_ready=0
      elif [ -n "$previous" ]; then
        if ! "$target/.venv/bin/python" "$target/deploy/atomic_symlink.py" \
            "$previous" "$current" >/dev/null 2>&1; then
          rollback_ready=0
        fi
      elif [ -L "$current" ]; then
        rm -f -- "$current" || rollback_ready=0
      fi
    fi
    if [ "$service_changed" -eq 1 ]; then
      if [ "$service_had_file" -eq 1 ] && [ -n "$service_backup" ]; then
        if [ "${service_manager:-systemd}" = supervisor ]; then
          linux_service restore --template "$service_backup" || rollback_ready=0
        else
          cp -p "$service_backup" "$service_file" >/dev/null 2>&1 || rollback_ready=0
        fi
      elif [ "$service_had_file" -eq 0 ] && [ -f "$service_file" ]; then
        rm -f -- "$service_file" || rollback_ready=0
      fi
    fi
    if [ "$device_changed" -eq 1 ] && [ "$device_had_file" -eq 1 ] &&
       [ -n "$device_backup" ]; then
      device_recovery="$device_file.failed-$release_name-$$"
      cp -p "$device_file" "$device_recovery" >/dev/null 2>&1 || \
        rollback_ready=0
      cp -p "$device_backup" "$device_file" >/dev/null 2>&1 || \
        rollback_ready=0
      echo "New device credential retained for recovery: $device_recovery" >&2
    elif [ "$device_changed" -eq 1 ]; then
      echo "New device credential retained for a retry: $device_file" >&2
    fi
    if [ "$rollback_ready" -eq 1 ] && [ -n "${activation_id:-}" ]; then
      "$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" \
        claude-restore --id "$activation_id" || rollback_ready=0
    fi
    if [ "$rollback_ready" -eq 1 ] && { [ "$service_stopped" -eq 1 ] || \
       [ "$switched" -eq 1 ] || [ "$service_changed" -eq 1 ]; }; then
      if ! restart_after_rollback; then
        rollback_ready=0
      fi
    fi
    if [ "$rollback_ready" -eq 1 ]; then
      if [ -n "$retention_generation" ]; then
        rollback_proof=()
        if [ -n "$previous" ] && [ "$service_was_running" -eq 1 ]; then
          rollback_proof=(--rollback-verified)
        elif [ -z "$previous" ] && [ "$service_was_running" -eq 0 ] && [ ! -e "$service_file" ]; then
          rollback_proof=(--rollback-verified)
        fi
        "$target/.venv/bin/python" "$target/deploy/release_retention.py" abort \
          --root "$appdir" --generation "$retention_generation" "${rollback_proof[@]}" || true
      fi
      if [ "$snapshot_created" -eq 1 ]; then
        echo "ERROR: wrapper activation failed; code/service state and wrapper data were restored" >&2
      elif [ "$switched" -eq 1 ] || [ "$service_changed" -eq 1 ] || [ "$service_stopped" -eq 1 ]; then
        echo "ERROR: wrapper activation failed; code/service changes were rolled back; wrapper data was not changed" >&2
      elif [ "$device_changed" -eq 1 ]; then
        echo "ERROR: wrapper setup failed before activation; see device credential recovery above; service, code and wrapper data were not changed" >&2
      else
        echo "ERROR: wrapper preflight failed before activation; existing service, code and wrapper data were not changed" >&2
      fi
    else
      echo "ERROR: wrapper activation failed; automatic rollback is incomplete; manual recovery is required" >&2
    fi
  elif [ "$status" -ne 0 ]; then
    echo "WARNING: Wrapper activation was committed; inspect it before retrying." >&2
  fi
  if [ -n "${activation_id:-}" ]; then
    activation_outcome=recovery_required
    if [ "$activation_committed" -eq 1 ]; then
      activation_outcome=succeeded
    elif [ "${rollback_ready:-0}" -eq 1 ]; then
      activation_outcome=unchanged
      if [ "$service_stopped" -eq 1 ] || [ "$switched" -eq 1 ] || [ "$snapshot_created" -eq 1 ]; then
        activation_outcome=rolled_back
      fi
    fi
    "$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" \
      finish --id "$activation_id" --value "$activation_outcome" || true
  fi
  [ -z "$stage" ] || rm -rf -- "$stage"
  [ -z "$service_backup" ] || rm -f -- "$service_backup"
  [ -z "$device_backup" ] || rm -f -- "$device_backup"
  [ -z "$unit_verify_dir" ] || rm -rf -- "$unit_verify_dir"
  [ -z "${linux_profile:-}" ] || rm -f -- "$linux_profile"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' HUP INT TERM

if [ -e "$service_file" ]; then
  if [ ! -f "$service_file" ] || [ -L "$service_file" ]; then
    die "$service_file must be a regular file"
  fi
  service_had_file=1
  service_backup="$(mktemp "${TMPDIR:-/tmp}/cc-remote-service.XXXXXX")"
  cp -p "$service_file" "$service_backup"
fi
if [ -e "$device_file" ]; then
  if [ ! -f "$device_file" ] || [ -L "$device_file" ]; then
    die "$device_file must be a regular file"
  fi
  device_had_file=1
  if [ -n "$relay" ] && [ "$replace_pair" -ne 1 ]; then
    die "已有设备凭据 $device_file。复用原连接请运行安装器 wrapper（不带 --relay 和 --pair），仅在确认更换设备时使用 --replace-pair。"
  fi
  if [ -n "$relay" ]; then
    device_backup="$(mktemp "${TMPDIR:-/tmp}/cc-remote-device.XXXXXX")"
    cp -p "$device_file" "$device_backup"
  fi
elif [ -z "$relay" ] && [ -z "$previous" ] && [ "$service_manager" != supervisor ]; then
  die "首次安装需要服务器地址。请在网页的设备中心复制安装命令，或添加 --relay https://你的域名。"
fi

if [ -d "$target" ]; then
  [ -x "$target/.venv/bin/python" ] || \
    die "existing release is incomplete: $target"
  cmp -s "$manifest" "$target/release-manifest.json" || \
    die "existing release manifest differs: $target"
  echo "==> reusing installed wrapper release $release_name"
else
  stage="$(mktemp -d "$releases/.staging-$release_name.XXXXXX")"
  echo "==> staging wrapper release $release_name"
  tar -C "$bundle" -cf - . | tar -C "$stage" -xf -
  UV_PYTHON_INSTALL_DIR="$runtimes" \
    "$stage/bin/uv" venv --no-project --managed-python --relocatable \
    --python "$python_runtime" "$stage/.venv"
  # A persistent uv cache would keep every wheel, including what is pruned
  # below. Keep it in the stage unless the operator has their own or is offline.
  (
    # UV_LINK_MODE=symlink would leave the packages dangling once it is gone.
    [ -n "${UV_CACHE_DIR:-}${UV_OFFLINE:-}" ] || \
      export UV_CACHE_DIR="$stage/.uv-cache" UV_LINK_MODE=hardlink
    "$stage/bin/uv" pip sync \
      --python "$stage/.venv/bin/python" \
      --require-hashes --only-binary=:all: \
      "$stage/requirements-wrapper.lock"
  )
  rm -rf "$stage/.uv-cache"
  (
    cd "$stage"
    PYTHONPATH="$stage" "$stage/.venv/bin/python" - <<'PY'
import claude_agent_sdk
import httpx
import PIL
import pydantic
import websockets
from cc_remote.wrapper.machine import WrapperMachine

assert WrapperMachine
PY
  )
  "$stage/.venv/bin/python" -I -B "$stage/deploy/slim_release.py" trim "$stage"
  if [ "$system" = linux ]; then
    chown -R root:root "$runtimes"
    chmod -R a+rX,go-w "$runtimes"
    chown -R root:root "$stage"
    find "$stage" -type d -exec chmod go-w {} +
    find "$stage" -type f -exec chmod go-w {} +
  fi
  if [ -n "$previous" ]; then
    "$stage/.venv/bin/python" -I -B "$stage/deploy/slim_release.py" share "$stage" "$previous"
  fi
  mv "$stage" "$target"
  stage=""
fi

# Keep base arguments in each array: Bash 3.2 treats empty arrays as unset with -u.
retention_args=(
  begin --root "$appdir" --release "$target" --previous "$previous" --role wrapper
  --home "$target_home" --service "$service_label" --service-file "$service_file"
  --config "$device_file" --config "$wrapper_env_file"
  --config "$appdir/installation.json"
)
if [ "$system" = linux ] && [ "$service_manager" = supervisor ]; then
  linux_profile="$(mktemp "${TMPDIR:-/tmp}/cc-remote-linux-service.XXXXXX")"
  "$target/.venv/bin/python" - "$target" "$linux_profile" "$service_label" "$target_user" "$target_home" "$service_file" "$wrapper_env_file" "$device_file" "$supervisor_config" <<'PY_BIND'
import json
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from deploy.linux_service import validate
keys = ['name', 'user', 'home', 'service_file', 'env_file', 'device_file', 'supervisor_config']
profile = validate(dict(manager='supervisor', **dict(zip(keys, sys.argv[3:]))))
Path(sys.argv[2]).write_text(json.dumps(profile))
PY_BIND
  preflight_args=(preflight)
  if [ "$adopt_supervisor" -eq 1 ]; then preflight_args+=(--adopt); fi
  [ -f "$wrapper_env_file" ] || die "Supervisor requires a prepared --env-file (see installation guide)"
  linux_service "${preflight_args[@]}"
  retention_args+=(--linux-service "$linux_profile")
fi

# Journal staging before its recovery set; admission still happens only after upstream checks.
# The installer's inherited flock owns its lifetime; a UI receipt never does.
activation_args=(--root "$appdir" begin --release "$target"
  --home "$target_home" --user "$target_user")
if [ "$system" = darwin ] && [ "$service_had_file" -eq 1 ]; then
  activation_args+=(--plist "$service_file")
elif [ "$system" = linux ] && [ -f "$wrapper_env_file" ]; then
  activation_args+=(--env-file "$wrapper_env_file")
fi
activation_id="$("$target/.venv/bin/python" "$target/deploy/activation.py" "${activation_args[@]}")"

if [ "$previous" != "$target" ]; then
  retention_generation="$(
    "$target/.venv/bin/python" "$target/deploy/release_retention.py" "${retention_args[@]}"
  )"
  "$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" \
    phase --id "$activation_id" --value waiting --generation "$retention_generation"
fi

if [ -n "$relay" ]; then
  if [ "$system" = darwin ] && [ "$dsh_handoff" -eq 0 ] && [ -z "$previous" ] &&
     [ -z "$pair_code" ] && [ -t 0 ] &&
     { [ -d "/Applications/DeepSeek Harness.app" ] || [ -d "$target_home/Applications/DeepSeek Harness.app" ] ||
       command -v dsh >/dev/null 2>&1; }; then
    echo "检测到 DSH。接入后将配置本机共享插件，启动或在空闲时重载 Web 服务，保留现有账号和会话。"
    echo "缺少兼容 CLI 时，将从 nodejs.org 和 registry.npmjs.org 下载专用 Node.js 和 DSH CLI，不更改全局安装。"
    echo "选否将跳过接入，保留现有设置。"
    while true; do
      printf '允许 cc-remote 接入 DSH，启用桌面共享与 Web 自动接管？[Y/n] '
      IFS= read -r answer || die "已取消安装。"
      case "$answer" in
        ""|[yY]|[yY][eE][sS]) dsh_handoff=1; break ;;
        [nN]|[nN][oO]) break ;;
        *) echo "请输入 y 或 n。" ;;
      esac
    done
  fi
  pair_args=(pair "$relay")
  if [ -n "$pair_code" ]; then
    pair_args+=("$pair_code")
  else
    echo "==> 运行环境已就绪，准备配对。"
  fi
  if [ -n "$device_name" ]; then
    pair_args+=(--name "$device_name")
  fi
  if [ "$replace_pair" -eq 1 ]; then
    pair_args+=(--replace)
  fi
  if [ "$system" = linux ] && [[ "$device_file" != *.json ]]; then
    pair_args+=(--env-file "$device_file")
  else
    pair_args+=(--config "$device_file")
  fi
  if [ "$system" = linux ] && [ "$service_manager" = supervisor ] && [[ "$device_file" = *.json ]] && [ "$target_user" != root ]; then
    # Native JSON credentials must be created by their actual owner, not root.
    (
      cd "$target"
      runuser -u "$target_user" -- env HOME="$target_home" PYTHONPATH="$target" \
        "$target/.venv/bin/python" -m cc_remote.device "${pair_args[@]}"
    )
  else
    (
      cd "$target"
      PYTHONPATH="$target" "$target/.venv/bin/python" \
        -m cc_remote.device "${pair_args[@]}"
    )
  fi
  device_changed=1
fi

if [ ! -f "$device_file" ] || [ -L "$device_file" ]; then
  # Older system services may keep their original token in wrapper.env.
  # Preserve that authority in place; never copy it into a new pairing file.
  if [ "$system" = linux ] && [ -n "$previous" ] && [ ! -e "$device_file" ] && [ ! -L "$device_file" ]; then
    "$target/.venv/bin/python" - "$wrapper_env_file" <<'PY'
from pathlib import Path
import sys
from dotenv import dotenv_values

path = Path(sys.argv[1])
if not path.is_file() or path.is_symlink():
    raise SystemExit("existing wrapper credential configuration is missing")
env = dotenv_values(path)
token = env.get("WRAPPER_TOKEN") or ""
if not env.get("RELAY_URL") or len(token) < 32 or token.startswith("change-me"):
    raise SystemExit("existing wrapper credentials are incomplete; inspect the installation")
PY
  else
    die "device credential is missing; provide --relay and enter the pairing code"
  fi
else
  chmod 0600 "$device_file"
fi

# Older update commands only invoke the downloaded installer. Check the Relay
# here too, before stopping or switching the local Wrapper, so their first
# upgrade has the same server-first behavior. Fresh pairing is a separate flow.
if [ -n "$previous" ] && [ -z "$relay" ]; then
  upstream_args=(--root "$appdir" --bundle "$target" --user "$target_user")
  if [ -n "$adopt_root" ]; then
    upstream_args+=(--previous-root "$adopt_root")
  fi
  if [ -n "${linux_profile:-}" ]; then upstream_args+=(--linux-service "$linux_profile"); fi
  if [ "$system" = darwin ]; then
    upstream_args+=(--service-label "$service_label")
  fi
  if [ -n "$relay_ssh" ]; then
    upstream_args+=(--relay-ssh "$relay_ssh")
  fi
  if [ "$allow_protocol_change" -eq 1 ]; then
    upstream_args+=(--allow-protocol-change)
  fi
  (
    cd "$target"
    PYTHONPATH="$target" "$target/.venv/bin/python" \
      -m cc_remote.update_relay "${upstream_args[@]}"
  )
fi

if [ -n "${linux_profile:-}" ] && [ -n "$service_backup" ]; then
  cmp -s "$service_backup" "$service_file" || die "Supervisor configuration changed during staging; retry after reconciling it"
fi

# Downloads must finish before the activation barrier. The apply phase only
# rechecks local dependencies and never fetches packages with the Wrapper down.
if [ "$dsh_handoff" -eq 1 ]; then
  if ! "$target/.venv/bin/python" -IB "$target/deploy/install_dsh_handoff.py" \
      --wrapper-plist "$service_file" --prepare; then
    echo "WARNING: DSH 准备未完成，保留原设置，继续安装 Wrapper。" >&2
    dsh_handoff=0
  fi
fi

# Mutable Work metadata and private wrapper control state live outside immutable
# release directories. Capture them before activation so a code rollback also
# restores the schemas understood by the previous wrapper.
if [ "$service_had_file" -eq 1 ]; then
  if [ "$system" = darwin ]; then
    domain="gui/$(id -u)"
    if launchctl print "$domain/$service_label" >/dev/null 2>&1; then
      service_was_running=1
    fi
  elif wrapper_service_active; then
    service_was_running=1
  fi
fi
if [ "$service_was_running" -eq 1 ]; then
  "$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" prepare --id "$activation_id"
fi
"$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" phase --id "$activation_id" --value stopping
if [ "$system" = linux ] && [ "$service_manager" = systemd ] && [ "$service_had_file" -eq 1 ]; then
  # Check existing units even when is-active was false: an activating/restarting
  # legacy service must not bypass the barrier. A stopped unit is a no-op.
  codex_stop_dir="$(mktemp -d "$rollback_root/codex-stop-$release_name.XXXXXX")"
  codex_stop_receipt="$codex_stop_dir/attempted.json"
  "$target/.venv/bin/python" "$target/deploy/check_codex_lifetime.py" \
    --unit "$service_label" --uid "$(id -u "$target_user")" \
    --stop-receipt "$codex_stop_receipt"
  if [ -f "$codex_stop_receipt" ]; then
    service_stopped=1
    service_was_running=1
  fi
elif [ "$service_was_running" -eq 1 ]; then
  # A lost stop response may still mean the original process stopped.
  # Include it in rollback recovery even when the stop call reports failure.
  service_stopped=1
  stop_wrapper_service || die "existing wrapper could not be stopped safely"
fi
"$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" phase --id "$activation_id" --value stopped
"$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" claude-switch --id "$activation_id"
rollback_snapshot="$(
  mktemp -d "$rollback_root/activation-$release_name.XXXXXX"
)"
snapshot_args=(
  snapshot
  --destination "$rollback_snapshot"
  --home "$target_home"
)
if [ "$system" = darwin ] && [ "$service_had_file" -eq 1 ]; then
  snapshot_args+=(--plist "$service_file")
elif [ "$system" = linux ] && [ -f "$wrapper_env_file" ]; then
  snapshot_args+=(--env-file "$wrapper_env_file")
fi
if [ -n "${linux_profile:-}" ]; then
  linux_service snapshot --destination "$rollback_snapshot"
else
  "$target/.venv/bin/python" "$target/deploy/work_registry_snapshot.py" \
    "${snapshot_args[@]}" >/dev/null
fi
snapshot_created=1
"$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" phase --id "$activation_id" \
  --value snapshotted --snapshot "$rollback_snapshot"

if [ "$system" = darwin ]; then
  "$target/.venv/bin/python" - \
    "$target/deploy/com.muggle.cc-remote.wrapper.plist.in" \
    "$service_file" "$current" "$target_home" "$log_dir" \
    "$service_backup" "$service_label" <<'PY'
import os
from pathlib import Path
import plistlib
import sys
from xml.sax.saxutils import escape

source, destination, current, home, log_dir = map(Path, sys.argv[1:6])
previous_plist = Path(sys.argv[6]) if sys.argv[6] else None
text = source.read_text(encoding="utf-8")
previous_environment = {}
work_roots = {
    "CLAUDE_WORK_ROOT": str(home / ".claude" / "cc-remote" / "work"),
    "CODEX_WORK_ROOT": str(home / ".codex" / "cc-remote" / "work"),
}
if previous_plist is not None:
    with previous_plist.open("rb") as stream:
        previous = plistlib.load(stream)
    environment = previous.get("EnvironmentVariables", {})
    if isinstance(environment, dict):
        previous_environment = environment
        for key in work_roots:
            value = environment.get(key)
            if isinstance(value, str) and value:
                work_roots[key] = value
values = {
    "__CURRENT__": escape(str(current)),
    "__HOME__": escape(str(home)),
    "__LOG_DIR__": escape(str(log_dir)),
    "__CLAUDE_WORK_ROOT__": escape(work_roots["CLAUDE_WORK_ROOT"]),
    "__CODEX_WORK_ROOT__": escape(work_roots["CODEX_WORK_ROOT"]),
}
for marker, value in values.items():
    text = text.replace(marker, value)
if any(marker in text for marker in values):
    raise SystemExit("unresolved LaunchAgent template marker")
staged = destination.with_name(f".{destination.name}.new")
payload = plistlib.loads(text.encode("utf-8"))
payload["Label"] = sys.argv[7]
# Operator configuration (including the independent Claude service endpoint)
# survives a Wrapper upgrade. New installs still use the secret-free template.
environment = payload["EnvironmentVariables"]
environment.update(previous_environment)

def same_log_path(left, right):
    if not isinstance(left, str) or not isinstance(right, str) or not left or not right:
        return False
    if os.path.realpath(left) == os.path.realpath(right):
        return True
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False

if previous_plist is not None:
    if isinstance(previous.get("StandardOutPath"), str):
        payload["StandardOutPath"] = previous["StandardOutPath"]
    stderr = previous.get("StandardErrorPath")
    if isinstance(stderr, str) and not any(same_log_path(stderr, path) for path in (
            str(log_dir / "wrapper.stderr.log"), payload["StandardErrorPath"])):
        payload["StandardErrorPath"] = stderr
        if "CC_REMOTE_WRAPPER_LOG_FILE" not in previous_environment:
            environment.pop("CC_REMOTE_WRAPPER_LOG_FILE", None)
# A launchd descriptor must never keep appending to the archived inode.
if any(same_log_path(environment.get("CC_REMOTE_WRAPPER_LOG_FILE"), payload[key])
       for key in ("StandardOutPath", "StandardErrorPath")):
    environment.pop("CC_REMOTE_WRAPPER_LOG_FILE", None)
staged.write_bytes(plistlib.dumps(payload))
staged.replace(destination)
PY
  service_changed=1
  chmod 0644 "$service_file"
  plutil -lint "$service_file" >/dev/null
  # The Wrapper is stopped and its rollback snapshot is durable. Register
  # sockets before startup so enabling handoff never needs a second restart.
  if [ "$dsh_handoff" -eq 1 ]; then
    dsh_backup="$rollback_snapshot/dsh-handoff"
    if "$target/.venv/bin/python" -IB "$target/deploy/install_dsh_handoff.py" \
        --wrapper-plist "$service_file" --backup "$dsh_backup"; then
      :
    else
      dsh_result=$?
      if [ "$dsh_result" -ne 1 ] || [ -f "$dsh_backup/changes.json" ]; then
        die "DSH 配置事务未完成，正在回退安装。"
      fi
      echo "WARNING: 未启用 DSH 自动接管，继续安装 Wrapper，保留原 DSH 设置。" >&2
    fi
  fi
elif [ "$service_manager" = supervisor ]; then
  linux_service render --template "$target/deploy/cc-remote-wrapper.service"
  service_changed=1
else
  if [ ! -e "$wrapper_env_file" ]; then
    umask 077
    env_stage="$(mktemp "$config_dir/.wrapper.env.XXXXXX")"
    {
      printf 'CC_CWD=%s\n' "$target_home"
      printf 'CLAUDE_BIN=%s/.local/bin/claude\n' "$target_home"
      printf 'CLAUDE_WORK_ROOT=%s/.claude/cc-remote/work\n' "$target_home"
      printf 'CODEX_WORK_ROOT=%s/.codex/cc-remote/work\n' "$target_home"
      printf '%s\n' \
        'CC_REMOTE_CODEX_DAEMON=auto' \
        'WRAPPER_INBOX_CAP=1024' \
        'WRAPPER_SEND_QUEUE_CAP=8192' \
        'LOG_LEVEL=INFO'
    } > "$env_stage"
    install -o root -g root -m 0600 "$env_stage" "$wrapper_env_file"
    rm -f -- "$env_stage"
  else
    if [ ! -f "$wrapper_env_file" ] || \
        [ -L "$wrapper_env_file" ]; then
      die "$wrapper_env_file must be a regular file"
    fi
    chmod 0600 "$wrapper_env_file"
  fi
  "$target/.venv/bin/python" - \
    "$target/deploy/cc-remote-wrapper.service" "$service_file" \
    "$target_user" "$current" "$target_home" "$adopt_root" "$service_backup" <<'PY'
from pathlib import Path
import sys

source, destination = map(Path, sys.argv[1:3])
user, current, home, legacy, backup = sys.argv[3:]
if backup:
    sys.path.insert(0, str(source.parents[1]))
    from deploy.adopt_wrapper import rebase_service
    old_current = Path(legacy) / "current" if legacy else Path(current)
    text = rebase_service(Path(backup).read_text(encoding="utf-8"), old_current, Path(current), user)
else:
    text = source.read_text(encoding="utf-8")
    text = text.replace("youruser", user)
    text = text.replace("/path/to/cc-remote", current)
    text = text.replace(f"/home/{user}", home)
staged = destination.with_name(f".{destination.name}.new")
staged.write_text(text, encoding="utf-8")
staged.replace(destination)
PY
  service_changed=1
  chmod 0644 "$service_file"
  unit_verify_dir="$(mktemp -d /run/cc-remote-wrapper-unit.XXXXXX)"
  sed "s#$current#$target#g" "$service_file" \
    > "$unit_verify_dir/cc-remote-wrapper.service"
  systemd-analyze verify \
    "$unit_verify_dir/cc-remote-wrapper.service" >/dev/null
  rm -rf -- "$unit_verify_dir"
  unit_verify_dir=""
fi

"$target/.venv/bin/python" "$target/deploy/atomic_symlink.py" "$target" "$current"
switched=1
activation_started="$(date +%s)"
"$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" phase --id "$activation_id" --value verifying

if [ "$system" = darwin ]; then
  domain="gui/$(id -u)"
  launchctl bootout "$domain/$service_label" >/dev/null 2>&1 || true
  launchctl bootstrap "$domain" "$service_file"
  launchctl kickstart -k "$domain/$service_label"
  launchctl print "$domain/$service_label" >/dev/null
elif [ "$service_manager" = supervisor ]; then
  linux_service start
  for _attempt in $(seq 1 20); do
    if wrapper_service_active; then break; fi
    sleep 1
  done
  wrapper_service_active || die "Supervisor Wrapper did not start"
else
  systemctl daemon-reload
  systemctl enable "$service_label"
  systemctl restart "$service_label"
  systemctl is-active --quiet "$service_label"
fi

migration_ready=0
for _attempt in $(seq 1 20); do
  if "$target/.venv/bin/python" \
      "$target/deploy/work_registry_snapshot.py" verify \
      --snapshot "$rollback_snapshot" >/dev/null 2>&1; then
    migration_ready=1
    break
  fi
  wrapper_service_active || break
  sleep 1
done
if [ "$migration_ready" -ne 1 ]; then
  "$target/.venv/bin/python" \
    "$target/deploy/work_registry_snapshot.py" verify \
    --snapshot "$rollback_snapshot" || true
  die "Claude/Codex Work profile migrations did not become ready"
fi
"$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" claude-verify --id "$activation_id"

# The real Wrapper prepares and probes each account as the service user. Read
# its fresh result here; never run a user's Codex binary as the Linux installer.
codex_check_args=(--home "$target_home" --release "$target" --after "$activation_started")
if [ "$system" = darwin ]; then
  codex_check_args+=(--plist "$service_file")
elif [ -n "${linux_profile:-}" ]; then
  codex_check_args+=(--state-dir "$(linux_service probe-state)")
else
  codex_check_args+=(--env-file "$wrapper_env_file")
fi
echo "==> checking Codex shared connections (no model messages)"
if ! "$target/.venv/bin/python" "$target/deploy/check_codex_readiness.py" \
    "${codex_check_args[@]}"; then
  echo "WARNING: Wrapper is installed; Codex sharing still needs attention."
fi

if [ -n "${linux_profile:-}" ]; then linux_service health; fi

# Keep registration after the interruptible readiness check. Once it succeeds,
# post-install output failures must not roll back a registered installation.
cli_args=(--root "$appdir" --destination "$cli_path" --role wrapper --user "$target_user")
if [ "$system" = darwin ]; then
  cli_args+=(--service-label "$service_label")
elif [ -n "${linux_profile:-}" ]; then
  cli_args+=(--linux-service "$linux_profile")
fi
"$target/.venv/bin/python" "$target/deploy/install_cli.py" "${cli_args[@]}"
activation_committed=1
"$target/.venv/bin/python" "$target/deploy/activation.py" --root "$appdir" \
  finish --id "$activation_id" --value succeeded

# The downloaded installer owns retention, so even an older update command gets
# the new policy. Never roll back a committed activation because cleanup defers.
if [ -n "$retention_generation" ]; then
  if "$target/.venv/bin/python" "$target/deploy/release_retention.py" commit \
      --root "$appdir" --generation "$retention_generation" --snapshot "$rollback_snapshot"; then
    if [ -n "${CC_REMOTE_DEPLOY_STAGE:-}" ]; then
      "$target/.venv/bin/python" "$target/deploy/retention_staging.py" finish \
        --root "$appdir" --stage "$CC_REMOTE_DEPLOY_STAGE" || \
        echo "WARNING: Deployment staging still needs its activation outcome verified."
    fi
    scan_args=(prune --root "$appdir")
    if [ "$system" = darwin ]; then scan_args+=(--authorize-system-scan); fi
    "$target/.venv/bin/python" "$target/deploy/release_retention.py" "${scan_args[@]}" || \
      echo "WARNING: Older backups retained; inspect the retention report before cleanup."
  else
    echo "WARNING: Installed, but retention acceptance is incomplete; all backups retained."
  fi
fi

"$target/.venv/bin/python" "$target/deploy/retention_job.py" install --root "$appdir" || \
  echo "WARNING: Deferred cleanup scheduling needs attention; use cc-remote cleanup to retry."

echo
echo "Wrapper v$version installed from $git_sha."
if [ -n "$relay" ]; then
  echo "设备端已安装。请回到设备中心确认在线，再选择已登录的引擎。"
fi
echo "Active release: $target"
if [ -n "$previous" ] && [ "$previous" != "$target" ]; then
  echo "Previous release retained for rollback: $previous"
  echo "Matching wrapper data snapshot: $rollback_snapshot"
fi
if [ "$system" = darwin ]; then
  echo "Logs: $log_dir"
elif [ "${service_manager:-systemd}" = supervisor ]; then
  echo "Logs: supervisorctl -c $supervisor_config tail $service_label"
else
  echo "Logs: journalctl -u $service_label -f"
fi
echo "Updates: $cli_path update (check only: $cli_path update --check)"
if [ "$system" = darwin ] && ! command -v cc-remote >/dev/null 2>&1; then
  echo 'Add ~/.local/bin to PATH to use the cc-remote command.'
fi
