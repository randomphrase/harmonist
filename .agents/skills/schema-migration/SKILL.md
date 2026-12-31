---
name: schema-migration
description: How to evolve the SQLite schema in src/harmonist/activity_store.py. Consult BEFORE adding, renaming, or removing any column, table, or index there — and before adding a second SQLite store. Harmonist ships to self-hosted users, so a migration that lands wrong corrupts a database on someone's NAS that you cannot reach, and one that shuts out the previous release strands anyone who needs to go back. Also consult before changing what an existing column's values or stored JSON look like. The rules that keep upgrades and going back safe are collected here.
---

# SQLite schema migrations

`activity.db` lives in the user's config dir on their own hardware. There is no
staging environment, no ops team, and no way to fix a bad migration after the
fact — an upgraded Harmonist opens whatever file is already there. Treat the
schema as a published interface.

It's an interface in **both directions**. The same file is opened by the next
release and, when someone regrets an upgrade, by the previous one. 1.36.0 added
a column and a table that 1.35.0 would never have noticed, and shut it out of the
user's history all the same (#1178). Every rule here had been followed; the rules
only looked forward.

The mechanism is deliberately dependency-free: an append-only tuple of forward
migrations in `activity_store.py`, and two numbers in the file. That's the
stdlib equivalent of Rails migrations, sized to one small store.

| Number | Where | Means | Constant |
|---|---|---|---|
| Applied | `schema_version` table | how many migrations the file has had | `SCHEMA_VERSION` |
| Usable from | `PRAGMA user_version` | the oldest schema whose build can use it | `OLDEST_USABLE` |

`user_version` holds the second because every release up to 1.36.0 reads it, and
treats anything above its own number as a file it mustn't touch.

## 1. A schema change is always a NEW appended migration

`_MIGRATIONS[i]` takes the database from version `i` to `i+1`.

- **Never edit a shipped entry.** A user whose DB is already past that version
  will never re-run it, so their schema silently diverges from a fresh install's.
  The two databases then disagree forever, and nothing detects it.
- **Never reorder or delete entries**, for the same reason.
- **Never renumber.** `SCHEMA_VERSION = len(_MIGRATIONS)` — the version is derived
  from the tuple's length, so appending is the only correct edit.

The only time an entry may change is before it has ever been released. If you're
unsure whether it shipped, assume it did.

## 2. Write forward-only, additive DDL

SQLite's `ALTER TABLE` is limited, and destructive changes are unrecoverable on
a user's machine.

- **Add**, don't rewrite: `ALTER TABLE events ADD COLUMN album_id TEXT` is the
  model. New columns must be **nullable** or have a default — existing rows can't
  be back-filled with information nobody recorded.
- Dropping or renaming a column means the 12-step table rebuild. Don't, unless
  there is a real reason; a dead column costs nothing.
- Add the index in the same migration as the column it serves.
- Statements run **exactly once**, tracked by `schema_version` — so don't write
  `IF NOT EXISTS` defensively. If a migration needs that to be safe, it's a sign
  the versioning has already gone wrong somewhere else.

## 3. Decide what it does to the build before it

For every migration, answer: **can the previous release still read and write this
file?** Then go on to every release back to `OLDEST_USABLE`.

**Yes: leave `OLDEST_USABLE` alone.** Those users can go back with their history.
DDL that only adds is necessary and not sufficient. Check the rest:

- **Old code will write rows here, after your migration has run.** It leaves your
  column `NULL`. So `NULL` can't mean only "from before the upgrade", and an
  `UPDATE` that fills the column in once won't reach the rows written later. Read
  the gap, or you need the other answer.
- **Nothing you add may reject an old write:** no `NOT NULL` without a default, no
  unique index on an existing table, no `CHECK`, no trigger.
- **Additive in meaning too.** A new value in a column old code parses into an enum
  (`events.level`, `events.source`), or a changed shape inside stored JSON (the
  MusicBrainz cache), breaks an old reader with no DDL at all. It needs the same
  answer even where there's no migration to hang it on.

**No: raise `OLDEST_USABLE` to the new version, in the same commit.** That's the
cost, and it's the user's: everyone below it loses the way back with their
history intact, keeping only the copy `_keep_copy` makes before the upgrade.
Reach for an additive shape first (a new column beside the old one, both
written for a while), and if there isn't one, say so in the issue and the
changelog. **Never lower it**, and never raise it "to be safe": unneeded, that is
#1178 again.

## 4. Keep each step atomic, and refuse only what you can't use

`_migrate()` wraps each step's DDL *and* both numbers in one transaction, rolling
back on failure. That's what makes an interrupted upgrade resumable rather than
half-applied. Preserve that shape.

It refuses a database whose `user_version` exceeds this build's `SCHEMA_VERSION`,
since an older binary mustn't write rows against a schema it can't honour.
`init()` catches the refusal, degrades to an in-memory store, and logs loudly.
**Degrade, never crash, never corrupt.** But that is the last resort, not the plan
for going back: the app looks fine while the user's history is missing and each
new change is forgotten at the next restart, its Undo with it. A migration that
relies on the refusal has answered section 3 with "no", and should say so.

## 5. The new column must be load-bearing

The `review-gate` rule about sidecar fields applies here too: a persisted column
needs at least one reader and must drive a concrete affordance. `album_id` earned
its place by being written on *both* sources, so one query returns an album's
whole history — the foundation for per-album history (#14).

Ask before appending: what query does this enable, and what does the user see as
a result? "We might want it later" is not an answer — the migration is append-only,
so a speculative column is permanent.

### Key it on a durable ID, not a path

A path only says where something is today. Renaming a folder or changing where the
library is mounted breaks it, and whatever was stored under it is lost, the user's
decisions included. Key a row on what it is *about*:

| The row is about | Key |
|---|---|
| an album | `Album.id`, whose changes are recorded as aliases |
| a track's metadata | its release track MBID, or its recording's |
| an artist | the artist's MBID |
| the audio in one file | `album_files.signature` |

The last isn't an MBID on purpose. Matching an album to another release changes its
MBIDs but not its audio, and a fingerprint is evidence about whether the MBID is
right.

**A path is the last resort**, for something with no ID yet, such as an NFO without
an MBID. Store it relative to the library root, and say in the migration's comment
why nothing else would do. The fingerprint, audio-gap and lyrics tables were keyed on
absolute paths, although each row already held a signature that had to match too. That
stood in the way of renaming a folder at all (#1425).

## 6. Test the upgrade path, and the way back

A test that opens a fresh database proves nothing about the case that matters.
Cover:

- **Upgrade in place:** build a DB at version `N-1` (apply a prefix of
  `_MIGRATIONS` by hand), open it through `init()`, assert `schema_version`
  reached `SCHEMA_VERSION` and that pre-existing rows survived intact with the new
  column reading `NULL`.
- **Idempotent re-open:** opening an already-current DB applies nothing and
  changes no data.
- **Back, and forward again:** `test_activity_rollback.py` covers the mechanism
  for any migration, and fails one that does more than add without raising
  `OLDEST_USABLE`. It can't see meaning, so a new column needs its own test: a row
  written without it, as the older build would, is still read sensibly. Going
  forward again is the half that's easily missed. Resetting `user_version` by hand
  lets 1.35.0 open the file, and then the next upgrade fails on a duplicate column.
- **Refusal:** a DB stamped at `SCHEMA_VERSION + 1` degrades to in-memory instead
  of raising out of `init()`.

Then run **the previous release's real code** on a file the new build has written,
since the test's stand-in only knows the version check:

```
git archive vPREV src | tar -x -C <empty dir>     # then PYTHONPATH=<dir>/src
```

Open the file with `activity_store.init`, read and append, then open it with the
new build again. Do it when the migration is written, not at release time, when
it's awkward to change.

## 7. Before committing

- Appended, not edited — confirm by diffing `_MIGRATIONS`: existing entries must
  be untouched.
- `SCHEMA_VERSION` still derived from `len(_MIGRATIONS)`, not hardcoded.
- Section 3 answered, and the answer is in the commit message: "1.x can still
  use the file", or why not, with `OLDEST_USABLE` raised.
- New column nullable or defaulted; index added alongside.
- Upgrade-path test present, and the previous release's code has opened the file.
- The column has a reader.
- Rows are keyed on a durable ID, or the migration's comment says why only a path
  would do.
- Schema changes are functional work — issue and PR (`issue-first` skill), and
  run `review-gate`.
