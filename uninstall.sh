#!/bin/bash
# SPDX-License-Identifier: MIT

set -e
set -o pipefail

# AutoShore for Victron GX uninstaller.
#
# The installer owns /data/autoshore, the /service/autoshore symlink, and one
# exact line in /data/rc.local. This script deliberately refuses to remove
# paths that do not match that layout.

SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

# --- CLI option handling ---
usage() {
  cat <<'EOF'
Usage: ./uninstall.sh [options]

Options:
  -h, --help                 Show this help text.
      --address ADDRESS      Use this GX device IPv4 address or .local hostname.
      --key PATH             Use this SSH private key instead of password authentication.
      --non-interactive      Do not prompt; requires --address and uses --key or SSH agent.
      --force                Confirm the approved removal plan without prompting.
      --dry-run              Inspect the GX device and print planned changes only.
      --keep-data            Keep /data/autoshore, including configuration and price caches.
      --purge-logs           Also remove /var/log/autoshore after confirmation.
EOF
}

CLI_ADDRESS=""
CLI_KEY=""
CLI_ADDRESS_PROVIDED=false
CLI_KEY_PROVIDED=false
CLI_NON_INTERACTIVE=false
CLI_FORCE=false
CLI_DRY_RUN=false
CLI_KEEP_DATA=false
CLI_PURGE_LOGS=false
OPTIND=1
OPTERR=0

while getopts ":h-:" opt; do
  case "$opt" in
    h)
      usage
      exit 0
      ;;
    -)
      case "$OPTARG" in
        help)
          usage
          exit 0
          ;;
        address)
          if (( OPTIND > $# )) || [[ -z "${!OPTIND}" ]]; then
            echo "Error: --address requires a value." >&2
            exit 2
          fi
          CLI_ADDRESS="${!OPTIND}"
          CLI_ADDRESS_PROVIDED=true
          ((OPTIND++))
          ;;
        address=*)
          CLI_ADDRESS="${OPTARG#address=}"
          if [[ -z "$CLI_ADDRESS" ]]; then
            echo "Error: --address requires a value." >&2
            exit 2
          fi
          CLI_ADDRESS_PROVIDED=true
          ;;
        key)
          if (( OPTIND > $# )) || [[ -z "${!OPTIND}" ]]; then
            echo "Error: --key requires a value." >&2
            exit 2
          fi
          CLI_KEY="${!OPTIND}"
          CLI_KEY_PROVIDED=true
          ((OPTIND++))
          ;;
        key=*)
          CLI_KEY="${OPTARG#key=}"
          if [[ -z "$CLI_KEY" ]]; then
            echo "Error: --key requires a value." >&2
            exit 2
          fi
          CLI_KEY_PROVIDED=true
          ;;
        non-interactive)
          CLI_NON_INTERACTIVE=true
          ;;
        force)
          CLI_FORCE=true
          ;;
        dry-run)
          CLI_DRY_RUN=true
          ;;
        keep-data)
          CLI_KEEP_DATA=true
          ;;
        purge-logs)
          CLI_PURGE_LOGS=true
          ;;
        *)
          echo "Error: unknown option --$OPTARG." >&2
          usage >&2
          exit 2
          ;;
      esac
      ;;
    \?)
      echo "Error: unknown option -$OPTARG." >&2
      usage >&2
      exit 2
      ;;
  esac
done
shift "$((OPTIND - 1))"

# --- Validate CLI options ---
if (( $# > 0 )); then
  echo "Error: unexpected argument '$1'." >&2
  usage >&2
  exit 2
fi

if [[ "$CLI_NON_INTERACTIVE" == true && "$CLI_FORCE" != true && "$CLI_DRY_RUN" != true ]]; then
  echo "Error: --non-interactive requires --force unless --dry-run is supplied." >&2
  exit 2
fi

if [[ "$CLI_NON_INTERACTIVE" == true && "$CLI_ADDRESS_PROVIDED" != true ]]; then
  echo "Error: --non-interactive requires --address." >&2
  exit 2
fi

# --- Check that SSH is available on this machine ---
if ! command -v ssh >/dev/null 2>&1; then
  echo "Error: command 'ssh' was not found on this machine." >&2
  exit 1
fi

ADDR="$CLI_ADDRESS"
ADDR_FROM_CLI="$CLI_ADDRESS_PROVIDED"
SSH_KEY_PATH="$CLI_KEY"
SSH_KEY_FROM_CLI="$CLI_KEY_PROVIDED"

# --- Explain the uninstaller scope ---
if [[ "$CLI_NON_INTERACTIVE" != true ]]; then
  cat <<'EOF'
This uninstaller removes the AutoShore service from a Victron GX device.
It does not remove SSH access or change other device configuration.
EOF
fi

# --- Choose SSH authentication method ---
SSH_AUTH_OPTS=()
AUTH_METHOD=""

if [[ "$SSH_KEY_FROM_CLI" == true || "$CLI_NON_INTERACTIVE" == true ]]; then
  AUTH_METHOD="key"
else
  while true; do
    read -rp "Use a password or SSH key to log in? [password/key] " AUTH_METHOD
    case "$AUTH_METHOD" in
      [Pp]|[Pp][Aa][Ss][Ss]|[Pp][Aa][Ss][Ss][Ww][Oo][Rr][Dd])
        AUTH_METHOD="password"
        break
        ;;
      [Kk]|[Kk][Ee][Yy])
        AUTH_METHOD="key"
        break
        ;;
      *) echo "Please answer password or key." ;;
    esac
  done
fi

if [[ "$AUTH_METHOD" == password ]]; then
  SSH_AUTH_OPTS=(
    -o PreferredAuthentications=password,keyboard-interactive
    -o PubkeyAuthentication=no
  )
else
  if [[ "$SSH_KEY_FROM_CLI" == false ]]; then
    read -rp "Private key path (leave blank for ssh-agent/default keys): " SSH_KEY_PATH
  fi

  while true; do
    if [[ "$SSH_KEY_PATH" == "~/"* ]]; then
      SSH_KEY_PATH="$HOME/${SSH_KEY_PATH:2}"
    fi

    if [[ -z "$SSH_KEY_PATH" || -r "$SSH_KEY_PATH" ]]; then
      break
    fi

    echo "Error: private key '$SSH_KEY_PATH' is not readable." >&2
    if [[ "$SSH_KEY_FROM_CLI" == true && "$CLI_NON_INTERACTIVE" == true ]]; then
      echo "Error: --non-interactive prevents retrying --key." >&2
      exit 2
    fi

    read -rp "Private key path (leave blank for ssh-agent/default keys): " SSH_KEY_PATH
    SSH_KEY_FROM_CLI=false
  done

  SSH_AUTH_OPTS=(
    -o PreferredAuthentications=publickey
    -o PasswordAuthentication=no
    -o KbdInteractiveAuthentication=no
  )
  if [[ -n "$SSH_KEY_PATH" ]]; then
    SSH_AUTH_OPTS+=(-i "$SSH_KEY_PATH" -o IdentitiesOnly=yes)
  fi
fi

# --- Prompt for target device address ---
while true; do
  if [[ "$ADDR_FROM_CLI" == true ]]; then
    echo "Using address from --address: $ADDR"
  else
    read -rp "Enter address (leave blank to use venus.local, or type exit): " ADDR
  fi

  case "$ADDR" in
    [Ee][Xx][Ii][Tt]|[Qq][Uu][Ii][Tt])
      echo "Aborted by user."
      exit 0
      ;;
  esac

  if [[ -z "$ADDR" ]]; then
    ADDR="venus.local"
  fi

  OCTET='(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])'
  if [[ "$ADDR" =~ ^($OCTET\.){3}$OCTET$ ]] || [[ "$ADDR" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*\.local$ ]]; then
    break
  fi

  echo "Error: '$ADDR' is not a valid IPv4 address or .local hostname. Please try again." >&2
  if [[ "$ADDR_FROM_CLI" == true && "$CLI_NON_INTERACTIVE" == true ]]; then
    echo "Error: --non-interactive prevents retrying --address." >&2
    exit 2
  fi
  ADDR=""
  ADDR_FROM_CLI=false
done

USER="root@$ADDR"
CTRL_SOCK="/tmp/ssh-autoshore-root@${ADDR}:22"
MASTER_STARTED=false

# --- Clean up the SSH control connection ---
cleanup_ssh() {
  if [[ "$MASTER_STARTED" == true ]]; then
    ssh -F /dev/null -O exit -o ControlPath="$CTRL_SOCK" "$USER" 2>/dev/null || true
  fi
}

fail() {
  echo "Error: $1" >&2
  cleanup_ssh
  exit 1
}

trap cleanup_ssh EXIT

# --- Configure SSH host-key handling ---
SSH_HOSTKEY_OPTS=(
  -o StrictHostKeyChecking=no
  -o UserKnownHostsFile=/dev/null
  -o GlobalKnownHostsFile=/dev/null
  -o LogLevel=ERROR
)

# --- Open or reuse the master SSH connection ---
if ssh -F /dev/null -O check -o ControlPath="$CTRL_SOCK" "$USER" >/dev/null 2>&1; then
  echo "Reusing existing SSH control connection to $USER ..."
else
  if [[ -S "$CTRL_SOCK" ]]; then
    echo "Removing stale SSH control socket..."
    rm -f "$CTRL_SOCK" || fail "could not remove stale SSH control socket: $CTRL_SOCK"
  fi

  echo "Connecting to $USER ..."
  ssh -MNf \
    -F /dev/null \
    -o HostKeyAlgorithms=+ecdsa-sha2-nistp256 \
    -o ConnectTimeout=15 \
    -o ServerAliveInterval=5 \
    -o ServerAliveCountMax=3 \
    -o ControlPath="$CTRL_SOCK" \
    -o ControlPersist=5m \
    "${SSH_AUTH_OPTS[@]}" \
    "${SSH_HOSTKEY_OPTS[@]}" \
    "$USER" || fail "could not establish SSH connection to $ADDR. Check the address, that SSH on LAN is enabled, and that the selected authentication method is available for root."
  MASTER_STARTED=true
fi

# --- Build the multiplexed SSH command ---
SSH=(
  ssh
  -F /dev/null
  -o HostKeyAlgorithms=+ecdsa-sha2-nistp256
  -o ControlPath="$CTRL_SOCK"
  "${SSH_AUTH_OPTS[@]}"
  "${SSH_HOSTKEY_OPTS[@]}"
  "$USER"
)

# --- Check that device is actually a Victron GX device ---
echo "Verifying device is a Victron GX device..."
"${SSH[@]}" "grep -Fq 'Victron Energy' /opt/victronenergy/version && grep -Fq 'Victron Energy' /etc/issue" \
  || fail "target does not appear to be a Victron GX device."

# --- Inspect AutoShore-owned paths on the GX device ---
echo "Inspecting the existing AutoShore installation..."
INVENTORY="$("${SSH[@]}" '
set -eu
INSTALL_DIR=/data/autoshore
SERVICE_LINK=/service/autoshore
RC_LOCAL=/data/rc.local
AUTOSHORE_LINE="ln -sf /data/autoshore/service /service/autoshore"

if [ -e "$INSTALL_DIR" ] || [ -L "$INSTALL_DIR" ]; then
  if [ -d "$INSTALL_DIR" ] && [ -f "$INSTALL_DIR/autoshore.py" ] && [ -f "$INSTALL_DIR/VERSION" ] && [ -f "$INSTALL_DIR/service/run" ]; then
    printf "installation=owned\n"
  else
    printf "installation=unexpected\n"
  fi
else
  printf "installation=absent\n"
fi

if [ -L "$SERVICE_LINK" ]; then
  if [ "$(readlink "$SERVICE_LINK")" = /data/autoshore/service ]; then
    printf "service=owned\n"
  else
    printf "service=unexpected\n"
  fi
elif [ -e "$SERVICE_LINK" ]; then
  printf "service=unexpected\n"
else
  printf "service=absent\n"
fi

if [ -L "$RC_LOCAL" ] || { [ -e "$RC_LOCAL" ] && [ ! -f "$RC_LOCAL" ]; }; then
  printf "rc_local=unexpected\n"
  startup_count=0
elif [ -f "$RC_LOCAL" ]; then
  printf "rc_local=owned-or-user-file\n"
  startup_count=$(grep -Fxc "$AUTOSHORE_LINE" "$RC_LOCAL" || true)
else
  printf "rc_local=absent\n"
  startup_count=0
fi
printf "startup_count=%s\n" "$startup_count"

if [ -d /var/log/autoshore ]; then
  printf "logs=present\n"
else
  printf "logs=absent\n"
fi
')" || fail "could not inspect the AutoShore installation."

INSTALLATION=""
SERVICE=""
STARTUP_COUNT=""
LOGS=""
RC_LOCAL=""
while IFS='=' read -r key value; do
  case "$key" in
    installation) INSTALLATION="$value" ;;
    service) SERVICE="$value" ;;
    startup_count) STARTUP_COUNT="$value" ;;
    logs) LOGS="$value" ;;
    rc_local) RC_LOCAL="$value" ;;
    *) fail "received an unexpected inspection response from the device." ;;
  esac
done <<< "$INVENTORY"

# --- Reject incomplete or modified installations ---
if [[ "$INSTALLATION" == unexpected || "$SERVICE" == unexpected || "$RC_LOCAL" == unexpected || ! "$STARTUP_COUNT" =~ ^[0-9]+$ || "$STARTUP_COUNT" -gt 1 ]]; then
  fail "the target has an incomplete or modified AutoShore footprint; refusing to remove paths automatically."
fi

if [[ "$INSTALLATION" == absent && "$SERVICE" == absent && "$STARTUP_COUNT" == 0 ]]; then
  if [[ "$CLI_PURGE_LOGS" == true && "$LOGS" == present ]]; then
    echo "Only /var/log/autoshore remains. --purge-logs may remove it."
  else
    echo "AutoShore is not installed on this device. No changes made."
    exit 0
  fi
fi

# --- Display and confirm the removal plan ---
echo "Removal plan:"
if [[ "$STARTUP_COUNT" == 1 ]]; then
  echo "  - Remove AutoShore's startup line from /data/rc.local"
fi
if [[ "$SERVICE" == owned ]]; then
  echo "  - Stop and unlink /service/autoshore"
fi
if [[ "$CLI_KEEP_DATA" == true ]]; then
  echo "  - Keep /data/autoshore, including configuration and price caches"
elif [[ "$INSTALLATION" == owned ]]; then
  echo "  - Remove /data/autoshore, including configuration and price caches"
fi
if [[ "$CLI_PURGE_LOGS" == true && "$LOGS" == present ]]; then
  echo "  - Remove /var/log/autoshore"
elif [[ "$LOGS" == present ]]; then
  echo "  - Keep /var/log/autoshore"
fi

if [[ "$CLI_DRY_RUN" == true ]]; then
  echo "Dry run complete. No changes made."
  exit 0
fi

if [[ "$CLI_FORCE" != true ]]; then
  while true; do
    read -rp "Apply this removal plan? [y/n] " CONFIRM
    case "$CONFIRM" in
      [Yy]|[Yy][Ee][Ss]) break ;;
      [Nn]|[Nn][Oo])
        echo "Uninstallation cancelled by user."
        exit 0
        ;;
      *) echo "Please answer y(es) or n(o)." ;;
    esac
  done
fi

# --- Remove the persistent startup entry ---
if [[ "$STARTUP_COUNT" == 1 ]]; then
  echo "Removing AutoShore's startup entry..."
  "${SSH[@]}" '
set -eu
RC_LOCAL=/data/rc.local
AUTOSHORE_LINE="ln -sf /data/autoshore/service /service/autoshore"
TMP_FILE="${RC_LOCAL}.autoshore.$$"

[ -f "$RC_LOCAL" ]
[ "$(grep -Fxc "$AUTOSHORE_LINE" "$RC_LOCAL" || true)" = 1 ]
trap "rm -f \"$TMP_FILE\"" EXIT HUP INT TERM
cp -p "$RC_LOCAL" "$TMP_FILE"
awk -v line="$AUTOSHORE_LINE" '"'"'$0 != line { print }'"'"' "$RC_LOCAL" > "$TMP_FILE"
chmod +x "$TMP_FILE"
mv "$TMP_FILE" "$RC_LOCAL"
trap - EXIT HUP INT TERM
' || fail "could not remove AutoShore's startup entry from rc.local."
fi

# --- Stop and unlink the runit service ---
if [[ "$SERVICE" == owned ]]; then
  echo "Stopping and unlinking the AutoShore service..."
  "${SSH[@]}" '
set -eu
SERVICE_LINK=/service/autoshore
[ -L "$SERVICE_LINK" ]
[ "$(readlink "$SERVICE_LINK")" = /data/autoshore/service ]
  svc -d "$SERVICE_LINK"

attempt=0
while [ "$attempt" -lt 10 ]; do
  status=$(svstat "$SERVICE_LINK" 2>&1 || true)
  if ! printf "%s\n" "$status" | grep -Eq "up \\(pid [0-9]+\\)"; then
    rm "$SERVICE_LINK"
    exit 0
  fi
  attempt=$((attempt + 1))
  sleep 1
done

printf "AutoShore service did not stop: %s\n" "$status" >&2
exit 1
' || fail "could not stop and unlink the AutoShore service. No data was deleted."
fi

# --- Remove AutoShore data unless it was retained ---
if [[ "$CLI_KEEP_DATA" != true && "$INSTALLATION" == owned ]]; then
  echo "Removing AutoShore data..."
  "${SSH[@]}" '
set -eu
INSTALL_DIR=/data/autoshore
[ -d "$INSTALL_DIR" ]
[ ! -L "$INSTALL_DIR" ]
[ -f "$INSTALL_DIR/autoshore.py" ]
[ -f "$INSTALL_DIR/VERSION" ]
[ -f "$INSTALL_DIR/service/run" ]
rm -rf "$INSTALL_DIR"
' || fail "could not remove /data/autoshore."
fi

# --- Remove logs only when explicitly requested ---
if [[ "$CLI_PURGE_LOGS" == true && "$LOGS" == present ]]; then
  echo "Removing AutoShore logs..."
  "${SSH[@]}" '[ -d /var/log/autoshore ] && [ ! -L /var/log/autoshore ] && rm -rf /var/log/autoshore' \
    || fail "could not remove /var/log/autoshore."
fi

# --- Verify the requested removal completed ---
echo "Verifying removal..."
VERIFY="$("${SSH[@]}" '
set -eu
AUTOSHORE_LINE="ln -sf /data/autoshore/service /service/autoshore"
[ ! -e /service/autoshore ] && [ ! -L /service/autoshore ]
if [ -f /data/rc.local ]; then
  [ "$(grep -Fxc "$AUTOSHORE_LINE" /data/rc.local || true)" = 0 ]
fi
')" || fail "removal verification failed. Check the reported paths on the GX device."

if [[ "$CLI_KEEP_DATA" != true && "$INSTALLATION" == owned ]]; then
  "${SSH[@]}" '[ ! -e /data/autoshore ]' || fail "removal verification found /data/autoshore still present."
fi
if [[ "$CLI_PURGE_LOGS" == true && "$LOGS" == present ]]; then
  "${SSH[@]}" '[ ! -e /var/log/autoshore ]' || fail "removal verification found /var/log/autoshore still present."
fi

echo "AutoShore uninstallation complete."
