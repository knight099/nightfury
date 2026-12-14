//! Choose and supervise the detection pipeline (Go `internal/pipeline`):
//! nwpipe (`<pipeline>/bin/nwpipe`, or AGENT_NWPIPE) or the Python sidecar
//! (`<pipeline>/.venv/bin/python3 main.py`), restarted with backoff.

use std::path::{Path, PathBuf};
use std::time::Duration;

#[derive(Debug, Clone, PartialEq)]
pub struct Choice {
    pub kind: &'static str,
    pub command: PathBuf,
    pub args: Vec<String>,
}

pub fn nwpipe_path(dir: &str, over: &str) -> PathBuf {
    if !over.is_empty() {
        return PathBuf::from(over);
    }
    Path::new(dir).join("bin").join(if cfg!(windows) { "nwpipe.exe" } else { "nwpipe" })
}

pub fn venv_python(dir: &str) -> PathBuf {
    if cfg!(windows) {
        Path::new(dir).join(".venv").join("Scripts").join("python.exe")
    } else {
        Path::new(dir).join(".venv").join("bin").join("python3")
    }
}

fn executable(p: &Path) -> bool {
    let Ok(m) = std::fs::metadata(p) else { return false };
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        m.is_file() && m.permissions().mode() & 0o111 != 0
    }
    #[cfg(not(unix))]
    m.is_file()
}

/// (choice, note) or None when no pipeline is installed.
pub fn choose(mode: &str, dir: &str, nwpipe: &Path, python: &Path) -> Option<(Choice, String)> {
    let rust = Choice { kind: "rust", command: nwpipe.to_path_buf(), args: vec![] };
    let py = Choice { kind: "python", command: python.to_path_buf(), args: vec!["main.py".into()] };
    let have_rust = executable(nwpipe);
    let have_py = Path::new(dir).join("main.py").is_file() && executable(python);
    match mode.trim().to_ascii_lowercase().as_str() {
        "python" if have_py => Some((py, String::new())),
        "python" if have_rust => Some((rust, format!("AGENT_PIPELINE=python but {} is missing; running {}", python.display(), nwpipe.display()))),
        "rust" if have_rust => Some((rust, String::new())),
        "rust" if have_py => Some((py, format!("AGENT_PIPELINE=rust but {} is missing; running the Python pipeline", nwpipe.display()))),
        "python" | "rust" => None,
        _ if have_rust => Some((rust, String::new())),
        _ if have_py => Some((py, String::new())),
        _ => None,
    }
}

pub async fn supervise(c: Choice, dir: String, env: Vec<(String, String)>, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let mut backoff = Duration::from_secs(1);
    loop {
        let child = tokio::process::Command::new(&c.command).args(&c.args).current_dir(&dir).envs(env.iter().cloned()).kill_on_drop(true).spawn();
        let res = match child {
            Ok(mut ch) => {
                tokio::select! {
                    r = ch.wait() => r.map(|s| s.to_string()).map_err(|e| e.to_string()),
                    _ = shutdown.changed() => {
                        #[cfg(unix)]
                        if let Some(pid) = ch.id() {
                            unsafe { libc::kill(pid as i32, libc::SIGTERM) };
                        }
                        let _ = tokio::time::timeout(Duration::from_secs(10), ch.wait()).await;
                        let _ = ch.kill().await;
                        return;
                    }
                }
            }
            Err(e) => Err(e.to_string()),
        };
        log::warn!("pipeline sidecar exited ({}), restarting in {backoff:?}", res.unwrap_or_else(|e| e));
        tokio::select! {
            _ = tokio::time::sleep(backoff) => {}
            _ = shutdown.changed() => return,
        }
        backoff = (backoff * 2).min(Duration::from_secs(30));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn touch(p: &Path, exec: bool) {
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(p, "x").unwrap();
        #[cfg(unix)]
        if exec {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(p, std::fs::Permissions::from_mode(0o755)).unwrap();
        }
    }

    #[test]
    fn chooses_like_the_go_agent() {
        let d = tempfile::tempdir().unwrap();
        let dir = d.path().to_str().unwrap();
        let (nw, py) = (nwpipe_path(dir, ""), venv_python(dir));
        assert!(choose("auto", dir, &nw, &py).is_none());
        touch(&d.path().join("main.py"), false);
        touch(&py, true);
        assert_eq!(choose("auto", dir, &nw, &py).unwrap().0.kind, "python");
        let (c, note) = choose("rust", dir, &nw, &py).unwrap();
        assert!(c.kind == "python" && !note.is_empty());
        touch(&nw, true);
        assert_eq!(choose("auto", dir, &nw, &py).unwrap().0.command, nw);
        assert_eq!(choose("python", dir, &nw, &py).unwrap().0.kind, "python");
        assert_eq!(nwpipe_path(dir, "/x/nwpipe"), PathBuf::from("/x/nwpipe"));
    }
}
