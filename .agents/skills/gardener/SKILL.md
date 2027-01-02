---
name: gardener
description: Plan, build or review a Harmonist gardener. Use for Library findings and filters, actions that resolve them, background discovery, Inbox review, automatic Apply and Activity logging. Skip routine edits unrelated to a finding or update.
---

# Developing a Harmonist gardener

Start with one real example. What can Harmonist tell from the library today?
What could the listener do about it? What evidence would make it safe to
do that on their behalf? Read [Staying current](../../../docs/design/staying-current.md)
and the design for the affected domain. Find the earliest unanswered question
below and propose the smallest useful change that can ship on its own.
For each increment, say what the user can now do, how to verify it and
which decisions still need a person. Reuse stages already in place.

## 1. Derive a finding

Name the unit (album, artist, track or copy), its identity and the evidence.
Require an [exact, scoped, unique match](../../../docs/design/principles.md#no-guessing)
before targeting it for a change.
Start read-only with scan fields and cached answers. Keep missing, unreadable,
ambiguous and unknown cases distinct. For example, an empty lyrics field alone
cannot establish that a song needs words. Check real coverage when available
and put both a positive example and a plausible false positive in fixtures.

Keep the rule in the domain code. Derive the finding again when evidence
changes. See [what to store](../../../docs/design/storage.md) before adding
a persisted field. A cache can hold a dated answer and a sidecar can hold a
durable user choice. Neither needs a second copy of the verdict.

## 2. Make it findable in the Library

Expose the finding as a search filter with a count and a link to the relevant
album or artist section. Exercise it with text search, paging, empty results
and rescans. Filtering and rendering should use local evidence without making
provider calls or reading every file again.

Choose a name that reflects the evidence. In
[`lyric_coverage.py`](../../../src/harmonist/lyric_coverage.py),
**Can upgrade lyrics** identifies candidates for a search. **Duplicate lyrics**
already identifies a specific removal. Only the latter has a change to review
at this point. A useful filter can ship even if no automatic fix is safe.

## 3. Give the user an action that resolves one item

Build [one plan](../../../docs/design/artwork.md#one-plan-decides-everything)
for preview and write. Identify the targets, current and proposed values,
source versions, and [significance](../../../docs/design/tagging.md#how-significant-a-change-is).
Keep the normal album context visible and highlight the differences. Offer
Apply and Cancel. Show what stays unchanged, especially other copies.

Bind approval to the exact proposal. Rebuild it against the current files
and choices under the write reservation, rechecking after any provider wait.
A changed target, changed answer or extra proposed change needs fresh review.
Keep content matches valid across renames when location is irrelevant.
Use the existing writer, backups, [History and Undo](../../../docs/design/history.md).
Refresh the inventory so resolved findings clear and the next scan recognises
our own edit. If the user must resolve it elsewhere, link to the exact source
and provide a way to recheck.

Decide what declining or undoing means before repeating the action in the
background. **Keep both** covers the reviewed duplicates. **Don’t suggest
this version** belongs alongside the particular transcription and expires
when its words or timing change. Test both the unchanged and revised cases.
Ensure the next automatic pass respects Undo.

## 4. Discover concrete updates in the background where needed

Local cleanup can use the scan directly. For remote evidence, separate
permission to contact the service from permission to write. Follow the
[provider's limits](../../../docs/design/external-services.md). Reuse the
app's client, cache and request budget. Bound each pass, yield to interactive
work, honour settings changes and shutdown, and let failures back off across
passes. A successful miss gets a recheck date. An outage needs a retry and
diagnostics, never a cached negative answer.

Compare [lyrics timing](../../../src/harmonist/lyrics_gardener.py)
(`sweep`, `plans`, `reviewed_versions`) with
[release and artist checks](../../../src/harmonist/gardener.py).
Key an answer by what was asked, including relevant local content and
preferences. Keep enough evidence to validate it later. For lyrics, save
digests of the local copy and the provider version. Keep transcriptions
out of the cache.

## 5. Route the same plan to review or automatic Apply

Let users review and apply updates before adding unattended writes. Use the
[Settings checkboxes](../../../docs/configuration.md#gardener) and
`GardenerConfig` thresholds. Rank changes within their own domain. Judge
the whole plan the user would approve. Keep routing out of the finding.

| Setting | Decision |
| --- | --- |
| Apply | Up to the selected level, only where unattended writes are safe. Apply wins an overlap with Inbox. |
| Inbox | From the selected level upwards, with other findings still discoverable in the Library. |
| Log | Independently from the selected level upwards for new discoveries. Writes always have their own record. |

Enforce restrictions in configuration and at execution. Lyrics Cleanup can
be automatic with opt-in. Timing always needs approval, even with identical
words. An artwork plan that would replace even one image waits for review,
including its additions. Tag changes to track structure always need review.
Keep manual resolution available when checks or automatic writes are off.

Reuse the Inbox group, significance badge and
[`album_card` and `change_list`](../../../templates/partials/_update_card.html).
Show affected tracks and old → new values with a short list and Show all.
Keep Inbox controls for selection and bulk Apply. Give each affected album
its own selectable row, even when several contribute to the same finding.
Link to the finding on the album or artist page. That's where the check age,
refresh, “Don’t warn me” and other per-item choices belong. A dismissal there
also clears the corresponding Inbox rows. An Inbox row needs no separate
dismissal control.

Explain any server-specific behaviour in the group heading. Use “artist
artwork” and “album artwork” consistently in the UI and user docs.
Apply only the ticked changes. Bind each selection to its reviewed fingerprint so a refresh
that changes the proposal clears its tick. Give each album its own outcome
and Undo.

Use the [shared write claims](../../../src/harmonist/auto_apply.py) so an
Inbox selection and a scheduled pass cannot write the same item twice.
Hold an unsafe or failed automatic write for review with a reason.
Let unrelated albums proceed.

For [Activity](../../../docs/design/staying-current.md#what-gets-recorded),
record transitions. Group new track discoveries from one check by album
and name the affected tracks. Cache hydration, initial scan baselines and
unchanged checks stay quiet. A manual refresh that gets a genuinely new
answer follows the same logging rules as a background check. Avoid a second
discovery notice for work about to be applied.

## Prove the stage you changed

- Verify filter membership and the preview against the same fixtures. Check
  eligibility separately from a confirmed match.
- Change a file, choice or upstream version between preview and Apply.
  Check the stale album stays intact, another can succeed, and Undo survives
  the next pass.
- Exercise routing off, each boundary, overlaps and forbidden combinations.
  Restore a warm cache and repeat a check. Count requests, writes and events.
  A genuinely new answer should still be noticed once.
- Use [testing](../testing/SKILL.md) for the right test level. Examples live
  in `test/test_lyric_filters.py`, `test/test_lyrics_gardener.py`,
  `test/test_lyrics_routing.py` and `test/e2e/test_album_lyrics.py`.
  Follow [event-recording](../event-recording/SKILL.md) for writes and
  [review-gate](../review-gate/SKILL.md) before committing.
