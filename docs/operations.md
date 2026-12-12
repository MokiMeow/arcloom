# Operations

Follow the [quickstart](../README.md#run-locally) for the API, graph and authenticated lab. Typed settings read `.env`; the configuration helper refuses to replace existing credentials. The workspace planner label records whether investigations use deterministic or live selection.

[Documentation index](index.md) · [Graph hosting](cloud-hosting.md) · [Provider setup](provider-setup.md)

## Persistent state

| Store | Contents |
| --- | --- |
| `data/journal.sqlite3` | Transactions, approvals, jobs, audit events and graph projection outbox |
| `data/evidence/` | Workspace-bound, content-addressed JSON receipts |
| FalkorDB | Projected entities, evidence provenance and prerequisite paths |
| Private configuration | Access, runner-signing, graph and provider credentials |

Lite stores its database beside the journal. Compose uses separate named graph and journal volumes. Preserve these stores and signing configuration together. A restart must resume memory rather than reset or seed accepted findings. A new workspace identity denotes a separate assessment; restarting does not extend the assessment expiry.

Use `arcloom demo --workspace data/presentation --port 8002` for a separate persistent presentation workspace with its own journal and graph identity. It resumes the same presentation on subsequent runs, defaults to deterministic planning and preserves the main workspace. Keep the ordinary lab running; [demo setup](demo.md#start-a-separate-presentation-workspace) explains the process and session boundary.

## Readiness and diagnosis

- `/health/live` means the process responds. `/health/ready` additionally requires synchronized graph memory.
- `arcloom doctor` checks graph readiness, lab health and the audit chain. It does not make an inference request or validate provider billing/model access.
- During a graph outage, projection work remains queued in the journal while graph-guided discovery and new authorization fail closed. Restore connectivity and allow the worker to synchronize the outbox.
- Timed-out or interrupted execution becomes inconclusive. Review it and explicitly request/approve another attempt where appropriate.
- Model failures are recorded and consume their reservation. Check model ID, authentication, tool support and provider limits. There is no silent provider fallback.
- A new revision makes previous conclusions historical. Revalidate the relevant test; a blocked prerequisite alone does not prove every downstream issue repaired.
- Missing or short admin/runner secrets prevent startup. Generate private configuration rather than substituting public test tokens.

## Backup and recovery

Use a private, already existing destination parent outside the repository. `recovery-backup` creates a consistent SQLite snapshot using the Online Backup API, copies exactly the evidence referenced by it, and runs the offline verifier before publishing. Writers can continue committing to the source journal. If a referenced artifact is missing or fails its hash check, the command fails and publishes no snapshot. The command refuses an existing destination and does not load workspace settings. [SQLite Online Backup API](https://www.sqlite.org/backup.html), [Python SQLite backup](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)

```sh
arcloom recovery-backup --journal data/journal.sqlite3 --evidence data/evidence --destination /private/backups/backup-001
```

The SQLite copy checks its 30-second deadline between backup steps. Pass `--snapshot-timeout SECONDS` for a larger or busier journal. An in-flight SQLite step can finish after the deadline. Evidence copying and verification follow the snapshot step and depend on the amount of referenced data. [Python SQLite backup progress](https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup)

Pass `--checkpoint /trusted/tenant-a.json --checkpoint /trusted/tenant-b.json` to `recovery-backup` to require all the saved tenant audit prefixes before publication. `recovery-check` accepts the same repeatable option. `checkpoint_verified` is true when every supplied checkpoint matches. Store each checkpoint independently of the journal. [Append-only log consistency](https://www.rfc-editor.org/rfc/rfc9162.html#section-2.1.4)

The newly published files are in `/private/backups/backup-001/snapshot/`. `backup-receipt.json` is published with the journal and evidence, so a caller that loses stdout can still recover the copy's SHA-256 and recorded checks. Retain `journal_sha256` independently in a trusted record and supply it to `recovery-check --expected-journal-sha256` before restoring. The on-disk receipt is unsigned and lives with the backup. The digest covers the entire journal, including state outside the audit chain, and detects subsequent byte changes. Save graph state and private configuration independently. Quiesce writers when your recovery plan needs a coordinated checkpoint across those stores. Verify the audit head after restoring and perform a full restore exercise before relying on the procedure. [Artifact verification](https://slsa.dev/spec/v1.2/verifying-artifacts)

The `snapshot/` child is the publication marker. After a hard process stop, an empty destination can be an unfinished reservation and `.arcloom-backup-*` directories can hold private staged data. Check that no backup process owns those directories before investigating them. Use a fresh destination for the retry. Handle confirmed abandoned files through your private backup retention process. `recovery-backup` leaves existing paths for the operator to inspect.

Before restoring, inspect the detached SQLite backup and its matching evidence directory offline. Keep these files stable for the duration of the check. The database must be a standalone file with no WAL, shared-memory, or rollback-journal sidecars. The check rejects any detected journal changes during verification. Keep the backup and any checkpoint outside the repo and under the same access controls as production data.

```sh
arcloom recovery-check --journal /backup/journal.sqlite3 --evidence /backup/evidence --checkpoint /trusted/audit.json
```

This command checks SQLite integrity, the journal schema and foreign keys, every tenant's audit chain, and the content hash of every distinct evidence artifact referenced by a run. An optional checkpoint, retained independently from the backup, checks the saved audit prefix for its named tenant. A checkpoint saved after the backup will cause that backup to fail the prefix check. The JSON report contains counts and problem codes. Exit status `1` means a failed check and `2` means invalid arguments or verifier input. The command opens the snapshot read-only and does not load workspace settings. Graph restoration still belongs to the full recovery exercise. [SQLite backup API](https://www.sqlite.org/backup.html), [SQLite integrity checks](https://www.sqlite.org/pragma.html#pragma_integrity_check), [NIST contingency planning](https://csrc.nist.gov/pubs/sp/800/34/r1/upd1/final)

The verifier reconciles each run with its artifact receipt and exactly one `execution.observed` audit event. It compares the recorded run, tenant, case, outcome and evidence hash across the records that contain them. It also compares the receipt's test and revision with the run. An audit checkpoint confirms the saved chain prefix, and these additional checks confirm that the journal still contains the runs and receipts the events describe. A mismatch also blocks `recovery-backup` publication.

Both recovery commands accept `--verify-receipt-signatures`. The command prompts without echo on a terminal, or reads one line from redirected stdin. It verifies Arcloom's receipt HMACs and reports the number verified. Keep the key out of shell arguments and published runbook logs. Use the original signing key for the snapshot. Backups spanning multiple historical keys still need a separate key-rotation recovery plan. [HMAC](https://www.rfc-editor.org/rfc/rfc2104.html), [Python hidden prompts](https://docs.python.org/3/library/getpass.html#getpass.getpass)

Run `python -m pytest tests/test_recovery.py` to rehearse with a disposable synthetic journal. It includes changed and missing evidence, an open WAL, and audit history truncated before its checkpoint. It also copies a verified snapshot into a separate directory, opens it with the application store, appends to its history, and takes a second verified backup.

## Restore into a new workspace

Use a private destination that does not exist. Supply the exact journal SHA-256 from your independent backup record. The input is the detached `snapshot/` directory created by `recovery-backup`.

```sh
arcloom recovery-restore --snapshot /private/backups/backup-001/snapshot \
  --destination /private/restores/restore-001 \
  --expected-journal-sha256 "$TRUSTED_JOURNAL_SHA256" \
  --checkpoint /trusted/tenant-a.json
```

**Keep room for other work.** Add `--min-free-bytes 1073741824` to
`recovery-backup` or `recovery-restore` to require 1 GiB free at each check.
Zero disables the checks. The option works with rehearsal and with synced
publication. For a detached restore, the initial check also includes the full
journal size. Arcloom samples the destination filesystem before staging,
during journal copying, after each evidence file, and just before publication
or rehearsal cleanup. With sync enabled the last check follows the staging
flush. Successful runs with the option report `staged_free_bytes` in the CLI
output. This sample is taken while the copy still occupies space.

If `insufficient_free_space` appears, compare `free_bytes` with
`required_free_bytes` at that step. Free space or choose another destination
and retry. The private copy is discarded. `free_space_unavailable` means the
filesystem could not report capacity. A filesystem or SQLite limit reached
during copying can return `storage_full` even with checks disabled.
Publication sync errors retain their separate visibility and retry rules below.

These samples cannot reserve space. Concurrent writes, allocation granularity,
SQLite temporary files and quotas can change the outcome between checks.
Allow additional headroom for them.

**Rehearse before committing disk space.** Add `--rehearse` to the command above.
Arcloom writes and verifies the full private copy beside the requested destination,
including the receipt, then removes it. A successful report includes
`rehearsal: true`, `publication_visible: false`, `file_bytes` for the journal,
evidence and receipt, and `total_bytes`. These are logical file sizes. Allow extra
space for filesystem overhead. No destination is reserved. Run the same command
without `--rehearse` to restore. Rehearsal skips the final rename and publication
syncs, so it cannot be combined with `--sync-publication`. It does not test graph
recovery or application startup.

The command copies the standalone journal bytes and the evidence referenced by them. It verifies the digest, supported schema, evidence, and any supplied checkpoints or receipt signatures before exposing `restore-001/workspace/`. It does not open the input journal through SQLite. A live journal with SQLite sidecars requires `recovery-backup` first. Keep the input snapshot stable. The command refuses detected changes to its journal during the copy and leaves existing destinations intact. [SQLite database copies](https://www.sqlite.org/howtocorrupt.html#backup_or_restore_while_a_transaction_is_active)

The resulting `workspace/` contains `journal.sqlite3`, `evidence/`, and an unsigned `restore-receipt.json`. Treat the receipt as the record of the completed local checks. The command does not start the app or restore the graph and private configuration. Validate those separately before selecting the restored workspace as `ARCLOOM_DATA_DIR`. Opening it for normal app operations may change its journal digest. Keep the original backup for future recovery drills. [NIST contingency planning](https://csrc.nist.gov/pubs/sp/800/34/r1/upd1/final)

The `workspace/` child marks publication. If the process stopped abruptly, inspect any empty destination or `.arcloom-restore-*` staging directory only after confirming the process has exited. Retry with a fresh destination. An interrupted retry never overwrites the earlier backup.

Use `--sync-publication` with either backup or restore when the destination must acknowledge file and directory flushes before the CLI reports success. The command syncs the staged contents and the renamed directory entries. The JSON response records `publication_synced`, `publication_visible`, and the directory sync method, `fsync` on POSIX or `FlushFileBuffers` on Windows. A sync failure before publication leaves no destination and reports `staging_sync_failed`. A sync failure after the rename leaves the complete copy visible and reports `status: uncertain` with exit code 1. Recheck that copy against the trusted digest and use a fresh destination for a new attempt. Retain the command's JSON response separately if you need the sync result. The local backup or restore receipt records content verification before the rename. The OS acknowledgements depend on the filesystem and storage device, including whether they honor flushes across a power loss. [Linux directory sync](https://man7.org/linux/man-pages/man2/fsync.2.html), [Windows file and directory handles](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew), [Windows buffer flushing](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-flushfilebuffers)

Use the [migration helper](cloud-hosting.md#migrate-an-existing-journal) to rebuild graph state from the complete journal into a fresh verified target. Keep source settings and evidence until cutover is verified. A stale retained graph is not automatic failover.

The runner signing key is required to verify old receipts. Key rotation needs a historical-key design so a new signing key does not strand old evidence. Anchor the audit head independently if replacement of the entire local history is a threat you need to detect.

## Application hosting

Keep the lab and graph private. Public UI hosting needs HTTPS, exact allowed hosts/origins, secure cookies, access control, protected secrets and reviewed network policy. Set `ARCLOOM_COOKIE_SECURE=true` behind HTTPS; the default local HTTP cookie cannot use that flag.

The API needs durable journal/evidence storage and coordinated writers. File-based SQLite requires a deliberate design before adding application replicas. Cloud graph hosting moves only the graph; it does not supply application state or a runner boundary. A remote model API also does not host the application. [Security](security.md) describes the trusted components and requirements for any broader target integration.

### Require an independent checkpoint for every tenant

Add `--require-all-checkpoints` to `recovery-check`, `recovery-backup` or
`recovery-restore` and repeat `--checkpoint PATH` for each tenant. Supply
checkpoints from trusted storage separate from the backup. If any tenant
lacks one, the command fails with a `tenant_without_checkpoint` count and
publishes no destination. Without this flag only supplied checkpoints are
required. This check complements the journal digest and receipt signatures.
