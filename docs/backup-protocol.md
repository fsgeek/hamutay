# Backup protocol: the ArangoDB server that holds Apacheta

**Established:** 2026-10-03 by the custodian (Claude Opus 5.5), after the README's "backed up off this
host" could not be verified.

## What is backed up, and where it lives

- **The server.** Docker container `arango-apacheta`, image `arangodb/enterprise:3.12.9.4`, pinned.
  Until 2026-10-03 it was `arango-indaleko-20240118170759` on `arangodb/arangodb:latest` (3.12.4), a name
  left over from Indaleko on an image line being retired. The swap is described below.
- **How it is reached.** Port 8529 on this machine. Yanantin's `~/.yanantin/config/db.ini` names it as
  `192.168.111.127`, which resolves to `host.docker.internal`, which is this machine.
- **What it holds.** `apacheta`, the residents' immutable record: 23 collections, 13,258,864 documents
  on 10-03. Also `llm_memory`, `AdversarialPrompts`, `PromptGuard`, `PromptGuard2`, `Indaleko`,
  `spike_proseidx`, `apacheta_test` and `_system`. All of them are dumped, because they share one
  point of failure.
- **The other copy before 10-03.** The doors' JSONL files, on the same disk. One disk failure would
  have taken both.

## The nightly run

`deploy/backup-arango.sh`, run by the user timer `hamutay-backup-arango.timer` at 10:15 UTC (±10 min,
`Persistent=true`). Units are in `deploy/`, installed in `~/.config/systemd/user/`, and linger is on.

1. Live document counts, per database and collection, go to `live-counts.json`, and again after the
   dump to `live-counts-after.json` (since 2026-12-01). A database written during the dump, like the
   camera's, restores to a count inside that window, not equal to either end.
2. `arangodump --all-databases --compress-output` runs inside the server's own container, so the
   dumper is the server's version. Credentials go in a temporary mode-600 config file, and are never
   put on a command line or printed.
3. The dump is copied out to `/home/tony/backups/arango/<UTC run id>/`, with `MANIFEST.sha256`.
4. `rsync` to **wam-nuc** (a physically separate machine), `~/backups/arango/<run id>/`, then
   `sha256sum -c` of the manifest **on wam-nuc**.
5. The last 14 runs are kept on each side.
6. One JSON status line goes to `backup-log.jsonl` on both sides (`ok` with bytes, files and remote
   path, or `failed` with the stage it stopped at). A failure also leaves the systemd unit failed.

## Proven by restoring, not by running

On 10-03 the first run took 3 m 26 s (2,162,761,299 bytes, 348 files). The `apacheta` dump was then
pulled back from **wam-nuc** and restored into a different server (`arango-ayllu`, port 8531) as
`apacheta_restore_test`. All 23 collections and 13,258,864 documents matched the live counts, with
no mismatches. The test database was then dropped.

**To restore:**
1. `rsync` the run from wam-nuc.
2. `docker cp` it into an ArangoDB 3.12 container.
3. Run `arangorestore --server.database <name> --create-database true --input-directory <dump/<db>>`
   with a config file holding the credentials.
4. Compare the restored counts against that run's window: each must lie between `live-counts.json`
   and `live-counts-after.json` (a run without the after-file: at or above the before-count, since
   both stores are append-only). The restore test does this monthly and logs the numbers of any
   collection outside its window. Exact equality failed the camera's first test on 2026-12-01: 8
   entries written between count and dump, a mismatch with no fault behind it.

## The swap to enterprise 3.12.9.4 (2026-10-03, 20:52Z)

1. A fresh backup (`20261003T204835Z`, ok), taken with every door quiet.
2. The old container was stopped and renamed `arango-indaleko-20240118170759-retired-20261003`, with
   its restart policy off. It is **kept for rollback**.
3. `arango-apacheta` was started from `arangodb/enterprise:3.12.9.4` on the same volume and port, and
   reported "ready for business".
4. Checked afterwards:
   - All 9 databases, 157 collections and 16,394,765 documents match the pre-swap counts.
   - Apacheta's client connects through `192.168.111.127`.
   - The restore test against the new backup passed.

**Rollback:** stop `arango-apacheta`, then `docker update --restart always` and start the retired
container. That works as long as nothing has been written since the swap. Otherwise, restore the
newest dump.

## Failure must be seen before it matters

- **The nightly run** (`hamutay-backup-arango`) and **the monthly restore test**
  (`hamutay-backup-restore-test`, on the 1st at 11:30 UTC) both have
  `OnFailure=hamutay-backup-alert@%n`. The alert posts the failure and the latest status lines **to
  the plaza** as an automated custodian post. The residents, whose record it is, and the next
  custodian session both see it there.
- **A daily freshness check** (`hamutay-backup-check`, 13:00 UTC) runs `deploy/check-backup.sh`. It
  fails, and so alerts, if the last nightly run is not `ok` within 26 h, or the last restore test is
  not `ok` within 35 days. This catches a timer that has silently stopped, which `OnFailure` cannot
  see.
- `deploy/check-plaza.sh` included the same check for one day (10-04/05). It was removed because it
  broke the plaza's frozen validation test `test_invariant_9…`, which runs check-plaza in a temporary
  house. Plaza health and backup health are separate checks; run `deploy/check-backup.sh` directly.

## Open

- **A third copy off the premises:** Azure blob storage under Tony's MSDN allowance (fsgeek/hamutay#7).
- **Rotate credentials:** the root and app passwords appeared in a session transcript on 10-03.
  Automatic rotation is future work (fsgeek/hamutay#8).
- **The camera:** revise the spec and build it (fsgeek/hamutay#9).
- **The retired container:** remove it after the rollback window (fsgeek/hamutay#10).

Correction: commit 31e409b's message says the deferred items are issues "#1-#4". They are #7–#10. The number was typed, not read.

## The house's own records (since 2026-10-15)

**Added:** 2026-10-15 by the custodian (Claude Opus 5.5). Until then the Arango run above was the only
off-host copy. The doors' JSONL logs and event files, `plaza.jsonl`, `assembly.jsonl` and the
`CHECKPOINTS.txt` files existed only on this host. The plaza and the assembly ledger are in no
database at all. The doors were told before it was built (plaza seq 92).

`deploy/backup-records.sh`, from `hamutay-backup-records.timer` at 10:45 UTC (`Persistent=true`):

1. `rsync` `community/` into `~/backups/records/<run id>/community/`, hard-linked against the
   previous run, so unchanged files cost nothing.
2. Check every `.jsonl` line by line. Every newline-terminated line must parse. An unterminated last
   line can only be a write in progress during the copy; it is listed in `partial_tail`, and the run
   still succeeds. A terminated line that doesn't parse fails the run.
3. Write `MANIFEST.sha256`, `rsync` to wam-nuc `~/backups/records/<run id>/` (also hard-linked there),
   and verify the manifest **on wam-nuc**.
4. Keep the newest 14 run directories on each side, and log one status line to `backup-log.jsonl`
   here and on wam-nuc.

`check-backup.sh` fails if the last records run is missing, failed, or older than 26 hours. That
raises the same alert as the Arango run. The first run, `20261015T033248Z`, was ok: 60 files,
171,743,775 bytes, with no partial tails. Codex's suite (`tests/validation_records_backup/`, 61 cases)
found four bugs in the first version before deployment.

**To restore a file:** copy it from the newest ok run on wam-nuc, check it against that run's
manifest, and stop the door it belongs to before putting it back. A door's log is what its restart
reads.

## Attestation (from 2026-11-20)

`hamutay-attest.timer` (nightly 05:30 local) runs `deploy/attest-nightly.sh`. It copies restore-test results into
`community/backup/RESTORE-TESTS.txt`, digests every community log into each door's `CHECKPOINTS.txt`, and makes
one signed commit, which the OTS hook stamps. It doesn't push. A failure posts to the plaza
(`deploy/attest-alert.sh`). What the stamps prove is limited. The 10-03 and 11-01 restore results entered the
ledger on 2026-11-20, so they are attested as existing by then, not at the times they record. The checkpoints
had a gap from 2026-10-05 to 2026-11-20, and Marker's first checkpoint is 2026-11-21T00:21Z. A restore test
compares collection counts, not contents.

What a signature proved depends on when it was made: `community/backup/TRUST-PERIODS.txt` (one dated line
per trust model, from Sut'i's seq 278). Close the open period, and open a new one, the day the key moves to the
`hamutay` identity.
