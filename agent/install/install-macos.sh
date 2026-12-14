#!/bin/sh
# Install the Nightwatch agent + detection pipeline on a Mac, as a launchd
# daemon that starts at boot.
#
#   sudo ./install-macos.sh --backend https://api.example.com [--binary ./nightwatch-agent] [--rust]
#        [--wheel ./nwframe-*.whl] [--no-sleep]
#
# Needs Homebrew for FFmpeg (and Python 3.10+ if the system one is older).
# The agent holds `caffeinate` while it runs, which keeps the Mac awake on
# power. --no-sleep also turns system sleep off on AC power (pmset), which
# is what a Mac used as an always-on camera box needs. A closed lid still
# sleeps a MacBook unless an external display is attached.
set -eu

BACKEND_URL="${BACKEND_URL:-}"
BINARY=""
RUST=0
WHEEL=""
NO_SLEEP=0
PREFIX=/usr/local/nightwatch
HERE="$(cd "$(dirname "$0")" && pwd)"

while [ $# -gt 0 ]; do
  case "$1" in
    --backend) BACKEND_URL="$2"; shift 2 ;;
    --binary) BINARY="$2"; shift 2 ;;
    --rust) RUST=1; shift ;;
    --wheel) WHEEL="$2"; shift 2 ;;
    --no-sleep) NO_SLEEP=1; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[ -n "$BACKEND_URL" ] || { echo "--backend URL is required" >&2; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
say() { printf '==> %s\n' "$*"; }

# Homebrew runs as the logged-in user, never as root.
BREW_USER="${SUDO_USER:-}"
brew_install() {
  BREW="$(command -v brew || ls /opt/homebrew/bin/brew /usr/local/bin/brew 2>/dev/null | head -1)"
  [ -n "$BREW" ] && [ -n "$BREW_USER" ] || { echo "install $* (Homebrew: brew install $*), then re-run" >&2; exit 1; }
  sudo -u "$BREW_USER" "$BREW" install "$@"
}
PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
command -v ffmpeg >/dev/null 2>&1 || { say "installing ffmpeg"; brew_install ffmpeg; }
PY=python3
if ! $PY -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
  say "installing python"; brew_install python@3.12; PY="$(ls /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 2>/dev/null | head -1)"
fi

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
mkdir -p "$PREFIX/bin" "$PREFIX/agent/pipeline" "$PREFIX/state"
install -m 0755 "$BINARY" "$PREFIX/bin/nightwatch-agent"

say "installing the detection pipeline"
PIPE="$PREFIX/agent/pipeline"
( cd "$HERE/../pipeline" && tar --exclude=.venv --exclude=__pycache__ --exclude=nwframe/target --exclude=nwpipe/target --exclude=tests -cf - . ) | ( cd "$PIPE" && tar -xf - )
[ -x "$PIPE/.venv/bin/python3" ] || "$PY" -m venv "$PIPE/.venv"
"$PIPE/.venv/bin/pip" install -q --upgrade pip
"$PIPE/.venv/bin/pip" install -q -r "$PIPE/requirements.txt"
if [ -n "$WHEEL" ]; then "$PIPE/.venv/bin/pip" install -q "$WHEEL"
elif command -v cargo >/dev/null 2>&1; then
  "$PIPE/.venv/bin/pip" install -q maturin && "$PIPE/.venv/bin/pip" install -q "$PIPE/nwframe" \
    || say "nwframe build failed; the pipeline runs its Python code"
else say "no nwframe wheel and no cargo: the pipeline runs its Python code"
fi
# nwpipe, the pipeline as one native binary; the agent prefers it (AGENT_PIPELINE=auto).
if command -v cargo >/dev/null 2>&1; then
  mkdir -p "$PIPE/bin"
  (cd "$HERE/../pipeline/nwpipe" && cargo build --release -q) \
    && install -m 0755 "$HERE/../pipeline/nwpipe/target/release/nwpipe" "$PIPE/bin/nwpipe" \
    || say "nwpipe build failed; the agent runs the Python pipeline"
fi

if [ "$NO_SLEEP" = 1 ]; then
  say "turning off system sleep on AC power"; pmset -c sleep 0 disablesleep 0
fi

PLIST=/Library/LaunchDaemons/com.nightwatch.agent.plist
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.nightwatch.agent</string>
  <key>ProgramArguments</key><array><string>$PREFIX/bin/nightwatch-agent</string></array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>BACKEND_URL</key><string>$BACKEND_URL</string>
    <key>AGENT_PIPELINE_DIR</key><string>$PIPE</string>
    <key>AGENT_STATE_DIR</key><string>$PREFIX/state</string>
    <key>AGENT_PREVENT_SLEEP</key><string>on</string>
    <key>HW_DECODE</key><string>auto</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/var/log/nightwatch-agent.log</string>
  <key>StandardErrorPath</key><string>/var/log/nightwatch-agent.log</string>
</dict>
</plist>
PL
launchctl bootout system "$PLIST" 2>/dev/null || true
launchctl bootstrap system "$PLIST"
say "started. Pairing code:"
i=0
while [ $i -lt 20 ]; do
  code=$(grep -o 'NW-[0-9A-Z-]*' /var/log/nightwatch-agent.log 2>/dev/null | tail -1 || true)
  [ -n "$code" ] && { echo "  $code  (enter it on the dashboard: Cameras > Connect)"; break; }
  i=$((i + 1)); sleep 1
done
[ -n "${code:-}" ] || echo "  grep 'PAIRING CODE' /var/log/nightwatch-agent.log"
