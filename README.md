# Contrail

Local-first flight recorder for AI coding sessions, plus a per-repo context layer. Contrail does two separate jobs:

- **Redacted capture and repo context.** The daemon records sessions from Codex, Claude Code, Cursor, Gemini, and DeepSeek Harness into a single local timeline with secret/PII redaction. `memex` pulls recent sessions into a repo's `.context/` folder for agents. Capture stays local.
- **Native history preservation.** Keep original transcripts and history-only database snapshots from Codex, Cursor, Claude Code and Antigravity. These archives contain unredacted data. Choose [Google Drive backups](#encrypted-google-drive-backups), [deduplicated local storage](#storage-analysis-and-deduplicated-snapshots) or [portable archives](#native-history-archives).

## Install

For normal use, install the latest published bundle from crates.io:

```bash
cargo install contrails --locked
```

This single command installs all eight binaries: `contrail`, `memex`, `core_daemon`, `dashboard`, `analysis`, `importer`, `exporter`, `wrapup`.

<details>
<summary>Other install methods</summary>

Individual packages (if you only need one tool):

```bash
cargo install contrail-cli          # just the CLI
cargo install contrail-memex        # just memex
cargo install core_daemon           # just the daemon
cargo install contrail-dashboard    # just the dashboard
cargo install analysis              # just the analysis UI
cargo install importer              # backward-compatible CLI alias
cargo install exporter              # dataset export
cargo install wrapup                # year-in-code report
```

Use GitHub `main` when you need a fix that has merged but is not published to crates.io yet:

```bash
cargo install --git https://github.com/strangeloopcanon/contrail --package contrails
```

Use a local clone when you are actively developing Contrail or want the exact binaries from your checkout:

```bash
./install.sh
# equivalent core command:
cargo install --path contrails --locked --force
```

For a single binary from a local clone, install the package directly, for example:

```bash
cargo install --path tools/contrail --locked --force
```

</details>

## Quickstart

**Per-repo memory** -- in any repo:

```bash
memex init      # creates .context/, wires agents, installs hooks
memex sync      # pulls recent sessions into .context/sessions/
```

**Start Contrail services (from anywhere):**

```bash
contrail up       # starts core_daemon + dashboard + analysis
contrail status   # check running state
contrail down     # stop all three
```

If your PATH has conflicting binary names, set explicit paths before `contrail up`:

```bash
export CONTRAIL_CORE_DAEMON_BIN="$HOME/.cargo/bin/core_daemon"
export CONTRAIL_DASHBOARD_BIN="$HOME/.cargo/bin/dashboard"
export CONTRAIL_ANALYSIS_BIN="$HOME/.cargo/bin/analysis"
```

**Individual service entrypoints (optional):**

```bash
core_daemon     # one-time backfill on first run, then live watchers
dashboard       # http://127.0.0.1:3000
analysis        # http://127.0.0.1:3210
```

Dashboard lookback modes:
- `Live` (SSE stream with polling fallback)
- `Last 24h`, `Last 7d`, `Last 30d`, `Last 365d`, `All Time`

Historical windows read both `master_log.jsonl` and rotated archives, so older data stays visible after rotation.

### DeepSeek Harness capture

The daemon watches DeepSeek Harness's native rc.8 session root and reads both
the default append-only `session.jsonl.zstd` format and uncompressed
`session.jsonl`. It records canonical user and assistant messages, exact
provider/model request provenance, tool call/result pairs, token counters, and
turn outcomes. Native session IDs, lineage, turn/step numbers, and event
sequence numbers stay available as metadata for downstream trajectory
compilers. Credentials and complete request headers are never copied; captured
message and tool payloads pass through the normal secret/PII redactor.

The live watcher resumes from durable sequence watermarks in the current and
rotated Contrail logs, so it also captures events written while the daemon was
stopped. To backfill explicitly, run `contrail import-history`; re-running it
is safe because DSH records deduplicate by source instance, session ID, and
native event sequence. Contrail retains canonical messages and lifecycle
events rather than private reasoning or packed streaming deltas.

**Explain a commit:**

```bash
memex explain abc123    # which sessions produced this diff?
```

## Encrypted Google Drive backups

Use the CLI on macOS or Linux with Python 3.14+ and the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install). No Contrail service needs to run.

```sh
contrail drive setup --owner you@example.com --sign-in
contrail drive backup
contrail drive status
```

**Save the recovery key off the computer and outside Drive.** Setup prints the key path and a stable folder URL. Keep both. With the key and Google access, `contrail drive restore --latest` can find a backup on a replacement computer. See the [recovery commands](tools/contrail/DRIVE.md#recover-on-another-computer).

By default, Contrail encrypts history and indexes before upload. For keyless recovery on another computer, [set up a separate unencrypted backup](tools/contrail/DRIVE.md#unencrypted-backups). It downloads and checks new objects before removing the local transfer files. It leaves the original histories intact. You can run `contrail drive backup --if-due-days 14` from an existing scheduler.

Read the [Drive guide](tools/contrail/DRIVE.md) for permissions, offline recovery, failed transfers and the connected Drive adapter.

## Storage analysis and deduplicated snapshots

Use `contrail storage analyze --deep` to measure supported histories by app, find exact file duplicates and measure repeated Codex thread fields. The report counts thread references without a matching transcript. A match inside a live database does not establish that it is safe to delete.

```sh
contrail storage analyze --deep --summary
contrail storage archive --store "$HOME/Private/contrail-store"
contrail storage verify --store "$HOME/Private/contrail-store"
contrail storage compare --store "$HOME/Private/contrail-store"
contrail storage restore --store "$HOME/Private/contrail-store" --destination "$HOME/Private/recovered"
```

Repeat `archive` with the same store to reuse blocks across files and versions. Changed SQLite blocks can use earlier bytes as compression dictionaries. Each snapshot passes reconstruction, SHA-256 and SQLite integrity checks before it becomes visible. The optional comparison measures the equivalent portable backup payload without saving a second copy.

This opt-in local store includes standard Codex automation transcripts and contains sensitive, unencrypted history. Keep the entire store on a private encrypted volume. It has no uploader, automatic pruning or live import. Existing `history` backups and their cloud workflow remain separate. Read the [storage guide](tools/contrail/STORAGE.md) for recovery, limits and the meaning of the measurements.

## Native history archives

`contrail history` preserves supported native history from Codex, Cursor, Claude Code and Antigravity, including original transcripts and coherent history-only SQLite snapshots. It does not use the daemon or the redacted master log, and it never changes live app histories. Each run is a folder of numbered compressed parts, plus a manifest, hashes and a verification receipt. Catalog browsing, restore planning and selected extraction require `contrail-cli` 0.1.7 or `contrails` 0.1.6 or later. Antigravity native backup requires CLI 0.1.8 or bundle 0.1.7.

```bash
# Full archive of all installed default-profile apps (output must be outside app profiles)
contrail history backup --output /path/to/snapshots

# Incremental: store only files that are new or changed since a previous sibling run
contrail history backup --output /path/to/snapshots --base-run /path/to/snapshots/PREVIOUS-RUN

# Antigravity alone, when an explicitly partial backup is wanted
contrail history backup --output /path/to/snapshots --app antigravity

# Browse the latest retained files using local metadata only
contrail history catalog --run /path/to/snapshots/LATEST-RUN --app claude-code --contains SESSION-ID

# See which runs and parts one file needs; reads metadata only and downloads nothing
contrail history restore-plan --run /path/to/snapshots/LATEST-RUN \
  --member .claude/projects/PROJECT/SESSION-ID.jsonl

# After the listed parts are back in their run folders, extract into a new folder
contrail history extract --run /path/to/snapshots/LATEST-RUN \
  --member .claude/projects/PROJECT/SESSION-ID.jsonl \
  --destination /path/to/new-recovery-folder
```

**Portable archive handoff.** Each `contrail history` run can produce a `cloud-handoff.json` upload list for a private Google Drive folder. An external authenticated connector uploads those unencrypted files and supplies evidence for `contrail history record-cloud`. Then `contrail history release-local` removes that run's local archive parts. Release requires remote checksums for every file by default. The optional `--accept-size-only` flag reduces assurance by relying on the provider after checking size, parent and private permissions. Manifests, receipts and catalog metadata remain local for the next incremental and for restore planning. For encrypted backups, use [contrail drive](#encrypted-google-drive-backups) in a separate chain.

Oversized manifests omit only the redundant inline catalog to fit the connector's 100 MiB file limit. Catalog entries are reconstructed from the preserved parent manifests and current file records. The source inventory, archive payloads, and recovery metadata remain intact. Compaction holds the backup output lock and refuses runs with cloud or release receipts or existing child backups. The handoff verifies the final manifest before upload.

For a full byte check after authenticated downloads, use `contrail history verify-readback --run /path/to/original-run --download-dir /path/to/private-downloads`. This checks every file against the bound handoff, every archive member, and each SQLite database. It keeps a separate readback receipt and leaves the original upload evidence intact. Verify every required base run separately, then remove the download scratch. A verified backup does not authorize native history deletion.

**Antigravity coverage.** Default all-app backups and `--app antigravity` include supported history from `~/.gemini/antigravity`, `~/.gemini/antigravity-cli` and `~/.gemini/antigravity-ide`. Each profile keeps its own home-relative paths, including conversation protobufs and history-only databases, conversation artifacts, annotations, browser recordings, and native `agyhub` or `jetbox` summary protobufs. Account state, credentials, configuration, binaries, code tracking, diagnostic logs, scratch and plugins are excluded. Copied directories such as `antigravity-backup` are excluded. This archive preserves files and history records; the daemon's normalized Antigravity capture is separate. Native import/resume remains untested. Existing combined or Antigravity-only chains can add these profiles in the next incremental; retain their remote parents.

Conversation history includes `transcript.jsonl`, `transcript_full.jsonl`, their numbered chunks and step media under `brain/<conversation UUID>/.system_generated/logs/`. Other log directories stay excluded. Check the manifest for unsupported media. History can contain sensitive content. Keep the archive private.

**Compressed Codex transcripts.** Backups preserve `.jsonl` and `.jsonl.zst` files in both `sessions` and `archived_sessions`. Recovery restores their exact stored bytes and names. Existing combined backup chains can add compressed transcripts in the next incremental. Retention planning resolves a missing native `.jsonl` path to its adjacent `.jsonl.zst` file and reads compressed activity and fork links with Python 3.14's `compression.zstd`. Missing decoders or invalid compressed files block age candidates. Native deletion remains disabled.

Codex snapshots preserve attached-thread parent links. Unknown history columns still fail before projection. Antigravity is captured before the large Codex databases to reduce its discovery-to-capture delay. Every discovered source remains required; a source that disappears before capture still fails the backup and discards the incomplete run.

Incremental extraction restores retained history across runs, not a current native profile. It can restore an earlier `.jsonl` beside its later `.jsonl.zst` replacement. Catalog and restore-plan list these separately without choosing the current representation. Do not copy the full extracted tree into Codex. Review the latest source inventory and select the current files for offline recovery. Native import and resume remain untested.

**Backup space.** SQLite snapshots reserve twice the database size within `--scratch-mib`, including committed WAL pages. Codex and Cursor projections disable rollback journals only in disposable offline copies, compact into one private file, verify it, then replace the snapshot. A failed projection discards the incomplete run. Closed-store fallback copies are removed before compaction. A database larger than half the scratch budget fails before projection. Backup also requires free space for the full scratch and output budgets plus 256 MiB for metadata.

The CLI probes `python3` and `python3.14` from `PATH`, then `/opt/homebrew/bin/python3.14` and `/usr/local/bin/python3.14`. It selects the first compatible runtime with `compression.zstd`, or the first compatible runtime without it. Python 3.9+ and SQLite 3.27+ with `journal_mode=OFF` are required. Without a decoder, compressed retention reads remain blocked; backups still preserve compressed bytes. Set `CONTRAIL_HISTORY_PYTHON` to one executable path or command name to select a runtime explicitly. An invalid override fails instead of selecting another runtime. Direct Python source commands use the interpreter you invoke.

**Limits.**

- Native history deletion remains disabled. `retention-plan` defaults to a 90-day review window; `--days` changes that window. Keep useful older work regardless of age. Pins, active work, automations and fork links require independent protection. Codex deletion can cascade to descendants; `retention-apply` refuses to run without supported guards.
- Importing restored files into the native apps and resuming conversations there is untested. Extraction writes only to a new folder.
- Selection is by file, not by conversation. Contrail does not infer dependencies such as tool outputs, subagents, indexes or attachments. Add known dependencies with repeated `--member`. A SQLite database can hold many chats.
- Each run is a single compressed stream split into parts. Recovering even one small file needs every part of each origin run listed by `restore-plan`.
- The archive format is unchanged. `verify` checks the whole chain, and `extract` without `--member` restores it as before.

Read the [history archival guide](tools/contrail/HISTORY-ARCHIVAL.md) for a walkthrough and [coverage, recovery and retention limits](tools/contrail/NATIVE-HISTORY.md) before relying on an archive.

## Dev Workflow

Use interface contract targets:

```bash
make setup
make check
make test
make all
```

Local orchestration helper:

```bash
./scripts/dev.sh start    # build + launch core_daemon/dashboard/analysis
./scripts/dev.sh status
./scripts/dev.sh logs
./scripts/dev.sh stop
./scripts/dev.sh check
```

## Release Workflow

Use this before publishing a release to crates.io:

```bash
./scripts/release-bump.sh patch   # or minor / major
make check
make test
```

The bump script updates:
- package versions in workspace `Cargo.toml` files
- internal workspace dependency pins (`contrail-types`, `scrapers`, `importer`, `contrail-memex`, `contrail-cli`)

For changes confined to the embedded native-history engine, bump only `tools/contrail/Cargo.toml`, `contrails/Cargo.toml` (including its CLI dependency), and their `Cargo.lock` entries. The workspace-wide bump script is not needed. After checks and publication approval, publish `contrail-cli` first, then `contrails`. Keep unrelated local policy changes out of the release.

Publish in dependency order:

```bash
cargo publish --package contrail-types
cargo publish --package scrapers
cargo publish --package importer
cargo publish --package contrail-memex
cargo publish --package contrail-cli
cargo publish --package core_daemon
cargo publish --package contrail-dashboard
cargo publish --package analysis
cargo publish --package exporter
cargo publish --package wrapup
cargo publish --package contrails
```

## Claude Profile Import

Migrate your Claude Code setup to Codex in one command. Safe to re-run.

```bash
contrail import-claude                                          # global
contrail import-claude --repo-root /path/to/repo                # one repo
contrail import-claude --repo-root /path/to/repo --include-global
contrail import-claude --dry-run                                # preview only
```

| Claude source | Codex destination |
|---|---|
| `CLAUDE.md`, `.clauderc` | `~/AGENTS.md` or `<repo>/AGENTS.md` |
| `commands/*.md` | `~/.agents/skills/` or `<repo>/.agents/skills/` |
| `agents/*.md` | `~/.agents/skills/` or `<repo>/.agents/skills/` |
| `history.jsonl`, `projects/*.jsonl` | Contrail master log (deduplicated) |
| `settings.json`, `todos/`, `plugins/` | Archived under `.codex/imports/claude/` |

Instructions are appended with idempotent markers. Commands and agents become Codex `SKILL.md` files with parsed frontmatter. Use `--scope broad|full` to widen what's included, or `--source /path` to override the Claude profile location.

## Cross-Machine Merge

Each machine builds its own log. To combine them:

```bash
# Machine A: export
contrail export-log -o ~/Desktop/contrail-export.jsonl

# Machine B: merge (stop daemon first)
contrail down
contrail merge-log ~/Desktop/contrail-export.jsonl
```

Re-running merge is safe -- it deduplicates by event ID and content fingerprint.
`merge-log` refuses to run while the Contrail daemon is active through either
the macOS LaunchAgent or `contrail up`.

## Privacy

Session capture and memex context stay local and are redacted. Redaction covers common API keys, tokens, JWTs, and emails, but treat logs as sensitive anyway. `memex init` gitignores plaintext sessions; use `memex share` / `memex unlock` for encrypted team sharing via `.context/vault.age`.

Native history archives preserve transcripts and supported database records without redaction. They can contain pasted secrets and personal data. The `history` and `storage` commands create unencrypted archives. Keep them on a private encrypted volume. The `drive` command encrypts history, indexes and commits by default. With `--unencrypted`, anyone who can download the files can read the history. Protect local scratch space and the separate recovery key.

## License

MIT. See [LICENSE](LICENSE).

<details>
<summary>Data model</summary>

Contrail writes an append-only JSONL log to `~/.contrail/logs/master_log.jsonl`. Each line:

```json
{
  "event_id": "550e8400-e29b-41d4-a716-446655440000",
  "timestamp": "2025-11-22T10:00:00Z",
  "source_tool": "cursor",
  "project_context": "/path/to/my-app",
  "session_id": "7a125a...",
  "interaction": { "role": "assistant", "content": "..." },
  "security_flags": { "has_pii": true, "redacted_secrets": ["openai_key"] },
  "metadata": { "git_branch": "feature/login", "file_effects": ["M src/main.rs"] }
}
```

</details>

<details>
<summary>Configuration</summary>

All paths and behaviour are overrideable via environment variables.

**Paths:**
`CONTRAIL_LOG_PATH` (default `~/.contrail/logs/master_log.jsonl`), `CONTRAIL_CURSOR_STORAGE`, `CONTRAIL_CODEX_ROOT`, `CONTRAIL_CLAUDE_HISTORY`, `CONTRAIL_CLAUDE_PROJECTS`, `CONTRAIL_ANTIGRAVITY_BRAIN`, `CONTRAIL_DSH_SESSIONS` (default `$DSH_HOME/sessions`, otherwise `~/.dsh/sessions`)

**Feature flags:**
`CONTRAIL_ENABLE_CURSOR`, `CONTRAIL_ENABLE_CODEX`, `CONTRAIL_ENABLE_CLAUDE`, `CONTRAIL_ENABLE_ANTIGRAVITY`, `CONTRAIL_ENABLE_DSH` (all default `true`)

**Timing:**
`CONTRAIL_CURSOR_SILENCE_SECS` (5), `CONTRAIL_CODEX_SILENCE_SECS` (3), `CONTRAIL_CLAUDE_SILENCE_SECS` (5)

**Rotation:**
`CONTRAIL_LOG_MAX_BYTES` (524288000), `CONTRAIL_LOG_KEEP_FILES` (5)

When `master_log.jsonl` exceeds the max size at daemon startup, Contrail rotates it to `master_log.<UTC timestamp>.jsonl` and prunes older archives to the keep count.

**Service lifecycle overrides (`contrail up/down/status`):**
`CONTRAIL_CORE_DAEMON_BIN`, `CONTRAIL_DASHBOARD_BIN`, `CONTRAIL_ANALYSIS_BIN`

**Logging:** `RUST_LOG=info` (or `debug`, etc.)

**Default watch locations (macOS):**
Cursor (`~/Library/Application Support/Cursor/User/workspaceStorage`), Codex (`~/.codex/sessions`), Claude (`~/.claude`), Gemini/Antigravity (`~/.gemini/antigravity/brain`), DeepSeek Harness (`$DSH_HOME/sessions` or `~/.dsh/sessions`)

</details>

<details>
<summary>Workspace tools</summary>

- `contrail` / `importer`: history import + export/merge
- `exporter`: trimmed dataset export
- `wrapup`: "AI year in code" report
- `analysis`: session browser/scorer UI at `http://127.0.0.1:3210`

</details>
