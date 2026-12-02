# Git pull with rebase — EduPath guide

## Key idea

`git pull --rebase` does **fetch + replay your local commits on top of the remote branch**.
It does **not** merge by hand. For a binary file like `edupath.db`, Git **cannot auto-merge** it — you must pick/resolve a version yourself.

## Safe routine (do this every time)

```bash
# 0. Know where you are
git status -sb
git branch --show-current          # usually simple-ib

# 1. Never rebase with uncommitted work
git add .
git commit -m "describe your change"      # for db-only: git add edupath.db && git commit -m "db"

# 2. Pull with rebase
git pull --rebase origin simple-ib

# 3a. If it succeeds → push
git push origin simple-ib

# 3b. If it says CONFLICT in edupath.db → see below
```

## If `edupath.db` conflicts during `git pull --rebase`

You'll see something like:

```
Auto-merging edupath.db
warning: Cannot merge binary files: edupath.db (HEAD vs. ...)
CONFLICT (content): Merge conflict in edupath.db
```

**Do NOT run `git add .`.** Only resolve that file.

1. Decide which DB to keep. The staged states are:

   ```bash
   git ls-files -u -- edupath.db
   # stage 2 = "ours"  = your local DB (the commit being replayed)
   # stage 3 = "theirs" = the remote/upstream DB (where you rebased onto)
   ```

2. Simple keep-one-side resolution (standard):

   ```bash
   # keep YOUR local DB (most common if you just updated grades/submissions)
   git checkout --ours -- edupath.db
   git add edupath.db
   GIT_EDITOR=true git rebase --continue
   ```

   If you need the remote DB instead:

   ```bash
   git checkout --theirs -- edupath.db
   git add edupath.db
   GIT_EDITOR=true git rebase --continue
   ```

   Rebase replays one commit at a time; the same conflict can appear again — repeat
   `git add edupath.db && GIT_EDITOR=true git rebase --continue` for each one.

3. **Keep both sets of data (recommended for this project).** Because the DB is binary, use sqlite level merge so no rows are lost:

   ```bash
   # Make two copies from the conflict stages first
   git ls-files -u -- edupath.db
   git cat-file blob <stage-2-sha> > /tmp/db_ours.db      # your local DB
   git cat-file blob <stage-3-sha> > /tmp/db_theirs.db    # remote DB
   cp /tmp/db_ours.db /tmp/db_merged.db
   sqlite3 /tmp/db_merged.db "ATTACH '/tmp/db_theirs.db' AS th; PRAGMA integrity_check;"
   # Example: import missing IB exam submissions (no duplicates due to UNIQUE exam_id,student_id)
   sqlite3 /tmp/db_merged.db <<'SQL'
   ATTACH '/tmp/db_theirs.db' AS th;
   INSERT INTO ib_exam_submissions (exam_id, student_id, status, answers_json, criteria_json,
       total_score, ib_score, feedback_json, started_at, submitted_at, timed_out, manual_note, graded_at)
   SELECT exam_id, student_id, status, answers_json, criteria_json,
       total_score, ib_score, feedback_json, started_at, submitted_at, timed_out, manual_note, graded_at
   FROM th.ib_exam_submissions t
   WHERE NOT EXISTS (SELECT 1 FROM main.ib_exam_submissions m
                     WHERE m.exam_id=t.exam_id AND m.student_id=t.student_id);
   SQL
   sqlite3 /tmp/db_merged.db "PRAGMA integrity_check;"
   cp /tmp/db_merged.db edupath.db
   git add edupath.db
   GIT_EDITOR=true git rebase --continue
   ```

4. When rebase finishes:

   ```bash
   git status -sb      # should show "ahead N" (or clean)
   git push origin simple-ib
   ```

## If you need to stop and retry

- `git rebase --abort` → goes back to the state before the rebase. Your work is safe as a branch tip.
- `git reflog` → find commits you made before/after the rebase.
- `git log --oneline --graph --decorate --all -15` → see branches/commits visually.
- Backup before experimenting:

  ```bash
  cp edupath.db /tmp/edupath_backup_$(date +%s).db
  ```

## Will `git pull --rebase` pull database changes?

**Yes — if `edupath.db` is tracked by git (it is).** Git treats it like any other file:

- If the remote changed `edupath.db` and you did not, your DB is replaced with the remote one.
- If you changed it and remote did not, your DB stays.
- If **both** changed it, you get a binary conflict and must resolve it yourself (see above).
- Rebase replays commits one by one, so a DB conflict can happen more than once in a single pull.

Consequences to plan for:

- Pulling a different DB can bring other people's grades/submissions in — and can **overwrite** local data you never committed.
- Commit your DB *before* `git pull --rebase` so you can always recover: `git add edupath.db && git commit -m "db"`.
- If you don't want a remote DB change, resolve with `--ours`; if you want it, resolve with `--theirs`; if you want both, do the sqlite-level merge above.

## Quick reference (copy/paste)

```bash
# Normal day-to-day
git status -sb
git add edupath.db && git commit -m "db"
git pull --rebase origin simple-ib
git push origin simple-ib

# On binary conflict
git checkout --ours -- edupath.db
git add edupath.db
GIT_EDITOR=true git rebase --continue
# repeat add + continue for each conflicting commit, then:
git push origin simple-ib
```
