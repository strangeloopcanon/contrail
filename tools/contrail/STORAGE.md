# Measure and archive native histories

`contrail storage` measures supported histories and keeps recoverable versions in a private local store. Repeated archives reuse blocks across files, applications and snapshots. The commands never prune profiles, start a daemon, upload files or change a schedule. A local store uses additional disk space. Choose a separate private volume to keep backups off the laptop.

## Try it

For encrypted backups that release local payloads after readback, use [contrail drive](DRIVE.md). Each command family manages a separate store.

Use a build that includes `contrail storage --help`. From a checkout, substitute `cargo run -p contrail-cli -- storage` for `contrail storage`. The CLI uses the [native history runtime](NATIVE-HISTORY.md) and Python's standard library.

```sh
contrail storage analyze --summary
contrail storage analyze --app codex --deep

store="$HOME/Private/contrail-store"
contrail storage archive --store "$store"
contrail storage list --store "$store"
contrail storage verify --store "$store"
contrail storage compare --store "$store"
```

Repeat `archive` with the same options to append a snapshot. Keep the returned snapshot ID separately. It includes the SHA-256 of that generation's compressed index. Use a trusted ID for recovery if someone could replace the store or remove newer generations.

Use a dedicated directory on a private macOS or Linux volume with directory locks and atomic rename. Contrail creates the store with mode 0700. Keep it outside native profiles and use a physical path without symlinks. **The store contains unencrypted history and can contain secrets from conversations.** Use an encrypted volume. Keep the active store outside sync folders because scratch can briefly hold full databases before projection. Checksums detect damage. Authenticating a replacement store requires a trusted ID.

## What the analyzer measures

- `logical_bytes` sums file lengths, including recognized SQLite sidecars. `allocated_bytes` counts reported filesystem blocks once per inode. Clones, compression and filesystem snapshots can affect free space.
- `--deep` hashes same-size ordinary files and counts extra copies. Hard links and filesystem clones can share storage.
- For Codex state databases, deep analysis compares nonempty title, preview and first-message fields within each thread as exact bytes. Three identical values count as two extra copies. These fields can serve different functions in the application. Leave them intact.
- The deep scan and archive receipt count Codex thread paths against the discovered transcripts. Contrail checks each path and its plain or compressed counterpart. It never follows paths supplied by the database. A missing match can indicate a moved home, concurrent activity or a source outside the supported roots. Investigate any gaps before relying on coverage. A path match alone cannot prove app resumption.
- The analyzer checks database and WAL identities before and after staging. On macOS it tries a copy-on-write clone. The deep scan bounds a streamed fallback to the smaller of 1 GiB and one quarter of free scratch space. Use `analyze --deep --scratch-mib N` to allow a larger streamed copy or cap each staged database and WAL. Check skipped database and file counts before drawing conclusions.
- The report contains aggregate measurements. Add `--summary` for a compact terminal table or omit it for full JSON. Discovery notices cover all apps before filtering. Use `contrail history inventory` privately to investigate individual paths in the portable scope. It omits local-only automation trees.

## Capture and limits

The default scope covers [supported files and database projections](NATIVE-HISTORY.md) for Codex, Cursor CLI and projects, Cursor desktop, Claude Code and three named Antigravity profiles. Compressed Codex transcripts retain their exact bytes. Supported Antigravity streams, chunks and step media are included. Authentication stores, settings and unsupported dependencies stay outside this scope.

Local storage also covers standard `rollout-<timestamp>-<uuid>.jsonl` and `.jsonl.zst` transcripts under `.codex/automations/<name>/sessions` and `archived_sessions`. It checks flat files and year/month/day folders. It skips links, hidden automation homes, configuration, memory and arbitrary output folders. Filenames identify candidates. They cannot guarantee the content is safe to share. The separate portable `history` command keeps its previous automation exclusion.

Use an absolute `--home` or repeat `--app` to narrow the source set. The app names are `codex`, `cursor-cli`, `cursor-desktop`, `claude-code` and `antigravity`. Each store binds the home path hash and app scope at creation. Changing either requires a separate store. Recovery works without access to the original home.

Each file must stay stable during its copy. On macOS, Contrail tries a private copy-on-write clone for databases and ordinary files of at least 1 MiB. It can stream a copy on other filesystems. Both methods check source identity, size and timestamps. SQLite opens private copies of the database and any write-ahead log (WAL). Only committed transactions enter the backup. An active rollback journal, persistent source race, unknown history-table layout or validation failure stops capture. Capture times can differ between files. Verified database bytes represent the history projection, which can differ from a live app database.

| Option | Meaning |
| --- | --- |
| `--scratch-mib` | Space for the largest file or twice the largest database including its WAL, whichever is larger. The analyzer reports the current floor. Automatic sizing adds growth room. |
| `--output-mib` | Maximum new payload plus compressed index for this run. The default fits available space after scratch and a margin, up to 24 GiB. |
| `--max-expanded-mib` | Positive decode limit, default 65,536 MiB. Archive verification and full recovery count all current files and their dictionary reads. Selected recovery counts only the selection and its dictionary reads. Comparison counts equivalent whole-file changes and their dictionary reads. |
| `--codec zlib` | Use DEFLATE for new blocks. The default prefers Zstandard when available. Recovery of Zstandard blocks requires Python 3.14+ with `compression.zstd`. Existing blocks retain their codec. |

Contrail checks free space before capture. Explicit budgets require an extra 256 MiB margin. These checks cannot reserve disk space against other writers. The expanded limit excludes directory entries, metadata and filesystem overhead. Each index has a 192 MiB limit before and after compression. A chain can track up to one million distinct paths.

The archive receipt and `storage list` show `required_expanded_mib` for full recovery. A dictionary adds at most one extra block read of the same size per occurrence. Allow up to twice the captured file bytes when planning for changed databases. Encoding can test a prior block even if it ultimately chooses independent compression. Final verification can reject an over-budget generation after capture. Contrail discards that stage and keeps earlier snapshots intact.

For a large history, choose a decode ceiling before capture. The following example allows 96 GiB of decoded data. Check free space for the restored files separately.

```sh
limit=98304
contrail storage archive --store "$store" --max-expanded-mib "$limit"
contrail storage verify --store "$store" --max-expanded-mib "$limit"
contrail storage compare --store "$store" --max-expanded-mib "$limit"
contrail storage restore --store "$store" --max-expanded-mib "$limit" \
  --destination "$HOME/Private/recovered-large"
```

## Read the numbers

- `expanded_bytes` measures current captured files after projection. The native analyzer also sees sidecars and rows that projections exclude.
- `added_bytes` measures this generation's pack and index lengths. Sum this across snapshots for the store's logical size.
- `unchanged_file_bytes` would also be skipped by a whole-file incremental backup. `reused_changed_bytes` counts raw block reuse within new and changed files.
- `encoded_bytes_avoided` sums the encoded lengths of reused block references in those files. It isolates reuse under the store's own encoding.
- `dictionary_bytes_avoided` counts the additional payload saved on distinct changed blocks compared with compressing each independently. `dictionary_bytes` counts the prior decoded bytes needed for recovery. Reading those bytes requires access to the earlier packs.
- `compare` measures the equivalent portable payload on an identical file set, including any local-only automation transcripts. It applies the portable retained-file comparison, then streams PAX TAR through gzip to a byte counter. It discards the output. Compare using the same Python runtime for consistent gzip defaults. A positive `difference_bytes` means the store added fewer bytes. The comparison includes the storage index and excludes portable side metadata. Tiny or unchanged generations can have a negative difference.

## Recover offline

```sh
contrail storage list --store "$store"
contrail storage catalog --store "$store" --contains .jsonl --limit 20
contrail storage restore --store "$store" --destination "$HOME/Private/recovered"
```

The catalog displays private home-relative names and hashes. The default is the latest complete generation. Set `id` to an exact snapshot ID and `name` to a member from that snapshot's catalog.

```sh
contrail storage catalog --store "$store" --snapshot "$id"
contrail storage verify --store "$store" --snapshot "$id" --member "$name"
contrail storage restore --store "$store" --snapshot "$id" \
  --member "$name" --destination "$HOME/Private/selected-recovery"
```

Repeat `--member` for related files. Selection works at file level. One database may contain many conversations. A missing file remains available from its older snapshot and stays absent from later snapshots until it reappears.

Full verification checks required pack hashes, every decoded block, each reconstructed file and SQLite integrity. Selected verification reads the referenced blocks. Restore rehashes the files written to private scratch and checks SQLite integrity before publishing a fresh directory. Keep recovery offline. Native application import and conversation resumption remain untested. Never overlay a recovered directory onto a live profile.

## Store layout and interruptions

Each numbered generation holds `blocks` and `index.zlib`. The index records its parent, file changes, absences, block sizes and codecs, checksums and database projection details. SHA-256 identifies uncompressed blocks. Ordinary files use content anchors with a 64 KiB minimum and 1 MiB maximum except for the last block. SQLite uses 1 MiB blocks to preserve page alignment and compression. Blocks that would grow under compression stay raw.

SQLite compaction can move rows enough to defeat exact block matches. For changed full SQLite blocks, Contrail can use a prior block at the same offset as a Zstandard dictionary. It uses that encoding only when it saves at least 1 KiB and 20 percent of the standalone payload. Each dictionary comes from an earlier generation and decodes independently. The reader hashes that block before use and checks the resulting block and file. Dictionary chains are forbidden.

The current storage reader accepts the experimental v1 format and writes v2. A v1 reader cannot open a v2 generation. Keep a compatible reader and all ancestors with the backup. This versioning is separate from the portable history format.

**Keep every generation together.** Later files can depend on earlier blocks. Existing `history` upload, release and extraction commands work only with portable runs. This format has no garbage collector or cloud release command.

One writer holds a directory lock. It verifies the staged generation before one rename makes it visible. Handled failures remove unfinished scratch. A hard kill or power loss can leave `.building-*` or `.recover-*` directories containing sensitive pre-projection data. Confirm that the writer exited. Inspect the exact scratch directory and verify the last trusted snapshot ID. Move only confirmed interrupted scratch into private quarantine before retrying. Never remove a numbered generation. If the latest chain is damaged, try an earlier trusted ID with intact ancestors.
