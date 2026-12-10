# Issue tracker: GitHub

Issues and specs for this repository live at https://github.com/rigibe/wealthfolio-companion/issues.
Use the `gh` CLI, targeting `rigibe/wealthfolio-companion`.

## Conventions

- Create: `gh issue create --repo rigibe/wealthfolio-companion --title "..." --body "..."` (use a heredoc for multiline bodies).
- Read: `gh issue view <number> --repo rigibe/wealthfolio-companion --json number,title,body,labels,comments`.
- List: `gh issue list --repo rigibe/wealthfolio-companion --state open`, with `--label`, `--state`, and `--json` filters as needed.
- Comment: `gh issue comment <number> --repo rigibe/wealthfolio-companion --body "..."`.
- Label: `gh issue edit <number> --repo rigibe/wealthfolio-companion --add-label "..."` or `--remove-label "..."`.
- Close: post the explanation as a comment, then run `gh issue close <number> --repo rigibe/wealthfolio-companion`.

Use GitHub's native sub-issues and issue dependencies when available. Otherwise, record `Part of #<parent>` or `Blocked by: #<number>` in the issue body. An issue is unblocked when every blocker is closed.

## Pull requests as a triage surface

**PRs as a request surface: no.**

## Skill operations

When a skill says "publish to the issue tracker", create a GitHub issue. When it says "fetch the relevant ticket", read the GitHub issue.

For `/wayfinder`, use an issue labelled `wayfinder:map` as the map, linked sub-issues as tickets, and `wayfinder:<type>` labels for ticket types. Claim a ticket by assigning it to yourself; resolve it by commenting, closing it, and recording the decision and link in the map.
