# Issue tracker: GitHub

Issues and specs for this repository live at https://github.com/rigibe/wealthfolio-companion/issues.
Use the `gh` CLI, targeting `rigibe/wealthfolio-companion`.

## Conventions

- Create: `gh issue create --repo rigibe/wealthfolio-companion --title "..." --body "..."` (use a heredoc for multiline bodies).
- Read: `gh issue view <number> --repo rigibe/wealthfolio-companion --json number,title,body,labels,comments`.
- List: `gh issue list --repo rigibe/wealthfolio-companion --state open`, with `--label`, `--state`, and `--json` filters as needed.
- Comment: `gh issue comment <number> --repo rigibe/wealthfolio-companion --body "..."`.
- Label: `gh issue edit <number> --repo rigibe/wealthfolio-companion --add-label "..."` or `--remove-label "..."`.
- Close: code work closes through its PR — `Closes #<number>` in the PR body, merged to `main`. Work landed without a PR: post the explanation as a comment, then run `gh issue close <number> --repo rigibe/wealthfolio-companion`.
- PR edits: prefer REST (`PATCH /repos/rigibe/wealthfolio-companion/pulls/<number>`, `POST .../issues/<number>/comments`); `gh pr edit` fails here on a deprecated GraphQL field, REST `ready_for_review` returned 404 once — `gh pr ready` worked.

Use GitHub's native sub-issues and issue dependencies when available. Otherwise, record `Part of #<parent>` or `Blocked by: #<number>` in the issue body. An issue is unblocked when every blocker is closed.

File sub-issues with every spec before labelling it `ready-for-agent`: one per PR/ticket, with `Blocked by:` lines where order matters — an issue whose blocker is unfiled or still open is not ready, whatever its other labels say. Commit planning artefacts created with a spec (e.g. `GLOSSARY.md`) instead of leaving them untracked in a worktree.

## Pull requests as a triage surface

**PRs as a request surface: no.**

## Skill operations

When a skill says "publish to the issue tracker", create a GitHub issue. When it says "fetch the relevant ticket", read the GitHub issue.

For `/wayfinder`, use an issue labelled `wayfinder:map` as the map, linked sub-issues as tickets, and `wayfinder:<type>` labels for ticket types. Claim a ticket by assigning it to yourself; resolve it by commenting, closing it, and recording the decision and link in the map.
