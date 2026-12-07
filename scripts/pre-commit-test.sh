#!/usr/bin/env bash
# .githooks/pre-commit: the committed CLAUDE.md is a copy of the *staged*
# AGENTS.md, and the hook never discards work in the working tree.
#
# Usage: bash scripts/pre-commit-test.sh
set -euo pipefail

# shellcheck source=scripts/safe-mktemp.sh
. "$(dirname "${BASH_SOURCE[0]}")/safe-mktemp.sh" || exit 1

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOOKS="$ROOT/.githooks"
TEST_ROOT="$(mktemp -d)"
trap 'rm -rf "$TEST_ROOT"' EXIT

# Never inherit another repository (e.g. one rooted at $HOME).
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY

export HOME="$TEST_ROOT/home"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
mkdir -p "$HOME"

failures=0
case_name=""
count=0

# new_repo NAME [bare]: enter a fresh repo; unless "bare", with both docs at v1.
new_repo() {
  case_name="$1"
  count=$((count + 1))
  git init -q "$TEST_ROOT/repo$count"
  cd "$TEST_ROOT/repo$count"
  echo base > other
  if [[ "${2:-}" != bare ]]; then
    echo v1 > AGENTS.md
    echo v1 > CLAUDE.md
  fi
  git add -A
  git commit -qm base
  git config core.hooksPath "$HOOKS"
}

commit() {
  if ! output="$(git commit -qm "$case_name" "$@" 2>&1)"; then
    fail "commit failed: $output"
  fi
}

fail() {
  echo "FAIL: $case_name: $1" >&2
  failures=$((failures + 1))
}

# expect LABEL ACTUAL WANTED
expect() { [[ "$2" == "$3" ]] || fail "$1 is '$2', expected '$3'"; }
committed() { git show "HEAD:$1" 2>/dev/null || echo "<absent>"; }
on_disk() { cat "$1" 2>/dev/null || echo "<absent>"; }

new_repo "unstaged AGENTS.md edits stay out of the commit"
echo staged > AGENTS.md
git add AGENTS.md
echo unstaged > AGENTS.md
echo unstaged > CLAUDE.md # what the agent's file-sync hook leaves on disk
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" staged
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" unstaged
expect "working AGENTS.md" "$(on_disk AGENTS.md)" unstaged

new_repo "partially staged, CLAUDE.md never synced on disk"
echo staged > AGENTS.md
git add AGENTS.md
echo unstaged > AGENTS.md
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" staged
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" unstaged

new_repo "unstaged AGENTS.md, unrelated commit"
echo unstaged > AGENTS.md
echo change > other
git add other
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" v1

new_repo "ordinary AGENTS.md change syncs both"
echo v2 > AGENTS.md
git add AGENTS.md
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" v2
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" v2
expect "status" "$(git status --porcelain)" ""

new_repo "unstaged CLAUDE.md edit is not overwritten"
echo mine > CLAUDE.md
echo change > other
git add other
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" v1
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" mine

new_repo "staged CLAUDE.md-only edit is replaced with a warning"
echo mine > CLAUDE.md
echo change > other
git add CLAUDE.md other
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" v1
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" mine
[[ "$output" == *"staged CLAUDE.md differs"* ]] || fail "no warning: $output"

new_repo "missing CLAUDE.md is created" bare
echo v1 > AGENTS.md
git add AGENTS.md
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" v1
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" v1

new_repo "untracked AGENTS.md changes nothing" bare
echo private > AGENTS.md
echo change > other
git add other
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" "<absent>"
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" "<absent>"

new_repo "intent-to-add AGENTS.md does not empty CLAUDE.md" bare
echo own > CLAUDE.md
git add CLAUDE.md
git commit -qm own --no-verify
echo draft > AGENTS.md
git add -N AGENTS.md
echo change > other
git add other
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" own
expect "working CLAUDE.md" "$(on_disk CLAUDE.md)" own

new_repo "ignored CLAUDE.md stays untracked" bare
echo CLAUDE.md > .gitignore
echo v1 > AGENTS.md
git add .gitignore AGENTS.md
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" "<absent>"

new_repo "CLAUDE.md symlink is left alone" bare
echo v1 > AGENTS.md
ln -s AGENTS.md CLAUDE.md
git add AGENTS.md CLAUDE.md
commit
expect "CLAUDE.md mode" "$(git ls-files -s CLAUDE.md | cut -c1-6)" 120000
expect "AGENTS.md" "$(on_disk AGENTS.md)" v1

new_repo "AGENTS.md symlink does not replace CLAUDE.md" bare
echo real > CLAUDE.md
ln -s CLAUDE.md AGENTS.md
git add AGENTS.md CLAUDE.md
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" real

new_repo "the commit after a partial commit does not revert CLAUDE.md"
echo v2 > AGENTS.md
commit AGENTS.md
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" v2
echo change > other
git add other
commit
expect "CLAUDE.md after next commit" "$(committed CLAUDE.md)" v2

new_repo "first commit, no HEAD yet" bare
rm -rf .git
git init -q .
git config core.hooksPath "$HOOKS"
echo v1 > AGENTS.md
echo v1 > CLAUDE.md
git add -A
commit
expect "committed CLAUDE.md" "$(committed CLAUDE.md)" v1
expect "status" "$(git status --porcelain)" ""

# The hook runs "just check-docs" next, which compares the working files.
if command -v just >/dev/null 2>&1; then
  docs_gate() {
    new_repo "$1"
    printf 'check-docs:\n    cmp -s AGENTS.md CLAUDE.md\n' > justfile
    git add justfile
    git commit -qm gate --no-verify
  }

  docs_gate "check-docs passes: partially staged, never synced"
  echo staged > AGENTS.md
  git add AGENTS.md
  echo unstaged > AGENTS.md
  commit
  expect "committed CLAUDE.md" "$(committed CLAUDE.md)" staged

  docs_gate "check-docs passes: synced to staged, then edited"
  echo staged > AGENTS.md
  cp AGENTS.md CLAUDE.md
  git add AGENTS.md
  echo unstaged > AGENTS.md
  commit
  expect "committed CLAUDE.md" "$(committed CLAUDE.md)" staged

  docs_gate "check-docs passes: disk copies already match"
  echo staged > AGENTS.md
  git add AGENTS.md
  echo unstaged > AGENTS.md
  cp AGENTS.md CLAUDE.md
  commit
  expect "committed CLAUDE.md" "$(committed CLAUDE.md)" staged
else
  echo "SKIP: just is not installed; check-docs cases not run" >&2
fi

[[ "$failures" == 0 ]] || { echo "$failures CLAUDE.md sync check(s) failed" >&2; exit 1; }
echo "pre-commit CLAUDE.md sync tests passed"
