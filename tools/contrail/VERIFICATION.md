# Native history verification

## Encrypted Google Drive

Run `make check` and `make test`. The native CLI fixture uses the packaged encryption path and a disposable Drive substitute. It checks interrupted uploads, damaged downloads, fresh verification, three generations and recovery after removing the disposable source and state directories. A local Google API fixture exercises the gcloud path, newest-generation lookup and recovery without local state. The Python tests exercise transfer evidence, permissions, key handling, bounded reads and interrupted writes. No live accounts are required for these tests.

For an authorized live test, check the active account and the exact private parent. Upload through the chosen adapter. Check the final receipt and confirm that no payload remains locally. Recover from the saved Drive commit ID with the key and an empty state directory. Check all file hashes and SQLite integrity. Test a subsequent generation and recover a member independently. Distinguish cloud readback, offline recovery and native application import. See the [Drive guide](DRIVE.md).

## Local storage commands

Run `make check` and `make test`. The Rust integration test executes the compiled CLI from a disposable directory outside the checkout. It exercises both storage recovery and the portable history path. The Python fixtures cover WAL staging, metadata-only inspection, byte-for-byte recovery, insertion shifts, interrupted writes, corrupted packs, reappearing files, private destinations and payload budgets.

To check the size comparison, `test_native_storage.py` runs real portable backups over the same fixtures as the block store. It requires exact agreement with the portable archive length for a baseline, a changed snapshot, an identical reappearance and a no-change snapshot. Additional fixtures verify local-only automation transcript discovery and plain or compressed path matching without following database paths.

On Python 3.14 or later, `test_native_dictionary.py` checks mixed v1 and v2 recovery. It exercises corrupt bases, malformed and chained references, repeated upgrades, decoder bounds and exact verification limits. For a large real store, inspect `required_expanded_mib` and pass a sufficient `--max-expanded-mib` to archive, verify, compare and restore.

For an authorized real-data trial, keep a private store outside application profiles. Capture two generations and record their IDs. Run `storage compare` and `storage verify` for each ID. Restore the latest generation into a fresh directory and recover an older version separately. Compare file SHA-256 values with the chosen catalog and check projected databases offline. Report unsupported sources separately. Keep native histories, existing backup chains and schedules intact. See [storage limits](STORAGE.md).

## Portable archives

The native-history engine is embedded in both the standalone CLI and the all-in-one package. It uses Python 3 with SQLite and the standard library; no new Rust or Python dependencies are required.

The contract gates are `make check` (workspace formatting and clippy with warnings denied) and `make test` (workspace Rust tests, including the disposable Python history fixtures). Release 0.1.6 CLI / 0.1.5 bundle: `make check`, `make test` and `git diff --check` passed; the test bridge ran 79 Python fixtures. LLM live checks are not applicable to this archive path.

Fixtures cover original-byte roundtrips, committed WAL and continuous writers, closed WAL-header stores, source races, interruption and budget handling, malformed archives, path/link rejection, credential-store projection, immutable incremental chains, narrower overlapping source lists, growing transcripts, cloud configuration, checksum evidence, released-parent continuity and interrupted local release.

CLI 0.1.8 / bundle 0.1.7 adds Antigravity fixtures for default discovery, UUID conversation roots, live WAL snapshots without source mutation, known history tables, account/credential exclusion, derived FTS index removal, unknown and hidden/generated column rejection, symlink exclusion, CLI app filters, and adding Antigravity to an older all-app incremental chain. Recovery tests extract native files into a new folder. Separate regressions cover compact manifest bytes and fresh manifest-bound verification when a handoff is regenerated. Existing Codex root-turn and bounded SQLite compaction fixtures remain included.

This change passed `make check`, `make test` (123 Rust tests and 125 native Python fixtures), and `git diff --check` with a compatible Python SQLite runtime. The installed CLI's four embedded modules matched the checked source bytes. A real Antigravity-only archive passed part/full/member hashes and SQLite integrity checks. Selected protobuf and SQLite files extracted into private scratch matched their archived hashes; native application import was not tested. The portable recovery ZIP also passed a disposable backup and selected-recovery smoke test. The CLI package dry-run passed; the bundle's registry dry-run requires the new CLI version to be published first. Package publication is a separate release step.

Selective recovery in CLI 0.1.7 / bundle 0.1.6 passed `make check`, `make test` and `git diff --check` on 2026-09-28. The bridge now runs 106 disposable Python fixtures, including 27 added recovery regressions. These cover metadata-only catalog/restore planning, latest and retained file selection across origin runs, recovery with unneeded older payloads absent, required/unselected member corruption, SQLite integrity, long Unicode/PAX paths, aggregate expansion limits, compressed padding bombs, staged-byte/metadata changes and concurrent destination creation. CLI fixtures exercise checkout execution and the concatenated engine used by installed binaries. No real archive downloads or native history deletion were part of these tests.

Live validation has covered Codex state and thread-history stores, Cursor CLI WAL stores, Cursor desktop workspace/global stores, and Claude Code transcripts. A combined baseline preserved 92,645 native files, including 21,335 SQLite snapshots, in 100 parts totaling 8,310,965,194 compressed bytes. Part/full/member SHA256 and SQLite integrity checks passed twice. A live unchanged Claude follow-up stored zero files, and verified extraction reproduced all 30 baseline files.

Cloud evidence must state its verification level. Correct remote size, parent and permissions alone are size-only verification and cannot authorize default local archive release. An explicit `--accept-size-only` policy records the user’s choice to rely on provider upload integrity without remote byte readback. Provider checksums or authenticated download hashes must cover every handoff file. Upload and scheduling use an external connected Drive workflow, not OAuth credentials in Contrail.

Whole-profile recovery and native app import remain untested. See [coverage and recovery limits](NATIVE-HISTORY.md); managed media, canvases and custom profiles have gaps. Incrementals store complete changed files, not merged message rows. Native deletion remains disabled.
