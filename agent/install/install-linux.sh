#!/bin/sh
# Install the Nightwatch agent + detection pipeline on a Linux PC or server
# (Debian/Ubuntu, Fedora/RHEL, Arch), as a systemd service.
#
#   sudo ./install-linux.sh --backend https://api.example.com [--binary ./nightwatch-agent] [--rust]
#        [--wheel ./nwframe-*.whl] [--nwpipe ./nwpipe] [--ignore-lid] [--no-service]
#        [--prefix /opt/nightwatch]
#
# Run from a checkout (or the unpacked release), so ../pipeline is the
# pipeline source. --binary defaults to a built ../nightwatch-agent, else it
# builds one with Go; --rust installs the Rust agent (agent/nwnode) instead. --wheel installs the Rust stages (nwframe); without it
# the Rust stages are built when cargo is present, else the pipeline runs
# its Python code (slower, same results). --nwpipe installs the native
# pipeline binary (agent/pipeline/nwpipe), which the agent then runs instead
# of the Python one (AGENT_PIPELINE=auto); without it nwpipe is built when
# cargo is present. The Python pipeline stays installed as the fallback.
#
# The agent keeps the computer awake while it runs (AGENT_PREVENT_SLEEP=off
# in /etc/nightwatch/agent.env to allow sleep). Closing a laptop lid still
# suspends it unless --ignore-lid is given (sets logind to ignore the lid).
set -eu

BACKEND_URL="${BACKEND_URL:-}"
BINARY=""
RUST=0
WHEEL=""
NWPIPE=""
IGNORE_LID=0
SERVICE=1
PREFIX=/opt/nightwatch
ENV_DIR=/etc/nightwatch
HERE="$(cd "$(dirname "$0")" && pwd)"

while [ $# -gt 0 ]; do
  case "$1" in
    --backend) BACKEND_URL="$2"; shift 2 ;;
    --binary) BINARY="$2"; shift 2 ;;
    --rust) RUST=1; shift ;;
    --wheel) WHEEL="$2"; shift 2 ;;
    --nwpipe) NWPIPE="$2"; shift 2 ;;
    --ignore-lid) IGNORE_LID=1; shift ;;
    --no-service) SERVICE=0; shift ;;
    --prefix) PREFIX="$2"; shift 2 ;;
    --env-dir) ENV_DIR="$2"; shift 2 ;;
    -h|--help) sed -n '2,21p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done

[ -n "$BACKEND_URL" ] || { echo "--backend URL is required" >&2; exit 2; }
if [ "$SERVICE" = 1 ] && [ "$(id -u)" != 0 ]; then
  echo "run as root (sudo), or pass --no-service --prefix <dir> --env-dir <dir>" >&2; exit 1
fi

say() { printf '==> %s\n' "$*"; }

pkg_install() {
  if command -v apt-get >/dev/null 2>&1; then
    DEBIAN_FRONTEND=noninteractive apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$@"
  elif command -v dnf >/dev/null 2>&1; then dnf install -y "$@"
  elif command -v pacman >/dev/null 2>&1; then pacman -Sy --noconfirm "$@"
  else echo "install $* yourself, then re-run" >&2; exit 1
  fi
}

# 1. FFmpeg and Python 3.10+ with venv.
if ! command -v ffmpeg >/dev/null 2>&1; then
  [ "$(id -u)" = 0 ] || { echo "ffmpeg missing; install it first" >&2; exit 1; }
  say "installing ffmpeg"; pkg_install ffmpeg
fi
if ! python3 -c 'import sys, venv; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
  [ "$(id -u)" = 0 ] || { echo "python3 (>= 3.10) with venv missing" >&2; exit 1; }
  say "installing python3"
  if command -v apt-get >/dev/null 2>&1; then pkg_install python3 python3-venv; else pkg_install python3; fi
fi
python3 -m venv --help >/dev/null 2>&1 || { [ "$(id -u)" = 0 ] && pkg_install python3-venv; }

# 2. Agent binary.
if [ -z "$BINARY" ] && [ "$RUST" = 1 ]; then
  # The agent as one Rust binary (agent/nwnode): same env, state files and
  # backend calls as the Go one, so a box switches either way without re-pairing.
  if [ -x "$HERE/../nwnode/target/release/nightwatch-node" ]; then BINARY="$HERE/../nwnode/target/release/nightwatch-node"
  elif command -v cargo >/dev/null 2>&1; then
    say "building the Rust agent (nightwatch-node)"; (cd "$HERE/../nwnode" && cargo build --release -q); BINARY="$HERE/../nwnode/target/release/nightwatch-node"
  else echo "--rust needs cargo or a built agent/nwnode/target/release/nightwatch-node" >&2; exit 1
  fi
fi
if [ -z "$BINARY" ]; then
  if [ -x "$HERE/../nightwatch-agent" ]; then BINARY="$HERE/../nightwatch-agent"
  elif command -v go >/dev/null 2>&1; then
    say "building the agent"; (cd "$HERE/.." && go build -o nightwatch-agent ./cmd/agent); BINARY="$HERE/../nightwatch-agent"
  else echo "no agent binary: pass --binary or install Go" >&2; exit 1
  fi
fi
mkdir -p "$PREFIX/bin" "$PREFIX/agent"
install -m 0755 "$BINARY" "$PREFIX/bin/nightwatch-agent"

# 3. Pipeline + its venv.
say "installing the detection pipeline in $PREFIX/agent/pipeline"
PIPE="$PREFIX/agent/pipeline"
mkdir -p "$PIPE"
( cd "$HERE/../pipeline" && tar --exclude=.venv --exclude=__pycache__ --exclude=nwframe/target --exclude=nwpipe/target --exclude=tests -cf - . ) | ( cd "$PIPE" && tar -xf - )
[ -x "$PIPE/.venv/bin/python3" ] || python3 -m venv "$PIPE/.venv"
"$PIPE/.venv/bin/pip" install -q --upgrade pip
"$PIPE/.venv/bin/pip" install -q -r "$PIPE/requirements.txt"
if [ -n "$WHEEL" ]; then
  "$PIPE/.venv/bin/pip" install -q "$WHEEL"
elif command -v cargo >/dev/null 2>&1; then
  say "building the Rust stages (nwframe)"
  "$PIPE/.venv/bin/pip" install -q maturin && "$PIPE/.venv/bin/pip" install -q "$PIPE/nwframe" \
    || say "nwframe build failed; the pipeline runs its Python code"
else
  say "no nwframe wheel and no cargo: the pipeline runs its Python code"
fi
mkdir -p "$PIPE/bin"
if [ -n "$NWPIPE" ]; then
  install -m 0755 "$NWPIPE" "$PIPE/bin/nwpipe"
elif command -v cargo >/dev/null 2>&1; then
  say "building nwpipe (the pipeline as one native binary)"
  if (cd "$HERE/../pipeline/nwpipe" && cargo build --release -q); then
    install -m 0755 "$HERE/../pipeline/nwpipe/target/release/nwpipe" "$PIPE/bin/nwpipe"
  else
    say "nwpipe build failed; the agent runs the Python pipeline"
  fi
fi

# 4. Config.
mkdir -p "$ENV_DIR"
if [ ! -f "$ENV_DIR/agent.env" ]; then
  cat > "$ENV_DIR/agent.env" <<CONF
BACKEND_URL=$BACKEND_URL
AGENT_PIPELINE_DIR=$PIPE
# auto (nwpipe when installed, else Python) | rust | python
AGENT_PIPELINE=auto
AGENT_STATE_DIR=/var/lib/nightwatch-agent
# on (default) keeps this computer awake while the agent runs
AGENT_PREVENT_SLEEP=on
# hardware video decoding: auto | off | vaapi | qsv | cuda | v4l2m2m
HW_DECODE=auto
CONF
  chmod 600 "$ENV_DIR/agent.env"
fi

if [ "$IGNORE_LID" = 1 ]; then
  say "closing the lid will no longer suspend this computer"
  mkdir -p /etc/systemd/logind.conf.d
  printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\nHandleLidSwitchDocked=ignore\n' \
    > /etc/systemd/logind.conf.d/nightwatch.conf
  systemctl reload systemd-logind 2>/dev/null || true
fi

# 5. Service.
if [ "$SERVICE" = 1 ]; then
  if ! command -v systemctl >/dev/null 2>&1 || [ ! -d /run/systemd/system ]; then
    say "no systemd here: start it yourself with"
    echo "  env \$(cat $ENV_DIR/agent.env | xargs) $PREFIX/bin/nightwatch-agent"
    exit 0
  fi
  cat > /etc/systemd/system/nightwatch-agent.service <<UNIT
[Unit]
Description=Nightwatch agent (camera detection)
Wants=network-online.target
After=network-online.target

[Service]
EnvironmentFile=$ENV_DIR/agent.env
ExecStart=$PREFIX/bin/nightwatch-agent
Restart=always
RestartSec=5
StateDirectory=nightwatch-agent

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now nightwatch-agent
  say "started. Pairing code:"
  i=0
  while [ $i -lt 20 ]; do
    code=$(journalctl -u nightwatch-agent --no-pager -n 200 2>/dev/null | grep -o 'NW-[0-9A-Z-]*' | tail -1 || true)
    [ -n "$code" ] && { echo "  $code  (enter it on the dashboard: Cameras > Connect)"; break; }
    i=$((i + 1)); sleep 1
  done
  [ -n "${code:-}" ] || echo "  journalctl -u nightwatch-agent | grep 'PAIRING CODE'"
else
  say "installed; run: env \$(cat $ENV_DIR/agent.env | xargs) $PREFIX/bin/nightwatch-agent"
fi
