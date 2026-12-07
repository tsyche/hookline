# Project task runner. Run `just --list` to see all available commands.

# Default: show available commands
default:
    @just --list

# Install hookline (hook, daemon, CLI, launchd registration)
install:
    bash install.sh

# Uninstall hookline (removes hook, daemon, launchd entry)
uninstall:
    bash uninstall.sh

# Send a test notification to verify hookline is wired up
test:
    bash scripts/test.sh

# Show config, daemon status, connectivity, recent log
status:
    hookline status

# Tail hook and daemon logs
logs:
    tail -f ~/.local/share/hookline/hookline.log ~/.local/share/hookline/daemon.log

# Start the background daemon
daemon-start:
    hookline daemon start

# Stop the background daemon
daemon-stop:
    hookline daemon stop

# Restart the background daemon
daemon-restart:
    hookline daemon restart

# Lint shell scripts (shellcheck) and syntax-check the Python daemon
lint:
    @command -v shellcheck >/dev/null || { echo "shellcheck not installed — run: brew install shellcheck"; exit 1; }
    shellcheck hooks/hookline.sh hooks/core.sh hooks/adapters/*.sh install.sh uninstall.sh get.sh hookline scripts/*.sh .githooks/pre-commit .githooks/pre-push
    /usr/bin/python3 -m py_compile daemon/hookline-daemon daemon/watchdog.py tests/*.py
    @echo "lint ok"

# Auto-fix is a no-op for shell (shellcheck has no fixer) — kept as convention alias
lintfix: lint

# Golden stdout tests for the hook entry point (sandboxed, no network)
golden:
    bash scripts/hook-golden.sh

# Unit tests for the Python daemon (registry, routing, heartbeat, watchdog)
test-daemon:
    /usr/bin/python3 -m unittest discover -s tests -p 'test_*.py'

# Unit tests for the opencode plugin (node --test, sandboxed fake HOME)
test-plugin:
    @command -v node >/dev/null || { echo "node not installed — run: brew install node"; exit 1; }
    node --test tests/test_plugin.mjs

# Run every gate CI runs — the single source of truth for local + CI checks
check-gates: lint golden test-daemon test-plugin doctor-test status-test patterns-test snooze-test install-test get-test focus-test inject-test screen-test release-smoke-test pre-commit-test mktemp-guard-test check-docs
    @echo "all gates passed"

# Sandboxed checks for `hookline doctor` (fake HOME, no network, no launchd)
doctor-test:
    bash scripts/doctor-test.sh

# Sandboxed checks for `hookline status` daemon section (fake HOME, no network)
status-test:
    bash scripts/status-test.sh

# Sandboxed checks for get.sh one-line install (fake HOME, file:// tarball, no launchd)
get-test:
    bash scripts/get-test.sh

# Sandboxed checks for bare-terminal focus targeting (dry-run, no osascript/wezterm)
focus-test:
    bash scripts/focus-test.sh

# Sandboxed keystroke-injection checks: submit delay, no blind typing (fake tmux/osascript)
inject-test:
    bash scripts/inject-test.sh

# Sandboxed screen-capture checks for the grok card read (fake osascript/wezterm/tmux)
screen-test:
    bash scripts/screen-test.sh

# Sandboxed checks for the pattern-management commands (fake HOME, no network)
patterns-test:
    bash scripts/patterns-test.sh

# Sandboxed checks for `hookline snooze` (fake HOME, no network, no daemon)
snooze-test:
    bash scripts/snooze-test.sh

# Sandboxed checks for the CLAUDE.md sync in .githooks/pre-commit (temp repos)
pre-commit-test:
    bash scripts/pre-commit-test.sh

# Test scripts must abort when mktemp fails (never write under /)
mktemp-guard-test:
    bash scripts/mktemp-guard-test.sh

# Sandboxed install/uninstall round-trip tests (fake HOME, no launchd)
install-test:
    bash scripts/install-test.sh

# Assert the latest GitHub release tag matches VERSION (needs gh auth)
release-smoke:
    bash scripts/release-smoke.sh

# Sandboxed regression tests for the release smoke check (fake gh, no network)
release-smoke-test:
    bash scripts/release-smoke-test.sh

# Promote CHANGELOG [Unreleased] → current VERSION entry (run before bumping VERSION)
changelog-promote:
    bash scripts/changelog-promote.sh

# Enable the in-repo git hooks (pre-commit doc sync + check-docs, pre-push gates)
hooks:
    git config core.hooksPath .githooks
    @echo "core.hooksPath -> .githooks (pre-commit: check-docs, pre-push: check-gates)"

# Sync CLAUDE.md <-> AGENTS.md (copy whichever is newer onto the other)
sync-docs:
    @if [ AGENTS.md -nt CLAUDE.md ]; then cp AGENTS.md CLAUDE.md && echo "synced AGENTS.md -> CLAUDE.md"; \
     elif [ CLAUDE.md -nt AGENTS.md ]; then cp CLAUDE.md AGENTS.md && echo "synced CLAUDE.md -> AGENTS.md"; \
     else echo "already in sync"; fi

# Validate documentation claims (agent-doc sync, justfile/README consistency)
check-docs:
    ./scripts/check-docs.sh

# Remove build/test artifacts
clean:
    rm -rf daemon/__pycache__ __pycache__

# Full reset: clean + reinstall
fresh: clean install
