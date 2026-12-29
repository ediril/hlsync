# Work Queue

- [x] Relicense under MIT and remove commercial licensing and pricing from
  the website, README, `llms.txt`, and package metadata.

- [x] Add `-I` / `--include-excluded` to `diff`, `push`, and `pull` to treat
  locally excluded paths as included for one command; remote exclusions still
  apply.

- [x] Tighten README and website licensing summaries to match PolyForm Strict's
  personal-use qualification, listed-organization permissions, and restrictions
  on modification, redistribution, and works based on HLSync.

- [x] Replace HLSync history with a fresh Strict-licensed source snapshot that
  calculates as `1.16.3`; preserve a recovery backup and verify release artifacts.

- [x] Use the unchanged PolyForm Strict 1.0.0 terms for future releases,
  granting noncommercial use without modification or redistribution rights;
  align package metadata, documentation, and website licensing copy.

- [x] Add a website licensing and pricing section with free PolyForm use and
  commercial pricing by inquiry; use HLSync branding and the renamed repository
  in current documentation and package metadata.

- [x] Continue the version 1 release sequence after the history restart by
  assigning a starting version to the baseline commit; advance to `1.16.2`
  without changing work-day or daily-commit counting.
- [x] Start a fresh HLSync Git history with a separate release baseline while
  preserving the current source and a separate recovery backup.
- [x] Adopt PolyForm Noncommercial 1.0.0 and a separate paid license for
  commercial use outside its permissions; align package metadata, README,
  and website licensing information.

- [x] Store prepared releases under `dist/hlsync/<version>/` so artifacts
  from the former distribution cannot block or be reused for `hlsync`.

- [x] Rename the PyPI distribution to `hlsync` and update release artifacts,
  installation instructions, and website package links.

- [x] Make default diff show only what push or pull would do, with a hidden-count
  footer; `-x` adds exclusions and `-a` shows everything. Remove diff's `-i`.
- [x] Replace `rules -e` / `rules -i` with top-level `exclude` and `include`
  commands, and `rules --remove ID` with `rules rm ID`.
- [x] Make remote deletion opt-in: push and diff retain remote-only paths unless
  `-p` / `--prune` is given, replacing `-k` / `--keep-remote`.
- [x] Replace a changed file only when the source is strictly newer; treat a
  newer or same-age destination as a `?` conflict that stops push or pull
  unless `--force` is given.
- [x] Give diff status a dedicated exclusion slot (action, exclusion, presence)
  so a pruned excluded path shows both `-` and `x`.
- [x] Make diff and push recursive by default; support `-s` / `--shallow` for
  immediate contents and preserve that scope in dry push and paged diff.
- [x] Review decision notes, retain substantial architectural rationale, and
  consolidate related choices while keeping usage conventions in README.
- [x] Keep status columns fixed while indenting nested path names in tree output.
- [x] Remove per-directory read announcements from diff while preserving
  streamed folder grouping.
- [x] Document the uv command for reinstalling and trying local changes.
- [x] Display action/exclusion before presence in diff status columns; update
  colored output, legend, and examples consistently.
- [x] Derive `<major>.<work-day>.<daily-commit>` versions from a pinned major
  baseline and verify release artifacts preserve the version without Git.
- [x] Remove the dated-changelog requirement from release validation; publishing
  does not depend on release-note formatting.
- [x] Move release helpers under `scripts/helpers/` and expose preparation
  through `scripts/publish.sh --prepare`.
- [x] Consolidate maintainer release instructions into README's development
  and maintenance section.
- [x] Suggest `--keep-remote` when a dry push plans remote deletions, omitting
  the tip when the option is already selected or no deletions are planned.
- [x] Remove the redundant retained-path reminder from push summaries, including
  when `--keep-remote` is explicitly selected.
- [x] Separate actual path presence from diff actions and exclusion source;
  reserve blank for both sides and distinguish local `x` from remote `#`.
- [x] Show the uninspected-contents marker on excluded diff directories too.
- [x] Align unmarked diff directories with marked siblings by retaining blank
  status columns, including ancestor headings and collapsed directories.
- [x] Inherit `.gitignore` rules from all ancestors within the nearest Git
  repository, preserving explicit HLSync inclusion overrides.
- [x] Announce remote directories before diff reads them so a slow scan cannot
  appear to be stuck on the preceding excluded-directory result.
- [x] Add `-v` as an alias for `--version` and document the existing `version`
  command and its `v` abbreviation.
- [x] Honor local exclusions when recursive diff encounters a remote-only
  directory, preserving explicit descendant inclusions.
- [x] Make push and its default diff projection delete selected remote-only
  paths, replacing opt-in pruning with `-k` / `--keep-remote` retention.
- [x] Remove persisted rule-ID allocation counters and derive disposable IDs
  from the rules that currently exist.
- [x] Namespace global rule identifiers as `gN` in the CLI so they cannot be
  confused with profile rule IDs.
- [x] Fold interrupted-upload recovery into selected push traversal so it does
  not recursively pre-scan the remote profile or list its directories twice.
- [x] Add a user-owned global synchronization policy with conservative defaults,
  `-g` management, and profile-level override precedence.
- [x] Unify the command, Python package, configuration directory, persisted
  profile schema, and staging artifacts under the `hlsync` identity.
- [x] Consolidate obsolete profile decisions and supersede stale traversal
  guidance with newly dated decisions.
- [x] Rename `add` to `create`, standardize profile terminology, and let `map`
  update either mapping root atomically.
- [x] Clarify the alternate local-folder prompt in `create`.
- [x] Make `create` always establish a local root, with an explicit option and an
  alternate-folder prompt.
- [x] Add concise next-step guidance when no profile is active.
- [x] Treat an unmapped `hlsync profile` lookup as informational.
- [x] Add a script-friendly command that prints a profile's mapped local root.
- [x] Frame mapped-directory inference as the normal workflow and improve the
  outside-root profile-override diagnostic.
- [x] Make routine diff output compact by default and retain the complete
  exploratory comparison behind `-a`/`--all`.
- [x] Render recursive local listings as a properly indented tree without
  repeated parent prefixes.
- [x] Preserve parent-child adjacency while streaming recursive diff output.
- [x] Replace `--project` with a leading profile that establishes an explicit
  virtual working directory for path-oriented commands.
- [x] Report active behavioral options in inspection and transfer command output.
- [x] Add a v2 `llms.txt` project summary and strengthen website search metadata
  with explicit robots directives, locale, and SoftwareApplication JSON-LD.
- [x] Complete the website favicon set from the existing hook mark with SVG,
  PNG, ICO, and Apple touch formats.
- [x] Add a branded 1200-by-630 social preview and absolute Open Graph and
  Twitter card metadata to the project website.
- [x] Add a concise user-audience section near the top of the README using the
  website's manual-FTP versus deployment-stack positioning.
- [x] Recommend uv's isolated tool installation for the CLI and retain plain
  `pip install` as the user-facing alternative.
- [x] Present PyPI as the user installation path and keep source-checkout setup
  exclusively in the development section.
- [x] Reorder the README around installation and tool usage, moving contributor
  setup and release-maintenance details to the end.
- [x] Indent zero-action transfer results and report the number of unchanged
  included files in an empty push's selected scope.
- [x] Keep remote deletion policy independent from traversal depth so excluded
  directories are entered only within an explicitly recursive scope.
- [x] Treat excluded local paths as absent for push authority so remote copies
  are deleted by default, without traversing excluded directories in a shallow
  push.
- [x] Collapse the post-push remote-only retention report instead of
  repeating paths already available through `diff`.
- [x] Report an empty transfer plainly and confirm when `--keep-remote`
  deliberately retains selected remote-only paths.
- [x] Align streamed transfer paths in a stable fixed-width operation column.
- [x] Stream plain-language path updates as transfer operations begin and
  replace the internal comparison table with a compact success summary.
- [x] Rewrite the README as a concise but complete current-user guide and
  document why safe FTPS replacement requires staging files.
- [x] Recover HLSync-owned abandoned upload and backup artifacts automatically
  within push scope independently of remote-only retention policy.
- [x] Accept server-specific successful MFMT responses while independently
  verifying the staged timestamp with MDTM before installing an upload.
- [x] Replace internal push/pull plan terminology in progress output with plain
  comparison and transfer phases.
- [x] Make shallow child directories diagnostic-only so push does not create an
  untraversed directory while synchronizing its parent's immediate files.
- [x] Add an offline top-level `hlsync --legend` reference for diff symbols and
  their terminal colors without duplicating it across command help.
- [x] Distinguish excluded local-only paths with `x` from excluded paths that
  exist remotely with a burnt-orange `!`.
- [x] Separate remote-present exclusions from untraversed directories by using
  burnt orange rather than a cyan adjacent to the directory blues.
- [x] Detect color capability automatically, honor `NO_COLOR`, remove the
  public color override, and distinguish remote-present exclusions visually.
- [x] Align diff hierarchy from a column-zero scope anchor and stop reserving
  an invisible status column for neutral directories.
- [x] Add `-i`, `--inc`, and `--included-only` to `hlsync list` so its
  exclusion diagnostics can be hidden consistently with `hlsync diff`.
- [x] Rename the installed CLI command from `hls` to `hlsync` without changing
  the Python package, configuration path, or PyPI distribution name.
- [x] Continue independent push paths after path-scoped FTPS permission
  failures, skip descendants of failed directories, return a failing status,
  and suppress pruning after an incomplete upload phase.
- [x] Make diff traversal local-led and start literal directory selections at
  their exact local and remote paths instead of walking from the project root;
  retain ancestor inspection only when a wildcard has no narrower fixed prefix.
- [x] Make shallow diff scope visible with an independent trailing dark-blue
  italic `▸` traversal indicator, use dark/bright cyan `r` and `l` for retained
  remote/local paths, use trailing `/` plus blue coloring for directories, and
  reserve gray status styling for exclusions.
- [x] Group synchronization-rule inspection by folder while preserving visible
  precedence IDs, remove provably unnecessary exact rules during include or
  exclude updates, and use file-browser ordering in list and diff output.
- [x] Treat explicit `hlsync list` directory operands as containers and standardize
  the gray excluded-path marker as `x` across list and diff.
- [x] Make `hlsync list` current-directory-scoped by default, including dotfiles,
  with explicit `-r`/`--recursive` subtree traversal.
- [x] Use `x` and diff-consistent terminal coloring for excluded paths in
  `hlsync list`.
- [x] Align the homepage mini-diff with the push-only pruning markers.
- [x] Simplify inspection commands and make remote comparison interruptible:
  - [x] Use `profiles` for configured entries and `list` for the complete local
    tree with exclusion status; remove `tracked`, `lsl`, and `lsr`.
  - [x] Stream diff results one deterministic directory at a time.
  - [x] Show unchanged and excluded paths by default, with
    `-i`/`--included-only` for an included-path-only view.
  - [x] Add stateless `--paged` and `--resume` directory cursors.
- [x] Split profile inspection into a minimal `profiles` list and detailed
  `profile [PROFILE]` view, and interactively resolve ambiguous command prefixes
  without guessing in noninteractive use.
- [x] Give `list` the shared path-selector model and make remote deletion a
  push-only action with unambiguous diff markers.
- [x] Implement current-directory scope contracts for `diff`, `push`, and
  `pull`: bare push uses the complete current subtree, pull requires an explicit
  path, and diff plus explicit directory operands remain shallow unless `-r`
  is supplied.
- [x] Complete packaging documentation, release checks, and PyPI publication
  preparation:
  - [x] Define the initial optional Business support offering, superseded by
    the current noncommercial and paid commercial licensing policy.
- [x] Add SFTP as a second transport on a shared staged-upload base, with
  SSH key or password login and known_hosts verification.
- [x] Verify SFTP against a real OpenSSH server on the user's VM: a deploy
  user, key login, a known_hosts entry, then connect, diff, push with `-j`,
  replacement, prune, and pull. Record any server behavior the asyncssh test
  server does not reproduce.
- [x] Make exclusions protect remote copies: `-p` never deletes an excluded
  path unless `-x` / `--include-excluded` (formerly `-I`) is given; remove
  diff's display-only `-x`. Start push and pull at named folders like diff, so
  a folder inside an excluded one reports "nothing to push" with diff's
  footer instead of matching nothing.
- [ ] Make push's `Skipped:` counts match diff's for the same scope: push
  reads inside remote-only folders even without `-p` and counts their
  contents (`6 excluded, 2 remote-only` where diff shows 5 and 1).

- [ ] Make `diff -p` agree with push about remote-only folders that hold an
  excluded path: push keeps such a folder, but diff decides each folder's row
  before reading inside it and shows it as deleted. Older defect for
  remote-excluded descendants; now also for local exclusions.
- [ ] Match Git for negated folders: pathspec expands `!notes/` to every file
  inside `notes`, re-including files that another pattern such as `*.log`
  ignores; Git re-includes only the folder.
- [ ] Design interactive subselection from a live push scan so reviewing
  changes and deploying a subset takes one remote scan instead of `diff`
  followed by retyping paths into `push`: weigh a numbered-list prompt
  (`all`, `1,2`, `1-3`, `-4`, `n`) against a checkbox TUI (toggling files and
  folders), and decide whether it is opt-in (`push -i`) or `push`'s default
  interactive behavior (with `-y` to skip), keeping `diff` as the read-only
  comparison.
- [ ] Characterize and scale structured rule matching without requiring user
  discipline:
  - [x] Replace raw Gitignore entries with explicit, stable-ID HLSync rules and
    automatically retain only the latest rule for an identical normalized
    pattern.
  - Index literal rules separately from wildcard rules while preserving their
    shared ordered reconciliation.
  - Characterize matching cost with hundreds and thousands of mixed rules.
- [ ] Characterize and improve FTPS scalability without weakening transfer
  guarantees:
  - Instrument directory listings, control-command round trips, data
    connections, bytes transferred, and elapsed time before selecting
    optimizations.
  - Measure shallow wide trees, deeply nested trees, many-small-file transfers,
    selector-pruned operations, and diff diagnostics that expose exclusions.
  - Add a way to omit excluded-file diagnostics when their remote traversal cost
    is unwanted.
  - [x] Upload concurrently over independent FTPS sessions with `push -j N`
    (default 4, at most 10), continuing with the sessions a shared host accepts,
    reporting each outcome as it completes, and keeping creation and deletion on
    the scanning session.
  - Read LIST-mode file metadata (SIZE and MDTM) over several sessions on
    servers without MLSD, for diff, list, and push's scan. vsFTPd needs about
    77 ms per file, so a 644-file folder takes about 50 s on one session.
  - Skip SIZE and MDTM for LIST entries that the rules exclude when the
    command does not display or compare them.
  - Persist a per-profile connection limit. This needs a new profile
    configuration field and therefore a configuration version change; confirm
    the migration with the user first.
  - Download concurrently for `pull` with the same session model.
  - Design a validated incremental remote manifest only if measurements justify
    it, with explicit invalidation for remote drift, interrupted transfers, and
    configuration or rule changes.
  - Document when FTPS is the limiting protocol and SFTP on a VM is the
    appropriate production path.
