---
name: codex-persistent-exec
description: Run headless Codex CLI (gpt-6.3-astra, persistent reasoning, up to 6 concurrent subagents) on a multi-step goal with a time budget, then automatically patch-bump from the latest GitHub release and open a PR. Explicit slash-command only (/skill:codex-persistent-exec).
disable-model-invocation: true
---

# Codex Persistent Exec

Delegate a multi-step coding goal to headless Codex CLI (`gpt-6.3-astra`, `persistent` reasoning, up to 6 concurrent subagents), then automatically bump the patch version from the latest GitHub release and open a pull request.

Resolve scripts relative to this skill directory. Keep `scripts/codex_guard.py` beside `scripts/run-codex.sh`; the guard requires Python 3.10+. Use Git Bash on Windows.

## 1. Parse the request

Extract from the user's `/skill:codex-persistent-exec` arguments:
- **Goal:** The multi-step task to delegate. If no goal was provided, ask the user for the goal before running Codex.
- **Time budget (soft):** Default **60 minutes** unless the user specifies another duration (e.g., `20m`, `30 minutes`, `90m`).
- **Hard timeout:** Soft budget **+ 5 minutes** (default **65m**), passed via `--timeout <N>m`.
- **Optional overrides (only when explicitly requested by the user):**
  - `--model <MODEL>` (default `gpt-6.3-astra`)
  - `--effort <EFFORT>` (default `persistent`)
  - `--threads <N>` (default `6`)
  - `--sandbox <read-only|workspace-write|danger-full-access>` (default `workspace-write`)
  - `--cd <DIR>` (default current working directory)
  - `--worktree` (opt-in managed Git worktree; default is in-place)
  - `--resume-session <SESSION_ID>` (continue that native session in its existing worktree with a follow-up prompt; never guess a session using `--last`)

## 2. Build the structured `<goal>` prompt

Construct a clear, self-contained prompt combining the user's goal with relevant context from the current Pi session (key files, constraints, acceptance criteria). Always include:

```markdown
<goal>
<User's multi-step objective, enriched with relevant session context, paths, and acceptance criteria.>

Delegate independent tasks to subagents where helpful.

Time budget: You have a <SOFT_MINUTES>-minute time budget. Track your progress and begin wrapping up before the limit so you leave the workspace in a clean, tested state.
</goal>

<constraints>
- Do NOT run `git commit`, `git push`, `git tag`, or switch branches. Leave all changes uncommitted in the working tree for post-run PR automation.
- Run relevant tests/checks before finishing and record exact results.
- If you reach the time budget before everything is complete, stop cleanly at a safe checkpoint and clearly list what is done vs. remaining.
</constraints>

<final_report>
Provide a concise summary covering:
1. What was accomplished
2. Files changed
3. Verification / tests run and their outcomes
4. Remaining work or follow-ups (if any)
</final_report>
```

## 3. Run Codex via the bundled wrapper

Pipe the prompt on stdin to `scripts/run-codex.sh`.

```bash
bash "<SKILL_DIR>/scripts/run-codex.sh" \
  --cd "<WORKDIR>" \
  --timeout "<HARD_MINUTES>m" \
  [optional overrides] <<'EOF'
<structured prompt>
EOF
```

**Important execution rules:**
- Do **not** pass a short `timeout` to Pi's `bash` tool — omit `timeout` (or set it strictly higher than `<HARD_MINUTES>m`, e.g., `<HARD_MINUTES + 5>` minutes in seconds) so `run-codex.sh`'s own `timeout` handles the hard cutoff cleanly.
- `run-codex.sh` applies `-c approval_policy="never"` (so `codex exec` truly runs with `approval: never` instead of falling back to `on-request`), auto-adds `--skip-git-repo-check` outside Git repos, persists sessions for targeted resume, writes the clean final message to `LAST_MESSAGE_FILE`, and saves the full raw stream to `RAW_LOG_FILE`.

## 4. Inspect outcome and workspace state

Read the wrapper output:
- `STATUS` (`ok`, `timeout`, or `error`)
- `EXIT_CODE` (`0`, `124`/`137` on hard timeout, or non-zero)
- `SESSION_ID` (for targeted resume)
- `LAST_MESSAGE_FILE` and `RAW_LOG_FILE`

**Fail closed:** If the wrapper dies, returns missing or inconsistent `STATUS`/`EXIT_CODE`, or refuses a duplicate (exit 75), do not retry, commit, push, open a PR, or start follow-up stages. The Codex child can still be working after a wrapper crash. Check the run log for `session id:` and wait until the worktree is free before explicitly resuming with `--resume-session <SESSION_ID>`. Never remove a lock file to bypass a running job. A verified Codex timeout is different: the draft PR flow below still applies.

Determine the target repository directory (`TARGET_DIR`):
- Default: `<WORKDIR>`.
- If `--worktree` was used: inspect `git -C "<WORKDIR>" worktree list` and `RAW_LOG_FILE` to locate the created worktree directory and use that as `TARGET_DIR`.

Check whether to proceed to PR creation:
1. Run `bash "<SKILL_DIR>/scripts/next-patch-version.sh" -C "<TARGET_DIR>"`.
2. Check `git -C "<TARGET_DIR>" status --porcelain`.

**Skip the PR step cleanly** (and jump to Section 6) if ANY of these hold:
- `IN_GIT_REPO=false`
- `HAS_GITHUB_REMOTE=false`
- `git status --porcelain` is empty (no file changes were produced)

## 5. Post-run patch increment & automatic PR

Run this automatically without pausing for user confirmation.

From `next-patch-version.sh`, read:
- `CURRENT_VERSION` (e.g., `0.2.1`, or empty if `SOURCE=default`)
- `NEXT_VERSION` (e.g., `0.2.2`)
- `NEXT_TAG` (e.g., `v0.2.2`)
- `BRANCH_NAME` (e.g., `v0.2.2`, or `v0.2.2-2` on collision)
- `DEFAULT_BRANCH` (e.g., `main`)

Then perform these steps in `<TARGET_DIR>`:

1. **Bump matching version manifests (if present):**
   - Only when `CURRENT_VERSION` is non-empty, check top-level version files if they exist (`package.json`, `pyproject.toml`, `Cargo.toml`, `VERSION`, `version.txt`, `composer.json`, etc.).
   - Update the version field from `CURRENT_VERSION` to `NEXT_VERSION` **only** in files that already declare `CURRENT_VERSION`. Leave unrelated files untouched.
   - Do **not** create a git tag or publish a GitHub Release.

2. **Branch, commit, and push:**
   - Create the new branch from current HEAD:
     ```bash
     git -C "<TARGET_DIR>" checkout -b "<BRANCH_NAME>"
     ```
   - Stage changes and commit:
     - If `STATUS=ok`: commit message `"<NEXT_TAG>: <concise summary>"`
     - If `STATUS=timeout` or `STATUS=error`: commit message `"WIP <NEXT_TAG>: <concise summary>"`
   - Push to `origin`:
     ```bash
     git -C "<TARGET_DIR>" push -u origin "<BRANCH_NAME>"
     ```

3. **Open the Pull Request via `gh`:**
   - **Normal completion (`STATUS=ok`):**
     ```bash
     gh pr create \
       --base "<DEFAULT_BRANCH>" \
       --head "<BRANCH_NAME>" \
       --title "<NEXT_TAG>: <concise summary>" \
       --body "<summary, version bump, changed files, verification results>"
     ```
   - **Timed out or failed with partial edits (`STATUS=timeout` or `STATUS=error`):**
     Add `--draft` and prefix the title with `[WIP] `:
     ```bash
     gh pr create \
       --draft \
       --base "<DEFAULT_BRANCH>" \
       --head "<BRANCH_NAME>" \
       --title "[WIP] <NEXT_TAG>: <concise summary>" \
       --body "<partial progress, remaining work, raw log path, and resume hint: codex exec resume <SESSION_ID> if known>"
     ```

## 6. Report back concisely

Report to the user:
- Codex run status (`ok` / `timeout` / `error`), exit code, and elapsed time
- Summary of Codex's changes and verification results
- Version bump (`<CURRENT_TAG or none>` → `<NEXT_TAG>` and any updated version files)
- Branch name and PR URL (including whether it was opened as Draft, or why PR creation was skipped)
- `SESSION_ID`, `LAST_MESSAGE_FILE`, and `RAW_LOG_FILE` paths
- If timed out or incomplete: give the exact session ID if known and resume through `run-codex.sh --resume-session <SESSION_ID>` with a follow-up prompt.
