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
TAG_ONLY=0
DEFAULT_BRANCH_ARG=""

usage() {
  cat <<'EOF'
Usage: next-patch-version.sh [-C <DIR>] [--tag-only] [--default-branch <BRANCH>]

Options:
  -C, --cd <DIR>                Repository directory (default: current directory)
      --tag-only                Skip gh repo view remote probe and remote branch collision checks
      --default-branch <BRANCH> Use the provided default branch instead of probing gh/git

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
    --tag-only)
      TAG_ONLY=1; shift ;;
    --default-branch)
      [[ $# -ge 2 ]] || { echo "ERROR: Missing value for $1" >&2; exit 2; }
      DEFAULT_BRANCH_ARG="$2"; shift 2 ;;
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

# Helper: return 0 iff semver A > semver B (both in MAJOR.MINOR.PATCH format)
semver_gt() {
  local a_maj a_min a_pat b_maj b_min b_pat
  IFS='.' read -r a_maj a_min a_pat <<< "$1"
  IFS='.' read -r b_maj b_min b_pat <<< "$2"
  if (( 10#$a_maj != 10#$b_maj )); then
    (( 10#$a_maj > 10#$b_maj ))
    return
  fi
  if (( 10#$a_min != 10#$b_min )); then
    (( 10#$a_min > 10#$b_min ))
    return
  fi
  (( 10#$a_pat > 10#$b_pat ))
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
  elif [[ "$TAG_ONLY" -eq 0 ]] && command -v "$GH_BIN" >/dev/null 2>&1 && (cd "$WORKDIR" && "$GH_BIN" repo view --json name >/dev/null 2>&1); then
    HAS_GITHUB_REMOTE="true"
  fi
fi

if [[ "$TAG_ONLY" -eq 0 && "$HAS_GITHUB_REMOTE" != "true" ]]; then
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
DEFAULT_BRANCH="$DEFAULT_BRANCH_ARG"
if [[ -z "$DEFAULT_BRANCH" && "$TAG_ONLY" -eq 0 ]] && command -v "$GH_BIN" >/dev/null 2>&1; then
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

# Lookup chain for latest release version:
# Compute max(gh_release_ver, local_git_tag_ver) so previously pushed unreleased tags never collide.
GH_TAG=""
GH_VERSION=""
GH_SOURCE=""

if command -v "$GH_BIN" >/dev/null 2>&1; then
  # 1. Primary: latest published release (kept primary for stub compatibility)
  CAND="$(cd "$WORKDIR" && "$GH_BIN" release view --json tagName -q .tagName 2>/dev/null || true)"
  if [[ -n "$CAND" ]] && PARSED="$(parse_semver "$CAND")"; then
    GH_TAG="$CAND"
    GH_VERSION="$PARSED"
    GH_SOURCE="gh_release_latest"
    HAS_GITHUB_REMOTE="true"
  fi

  # 2. Fallback: latest releases list (handles prereleases / non-semver latest)
  if [[ -z "$GH_VERSION" ]]; then
    while IFS= read -r cand_line; do
      [[ -n "$cand_line" && "$cand_line" != "null" ]] || continue
      if PARSED="$(parse_semver "$cand_line")"; then
        if [[ -z "$GH_VERSION" ]] || semver_gt "$PARSED" "$GH_VERSION"; then
          GH_TAG="$cand_line"
          GH_VERSION="$PARSED"
          GH_SOURCE="gh_release_list"
          HAS_GITHUB_REMOTE="true"
        fi
      fi
    done < <(cd "$WORKDIR" && "$GH_BIN" release list --limit 5 --json tagName -q '.[].tagName' 2>/dev/null || true)
  fi
fi

# 3. Local semver git tags (take highest across v-prefixed and bare semver tags)
GIT_TAG=""
GIT_VERSION=""
for pat in 'v*' '[0-9]*'; do
  count=0
  while IFS= read -r tag; do
    [[ -n "$tag" ]] || continue
    if PARSED="$(parse_semver "$tag")"; then
      if [[ -z "$GIT_VERSION" ]] || semver_gt "$PARSED" "$GIT_VERSION"; then
        GIT_TAG="$tag"
        GIT_VERSION="$PARSED"
      fi
      count=$((count + 1))
      if (( count >= 20 )); then
        break
      fi
    fi
  done < <("$GIT_BIN" -C "$WORKDIR" tag -l "$pat" --sort=-v:refname 2>/dev/null || true)
done

CURRENT_TAG=""
CURRENT_VERSION=""
SOURCE=""

if [[ -n "$GH_VERSION" && -n "$GIT_VERSION" ]]; then
  if semver_gt "$GIT_VERSION" "$GH_VERSION"; then
    CURRENT_TAG="$GIT_TAG"
    CURRENT_VERSION="$GIT_VERSION"
    SOURCE="git_tag"
  else
    CURRENT_TAG="$GH_TAG"
    CURRENT_VERSION="$GH_VERSION"
    SOURCE="$GH_SOURCE"
  fi
elif [[ -n "$GH_VERSION" ]]; then
  CURRENT_TAG="$GH_TAG"
  CURRENT_VERSION="$GH_VERSION"
  SOURCE="$GH_SOURCE"
elif [[ -n "$GIT_VERSION" ]]; then
  CURRENT_TAG="$GIT_TAG"
  CURRENT_VERSION="$GIT_VERSION"
  SOURCE="git_tag"
fi

# 4. Fallback: v0.0.1
if [[ -n "$CURRENT_VERSION" ]]; then
  NEXT_VERSION="$(increment_patch "$CURRENT_VERSION")"
else
  NEXT_VERSION="0.0.1"
  SOURCE="default"
fi
NEXT_TAG="v${NEXT_VERSION}"

# Find an unused branch name (v0.2.2, v0.2.2-2, v0.2.2-3, ...) unless --tag-only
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
if [[ "$TAG_ONLY" -eq 0 ]]; then
  SUFFIX=2
  while branch_exists "$BRANCH_NAME"; do
    BRANCH_NAME="${NEXT_TAG}-${SUFFIX}"
    SUFFIX=$((SUFFIX + 1))
  done
fi

printf 'IN_GIT_REPO=true\n'
printf 'HAS_GITHUB_REMOTE=%s\n' "$HAS_GITHUB_REMOTE"
printf 'DEFAULT_BRANCH=%s\n' "$DEFAULT_BRANCH"
printf 'CURRENT_TAG=%s\n' "$CURRENT_TAG"
printf 'CURRENT_VERSION=%s\n' "$CURRENT_VERSION"
printf 'NEXT_VERSION=%s\n' "$NEXT_VERSION"
printf 'NEXT_TAG=%s\n' "$NEXT_TAG"
printf 'BRANCH_NAME=%s\n' "$BRANCH_NAME"
printf 'SOURCE=%s\n' "$SOURCE"
