# Licensing

Date: 2026-10-25
Updated: 2026-12-13 — MIT replaces PolyForm Strict; HLSync no longer offers
paid commercial licenses.

## Decision

HLSync is released under the MIT License, with the notice
`Copyright (c) 2026 Emrah Diril`. Package metadata uses the SPDX expression
`MIT`. There are no paid licenses, commercial terms, or pricing, and the
website and `llms.txt` carry no pricing section.

## Rationale

HLSync is not being developed as a business. It moved from PolyForm
Noncommercial 1.0.0 (through `1.16.2`) to PolyForm Strict 1.0.0 (from
`1.16.3`) so that personal and noncommercial use stayed free while commercial
use required a paid agreement. Without a commercial offering, those terms only
stop people from using, changing, and sharing the tool. MIT is the common
permissive license for small developer tools and asks only that the copyright
and permission notice travel with copies.

## Boundaries

Releases already published keep the license they were distributed with; MIT
applies from the next release. The Strict-licensed commits stay in history;
the change needs no history rewrite.

## Release history

The repository starts a fresh Git history with PolyForm Strict on its first
source snapshot. An empty root commit is the baseline in `version.json`, with
the assigned counter value `1.16.2`. The next commit contains the complete source
and calculates as `1.16.3`. There are no earlier software snapshots in this
history. This preserves the version 1 release sequence without a major bump.

Version calculation advances the baseline's work-day and daily-commit values
using first-parent commit dates. Later commits on the snapshot date advance to
`1.16.4` and beyond; later work days reset the daily increment to `1`. The
baseline's starting version is fixed configuration, not a counter edited for
each release. Release artifacts preserve their computed version without Git.

The previous history and uncommitted changes are backed up separately before
replacement. They are not ancestors or refs in the new history. Rewriting Git
does not revoke any permissions already granted for previously shared copies.
