#!/bin/sh
# Installs okg once for this whole machine:
#   ~/.okg/venv   the tool, in its own Python environment
#   ~/.okg/bin    the okg command (also linked into ~/.local/bin)
#   ~/.okg/graph.db the graph (one SQLite file), unless you point okg at a Postgres database
# and, if Claude Code is installed, the okg plugin. Safe to run again to upgrade.
set -e
REPO="broomstick-ai/ontological-knowledge-graph"
DIR="${OKG_HOME:-$HOME/.okg}"
HERE=$(cd "$(dirname "$0")" 2>/dev/null && pwd)
SRC="git+https://github.com/$REPO"
[ -f "$HERE/okg/types.yaml" ] && SRC="$HERE"   # running from a checkout of this repo

command -v python3 >/dev/null || { echo "okg needs Python 3.9 or newer (python3 was not found)."; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || { echo "okg needs Python 3.9 or newer."; exit 1; }

echo "Installing okg into $DIR ..."
python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install --quiet --upgrade pip
"$DIR/venv/bin/pip" install --quiet --upgrade "$SRC"
mkdir -p "$DIR/bin" "$HOME/.local/bin"
ln -sf "$DIR/venv/bin/okg" "$DIR/bin/okg"
ln -sf "$DIR/venv/bin/okg" "$HOME/.local/bin/okg"
"$DIR/bin/okg" status

if command -v claude >/dev/null; then
  echo "Adding the Claude Code plugin ..."
  [ -f "$HERE/okg/types.yaml" ] && MARKET="$HERE" || MARKET="$REPO"
  claude plugin marketplace add "$MARKET" || true
  claude plugin install okg@okg || echo "Could not install the plugin. In Claude Code run: /plugin install okg@okg"
  claude plugin marketplace update okg >/dev/null 2>&1 || true   # when upgrading: fetch and apply the new plugin version
  claude plugin update okg@okg >/dev/null 2>&1 || true
else
  echo "Claude Code was not found, so the plugin was skipped. okg still works from any terminal."
fi

case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) echo "Note: add $HOME/.local/bin to your PATH to type 'okg' in a terminal. (Claude Code sessions find it either way.)" ;; esac
echo "Done. Next: open Claude Code in a project folder and say \"set up okg for this project\"."
