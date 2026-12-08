# Fork hunk budget

The release CI recipe checks whether a PR adds to Aleph's fork delta. It
counts zero-context Git hunks in the PR's merge base and head, using the
same upstream commit for both comparisons. That commit comes from
`UPSTREAM_BASE` at the merge base. A PR that changes the marker still
compares against the starting pin. Once the sync lands, subsequent PRs use
the new pin. Both counts use Myers diff, compare content as text and leave
rename detection off. Empty files and mode-only changes have no hunks.
Adjacent hunks can coalesce in the merge result, so the measured change
on the PR head can differ from the change recorded later on the main branch.

The check accepts a decrease or no change. An increase requires at least one
tracker bead labeled `plugin-move` or `upstream-api` whose `external_ref`
is the exact PR URL.

The controller executes the separately pinned, reviewed CI recipe and
supplies `CI_EVENT=pull_request`, `CI_BASE_SHA`, `CI_HEAD_SHA` and
`CI_MERGE_SHA`. The recipe checks the merge's two parents against the
admitted base and head, then loads the checker from the reviewed recipe
commit. For linked growth, the controller also supplies `CI_PR_NUMBER`
and `CI_FORK_HUNK_BEADS_FILE`.
The latter points to independent tracker evidence with `base`, `head`,
`pullRequest` and a `beads` array. Each bead record has `id`, `status`,
`labels` and `external_ref`. The controller obtains those records from the
tracker. Files or declarations supplied by the PR are outside that trust
boundary.

Run the local fixtures with `node --test scripts/fork-hunk-budget.test.mjs`.
To measure a candidate manually, run
`node scripts/check-fork-hunk-budget.mjs BASE_SHA HEAD_SHA`. Both commits
and the upstream object must be available locally. Exit 1 means the budget
blocked growth. Exit 2 means the inputs could not be validated.

Manual source qualification runs the fixtures. Activating the PR gate
requires the reviewed recipe pin, PR admission, and controller transport for
the upstream object and trusted tracker evidence. Weekly upstream distance
and total hunk counts are measured separately.
