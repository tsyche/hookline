#!/usr/bin/env bash
# Sandboxed checks for focus_prompt_window and iterm_send (bare-terminal
# multi-session targeting) — HOOKLINE_FOCUS_DRY_RUN=1 prints the focus command instead of
# running osascript/wezterm, so assertions run offline with no Accessibility
# or terminal-control requirements.
#
# Usage: bash scripts/focus-test.sh
set -u

# shellcheck source=scripts/safe-mktemp.sh
. "$(dirname "${BASH_SOURCE[0]}")/safe-mktemp.sh" || exit 1

REPO="$(cd "$(dirname "$0")/.." && pwd)"
PASS=0
FAIL=0

# Source just the function: core.sh's top level only defines PYBIN + helpers.
# shellcheck source=/dev/null
source "$REPO/hooks/core.sh"

run_focus() { # run_focus <extra env KEY=VAL ...> — output in $out, rc in $rc
  # Clear terminal env first — the test may run inside a real terminal whose
  # TERM_PROGRAM/TERM_SESSION_ID would otherwise leak into "unset" cases.
  out=$(env -u TERM_PROGRAM -u TERM_SESSION_ID -u WEZTERM_PANE \
    HOOKLINE_FOCUS_DRY_RUN=1 HOOKLINE_PROMPT_TTY="" "$@" bash -c \
    "source '$REPO/hooks/core.sh'; focus_prompt_window" 2>&1)
  rc=$?
}

run_iterm() { # run_iterm <env KEY=VAL ...> [-- parts...] — default part "1"
  local envs=() parts=()
  while [ $# -gt 0 ] && [ "$1" != "--" ]; do envs+=("$1"); shift; done
  [ "${1:-}" = "--" ] && { shift; parts=("$@"); }
  [ ${#parts[@]} -gt 0 ] || parts=(1)
  out=$(env -u TERM_PROGRAM -u TERM_SESSION_ID -u WEZTERM_PANE \
    HOOKLINE_FOCUS_DRY_RUN=1 HOOKLINE_PROMPT_TTY="" "${envs[@]}" bash -c \
    "source '$REPO/hooks/core.sh'; iterm_send \"\$@\"" _ "${parts[@]}" 2>&1)
  rc=$?
}

pass() { echo "PASS $1"; PASS=$((PASS + 1)); }
fail() { echo "FAIL $1"; while IFS= read -r l; do echo "  | $l"; done <<< "$out"; FAIL=$((FAIL + 1)); }

contains() { # contains <name> <needle>
  case "$out" in *"$2"*) pass "$1" ;; *) fail "$1" ;; esac
}
absent() { # absent <name> <needle>
  case "$out" in *"$2"*) fail "$1" ;; *) pass "$1" ;; esac
}
expect_rc() { # expect_rc <name> <want:0|nonzero>
  if [ "$2" = "0" ] && [ "$rc" -eq 0 ]; then pass "$1"
  elif [ "$2" = "nonzero" ] && [ "$rc" -ne 0 ]; then pass "$1"
  else fail "$1 (rc=$rc, wanted $2)"; fi
}

# ── 1. iTerm2 never focuses (iterm_send writes to the session directly) ──
run_focus TERM_PROGRAM=iTerm.app TERM_SESSION_ID="w0t1p2:EE10DC2D-81E3-4357-B9B2-38EA13CDE463"
expect_rc "iterm-no-focus-rc" nonzero
absent "iterm-no-focus-no-osascript" 'osascript'

# ── 2. iterm_send: prefixed TERM_SESSION_ID → targets the UUID suffix ──
run_iterm TERM_PROGRAM=iTerm.app TERM_SESSION_ID="w0t1p2:EE10DC2D-81E3-4357-B9B2-38EA13CDE463"
expect_rc "iterm-prefixed-rc" 0
contains "iterm-prefixed-selects-uuid" 'iterm_send id EE10DC2D-81E3-4357-B9B2-38EA13CDE463 '
absent "iterm-prefixed-strips-prefix" 'w0t1p2:EE10DC2D'

# ── 2b. bare UUID session id (older builds) passes through ──
run_iterm TERM_PROGRAM=iTerm.app TERM_SESSION_ID="1BDECB41-1FF3-4917-8A1E-055B806AFEF9"
contains "iterm-bare-selects-id" 'iterm_send id 1BDECB41-1FF3-4917-8A1E-055B806AFEF9 '

# ── 3. no TERM_SESSION_ID or tty → can't target ──
run_iterm TERM_PROGRAM=iTerm.app
expect_rc "iterm-no-id-rc" nonzero
absent "iterm-no-id-no-send" 'iterm_send'

# ── 3b. no TERM_SESSION_ID → targets the session by tty ──
run_iterm TERM_PROGRAM=iTerm.app HOOKLINE_PROMPT_TTY=/dev/ttys004
expect_rc "iterm-tty-rc" 0
contains "iterm-tty-selects-tty" 'iterm_send tty /dev/ttys004 '

# ── 3c. key tokens: Enter → empty write + newline, Escape/C-c → raw bytes ──
run_iterm TERM_PROGRAM=iTerm.app TERM_SESSION_ID="X" -- "a b" Enter Escape C-c
contains "iterm-parts" "iterm_send id X N:a\\ b Y \$'N:\\E' \$'N:\\003'"

# ── 4. WezTerm: WEZTERM_PANE → activate-pane --pane-id ──
run_focus TERM_PROGRAM=WezTerm WEZTERM_PANE="42"
expect_rc "wezterm-rc" 0
contains "wezterm-activates-pane" 'wezterm cli activate-pane --pane-id 42'

# ── 5. WezTerm without WEZTERM_PANE → fallback signaled ──
run_focus TERM_PROGRAM=WezTerm
expect_rc "wezterm-no-pane-rc" nonzero
absent "wezterm-no-pane-no-cli" 'activate-pane'

# ── 6. Terminal.app without a tty → can't target ──
run_focus TERM_PROGRAM=Apple_Terminal TERM_SESSION_ID="whatever"
expect_rc "terminal-app-rc" nonzero
absent "terminal-app-no-osascript" 'osascript'

# ── 6b. Terminal.app → selects the tab by tty ──
run_focus TERM_PROGRAM=Apple_Terminal HOOKLINE_PROMPT_TTY=/dev/ttys007
expect_rc "terminal-app-tty-rc" 0
contains "terminal-app-tty-selects" 'if tty of t is "/dev/ttys007"'

# ── 7. Unknown terminal → fallback ──
run_focus TERM_PROGRAM=vscode TERM_SESSION_ID="whatever"
expect_rc "unknown-rc" nonzero

# ── 8. No TERM_PROGRAM at all → fallback ──
run_focus
expect_rc "unset-rc" nonzero

# ── 9. Background watcher keeps the tty the foreground hook saw ──
# Chain: agent (owns the tty) → runner sh (detached, exits with the hook) →
# hook. The watcher subshell's $PPID is the runner; once it exits, an ancestor
# walk from the background finds nothing. Fake ps: only the agent's pid owns
# ttys042, live pids are '??', dead pids print nothing (like real ps).
TTY_BIN=$(mktemp -d "${TMPDIR:-/tmp}/hookline-tty.XXXXXX")
cat > "$TTY_BIN/ps" <<'FAKE'
#!/bin/bash
pid="${@: -1}"
case "$*" in
  *tty=*) if [ "$pid" = "$(cat "$TTY_BIN/agentpid")" ]; then echo ttys042
          elif kill -0 "$pid" 2>/dev/null; then echo '??'; fi ;;
  *ppid=*) /bin/ps -o ppid= -p "$pid" ;;
esac
FAKE
cat > "$TTY_BIN/hook" <<'HOOK'
#!/bin/bash
source "$REPO/hooks/core.sh"
[ "$CAPTURE" = 1 ] && capture_prompt_tty
( sleep 0.5; prompt_tty > "$TTY_BIN/out" ) &>/dev/null &
HOOK
cat > "$TTY_BIN/agent" <<'AGENT'
#!/bin/bash
echo $$ > "$TTY_BIN/agentpid"
sh -c '"$TTY_BIN/hook" || true'  # compound, like codex's hook command: sh stays as the runner
sleep 1.2
AGENT
chmod +x "$TTY_BIN/ps" "$TTY_BIN/hook" "$TTY_BIN/agent"
run_bg_tty() { # run_bg_tty <capture:0|1> — watcher's prompt_tty in $out
  rm -f "$TTY_BIN/out"
  env -u HOOKLINE_PROMPT_TTY PATH="$TTY_BIN:$PATH" TTY_BIN="$TTY_BIN" REPO="$REPO" \
    CAPTURE="$1" "$TTY_BIN/agent" 2>/dev/null
  out=$(cat "$TTY_BIN/out" 2>/dev/null)
}
run_bg_tty 0
absent "bg-walk-alone-loses-tty" '/dev/ttys042'
run_bg_tty 1
contains "bg-captured-tty-survives" '/dev/ttys042'
rm -rf "$TTY_BIN"

# ── 10. codex daemon-run hooks: inherited terminal env is never trusted ──
# codex ≥0.173 runs hooks from its app-server daemon (no tty ancestry, env
# frozen at daemon start). The target must come from the codex TUI whose cwd
# matches the payload. Fakes: ps (process table from $FAKE_PS, TUI ancestry
# from $FAKE_TREE "pid:ppid:comm", the hook's parent command from
# $FAKE_HOOK_PARENT), lsof (cwd from $FAKE_CWD "pid:dir"), tmux panes.
CX_BIN=$(mktemp -d "${TMPDIR:-/tmp}/hookline-cx.XXXXXX")
cat > "$CX_BIN/ps" <<'FAKE'
#!/bin/bash
pid="${@: -1}"
case "$*" in
  *-axo*)  printf '%s\n' "$FAKE_PS" ;;
  *tty=*)  echo '??' ;;
  *ppid=*) for e in $FAKE_TREE; do [ "${e%%:*}" = "$pid" ] && { e=${e#*:}; echo "${e%%:*}"; }; done ;;
  *comm=*) for e in $FAKE_TREE; do [ "${e%%:*}" = "$pid" ] && echo "${e##*:}"; done ;;
  *command=*) echo "$FAKE_HOOK_PARENT" ;;  # hook's ancestry: daemon or TUI
esac
FAKE
cat > "$CX_BIN/lsof" <<'FAKE'
#!/bin/bash
pid=$(echo "$*" | sed -n 's/.*-p \([0-9]*\).*/\1/p')
for e in $FAKE_CWD; do [ "${e%%:*}" = "$pid" ] && echo "n${e#*:}"; done
FAKE
cat > "$CX_BIN/tmux" <<'FAKE'
#!/bin/bash
[ -n "${FAKE_PANES:-}" ] && printf '%s\n' "$FAKE_PANES"
FAKE
chmod +x "$CX_BIN"/*
CX_DAEMON="/x/bin/codex app-server --listen unix:// --managed-daemon"
ITREE="300:200:codex 200:100:login 100:1:/Applications/iTerm.app/Contents/MacOS/iTermServer-3.5.4"
run_cx() { # run_cx <env KEY=VAL ...> — resolved target + iterm_send dry run in $out
  out=$(env -u HOOKLINE_PROMPT_TTY -u TMUX_PANE -u TMUX PATH="$CX_BIN:$PATH" \
    TERM_PROGRAM=iTerm.app TERM_SESSION_ID="w0t0p0:STALE-DAEMON-SESSION" \
    HOOKLINE_FOCUS_DRY_RUN=1 FAKE_TREE="$ITREE" FAKE_HOOK_PARENT="$CX_DAEMON" "$@" bash -c "
      source '$REPO/hooks/core.sh'; source '$REPO/hooks/adapters/codex.sh'
      log() { :; }; CWD=/w/proj
      codex_resolve_terminal
      echo \"prog=\$TERM_PROGRAM tty=\${HOOKLINE_PROMPT_TTY-unset} pane=\${TMUX_PANE:-none} sid=\${TERM_SESSION_ID:-none}\"
      [ \"\$TERM_PROGRAM\" = iTerm.app ] && iterm_send Enter" 2>&1)
}
# iTerm2: target by the TUI's tty, never the daemon's stale session id. The
# node wrapper sharing the TUI's tty counts once.
run_cx FAKE_PS="$(printf '290 ttys007 node\n300 ttys007 /opt/codex/bin/codex\n59928 ?? /x/codex')" \
  FAKE_CWD="290:/w/proj 300:/w/proj 59928:/w/proj"
contains "cx-iterm-tty" 'prog=iTerm.app tty=/dev/ttys007 pane=none sid=none'
contains "cx-iterm-send-by-tty" 'iterm_send tty /dev/ttys007'
absent "cx-iterm-no-stale-id" 'STALE-DAEMON-SESSION'
# tmux: the pane owning the TUI's tty, not the daemon's stale TMUX_PANE.
run_cx TMUX_PANE=%1 FAKE_PS="300 ttys007 codex" FAKE_CWD="300:/w/proj" \
  FAKE_PANES="$(printf '/dev/ttys003 %%1\n/dev/ttys007 %%9')"
contains "cx-tmux-pane" 'pane=%9'
# Two TUIs in the same dir on different ttys: ambiguous → untargetable.
run_cx FAKE_PS="$(printf '300 ttys007 codex\n301 ttys008 codex')" FAKE_CWD="300:/w/proj 301:/w/proj"
contains "cx-ambiguous-untargetable" 'prog=unknown tty= pane=none sid=none'
# No TUI in the payload's dir: untargetable.
run_cx FAKE_PS="300 ttys007 codex" FAKE_CWD="300:/w/other"
contains "cx-no-match-untargetable" 'prog=unknown tty= pane=none'
# codex 0.174 parents the daemon to the TUI that launched it, so the hook
# finds a tty — the launcher's, not the prompt's. Still resolve by cwd.
run_cx HOOKLINE_PROMPT_TTY=/dev/ttys022 FAKE_PS="300 ttys007 codex" FAKE_CWD="300:/w/proj"
contains "cx-daemon-with-tty-resolves" 'prog=iTerm.app tty=/dev/ttys007 pane=none sid=none'
# Hook run by the TUI itself (pre-daemon codex): env left alone.
run_cx FAKE_HOOK_PARENT="codex -a on-request" HOOKLINE_PROMPT_TTY=/dev/ttys011 FAKE_PS="" FAKE_CWD=""
contains "cx-tui-run-untouched" 'prog=iTerm.app tty=/dev/ttys011 pane=none sid=w0t0p0:STALE-DAEMON-SESSION'
rm -rf "$CX_BIN"

# ── 12. Sandboxed hook: local osascript fails → daemon runs the script ──
# grok's Seatbelt profile blocks Apple Events (-600). Fake osascript fails;
# daemon_iterm is stubbed to record its argv and report success.
FB_BIN=$(mktemp -d "${TMPDIR:-/tmp}/hookline-fb.XXXXXX")
printf '#!/bin/bash\necho "execution error: Application is not running. (-600)" >&2\nexit 1\n' > "$FB_BIN/osascript"
chmod +x "$FB_BIN/osascript"
out=$(env -u HOOKLINE_FOCUS_DRY_RUN PATH="$FB_BIN:$PATH" TERM_SESSION_ID="w0t0p0:SESS-1" bash -c "
  source '$REPO/hooks/core.sh'; log() { :; }
  daemon_iterm() { echo \"daemon \$*\" >&2; printf true; }
  iterm_send Escape && echo SENT" 2>&1)
contains "fallback-daemon-called" 'daemon id SESS-1 N:'
contains "fallback-send-succeeds" 'SENT'
out=$(env -u HOOKLINE_FOCUS_DRY_RUN PATH="$FB_BIN:$PATH" TERM_SESSION_ID="w0t0p0:SESS-1" bash -c "
  source '$REPO/hooks/core.sh'; log() { :; }
  daemon_iterm() { return 1; }
  iterm_send Escape || echo REFUSED" 2>&1)
contains "fallback-daemon-down-refuses" 'REFUSED'
# daemon_iterm names the session: the daemon only acts for that session's
# just-delivered reply. A one-shot fake daemon echoes the request back.
FB_SOCK="$FB_BIN/d.sock"
/usr/bin/python3 - "$FB_SOCK" <<'PY' &
import json, socket, sys
s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(1)
c, _ = s.accept(); data = b''
while chunk := c.recv(65536):
    data += chunk
c.sendall(json.dumps({'ok': True, 'out': data.decode()}).encode()); c.close()
PY
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -S "$FB_SOCK" ] && break; sleep 0.2; done
out=$(DAEMON_SOCK="$FB_SOCK" SESSION_ID="sess-42" bash -c "
  source '$REPO/hooks/core.sh'; daemon_iterm id SESS-1 Y" 2>&1)
wait
contains "fallback-sends-session-id" '"session_id": "sess-42"'
rm -rf "$FB_BIN"

# ── 11. iTerm2 AppleScript compiles ──
# Dry runs never execute it; a reserved word (`prop`) once made every iTerm2
# write a syntax error. Needs osacompile + iTerm2's dictionary (macOS only).
if command -v osacompile >/dev/null 2>&1 && [ -d /Applications/iTerm.app ]; then
  out=$(iterm_applescript | osacompile -o "${TMPDIR:-/tmp}/hookline-iterm.scpt" - 2>&1)
  rc=$?
  expect_rc "iterm-applescript-compiles" 0
  rm -f "${TMPDIR:-/tmp}/hookline-iterm.scpt"
else
  echo "SKIP iterm-applescript-compiles (needs osacompile + iTerm2)"
fi

echo
echo "focus-test: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
