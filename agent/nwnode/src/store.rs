//! On-disk identity, same files as the Go agent so a box can switch either
//! way without re-pairing: `token.json`, `device_id`, `agent.key(.pub)`.

use std::path::{Path, PathBuf};

use base64::Engine;
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct Token {
    #[serde(default)]
    pub device_token: String,
    #[serde(default)]
    pub relay_url: String,
    #[serde(default)]
    pub org_id: String,
    #[serde(default)]
    pub agent_id: String,
}

pub struct Store {
    dir: PathBuf,
}

fn write_private(path: &Path, data: &[u8]) -> std::io::Result<()> {
    #[cfg(unix)]
    {
        use std::io::Write;
        use std::os::unix::fs::OpenOptionsExt;
        let mut f = std::fs::OpenOptions::new().write(true).create(true).truncate(true).mode(0o600).open(path)?;
        f.write_all(data)
    }
    #[cfg(not(unix))]
    std::fs::write(path, data)
}

impl Store {
    pub fn new(dir: &str) -> Store {
        let _ = std::fs::create_dir_all(dir);
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let _ = std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o700));
        }
        Store { dir: PathBuf::from(dir) }
    }

    #[allow(dead_code)] // used by tests
    pub fn dir(&self) -> &Path {
        &self.dir
    }

    fn token_path(&self) -> PathBuf {
        self.dir.join("token.json")
    }

    pub fn exists(&self) -> bool {
        self.token_path().exists()
    }

    pub fn save(&self, t: &Token) -> std::io::Result<()> {
        write_private(&self.token_path(), &serde_json::to_vec(t)?)
    }

    pub fn load(&self) -> Result<Token, String> {
        let b = std::fs::read(self.token_path()).map_err(|_| "not paired yet".to_string())?;
        serde_json::from_slice(&b).map_err(|e| e.to_string())
    }

    pub fn device_id(&self) -> String {
        let p = self.dir.join("device_id");
        if let Ok(s) = std::fs::read_to_string(&p) {
            if !s.trim().is_empty() {
                return s.trim().to_string();
            }
        }
        let id = uuid::Uuid::new_v4().to_string();
        let _ = write_private(&p, id.as_bytes());
        id
    }

    /// Base64 ed25519 public key, generated (and the private key kept
    /// beside it, 0600) on first run. The private key file holds the 64-byte
    /// Go form (seed || public).
    pub fn pubkey(&self) -> String {
        let pubp = self.dir.join("agent.key.pub");
        if let Ok(s) = std::fs::read_to_string(&pubp) {
            return s.trim().to_string();
        }
        let sk = ed25519_dalek::SigningKey::generate(&mut rand::rngs::OsRng);
        let pk = sk.verifying_key();
        let _ = write_private(&self.dir.join("agent.key"), &sk.to_keypair_bytes());
        let b64 = base64::engine::general_purpose::STANDARD.encode(pk.as_bytes());
        let _ = std::fs::write(&pubp, &b64);
        b64
    }
}

/// /etc/machine-id, else a digest of hostname and the first MAC address.
pub fn machine_id() -> String {
    if let Ok(s) = std::fs::read_to_string("/etc/machine-id") {
        if !s.trim().is_empty() {
            return s.trim().to_string();
        }
    }
    let host = std::fs::read_to_string("/etc/hostname").map(|s| s.trim().to_string()).or_else(|_| std::env::var("COMPUTERNAME")).or_else(|_| std::env::var("HOSTNAME")).unwrap_or_default();
    let mut mac = String::new();
    if let Ok(rd) = std::fs::read_dir("/sys/class/net") {
        let mut names: Vec<_> = rd.flatten().map(|e| e.file_name().to_string_lossy().to_string()).filter(|n| n != "lo").collect();
        names.sort();
        for n in names {
            if let Ok(a) = std::fs::read_to_string(format!("/sys/class/net/{n}/address")) {
                if !a.trim().is_empty() && a.trim() != "00:00:00:00:00:00" {
                    mac = a.trim().to_string();
                    break;
                }
            }
        }
    }
    use sha2::Digest;
    hex::encode(sha2::Sha256::digest(format!("{host}|{mac}")))[..32].to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn identity_files_persist() {
        let d = tempfile::tempdir().unwrap();
        let s = Store::new(d.path().to_str().unwrap());
        assert!(!s.exists() && s.load().is_err());
        let t = Token { device_token: "tok".into(), org_id: "o".into(), agent_id: "a".into(), ..Default::default() };
        s.save(&t).unwrap();
        assert_eq!(s.load().unwrap(), t);
        let id = s.device_id();
        assert_eq!(s.device_id(), id);
        let pk = s.pubkey();
        assert_eq!(s.pubkey(), pk);
        assert_eq!(base64::engine::general_purpose::STANDARD.decode(&pk).unwrap().len(), 32);
        assert_eq!(std::fs::read(d.path().join("agent.key")).unwrap().len(), 64);
        assert_eq!(machine_id().len() >= 32, true);
    }
}
