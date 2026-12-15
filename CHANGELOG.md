# Changelog

## contrail-cli 0.1.12 / contrails 0.1.11

- Replace the withdrawn `clipboard-win` 5.4.1 and `pin-project-lite` 0.2.16 in locked builds with 5.4.3 and 0.2.19, respectively.

## contrail-cli 0.1.11 / contrails 0.1.10

- Preserve Codex client turn IDs, item revisions and byte offsets in history snapshots. Unknown history columns still stop capture.
- Back up Antigravity conversation transcripts, numbered chunks and supported step media across all three native profiles.
- Exclude nested diagnostic logs, scratch folders, browser profiles and private application files from Antigravity artifacts. Earlier snapshots retain their original contents.

Native history deletion remains disabled. File recovery does not establish that an app can resume a restored conversation.

## contrail-cli 0.1.8 / contrails 0.1.7

- Include supported Antigravity native histories in default all-app backups. `backup --app antigravity` selects an explicitly partial backup; `catalog --app antigravity` filters retained files. Inventory summaries report Antigravity counts.
- Preserve conversation protobufs, history-only SQLite snapshots, conversation artifacts, annotations, recordings and summaries. Exclude account state, configuration and credentials. Unknown history schemas fail closed.
- Add Antigravity files to existing all-app incremental chains without discarding earlier history. Recovery uses the existing catalog, restore-plan and extract commands; native app import/resume remains untested.
- Bound SQLite projection scratch to two database copies and compact disposable offline snapshots without deletion journals. Keep live database settings unchanged.
- Accept the Codex thread-history `root_turn_id` column while retaining unknown-column rejection.
- Write compact manifests and refresh verification receipts when generating a cloud handoff, so the upload list and local release checks bind the same manifest bytes.

The archive format and cloud verification policies are unchanged. Native history deletion remains disabled. No new dependencies are required.
