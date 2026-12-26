# Contrail CLI

Measure local coding histories, keep deduplicated snapshots and restore encrypted or unencrypted backups from a private Google Drive folder. The same CLI manages Contrail services and imports historical sessions.

```sh
cargo install contrail-cli --locked
contrail storage analyze --summary
```

For Google Drive on macOS or Linux, install Python 3.14+ and the Google Cloud CLI. Substitute your Google account below.

```sh
contrail drive setup --owner you@example.com --sign-in
contrail drive backup
contrail drive status
```

Encryption is the default. For keyless recovery, use `--unencrypted` at setup with a separate private folder and state directory. Anyone with access to those files can read your history.

**For encrypted backups, save the recovery key off the machine, outside Drive.** Keep the folder URL with the key. Test recovery into a new directory. Backup leaves live histories intact. For unattended backups, run `contrail drive backup --if-due-days 14` daily from your scheduler.

Read the [Drive guide](https://github.com/strangeloopcanon/contrail/blob/main/tools/contrail/DRIVE.md) and [storage guide](https://github.com/strangeloopcanon/contrail/blob/main/tools/contrail/STORAGE.md). The [contrails bundle](https://crates.io/crates/contrails) installs all eight tools.
