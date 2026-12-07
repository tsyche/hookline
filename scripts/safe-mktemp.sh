# shellcheck shell=bash
# Sourced by the test scripts. A failed mktemp kills the whole script, also
# from inside $(...), where a plain exit would only leave the subshell.
mktemp() {
  command mktemp "$@" && return
  echo "mktemp failed; aborting" >&2
  kill -TERM $$
  exit 1
}
