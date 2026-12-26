# Encrypted Google Drive backups

Use `contrail drive` to keep encrypted, deduplicated versions of native coding history in a private Google Drive folder. Contrail requires no running service. Keep your profiles, existing archives and backup schedules until you have tested recovery.

## Set up once

Use macOS or Linux, a current Rust toolchain, Python 3.14 or newer with SQLite and `compression.zstd`, and the [Google Cloud CLI](https://cloud.google.com/sdk/docs/install). The all-in-one `contrails` package also includes this command.

```sh
cargo install contrail-cli --locked
contrail --version
contrail storage analyze --summary
contrail drive setup --owner you@example.com --sign-in
```

Replace the example email with the exact account that owns the backup. The optional `--sign-in` opens [Google sign-in through gcloud](https://docs.cloud.google.com/sdk/gcloud/reference/auth/login). It requests Drive access and leaves the active gcloud account unchanged. Review Google's consent screen. This authorization can cover other files in the account. Omit this flag if the account already has Drive access through gcloud. The CLI requests a short-lived access token for that account when it transfers files.

Setup creates a private folder in My Drive. To use a specific private parent, supply `--folder FOLDER_ID`. Keep one encrypted chain per parent. Setup with gcloud rejects a folder containing an existing encrypted chain. Shared drives and shared folders are ineligible. Setup saves local state in `~/.contrail/drive`. Use `--state DIR` on every command for a different directory.

**Save your key before relying on the backup.** The default key is `~/.config/contrail/drive-recovery.key`. Store a copy in a separate password manager or on an encrypted offline device. Keep the file private with mode 0600. Never paste the key in a chat or upload it beside your backups. A lost key cannot be replaced by signing in to Google.

Use a local encrypted volume for state, temporary space, keys and recovery. Keep them outside sync roots and native profiles. Contrail rejects symlink paths and several common sync directories. It cannot detect every sync client. The default key file works without an interactive keychain prompt. Anyone who can read it and your encrypted files can access the history.

## Run and check

```sh
contrail drive backup
contrail drive status
contrail drive catalog --contains .jsonl --limit 10
contrail drive restore --destination "$HOME/Private/first-recovery"
```

The first command reads the [supported native histories](STORAGE.md#capture-and-limits). These include standard and compressed Codex transcripts, named Codex automation transcripts, Cursor CLI and desktop, Claude Code and three named Antigravity profiles. Settings, credentials and unknown database layouts stay outside the backup. Conversation content can contain secrets. Review discovery notices. Unsupported items may require a separate backup. Unexpected fields in known history tables or missing indexed Codex transcripts stop capture.

For a smaller scope, repeat `--app` during setup. To change the home directory, use `--home /absolute/path` during setup. Start a separate state directory for a different scope. Every run captures a consistent version of each file. The files can have different capture times.

A successful transfer prints `status: verified`. The local status command checks the key and receipt chain. It does not contact Google. Record the stable folder URL once with your offline key. For important milestones, also save the commit ID and its SHA-256 to pin the exact version.

### Run unattended

Give an existing scheduler this command to run daily under the same user account.

```sh
contrail drive backup --if-due-days 14
```

Use absolute paths if the scheduler has a limited PATH. Include `gcloud` and a compatible Python there. Set `CONTRAIL_HISTORY_PYTHON` to an absolute Python executable to pin it. Contrail skips days before the interval expires. It always resumes an unfinished transfer. Without the interval option, each successful invocation adds a version.

Keep failure notifications enabled. Revoked sign-in, changed permissions, insufficient space, missing parents and incompatible application schemas need attention. No command installs a scheduler, removes live history, edits live databases or prunes remote versions.

## Recover on another computer

Install a compatible CLI, Python and Google Cloud CLI. Sign in to the same Google account. Restore the private key file from its separate copy with mode 0600. Use a new directory on a private volume. Skip setup on this machine. Copy `FOLDER_ID` from the end of the saved parent folder URL.

```sh
gcloud auth login you@example.com --enable-gdrive-access --no-activate
contrail drive restore --owner you@example.com --folder FOLDER_ID \
  --latest \
  --key-file "$HOME/.config/contrail/drive-recovery.key" \
  --destination "$HOME/Private/restored-history"
```

`--latest` uses gcloud to find the newest visible generation. Contrail checks every encrypted commit against the folder listing. It stops on gaps, ambiguous branches or an unfinished newest folder. A missing newest folder can still make an older backup look current. For proof of a specific version, replace `--latest` with `--commit COMMIT_FILE_ID --commit-sha256 SAVED_SHA256`.

The commit ID identifies the small file ending in `-commit.bin` in a generation folder. A connected Drive adapter requires the exact commit ID. On the original computer, the verified receipt supplies it automatically.

Use the same explicit account, folder, key and commit arguments with `catalog` or `verify`. On the original machine, omit them to use the latest local receipt.

```sh
contrail drive catalog --contains .jsonl --limit 20
contrail drive verify
contrail drive restore --member "$MEMBER" --destination "$HOME/Private/one-file"
```

Set `MEMBER` to an exact path from the private catalog. Repeat `--member` for related files. Catalog lookup fetches encrypted commits and indexes. Selected recovery fetches only the required payload pieces. Full recovery verifies all required packs, file hashes and SQLite integrity. A restored database can be a history-only projection. Keep recovered files offline. Native import and conversation resumption remain untested. Never overwrite a live profile.

## What Contrail stores

- Each generation has a new folder, encrypted index pieces, zero or more encrypted data pieces and a final encrypted commit. The commit binds the owner, parent, previous commit, exact object IDs, lengths and SHA-256 digests.
- [RustCrypto XChaCha20-Poly1305](https://docs.rs/chacha20poly1305/0.10.1/chacha20poly1305/) authenticates each object with a fresh random 24-byte nonce. A random 32-byte key stays on the client. Each object holds the nonce, ciphertext and 16-byte tag. Associated data binds the format and opaque object name. Google sees object counts, lengths, sequence numbers and timing.
- The first generation requires full reconstruction from downloaded data. Each incremental rechecks prior owner permissions and provider digests. A missing provider digest requires a download. Contrail compares changed file recipes to private source copies, checks SQLite integrity and decodes every new block after readback. It reuses authenticated earlier indexes without keeping earlier payloads or downloading unchanged parents again when their provider proofs remain valid.
- Cloud increments use exact block reuse and independent compression for new blocks. The local store can also use previous blocks as compression dictionaries. The two formats can have different incremental sizes.
- After successful readback, local state keeps encrypted commits, encrypted indexes, configuration and receipts. The local receipt includes file counts and verification status. The history payload stays in Drive. Keep every remote generation. Existing portable `contrail history` backups remain separate.

## Interrupted jobs and disk limits

Rerun the same command after a network error. Contrail reserves IDs before direct uploads and journals acknowledgments. It never overwrites a remote object. Do not remove pending files or run two clients against the same backup state. If ownership or a digest changes, inspect the protected folder before proceeding.

For a large recovery, use a dedicated private scratch folder on an encrypted volume. Set `TMPDIR` to that folder before running Contrail. A normal return clears temporary downloads and the staging area. After a forced shutdown, first confirm that no recovery is running. Check that run's scratch folder for `contrail-download-*` and the destination's parent for `.recover-*`. These directories can hold plaintext. Remove only incomplete stages you can attribute to that recovery. Keep the recovered destination, keys, receipts and pending backup state. A connected adapter reuses its own private exchange on retry.

Capture uses private SQLite copies and can require twice the largest database including committed WAL pages. The default new archive limit is up to 24 GiB. Use `--scratch-mib` and `--output-mib` on backup to change these limits. Allow additional room for encrypted staging, downloads and decoded packs. For full recovery, allow space for the download, the decoded archive and the recovered files.

The default Drive decode ceiling is 98,304 MiB. Pass a larger positive `--max-expanded-mib` to backup, verify or restore if needed. The limit covers decoded files and any required dictionary bytes. A selection only charges the requested files and their dependencies. Verification and recovery never raise the budget automatically.

## Connected Drive adapter

A host with a connected Drive provider can use `setup --connector --owner EMAIL --folder FOLDER_ID` instead of gcloud. The host must process the JSON requests. A response with `status: needs_drive` means the operation is still pending. The host must serialize transfers across calls and trust only its installed CLI.

1. Check the connected account. Fetch each requested metadata record by its exact ID. Write the normalized record to the requested private exchange path. Include the title, MIME type, ID, parent IDs, size, permissions, sharing flags and provider SHA-256 when exposed. Require an explicit active trash flag or confirm direct membership in the active parent listing and provide `active_parent_id`.
2. For a folder or upload, check for an existing exact name under the requested private parent. Reject ambiguous matches. Before adding a generation folder, require one contiguous predecessor chain with no competing generation. Upload only the specified ciphertext after checking its length and hash. Persist the returned ID immediately as `{"id":"…"}` at the requested path.
3. For each download, obtain authenticated bytes by saved ID. Check length and any requested SHA-256. Publish only finished private files at the requested paths. Never pass access tokens or signed download URLs in command arguments.
4. Repeat the same CLI command until it reports a terminal result. For connector recovery, pass a fresh private `--exchange DIR` and reuse it only while that operation is pending. Success clears the temporary transfer data. A later verification needs fresh provider observations.
