---
name: housekeeping
description: Weekly repo check-up — open PRs, dependency updates and open issues, plus a short review of this skill itself. Reports on the repo and changes nothing there; its only write is a draft PR improving this skill. Use when asked for housekeeping or a repo check-up.
---

# Housekeeping

Report only: don't push, comment, approve, merge, close or label anything.
The one exception is the self-review PR in step 4, which touches only this
file. Repo: `thijsvandiessen/scraping-composers`. Talk to GitHub only
through `gh api` (REST), not the GitHub MCP tools or other `gh` commands:
cloud sessions block GraphQL, so `gh pr list`, `gh pr create` and the like
fail. If `gh api` fails, stop and say so; don't produce a partial report.
Use `--jq` to keep only the fields you need, so listings stay small.

Start from the latest `main` with `git fetch origin main && git checkout -B
main origin/main` (only on a clean tree): auto mode refuses `git reset
--hard` as destructive.

## 1. Open PRs

For each open PR, check CI on the head commit, mergeable state and reviews.
`mergeable` comes back `null` (state `unknown`) until GitHub has computed it,
usually on the first read after `main` moves; query that PR again before
bucketing it. A conflict is `mergeable: false`; `mergeable_state: blocked`
only means required checks or reviews are missing. No check runs on the head
commit is not green: list `actions/runs?head_sha=<sha>`, and runs that
concluded `action_required` mean a fork PR from a first-time contributor
whose workflows wait for the owner's approval, so CI has not run at all.
Put it in one bucket:

- **Stuck bump**: a Dependabot PR open for more than a day. Minor and patch
  bumps auto-merge (`.github/workflows/dependabot-auto-merge.yml`), so say
  what blocked it: a failing check (with the root cause from its log), a
  conflict, or a major bump that needs a human. Also read the `dependabot`
  job on every open bump PR, whatever its age (with none open, skip this
  and the batch check below; merged bumps already got through): if it failed, auto-merge was never
  enabled and the PR won't merge itself even once CI is green. If all bump PRs
  share the failure, name it once (e.g. "Auto merge is not allowed for this
  repository", a repo setting) instead of per PR. If only some failed, check
  the `dependabot` job of bumps merged in the same batch: when those passed,
  the setting is on and the failure was transient, so the next step is to
  re-run that one job, not to change the repo setting. Compare the jobs'
  `completed_at`: a failure between two passes rules out a setting change.
  `commits/<sha>/check-runs?check_name=dependabot` returns just that job, so
  one loop over the batch's head SHAs (open and merged) gets every
  `conclusion` and `completed_at` at once.
  With CI green and the bot's approval in place, merging by hand works too.
  A bump already listed as stuck in an earlier week's report (its
  `created_at` predates the last batch) is better merged by hand than re-run.
- **Red or conflicted**: any other PR with a failing check or a conflict.
- **Stale**: no update in 30+ days.
- **Fine**: everything else.

For a failing check, read the log of the failed job itself
(`gh api .../actions/jobs/<id>/logs`) and grep it with `-B3 '##\[error\]'`:
the log's tail is usually checkout cleanup, and the `##[error]` line itself is
often just "Process completed with exit code 1"; the cause is the line above.
For a `pnpm install` failure, grep for `ERR_PNPM` too: its code (e.g.
`ERR_PNPM_OUTDATED_LOCKFILE`) and the lines after it name the package.

## 2. Dependencies

Dependabot handles updates (`.github/dependabot.yml`).

- Run the dependency audit from `CLAUDE.md`, and `pnpm audit --json` in
  `apps/frontend` after `pnpm install --frozen-lockfile`. Leave out `--prod`:
  it hides dev-only paths, which can need a different fix. Summarise the
  JSON's `advisories` (module, `github_advisory_id`, severity, patched
  versions, `findings[].version` and `paths`): the table output runs long,
  and tailing it drops advisories.
  Also run `git ls-files | grep -E 'lock'`: a lockfile CI never installs from
  (e.g. a `package-lock.json` beside the `pnpm install` workflow) is worth a line.
- List the open Dependabot alerts
  (`gh api 'repos/{owner}/{repo}/dependabot/alerts?state=open&per_page=100'`).
  They cover more than the audits: dev and transitive dependencies, and
  every lockfile in the repo, including ones CI never installs from. For an
  alert in a lockfile nothing uses, say so: the fix is deleting the file.
  If this one call is refused (it needs Dependabot alerts read access; cloud
  sessions get "Resource not accessible by integration"), say so in the
  report and carry on with the rest. Then nothing has audited a lockfile CI
  never installs from, so say that in its line too, and grep that lockfile
  for each package `pnpm audit` flagged, so its line can say whether it pins
  the same vulnerable version.
- For each advisory or alert: package, advisory id, severity, fixed version,
  the lockfile, and whether an open Dependabot PR already bumps it.
  For a transitive one with no PR, first check whether the parent version
  the lockfile already pins allows the fixed version
  (`npm view <parent>@<locked> dependencies`): if it does, the fix is just a
  lockfile refresh (`pnpm update <package>`), so say that. Otherwise check
  whether the parent's latest release allows it (`npm view <parent>@latest
  dependencies`): if not, say so, as the only fixes are waiting for upstream
  or a `pnpm.overrides` pin across a major.
- List any bump PR closed without merging in the past week. List closed PRs
  with `sort=created&direction=desc` and filter on `closed_at`:
  `sort=updated` has returned them out of order and hidden recent ones. One
  Dependabot closed with "Superseded by #<n>" goes in #<n>'s line, not its
  own. One it closed as "no longer updatable" may already be on `main`
  through another PR: check the lockfile, and if it has the new version,
  leave it out. Otherwise the manifest stays on the old version with no PR to come back:
  say which version it still pins, so the owner can decide whether to do that
  upgrade by hand.

## 3. Open issues

List open issues with `gh api --paginate repos/{owner}/{repo}/issues` and
drop entries with a `pull_request` key. Keep only number, title and
`updated_at` in the first listing: with bodies it overflows the tool output
(100k+ characters at 30 issues). With more than about ten issues, write the
bodies to a file in a second pass (`--jq` with `.body[0:1800]`) and hand it to
a subagent to triage, giving it every issue number so none are silently
skipped; check its report covers them all. Past about fifteen issues, split
them over two subagents run in parallel. Tell them which workspace members
were removed (`git log --diff-filter=D --name-only --format='%h %s' --
'packages/*/pyproject.toml' 'apps/*/pyproject.toml'`), since
several issues may be obsolete for that one reason. Otherwise read each with
`gh api .../issues/<n>`. The cloud checkout is shallow, so run
`git fetch --unshallow` before searching history. For each open issue, read
it, then look for merged PRs and commits that mention it (`git log --grep`,
`gh api 'search/issues?q=repo:{owner}/{repo}+is:pr+is:merged+<n>'`) and
check whether the code it describes still exists and still behaves that way.
Start by checking that the packages and files the issue names still exist
(`ls packages apps`); an issue about a removed package is obsolete.
An issue an open PR closes (`Fixes #<n>` in its body, or the issue number in
its branch name) goes under that PR's bucket, not here: name the issue in the
PR's line. Put every other issue in one bucket, with the evidence (PR, commit
or `file:line`):

- **Done**: all of it is on `main`; can be closed.
- **Partly done**: a short checklist of what's done and what's left.
- **Obsolete**: the code or premise is gone or replaced.
- **Still needed**: nothing landed yet; give the first step.

If unsure, call it still needed. An issue blocked on an upstream release
whose blocker has since lifted is still needed, not obsolete: say
"unblocked" and name the release, since that is the one to act on first.

## 4. Self-review

Look back at this run and pick at most three small changes to this file
that would make next week's report more useful: a check that was noisy, one
that missed something, a step that was unclear. Stay within housekeeping
(PRs, dependencies, issues), not code changes. If nothing needs changing,
say so and skip the PR.

Otherwise open a draft PR with them:

- First look for an open PR that already edits this file. If one exists,
  don't open a second: report its link and add only suggestions it doesn't
  already make to the report, not to that PR.
- Branch from the latest `main` (`git fetch origin main && git checkout -B
  main origin/main`; cloud sessions refuse `git reset --hard`, and the
  checkout may start on a detached HEAD). Use the branch the session names, if it
  names one, else `housekeeping/self-review-<YYYY-MM-DD>`.
- Edit only this file. Commit and title the PR as
  `docs(housekeeping): <what changes>` (commitlint checks both). Push with
  `git push`, then open it with `gh api repos/{owner}/{repo}/pulls -f
  draft=true -f head=<branch> -f base=main -f title=... -f body=...`.
- In the PR body, list each change with its one-line reason, taken from
  what this run ran into.
- Don't merge it, mark it ready or request reviewers: the owner decides.

## 5. Report

If `main`, the open PRs' head SHAs and the issues' `updated_at` are
unchanged since the last report in this conversation, say so and give only
the counts. Otherwise start with one line: "Nothing needs attention" or how
many items do. Then one short section per non-empty bucket, most urgent
first: stuck bumps, advisories, red PRs, issues to close, partly done
issues, stale PRs, still-needed issues, fine PRs, and last the self-review,
with the link to its PR. Each entry is one line with a link and a next step.
