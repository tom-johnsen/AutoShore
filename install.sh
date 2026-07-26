#!/bin/bash
# SPDX-License-Identifier: MIT

set -e
set -o pipefail

# AutoShore for Victron GX Installer

# --- Check if install.sh is ran from another folder and correct it if so ---
SCRIPT_DIR="$(cd -- "$(dirname -- "$0")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

# --- CLI option skeleton ---
usage() {
  cat <<'EOF'
Usage: ./install.sh [options]

Options:
  -h, --help                 Show this help text.
      --address ADDRESS      Use this GX device IPv4 address or .local hostname.
      --key PATH             Use this SSH private key instead of password authentication.
      --non-interactive      Skip prerequisite text and confirmation; do not retry supplied values.
      --force                Skip reinstall and configuration prompts; overwrite configuration.
EOF
}

CLI_ADDRESS=""
CLI_KEY=""
CLI_ADDRESS_PROVIDED=false
CLI_KEY_PROVIDED=false
CLI_NON_INTERACTIVE=false
CLI_FORCE=false
CLI_OPTIONS_USED=false
OPTIND=1
OPTERR=0

# getopts has no native long-option support; -: lets this parser handle it.
while getopts ":h-:" opt; do
  case "$opt" in
    h)
      usage
      exit 0
      ;;
    -)
      CLI_OPTIONS_USED=true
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

if (( $# > 0 )); then
  echo "Error: unexpected argument '$1'." >&2
  usage >&2
  exit 2
fi

ADDR="$CLI_ADDRESS"
ADDR_FROM_CLI="$CLI_ADDRESS_PROVIDED"
SSH_KEY_PATH="$CLI_KEY"
SSH_KEY_FROM_CLI="$CLI_KEY_PROVIDED"

if [[ "$CLI_OPTIONS_USED" == true ]]; then
  echo "CLI options: address=${CLI_ADDRESS:-<interactive>} key=${CLI_KEY:-<password-or-agent>} non-interactive=$CLI_NON_INTERACTIVE force=$CLI_FORCE"
fi

# --- Check that the files are present ---
for f in \
    src/autoshore.py \
    config/autoshore.conf \
    VERSION
do
    [[ -f "$f" ]] || {
        echo "FATAL: Missing file: $f"
        echo "Check the repository files and re-download the repo if necessary!"
        exit 1
    }
done

# --- Read version file ---
VERSION="$(tr -d '\r\n' < VERSION)"
[[ -n "$VERSION" ]] || {
  echo "FATAL: VERSION is empty."
  exit 1
}

# --- Check that SSH is available on this machine ---
if ! command -v ssh >/dev/null 2>&1; then
  echo "======================================================================="
  echo " ERROR: command 'ssh' was not found on this machine."
  echo " This installer needs SSH to talk to the Victron GX device."
  echo "======================================================================="

  case "$(uname -s)" in
    Darwin)
      echo "macOS should ship SSH by default. Since it is missing, try:"
      echo "  xcode-select --install"
      echo "or reinstall the Command Line Tools."
      ;;
    Linux)
      if command -v apt-get >/dev/null 2>&1; then
        echo "Install it with:"
        echo "  sudo apt-get update && sudo apt-get install -y openssh-client"
      elif command -v dnf >/dev/null 2>&1; then
        echo "Install it with:"
        echo "  sudo dnf install -y openssh-clients"
      elif command -v yum >/dev/null 2>&1; then
        echo "Install it with:"
        echo "  sudo yum install -y openssh-clients"
      elif command -v pacman >/dev/null 2>&1; then
        echo "Install it with:"
        echo "  sudo pacman -S openssh"
      elif command -v zypper >/dev/null 2>&1; then
        echo "Install it with:"
        echo "  sudo zypper install openssh"
      elif command -v apk >/dev/null 2>&1; then
        echo "Install it with:"
        echo "  sudo apk add openssh-client"
      else
        echo "Install OpenSSH's client package using your distro's package manager"
        echo "(look for a package named 'openssh-client' or 'openssh-clients')."
      fi
      ;;
    *)
      echo "Please install an OpenSSH-compatible SSH client for your OS and re-run this script."
      ;;
  esac

  exit 1
fi

# --- Instruct user about needing to enable local SSH on their Victron GX device ---
if [[ -t 1 ]]; then
  RED=$'\033[0;91m'
  GREEN=$'\033[0;92m'
  NC=$'\033[0m'
else
  RED=''
  GREEN=''
  NC=''
fi

if [[ "$CLI_NON_INTERACTIVE" != true ]]; then
  cat <<EOF
=======================================================================
 BEFORE YOU CONTINUE:

 This installer needs SSH root access to your Victron GX device.
 (Cerbo GX, Venus GX, MultiPlus-II GX, EasySolar-II GX, etc)
 On the device (or via Remote Console), you must already have:

   1. Raised the Access Level to "Superuser"
   2. Set a root password from that Superuser menu
     - if you already have added your SSH key you can ignore this.
   3. Enabled "SSH on LAN" under Settings -> General

 ${RED}NOTE!${NC} Setting a root password marks rootfs as ${RED}modified${NC}, this is
 expected. You can reinstall the same firmware after installation to
 revert this. If you want to keep SSH access and still have a clean
 rootfs, consider adding an SSH pub key instead, it lives on the
 /data partition and persists through firmware updates.

 ${RED}NOTE!${NC} Installing AutoShore's rc.local also causes "Custom startup
 scripts" under Settings -> General -> Support status (modifications
 checks) to show ${RED}"Installed and enabled (rc.local)"${NC} in red. This is
 also expected, rc.local is what starts the AutoShore service on
 boot. If you ever need to hand the device to Victron support with a
 fully green status, use the "Disable and reboot now" button on that
 same screen; this stops AutoShore from starting until you re-enable
 it.

 More information: https://www.victronenergy.com/live/ccgx:root_access
=======================================================================
EOF

  # --- Check if the user has done so ---
  while true; do
    read -rp "Have you completed these steps on the device? [y/n] " CONFIRM
    case "$CONFIRM" in
      [Yy]|[Yy][Ee][Ss]) break ;;
      [Nn]|[Nn][Oo])
        echo "Please complete the steps above on the Victron GX device, then re-run this installer."
        exit 1
        ;;
      *)
        echo "Please answer y(es) or n(o)."
        ;;
    esac
  done
fi

# --- Choose SSH authentication method ---
SSH_AUTH_OPTS=()
AUTH_METHOD=""

if [[ "$SSH_KEY_FROM_CLI" == true ]]; then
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
      *)
        echo "Please answer password or key."
        ;;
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
  if [[ "$ADDR" =~ ^($OCTET\.){3}$OCTET$ ]]; then
    :
  elif [[ "$ADDR" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*\.local$ ]]; then
    :
  else
    echo "Error: '$ADDR' is not a valid IPv4 address or .local hostname. Please try again." >&2
    if [[ "$ADDR_FROM_CLI" == true && "$CLI_NON_INTERACTIVE" == true ]]; then
      echo "Error: --non-interactive prevents retrying --address." >&2
      exit 2
    fi
    ADDR=""
    ADDR_FROM_CLI=false
    continue
  fi

  break
done

USER="root@$ADDR"
CTRL_SOCK="/tmp/ssh-autoshore-root@${ADDR}:22"
MASTER_STARTED=false

cleanup_ssh() {
  if [[ "$MASTER_STARTED" == true ]]; then
    ssh -F /dev/null -O exit -o ControlPath="$CTRL_SOCK" "$USER" 2>/dev/null || true
  fi
}

fail() {
  echo "${RED}Error: $1${NC}" >&2
  cleanup_ssh
  exit 1
}

ok() {
  echo "${GREEN}Ok...${NC}"
  return 0
}

confirm_install() {
  local prompt="$1"

  if [[ "$CLI_FORCE" == true ]]; then
    echo "$prompt Continuing because --force was supplied."
    return 0
  fi

  while true; do
    read -rp "$prompt [y/n] " CONFIRM_INSTALL
    case "$CONFIRM_INSTALL" in
      [Yy]|[Yy][Ee][Ss]) return 0 ;;
      [Nn]|[Nn][Oo])
        echo "Installation cancelled by user."
        cleanup_ssh
        exit 0
        ;;
      *) echo "Please answer y(es) or n(o)." ;;
    esac
  done
}

version_relation() {
  local installed="$1"
  local candidate="$2"
  local IFS=.
  local -a installed_parts candidate_parts
  local installed_part candidate_part
  local i max_parts

  read -r -a installed_parts <<< "$installed"
  read -r -a candidate_parts <<< "$candidate"
  max_parts=${#installed_parts[@]}
  (( ${#candidate_parts[@]} > max_parts )) && max_parts=${#candidate_parts[@]}

  for ((i = 0; i < max_parts; i++)); do
    installed_part=${installed_parts[i]:-0}
    candidate_part=${candidate_parts[i]:-0}

    if ! [[ "$installed_part" =~ ^[0-9]+$ && "$candidate_part" =~ ^[0-9]+$ ]]; then
      echo "different"
      return 0
    fi

    if (( 10#$candidate_part > 10#$installed_part )); then
      echo "upgrade"
      return 0
    elif (( 10#$candidate_part < 10#$installed_part )); then
      echo "downgrade"
      return 0
    fi
  done

  echo "same"
}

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
    "$USER" ||
    fail "could not establish SSH connection to $ADDR. Check the address, that SSH on LAN is enabled, and that the selected authentication method is available for root."

  MASTER_STARTED=true
fi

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
"${SSH[@]}" "grep -Fq 'Victron Energy' /opt/victronenergy/version && \
      grep -Fq 'Victron Energy' /etc/issue" && ok ||
  fail "target does not appear to be a Victron GX device."

# --- Check whether AutoShore is already installed ---
echo "Checking if AutoShore is installed already..."
VERSION_CHECK="$("${SSH[@]}" '
if [ -f /data/autoshore/VERSION ]; then
  printf "present "
  cat /data/autoshore/VERSION
else
  printf "absent"
fi
')" || fail "could not check for an existing AutoShore installation."

case "$VERSION_CHECK" in
  absent)
    echo "No existing AutoShore installation found."
    ;;
  "present "*)
    INSTALLED_VERSION="${VERSION_CHECK#present }"

    if [[ -z "$INSTALLED_VERSION" ]]; then
      confirm_install "An existing AutoShore installation has no version information. Install v$VERSION anyway?"
    else
      case "$(version_relation "$INSTALLED_VERSION" "$VERSION")" in
        same)
          confirm_install "AutoShore v$VERSION is already installed. Reinstall it?"
          ;;
        upgrade)
          confirm_install "AutoShore v$INSTALLED_VERSION is installed. Upgrade to v$VERSION?"
          ;;
        downgrade)
          confirm_install "AutoShore v$INSTALLED_VERSION is installed. Downgrade to v$VERSION?"
          ;;
        different)
          confirm_install "AutoShore version '$INSTALLED_VERSION' is installed. Install v$VERSION anyway?"
          ;;
      esac
    fi
    ;;
  *)
    fail "received an unexpected response while checking the installed AutoShore version."
    ;;
esac

# --- Check whether an AutoShore configuration already exists ---
echo "Checking whether an AutoShore configuration already exists..."
CONFIG_ACTION="overwrite"
CONFIG_CHECK="$("${SSH[@]}" '
if [ -f /data/autoshore/autoshore.conf ]; then
  printf "present"
else
  printf "absent"
fi
')" || fail "could not check for an existing AutoShore configuration."

case "$CONFIG_CHECK" in
  present)
    if [[ "$CLI_FORCE" == true ]]; then
      echo "Overwriting the existing AutoShore configuration because --force was supplied."
    else
      while true; do
        read -rp "An existing AutoShore configuration was found. Keep it? [y/n] " KEEP_CONFIG
        case "$KEEP_CONFIG" in
          [Yy]|[Yy][Ee][Ss])
            CONFIG_ACTION="keep"
            break
            ;;
          [Nn]|[Nn][Oo]) break ;;
          *) echo "Please answer y(es) or n(o)." ;;
        esac
      done
    fi
    ;;
  absent)
    echo "No existing AutoShore configuration found."
    ;;
  *)
    fail "received an unexpected response while checking the AutoShore configuration."
    ;;
esac

# --- Create target directories ---
echo "Creating target directories..."
"${SSH[@]}" "mkdir -p /data/autoshore/service/log /data/autoshore/data" && ok \
  || fail "could not create target directories on the device."

# --- Copy daemon and config ---
echo "Copying daemon and config..."
cat src/autoshore.py      | "${SSH[@]}" "cat > /data/autoshore/autoshore.py"   && ok \
  || fail "could not copy autoshore.py to the device."
if [[ "$CONFIG_ACTION" == "keep" ]]; then
  echo "Keeping the existing AutoShore configuration."
  ADDED_CONFIG_KEYS="$(
    awk -F: '
      $1 == "Connection_Logic" ||
      $1 == "Best_Of_Mode_Number_Of_Hours" ||
      $1 == "Best_Of_Mode_Late_Behavior" { print }
    ' config/autoshore.conf |
      "${SSH[@]}" '
CONFIG=/data/autoshore/autoshore.conf
while IFS= read -r line; do
  key=${line%%:*}
  if ! grep -Eq "^[[:space:]]*$key[[:space:]]*:" "$CONFIG"; then
    printf "%s\n" "$line" >> "$CONFIG"
    printf "%s\n" "$key"
  fi
done
'
  )" || fail "could not add missing AutoShore configuration settings."
  if [[ -n "$ADDED_CONFIG_KEYS" ]]; then
    echo "Added missing configuration settings: ${ADDED_CONFIG_KEYS//$'\n'/, }."
  fi
else
  cat config/autoshore.conf | "${SSH[@]}" "cat > /data/autoshore/autoshore.conf" && ok \
    || fail "could not copy autoshore.conf to the device."
fi
cat VERSION               | "${SSH[@]}" "cat > /data/autoshore/VERSION"        && ok \
  || fail "could not copy VERSION to the device."

# --- Create service files and make them executable ---
echo "Creating service files..."
printf '#!/bin/sh\nexec 2>&1\ncd /data/autoshore && exec python3 autoshore.py\n' \
  | "${SSH[@]}" "cat > /data/autoshore/service/run" && ok \
  || fail "could not create service/run on the device."
printf '#!/bin/sh\nexec 2>&1\nexec multilog t s25000 n4 /var/log/autoshore\n' \
  | "${SSH[@]}" "cat > /data/autoshore/service/log/run" && ok \
  || fail "could not create service/log/run on the device."
"${SSH[@]}" "chmod +x /data/autoshore/service/run /data/autoshore/service/log/run" && ok \
  || fail "could not chmod service files on the device."

# --- Check if rc.local exist, create it if not, or add AutoShore to existing ---
echo "Configuring rc.local..."

"${SSH[@]}" '
RC_LOCAL=/data/rc.local
AUTOSHORE_LINE="ln -sf /data/autoshore/service /service/autoshore"

if [ ! -e "$RC_LOCAL" ]; then
    printf "#!/bin/sh\n%s\n" "$AUTOSHORE_LINE" > "$RC_LOCAL"
elif ! grep -Fqx "$AUTOSHORE_LINE" "$RC_LOCAL"; then
    # Ensure the existing file ends with a newline before appending.
    if [ -s "$RC_LOCAL" ] && [ "$(tail -c 1 "$RC_LOCAL" | wc -l)" -eq 0 ]; then
        printf "\n" >> "$RC_LOCAL"
    fi

    printf "%s\n" "$AUTOSHORE_LINE" >> "$RC_LOCAL"
fi

chmod +x "$RC_LOCAL"
' && ok || fail "could not configure rc.local on the device."

# --- Enable the service on the Victron GX device ---
echo "Installation complete, enabling service..."
"${SSH[@]}" '
ln -sf /data/autoshore/service /service/autoshore

i=0
while [ ! -e /service/autoshore/supervise/ok ]; do
  i=$((i + 1))
  [ "$i" -lt 10 ] || exit 1
  sleep 1
done

svc -tu /service/autoshore
' && ok || fail "could not enable the autoshore service on the device."

# --- Verify the AutoShore Service is up ---
echo "Verifying service is brought up..."
"${SSH[@]}" '
attempt=0
while [ "$attempt" -lt 10 ]; do
  status=$(svstat /service/autoshore 2>&1 || true)
  if printf "%s\n" "$status" | grep -Eq "up \\(pid [0-9]+\\)"; then
    exit 0
  fi

  attempt=$((attempt + 1))
  sleep 1
done

printf "AutoShore service did not come up: %s\n" "$status" >&2
exit 1
' && ok || fail "AutoShore service did not come up after enabling it."

# --- Clean up the control socket ---
cleanup_ssh

# --- Congratulate the user on a successful installation ---
echo "AutoShore installation complete."
echo "Your Victron GX device is now running AutoShore version $VERSION."
