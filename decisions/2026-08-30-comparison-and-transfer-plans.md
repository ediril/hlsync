# Comparison and transfer planning

Date: 2026-08-30
Updated: 2026-12-01 — pruning no longer deletes excluded files; see the
selection and traversal decision.
Updated: 2026-12-29 — dropped `push --dry`; `diff` is the single read-only
preview.

## Decision

`hlsync diff` is the read-only comparison and push/pull preview over its
selected scope. Its default push perspective treats local existence as
authoritative for creation and replacement: local-only paths are created
remotely and changed files are replaced when the source is newer, while
remote-only paths are retained. Deletion is opt-in: `-p` / `--prune` on push,
and on diff to preview it, deletes selected remote-only paths that are not
excluded. `--pull` reverses replacement direction but never restores missing
local paths or deletes remote paths.

Every transfer takes fresh snapshots and builds a new plan immediately before
mutation; displayed output is never an executable cached plan. Excluded local
paths are absent from the authoritative set. Remote exclusions are hard
synchronization boundaries and suppress operations beneath an excluded remote
directory. An explicitly selected remote-only directory is inventoried fully
so deletion can proceed deepest-first, unless a protected descendant makes the
ancestor undeletable.

Comparison entries preserve observed local and remote kinds separately from
their planned action. An excluded path keeps its observed kinds and is never
planned for transfer or deletion; a retained excluded path also keeps the
remote-only folders above it. Presentation
derives presence from the observed kinds, exclusion from the state, and action
from the plan; exclusion and diagnostic markers never become transfer policy.

## Rationale

Once `diff` adopted push's recursive default and compact action-only view,
keeping a separate `push --dry` command duplicated preview behavior without
adding a distinct workflow. `diff` stays the one read-only preview (including
`-a` for full-tree inspection and `--pull` for pull previews).

Keeping observed presence separate from authority prevents display concerns
from erasing facts needed to explain a planned deletion.

Deletion requires an explicit flag so a user who does not understand how
exclusions or scope interact cannot remove remote files by running a bare
push. Exclusions frequently come from `.gitignore`, which describes the Git
repository rather than the deployed site; deployed-only files such as site
verification pages are commonly Git-ignored.

## Intentionally excluded

- Dry-run flags on `push` or `pull`; `diff` is the read-only preview.
- Executing a previously displayed or persisted plan.
- Inferring renames from FTP metadata or file similarity.
- Automatically restoring a remote-only path during pull.
- Deleting any remote path outside the selected traversal scope.
- Uploading or pulling excluded paths.
- Retaining `-k` / `--keep-remote` as a compatibility spelling.
