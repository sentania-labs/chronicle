# 028: the routing date is not the publication date

- **Status:** accepted
- **Date:** 2026-12-31
- **Supersedes:** the date-stamping half of ADR 022 (issue 98)

## Context

ADR 022 wrote a stamp into `frontmatter["date"]` at the slug pin to hold the
filename and url still. The publisher could not tell that stamp from a date an
author chose, so a post previewed on December 13 and first published on
December 31 showed December 13 in the page, Open Graph and JSON-LD.

## Decision

- `Draft.route_date` is pinned with the slug. The filename and default url are
  built from it and nothing else reads it as a publication date. A later
  change to `date` does not move either.
- `frontmatter["date"]` holds only a date somebody set. It wins when present.
- With none set, publish uses the earlier publication's date
  (`live_published`, else `first_published_date`, kept through an unpublish).
  A first publication uses the publish run's `created_at` in
  America/Chicago: a requeued run repeats it, a new attempt gets a new one.
- Opening a PR writes no date into the draft, so a failed or closed attempt
  leaves none behind.
- A preview of an undated, never published post shows the routing date.
- A save that omits `date` keeps the stored one, pinned or not. An empty
  string (the editor's cleared field) removes it.
- `lastmod` comes from the same run timestamp, so a requeued run writes an
  identical file.
- Content drift brings main's `date` back into the draft only when it differs
  from the published one. An unchanged generated date stays out of the field.
- The previous live date is captured into `first_published_date` before a
  merge, a new PR record or a reconciliation write can replace it.
- A slug pinned before `route_date` gets one at its next preview, approval or
  save.

## Records written before this

Nothing is rewritten in bulk, and no published post changes. A pending draft
that already carries a stamped `date` cannot be told apart from a hand-dated
one, so it is preserved. Clearing its Date field switches it to publication
time, and `route_date` is pinned from the old value first, so its url stays.

A legacy unpublished record gives up its date only when its unpublish PR is
recorded as merged. If a later attempt already overwrote that record before
this change, the date is not recovered. A failed or unmerged attempt never
counts.

## Limit

The date is the publish run's, not the pull request's merge. A PR merged days
later keeps the earlier date; changing that would take a second commit at
merge time.
