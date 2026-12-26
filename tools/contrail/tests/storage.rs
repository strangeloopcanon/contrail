//! Exercise the installed-style binary away from the checkout. No importer or daemon.
#![cfg(unix)]

use std::fs;
use std::os::unix::fs::DirBuilderExt;
use std::path::PathBuf;
use std::process::Command;
use std::time::{SystemTime, UNIX_EPOCH};

struct Fixture(PathBuf);

impl Drop for Fixture {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}

#[test]
fn embedded_native_commands_round_trip_outside_checkout() {
    let root = std::env::temp_dir().canonicalize().unwrap().join(format!(
        "contrail-storage-{}-{}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    fs::DirBuilder::new().mode(0o700).create(&root).unwrap();
    let fixture = Fixture(root);
    let root = &fixture.0;
    let home = root.join("home with spaces");
    let member = ".codex/sessions/example.jsonl";
    fs::create_dir_all(home.join(".codex/sessions")).unwrap();
    let original = b"{\"test\":true}\n";
    fs::write(home.join(member), original).unwrap();
    // No module or sitecustomize shadowing from the current working directory.
    fs::write(root.join("native_pack.py"), b"raise SystemExit(42)\n").unwrap();
    let run = |args: &[&str]| {
        let output = Command::new(env!("CARGO_BIN_EXE_contrail"))
            .args(args)
            .current_dir(root)
            .env("PYTHONPATH", root)
            .env_remove("CONTRAIL_HISTORY_CLOUD_PARENT")
            .env_remove("CONTRAIL_HISTORY_CLOUD_OWNER")
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{args:?}: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        String::from_utf8(output.stdout).unwrap()
    };
    let path = home.to_str().unwrap();
    assert!(
        run(&["storage", "analyze", "--home", path, "--deep"]).contains("live_bytes_reclaimed")
    );
    let archive = [
        "storage",
        "archive",
        "--home",
        path,
        "--store",
        "store",
        "--scratch-mib",
        "1",
        "--output-mib",
        "1",
    ];
    assert!(run(&archive).contains("\"new_files\": 1"));
    assert!(run(&["storage", "list", "--store", "store"]).contains("\"index_bytes\""));
    assert!(run(&["storage", "compare", "--store", "store"]).contains("\"whole_files\": 1"));
    assert!(run(&archive).contains("\"pack_bytes\": 0"));
    assert!(run(&["storage", "catalog", "--store", "store"]).contains(member));
    run(&["storage", "verify", "--store", "store"]);
    run(&[
        "storage",
        "restore",
        "--store",
        "store",
        "--member",
        member,
        "--destination",
        "restored",
    ]);
    assert_eq!(
        fs::read(root.join("restored").join(member)).unwrap(),
        original
    );
    run(&[
        "history",
        "backup",
        "--home",
        path,
        "--output",
        root.join("legacy").to_str().unwrap(),
        "--scratch-mib",
        "1",
        "--output-mib",
        "1",
        "--part-mib",
        "1",
    ]);
    let runs: Vec<_> = fs::read_dir(root.join("legacy"))
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.join("manifest.json").is_file())
        .collect();
    assert_eq!(runs.len(), 1);
    let run_id = runs[0].to_str().unwrap();
    run(&["history", "verify", "--run", run_id]);
    run(&[
        "history",
        "restore-plan",
        "--run",
        run_id,
        "--member",
        member,
    ]);
    run(&[
        "history",
        "extract",
        "--run",
        run_id,
        "--member",
        member,
        "--destination",
        root.join("legacy-restored").to_str().unwrap(),
    ]);
    assert_eq!(
        fs::read(root.join("legacy-restored").join(member)).unwrap(),
        original
    );
    assert_eq!(fs::read(home.join(member)).unwrap(), original);
}
