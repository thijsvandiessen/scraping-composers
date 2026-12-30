---
name: backlog
description: Weekly backlog ordering — give every open issue one priority and one epic label, then rewrite the "Backlog" issue as the ordered list, grouped by epic and sorted by priority, plus a short review of this skill itself. Use when asked to order, groom or prioritise the backlog.
---

# Backlog ordering

Repo: `thijsvandiessen/scraping-composers`. Talk to GitHub only through
`gh api` (REST): cloud sessions block GraphQL, so `gh issue ...`, `gh pr ...`
and GitHub Projects don't work. If `gh api` fails, stop and say so; don't
leave the labels half done. Use `--jq` to keep only the fields you need.

What this run may change, and nothing else:

- the `priority:*` and `epic:*` labels (create them, add or swap them on issues);
- the body of the one issue labelled `backlog-index`;
- the self-review PR in step 6, which touches only this file.

Don't close, comment on, retitle, assign or edit the body of any other issue.

## 1. Read the state

1. Open issues: `gh api --paginate 'repos/{owner}/{repo}/issues?state=open&per_page=100'`,
   drop entries with a `pull_request` key and the `backlog-index` issue.
   First pass: number, title, labels, `created_at`, `updated_at`. Write the
   bodies (`.body[0:1500]`) to a scratch file in a second pass and read them
   from there; with bodies in one listing the tool output overflows.
2. The `backlog-index` issue (`issues?labels=backlog-index&state=all`). If
   there is none, create it in step 5. Its body ends with a hidden
   `<!-- backlog-state {...} -->` comment: a JSON map of issue number to the
   `{"priority": ..., "epic": ...}` the last run set.
3. Labels: `gh api --paginate 'repos/{owner}/{repo}/labels?per_page=100'`.

## 2. Respect the owner's edits

For each issue, compare its current `priority:*` / `epic:*` labels with the
state comment. If they differ, a human changed them since the last run:
keep the human's values, mark the issue as pinned (`"pinned": true` in the
new state) and never change a pinned issue's labels again. A pinned issue
stays pinned until its labels are removed by hand, which hands it back.

## 3. Priority

Exactly one per issue. Labels (create if missing, with these colours):

| Label | Colour | Meaning |
|---|---|---|
| `priority:P0` | `b60205` | Wrong data in gold, CI red on `main`, or a security advisory. Do this week. |
| `priority:P1` | `d93f0b` | A bug or blocker with a workaround; a perf problem that makes a pipeline step impractical; something other issues wait on. |
| `priority:P2` | `fbca04` | Planned improvement with a clear first step. |
| `priority:P3` | `c5def5` | Nice to have, research, or blocked on someone outside the repo. |

Judge from the body, not the title prefix alone: a `fix(...)` can be P2,
a `chore(...)` that unblocks three issues can be P1. An issue other issues
reference as a blocker ("blocked on #n", "after #n") gets at least the
priority of the highest one waiting on it. Change an unpinned issue's
priority only with a reason you can name in one line; record that line.

Before scoring, look for work that already shipped: list the merged PRs that
mention each issue (`issues/<n>/timeline`, `cross-referenced` events, a few
calls in parallel) and check that the code the body names still exists. Score
only what is left. If nothing is left, or the code is gone, give it P3 and
name it in the report as a candidate to close.

## 4. Epic

Exactly one `epic:<slug>` per issue (colour `5319e7`, description: one
line on what the epic covers). Reuse existing epic labels first. A new epic
needs at least three issues; otherwise use the closest existing one, or
`epic:misc` as the last resort. Keep slugs short and about outcomes, e.g.
`epic:person-identity`, `epic:wikidata`, `epic:pipeline-perf`,
`epic:new-sources`, `epic:ci-build`, `epic:testing`, `epic:tech-debt`,
`epic:graph`, `epic:frontend`. If an epic label ends up with no open
issues, leave the label (closed issues still carry it) but drop it from
the list.

An issue whose title says it tracks other issues ("remaining work after
#n", a checklist of issue links) is an epic's umbrella: give it that epic's
label and the epic's highest priority, and list it first in its group.
If every issue it tracks is closed and it names no other work, it is P3 and a
candidate to close instead.

Apply labels with `POST .../issues/<n>/labels` and remove a stale one with
`DELETE .../issues/<n>/labels/<name>` (URL-encode the colon as `%3A`).
Touch only issues whose labels actually change.

## 5. Write the backlog issue

Title `Backlog`, label `backlog-index`. Rewrite the whole body:

1. One line: date, open issue count, count per priority.
2. **Changes since last run**: new issues, closed issues, priority or epic
   changes with their one-line reason, issues pinned by the owner. Skip
   if there was no earlier state.
3. **Next up**: the top five issues overall, in order.
4. One section per epic. Order the epics by their best priority, then by
   their number of P0+P1 issues, then by name. Within an epic, the umbrella
   issue first, then by priority, then blockers before what they block,
   then oldest first. Each line: `- [ ] #n P1 — title`; GitHub renders the
   issue's title and state, so don't add more.
5. The `<!-- backlog-state {...} -->` comment with every open issue:
   `{"<n>": {"priority": "P1", "epic": "wikidata", "pinned": false}}`.

Write the body to a scratch file and send it with
`gh api -X PATCH .../issues/<n> -F body=@<file>` (`-F` reads the file;
`-f` would send the literal text `@<file>`).

## 6. Self-review

Look back at this run and pick at most three small changes to this file
that would make next week's ordering better: a rubric line that fit badly,
an epic that keeps collecting unrelated issues, a step that was slow or
unclear, a pinned issue that shows the rubric disagrees with the owner.
Stay within ordering the backlog. If nothing needs changing, say so and
skip the PR.

Otherwise open a draft PR with them:

- First look for an open PR that already edits this file
  (`pulls?state=open`, then `pulls/<n>/files`). If one exists, don't open
  a second: report its link and add only new suggestions to the report.
- Branch from the latest `main`. Use the branch the session names, if it
  names one, else `backlog/self-review-<YYYY-MM-DD>`.
- Edit only this file. Commit and title the PR as `docs(backlog): <what
  changes>` (commitlint checks both). Push with `git push`, then open it
  with `gh api repos/{owner}/{repo}/pulls -f draft=true -f head=<branch>
  -f base=main -f title=... -f body=...`.
- In the PR body, list each change with its one-line reason, taken from
  what this run ran into.
- Don't merge it, mark it ready or request reviewers: the owner decides.

## 7. Report

Short: the link to the backlog issue, the "Next up" five, the changes since
last run, the candidates to close with the evidence for each, any issue you
were unsure about (with the two priorities or epics you weighed), and the
self-review PR link.
