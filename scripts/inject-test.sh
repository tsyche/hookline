#!/usr/bin/env bash
# Sandboxed checks for watcher-side keystroke injection (codex, claude and
# grok adapters). Fake tmux/osascript on PATH log each call with a timestamp, so
# assertions run offline with no Accessibility and no real terminal.
# Contracts:
#   - codex session-done reply: Enter goes out as its own keystroke at least
#     ~1s after the text (codex's paste-burst guard turns an Enter that follows
#     a fast typed burst into a newline, so the prompt never submits);
#   - iTerm2 writes into the prompt's own session (iterm_send): no focus, no
#     System Events, exact text;
#   - bare terminals never inject blind: when the prompt's own window can't be
#     focused, nothing is typed (a late reply would land in whatever app is
#     frontmost — another agent's session).
#
# Usage: bash scripts/inject-test.sh
set -u

# shellcheck source=scripts/safe-mktemp.sh
. "$(dirname "${BASH_SOURCE[0]}")/safe-mktemp.sh" || exit 1

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PASS=0
FAIL=0

FAKE_BIN=$(mktemp -d "${TMPDIR:-/tmp}/hookline-inject.XXXXXX")
trap 'rm -rf "$FAKE_BIN"' EXIT
export INJECT_TEST_LOG="$FAKE_BIN/calls.log"

for b in tmux osascript; do
  cat > "$FAKE_BIN/$b" <<FAKE
#!/bin/bash
printf '%s $b %s\n' "\$(/usr/bin/python3 -c 'import time; print(time.time())')" "\$*" >> "\${INJECT_TEST_LOG:?}"
# focus scripts (Terminal.app) and iterm_send (script on stdin: first arg "-")
# report whether the session was found
case "\$*" in -\ *|*'tell application "Terminal"'*) echo "\${FOCUS_RESULT:-true}" ;; esac
exit 0
FAKE
  chmod +x "$FAKE_BIN/$b"
done

pass() { echo "PASS $1"; PASS=$((PASS + 1)); }
fail() { echo "FAIL $1"; sed 's/^/  | /' "$INJECT_TEST_LOG" 2>/dev/null; FAIL=$((FAIL + 1)); }

# run_inject <adapter> <action> <label> [KEY=VAL ...] — env applied, then
# adapter_inject runs in a clean bash with only fake binaries ahead on PATH.
run_inject() {
  local adapter="$1" action="$2" label="$3"; shift 3
  : > "$INJECT_TEST_LOG"
  env -u TERM_PROGRAM -u TERM_SESSION_ID -u WEZTERM_PANE -u TMUX -u TMUX_PANE \
    -u HOOKLINE_TOPIC PATH="$FAKE_BIN:$PATH" LOG_FILE="$FAKE_BIN/hook.log" \
    HOOKLINE_PROMPT_TTY="" "$@" bash -c "
      source '$REPO/hooks/core.sh'
      source '$REPO/hooks/adapters/$adapter.sh'
      adapter_inject '$action' '$label'" >/dev/null 2>&1
}

# gap_ok <first-pattern> <second-pattern> — second call ≥0.8s after first
gap_ok() {
  /usr/bin/python3 - "$INJECT_TEST_LOG" "$1" "$2" <<'PY'
import sys
log, a, b = sys.argv[1:]
ta = tb = None
for line in open(log):
    t, rest = line.split(' ', 1)
    if ta is None and a in rest: ta = float(t)
    elif ta is not None and tb is None and b in rest: tb = float(t)
sys.exit(0 if ta is not None and tb is not None and tb - ta >= 0.8 else 1)
PY
}
logged() { grep -qF -- "$1" "$INJECT_TEST_LOG"; }

# ── 1. codex done reply in tmux: text literal, Enter separate and delayed ──
run_inject codex answer "do ship it" IS_DONE=1 TMUX_PANE=%3
if logged "send-keys -t %3 -l -- do ship it" && gap_ok "-l -- do ship it" "send-keys -t %3 Enter"; then
  pass "codex-tmux-enter-after-delay"; else fail "codex-tmux-enter-after-delay"; fi

# ── 2. codex done reply, iTerm2: written into the session by id (no focus,
#       no System Events), Enter as its own write ≥1s later ──
run_inject codex answer "do ship it" IS_DONE=1 TERM_PROGRAM=iTerm.app TERM_SESSION_ID="w0t0p0:ABC-123"
if logged "osascript - id ABC-123 N:do ship it" && gap_ok "N:do ship it" "osascript - id ABC-123 Y" \
  && ! logged "System Events"; then
  pass "codex-iterm-write-enter-after-delay"; else fail "codex-iterm-write-enter-after-delay"; fi

# ── 3. codex done reply, iTerm2 session not found: no Enter follows ──
run_inject codex answer "do ship it" IS_DONE=1 TERM_PROGRAM=iTerm.app TERM_SESSION_ID="w0t0p0:ABC-123" FOCUS_RESULT=false
if ! logged " Y" && ! logged "System Events"; then
  pass "codex-iterm-not-found-no-enter"; else fail "codex-iterm-not-found-no-enter"; fi

# ── 3b. iTerm2 key mapping per adapter (raw bytes for Esc / Ctrl+C) ──
run_inject codex deny Deny TERM_PROGRAM=iTerm.app TERM_SESSION_ID="ABC"
if logged "osascript - id ABC N:"$'\e'; then pass "codex-iterm-deny-escape"; else fail "codex-iterm-deny-escape"; fi
run_inject claude allow Allow TERM_PROGRAM=iTerm.app TERM_SESSION_ID="ABC"
if logged "osascript - id ABC N:1 Y"; then pass "claude-iterm-allow-1-enter"; else fail "claude-iterm-allow-1-enter"; fi
run_inject grok deny Deny TERM_PROGRAM=iTerm.app TERM_SESSION_ID="ABC"
if logged "osascript - id ABC N:"$'\003'; then pass "grok-iterm-deny-ctrl-c"; else fail "grok-iterm-deny-ctrl-c"; fi

# ── 4. codex done reply, unknown terminal: never types into frontmost ──
run_inject codex answer "do ship it" IS_DONE=1 TERM_PROGRAM=vscode
if ! logged "keystroke" && ! logged "key code"; then
  pass "codex-unknown-terminal-no-typing"; else fail "codex-unknown-terminal-no-typing"; fi

# ── 5. codex approval, unknown terminal: no blind Enter ──
run_inject codex allow Allow TERM_PROGRAM=vscode
if ! logged "key code"; then
  pass "codex-approval-unknown-terminal-no-enter"; else fail "codex-approval-unknown-terminal-no-enter"; fi

# ── 6. codex done reply, Terminal.app targeted by tty ──
run_inject codex answer "do ship it" IS_DONE=1 TERM_PROGRAM=Apple_Terminal HOOKLINE_PROMPT_TTY=/dev/ttys009
if logged 'tty of t is "/dev/ttys009"' && logged 'keystroke "do ship it"'; then
  pass "codex-terminal-app-by-tty"; else fail "codex-terminal-app-by-tty"; fi

# ── 7. claude approval, unknown terminal: no blind "1"+Enter ──
run_inject claude allow Allow TERM_PROGRAM=vscode
if ! logged "keystroke" && ! logged "key code"; then
  pass "claude-unknown-terminal-no-typing"; else fail "claude-unknown-terminal-no-typing"; fi

# ── 7b. codex done reply via System Events (Terminal.app): phone punctuation
#        folded to ASCII (keystroke mangles non-ASCII); tmux and iTerm2 keep it exact ──
# shellcheck disable=SC1111  # curly quotes are the test input
run_inject codex answer "do don’t — café “now” 🚀" IS_DONE=1 TERM_PROGRAM=Apple_Terminal HOOKLINE_PROMPT_TTY=/dev/ttys009
if logged "keystroke \"do don't - cafe \\\"now\\\" \"" && grep -q "dropped" "$FAKE_BIN/hook.log"; then
  pass "codex-osascript-ascii-fold"; else fail "codex-osascript-ascii-fold"; fi
run_inject codex answer "do café 🚀" IS_DONE=1 TERM_PROGRAM=iTerm.app TERM_SESSION_ID="ABC"
if logged "N:do café 🚀"; then
  pass "codex-iterm-keeps-unicode"; else fail "codex-iterm-keeps-unicode"; fi
run_inject codex answer "do café 🚀" IS_DONE=1 TMUX_PANE=%3
if logged "-l -- do café 🚀"; then
  pass "codex-tmux-keeps-unicode"; else fail "codex-tmux-keeps-unicode"; fi

# ── 8. grok deny, unknown terminal: no blind Ctrl+C into the frontmost app ──
run_inject grok deny Deny TERM_PROGRAM=vscode
if ! logged "keystroke"; then
  pass "grok-unknown-terminal-no-ctrl-c"; else fail "grok-unknown-terminal-no-ctrl-c"; fi

echo
echo "inject-test: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
