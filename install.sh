#!/bin/sh
# Install hq: curl -LsSf https://raw.githubusercontent.com/Mvp2o-ai/hq/main/install.sh | sh
#
# Gets uv if it is missing (astral.sh's installer), installs hq from the latest release (no git needed),
# then runs `hq setup`. Safe to run again: it is also how hq updates (`hq update` runs it).
#
#   --voice        add voice (Cactus); the voice model and your Deepgram key come from `hq voice setup`
#   --yes          accepted for older callers; setup asks nothing
#   --config-only  setup writes only ~/.hq/config.toml (the hq plugin brings the skills and MCP)
#   --ref <ref>    a tag or branch instead of the latest release
#   --quiet        print only errors (what the plugin's bootstrap uses)
set -eu

REPO="Mvp2o-ai/hq"
EXTRAS="desk"
SETUP=""
REF=""
QUIET=""

while [ $# -gt 0 ]; do
  case "$1" in
    --voice) EXTRAS="voice" ;;
    --yes) SETUP="$SETUP --yes" ;;
    --config-only) SETUP="$SETUP --config-only" ;;
    --ref) shift; REF="$1" ;;
    --quiet) QUIET=1 ;;
    *) echo "install.sh: unknown option $1" >&2; exit 2 ;;
  esac
  shift
done

say() { [ -n "$QUIET" ] || echo "$@"; }

case "$(uname -s)" in
  Darwin) ;;
  *) say "hq is built for macOS: the core works elsewhere, the cockpit's background job and keep-awake do not." ;;
esac

# uv: on PATH, where its installer puts it, or installed now.
ORIG_PATH="$PATH"
PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
export PATH
if ! command -v uv >/dev/null 2>&1; then
  say "Installing uv (Python's package manager, from astral.sh)…"
  if [ -n "$QUIET" ]; then
    curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  else
    curl -LsSf https://astral.sh/uv/install.sh | sh
  fi
fi

# The latest release's tag, else main.
if [ -z "$REF" ]; then
  REF=$(curl -fsS "https://api.github.com/repos/$REPO/releases/latest" 2>/dev/null \
        | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p' | head -n 1) || true
fi
if [ -z "$REF" ]; then
  SOURCE="https://github.com/$REPO/archive/refs/heads/main.tar.gz"
  REF="main"
else
  SOURCE="https://github.com/$REPO/archive/$REF.tar.gz"
fi

say "Installing hq ($REF)…"
if [ -n "$QUIET" ]; then
  uv tool install --python ">=3.11" --force --reinstall-package hq --refresh-package hq --quiet "hq[$EXTRAS] @ $SOURCE" >/dev/null
else
  uv tool install --python ">=3.11" --force --reinstall-package hq --refresh-package hq "hq[$EXTRAS] @ $SOURCE"
fi

# hq lands in uv's tool folder; make sure shells (and agents' shells) find it.
BIN=$(uv tool dir --bin)
uv tool update-shell >/dev/null 2>&1 || true        # adds it to the shell's startup files when missing
case ":$ORIG_PATH:" in
  *":$BIN:"*) ;;
  *) say "Added $BIN to your PATH; open a new terminal for \`hq\` to be found." ;;
esac

say ""
# Setup asks nothing, so it gets no terminal: agent CLIs it runs can fail on one as input.
if [ -n "$QUIET" ]; then
  "$BIN/hq" setup --yes $SETUP </dev/null >/dev/null
else
  "$BIN/hq" setup --yes $SETUP </dev/null
fi

say ""
say "hq is installed. Next:"
say "  hq doctor   checks everything hq needs"
say "  hq desk     opens the cockpit"
[ "$EXTRAS" = "voice" ] && say "  hq voice setup   the voice model and your Deepgram key"
say ""
say "Agents: finish with AGENT_README.md (config, doctor, cockpit, overlapping skills):"
say "  https://raw.githubusercontent.com/Mvp2o-ai/hq/main/AGENT_README.md"
exit 0
