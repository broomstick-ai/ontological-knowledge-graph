#!/bin/sh
# Hands a Claude Code hook event to `okg hook`.
#   session: links the session to its project and shows the project. After a
#            compaction it also resets what the agent is recorded as having seen.
#   bash:    gives each subagent its own viewer id when it runs okg.
input=$(cat)
if [ "$1" = bash ]; then
  case "$input" in *okg*) ;; *) exit 0 ;; esac   # not an okg command: do nothing, fast
fi
OKG="$HOME/.okg/bin/okg"
[ -x "$OKG" ] || OKG=$(command -v okg) || {
  [ "$1" = session ] && echo "The okg plugin is on, but the okg command is not installed. See https://github.com/broomstick-ai/ontological-knowledge-graph#install"
  exit 0
}
printf '%s' "$input" | "$OKG" hook
