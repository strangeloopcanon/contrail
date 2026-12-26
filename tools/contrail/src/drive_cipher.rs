//! Internal pipe between the embedded history engine and RustCrypto.
//! No key, plaintext or Drive token appears in a command argument.
use anyhow::{Result, bail, ensure};
use chacha20poly1305::{
    KeyInit, XChaCha20Poly1305, XNonce,
    aead::{AeadCore, AeadInPlace, OsRng},
};
use std::ffi::OsString;
use std::io::{self, Read, Write};
use zeroize::Zeroizing;

const MAX_PLAIN: usize = 96 * 1024 * 1024;
const NONCE: usize = 24;
const TAG: usize = 16;

pub(super) fn run(args: &[OsString]) -> Result<()> {
    ensure!(args.len() == 2, "invalid internal cipher request");
    let op = args[0].to_str().unwrap_or_default();
    let name = args[1].to_str().unwrap_or_default();
    let mut input = io::stdin().lock();
    let mut key = Zeroizing::new([0u8; 32]);
    input.read_exact(&mut *key)?;
    let mut data = Zeroizing::new(Vec::new());
    input
        .take((MAX_PLAIN + NONCE + TAG + 1) as u64)
        .read_to_end(&mut data)?;
    apply(op, name, &key, &mut data, io::stdout().lock())
}

fn apply(
    op: &str,
    name: &str,
    key: &[u8; 32],
    data: &mut Vec<u8>,
    mut out: impl Write,
) -> Result<()> {
    ensure!(
        !name.is_empty()
            && name.len() <= 128
            && name
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"-._".contains(&c)),
        "invalid object name"
    );
    let cipher = XChaCha20Poly1305::new(key.into());
    let context = format!("contrail-drive-v1/{name}");
    let aad = context.as_bytes();
    match op {
        "seal" => {
            ensure!(data.len() <= MAX_PLAIN, "oversized plaintext");
            let nonce = XChaCha20Poly1305::generate_nonce(&mut OsRng);
            cipher
                .encrypt_in_place(&nonce, aad, data)
                .map_err(|_| anyhow::anyhow!("encryption failed"))?;
            out.write_all(&nonce)?;
            out.write_all(data)?;
        }
        "open" => {
            ensure!(
                (NONCE + TAG..=MAX_PLAIN + NONCE + TAG).contains(&data.len()),
                "invalid ciphertext length"
            );
            let (prefix, rest) = data.split_at_mut(NONCE);
            let (body, tag) = rest.split_at_mut(rest.len() - TAG);
            cipher
                .decrypt_in_place_detached(
                    XNonce::from_slice(prefix),
                    aad,
                    body,
                    chacha20poly1305::Tag::from_slice(tag),
                )
                .map_err(|_| anyhow::anyhow!("authentication failed"))?;
            out.write_all(body)?;
        }
        _ => bail!("unknown cipher operation"),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn object_name_key_and_every_byte_are_authenticated() {
        let key = [42u8; 32];
        for message in [&b""[..], b"history"] {
            let seal = || {
                let mut sealed = Vec::new();
                apply("seal", "sample", &key, &mut message.to_vec(), &mut sealed).unwrap();
                sealed
            };
            let first = seal();
            assert_ne!(first, seal());
            assert_eq!(first.len(), message.len() + 40);
            let mut clear = Vec::new();
            apply("open", "sample", &key, &mut first.clone(), &mut clear).unwrap();
            assert_eq!(clear, message);
            let mut sink = Vec::new();
            assert!(apply("open", "other", &key, &mut first.clone(), &mut sink).is_err());
            assert!(apply("open", "sample", &[3; 32], &mut first.clone(), &mut sink).is_err());
            for i in 0..first.len() {
                let mut bad = first.clone();
                bad[i] ^= 1;
                assert!(apply("open", "sample", &key, &mut bad, &mut sink).is_err());
                assert!(
                    apply("open", "sample", &key, &mut first[..i].to_vec(), &mut sink).is_err()
                );
            }
            assert!(sink.is_empty());
        }
    }
}
