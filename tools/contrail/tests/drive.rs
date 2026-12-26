//! Real packaged CLI, real encryption, disposable private transport.
#![cfg(unix)]

#[test]
fn encrypted_drive_roundtrip() {
    let python = std::env::var_os("CONTRAIL_HISTORY_PYTHON").unwrap_or_else(|| "python3".into());
    let status = std::process::Command::new(python)
        .args([
            "-I",
            "-B",
            "-c",
            include_str!("drive_fixture.py"),
            env!("CARGO_BIN_EXE_contrail"),
        ])
        .status()
        .expect("launch offline Drive fixture");
    assert!(status.success());
}

#[test]
fn google_api_roundtrip_with_disposable_transport() {
    let python = std::env::var_os("CONTRAIL_HISTORY_PYTHON").unwrap_or_else(|| "python3".into());
    let status = std::process::Command::new(python)
        .args([
            "-I",
            "-B",
            "-c",
            include_str!("drive_google.py"),
            env!("CARGO_BIN_EXE_contrail"),
            env!("CARGO_MANIFEST_DIR"),
        ])
        .status()
        .expect("launch isolated Google HTTP fixture");
    assert!(status.success());
}
