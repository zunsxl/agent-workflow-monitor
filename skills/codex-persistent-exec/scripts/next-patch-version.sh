#!/usr/bin/env bash
set -euo pipefail

# Determine the next patch release tag and available branch name for a GitHub-backed repo.
# Lookup chain:
#   1. `gh release view --json tagName -q .tagName` (latest published release)
#   2. `gh release list --limit 1 --json tagName -q '.[0].tagName'` (includes pre-releases)
#   3. Latest semver `git tag` (`v*.*.*` or `*.*.*`)
#   4. Fallback `v0.0.1` (when no releases or tags exist)

GH_BIN="${GH_BIN:-gh}"
GIT_BIN="${GIT_BIN:-git}"
WORKDIR="$(pwd)"

usage() {
  cat <<'EOF'
Usage: next-patch-version.sh [-C <DIR>]

Outputs key=value fields:
  IN_GIT_REPO=true|false
  HAS_GITHUB_REMOTE=true|false
  DEFAULT_BRANCH=<branch>
  CURRENT_TAG=<tag or empty>
  CURRENT_VERSION=<X.Y.Z or empty>
  NEXT_VERSION=<X.Y.(Z+1)>
  NEXT_TAG=v<X.Y.(Z+1)>
  BRANCH_NAME=<available branch name, e.g. v0.2.2 or v0.2.2-2>
  SOURCE=gh_release_latest|gh_release_list|git_tag|default|none
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -C|--cd)
      [[ $# -ge 2 ]] || { echo "ERROR: Missing value for $1" >&2; exit 2; }
      WORKDIR="$2"; shift 2 ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2; exit 2 ;;
  esac
done

[[ -d "$WORKDIR" ]] || { echo "ERROR: Directory does not exist: $WORKDIR" >&2; exit 2; }
WORKDIR="$(cd "$WORKDIR" && pwd -P)"

# Helper: extract semver core MAJOR.MINOR.PATCH from a tag like v0.2.1 or 0.2.1-rc.1
parse_semver() {
  local raw="$1"
  if [[ "$raw" =~ ^v?([0-9]+)\.([0-9]+)\.([0-9]+)([-+].*)?$ ]]; then
    printf '%s.%s.%s\n' "${BASH_REMATCH[1]}" "${BASH_REMATCH[2]}" "${BASH_REMATCH[3]}"
    return 0
  fi
  return 1
}

increment_patch() {
  local ver="$1"
  local major minor patch
  IFS='.' read -r major minor patch <<< "$ver"
  printf '%s.%s.%d\n' "$major" "$minor" "$((10#$patch + 1))"
}

if ! "$GIT_BIN" -C "$WORKDIR" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  cat <<'EOF'
IN_GIT_REPO=false
HAS_GITHUB_REMOTE=false
DEFAULT_BRANCH=
CURRENT_TAG=
CURRENT_VERSION=
NEXT_VERSION=
NEXT_TAG=
BRANCH_NAME=
SOURCE=none
EOF
  exit 0
fi

ORIGIN_URL="$("$GIT_BIN" -C "$WORKDIR" remote get-url origin 2>/dev/null || true)"
HAS_GITHUB_REMOTE="false"
if [[ -n "$ORIGIN_URL" ]]; then
  if [[ "$ORIGIN_URL" == *"github.com"* ]]; then
    HAS_GITHUB_REMOTE="true"
  elif command -v "$GH_BIN" >/dev/null 2>&1 && (cd "$WORKDIR" && "$GH_BIN" repo view --json name >/dev/null 2>&1); then
    HAS_GITHUB_REMOTE="true"
  fi
fi

if [[ "$HAS_GITHUB_REMOTE" != "true" ]]; then
  cat <<'EOF'
IN_GIT_REPO=true
HAS_GITHUB_REMOTE=false
DEFAULT_BRANCH=
CURRENT_TAG=
CURRENT_VERSION=
NEXT_VERSION=
NEXT_TAG=
BRANCH_NAME=
SOURCE=none
EOF
  exit 0
fi

# Determine default branch
DEFAULT_BRANCH=""
if command -v "$GH_BIN" >/dev/null 2>&1; then
  DEFAULT_BRANCH="$(cd "$WORKDIR" && "$GH_BIN" repo view --json defaultBranchRef -q .defaultBranchRef.name 2>/dev/null || true)"
fi
if [[ -z "$DEFAULT_BRANCH" ]]; then
  SYM_REF="$("$GIT_BIN" -C "$WORKDIR" symbolic-ref refs/remotes/origin/HEAD 2>/dev/null || true)"
  if [[ -n "$SYM_REF" ]]; then
    DEFAULT_BRANCH="${SYM_REF#refs/remotes/origin/}"
  fi
fi
if [[ -z "$DEFAULT_BRANCH" ]]; then
  DEFAULT_BRANCH="main"
fi

# Lookup chain for latest release version
CURRENT_TAG=""
CURRENT_VERSION=""
SOURCE=""

if command -v "$GH_BIN" >/dev/null 2>&1; then
  # 1. Latest published release
  CAND="$(cd "$WORKDIR" && "$GH_BIN" release view --json tagName -q .tagName 2>/dev/null || true)"
  if [[ -n "$CAND" ]] && PARSED="$(parse_semver "$CAND")"; then
    CURRENT_TAG="$CAND"
    CURRENT_VERSION="$PARSED"
    SOURCE="gh_release_latest"
  fi

  # 2. Fallback: latest release in list (handles prereleases)
  if [[ -z "$CURRENT_VERSION" ]]; then
    CAND="$(cd "$WORKDIR" && "$GH_BIN" release list --limit 1 --json tagName -q '.[0].tagName' 2>/dev/null || true)"
    if [[ -n "$CAND" && "$CAND" != "null" ]] && PARSED="$(parse_semver "$CAND")"; then
      CURRENT_TAG="$CAND"
      CURRENT_VERSION="$PARSED"
      SOURCE="gh_release_list"
    fi
  fi
fi

# 3. Fallback: latest semver git tag
if [[ -z "$CURRENT_VERSION" ]]; then
  while IFS= read -r tag; do
    [[ -n "$tag" ]] || continue
    if PARSED="$(parse_semver "$tag")"; then
      CURRENT_TAG="$tag"
      CURRENT_VERSION="$PARSED"
      SOURCE="git_tag"
      break
    fi
  done < <("$GIT_BIN" -C "$WORKDIR" tag -l --sort=-v:refname 2>/dev/null || true)
fi

# 4. Fallback: v0.0.1
if [[ -n "$CURRENT_VERSION" ]]; then
  NEXT_VERSION="$(increment_patch "$CURRENT_VERSION")"
else
  NEXT_VERSION="0.0.1"
  SOURCE="default"
fi
NEXT_TAG="v${NEXT_VERSION}"

# Find an unused branch name (v0.2.2, v0.2.2-2, v0.2.2-3, ...)
branch_exists() {
  local name="$1"
  if "$GIT_BIN" -C "$WORKDIR" show-ref --verify --quiet "refs/heads/$name" 2>/dev/null; then
    return 0
  fi
  if "$GIT_BIN" -C "$WORKDIR" show-ref --verify --quiet "refs/remotes/origin/$name" 2>/dev/null; then
    return 0
  fi
  local ls_out=""
  if ls_out="$("$GIT_BIN" -C "$WORKDIR" ls-remote --heads origin "refs/heads/$name" 2>/dev/null)"; then
    if [[ -n "$ls_out" ]]; then
      return 0
    fi
  fi
  return 1
}

BRANCH_NAME="$NEXT_TAG"
SUFFIX=2
while branch_exists "$BRANCH_NAME"; do
  BRANCH_NAME="${NEXT_TAG}-${SUFFIX}"
  SUFFIX=$((SUFFIX + 1))
done

printf 'IN_GIT_REPO=true\n'
printf 'HAS_GITHUB_REMOTE=true\n'
printf 'DEFAULT_BRANCH=%s\n' "$DEFAULT_BRANCH"
printf 'CURRENT_TAG=%s\n' "$CURRENT_TAG"
printf 'CURRENT_VERSION=%s\n' "$CURRENT_VERSION"
printf 'NEXT_VERSION=%s\n' "$NEXT_VERSION"
printf 'NEXT_TAG=%s\n' "$NEXT_TAG"
printf 'BRANCH_NAME=%s\n' "$BRANCH_NAME"
printf 'SOURCE=%s\n' "$SOURCE"
