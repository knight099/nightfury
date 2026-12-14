//! Keep a customer's own PC awake while the node runs (AGENT_PREVENT_SLEEP=off
//! allows sleep) and tell the dashboard when it slept anyway: `asleep`
//! (logind PrepareForSleep on Linux), `awake` with how long (wall clock
//! jumped past the monotonic clock, every OS), `off` on shutdown.

use std::time::{Duration, Instant, SystemTime};

use serde_json::{json, Value};

pub type Send = std::sync::Arc<dyn Fn(Value) + std::marker::Send + Sync>;

fn rfc3339(t: SystemTime) -> String {
    chrono::DateTime::<chrono::Utc>::from(t).format("%Y-%m-%dT%H:%M:%SZ").to_string()
}

/// How long the machine slept between two readings: wall time that passed
/// beyond monotonic time.
pub fn sleep_gap(wall: Duration, mono: Duration) -> Duration {
    wall.saturating_sub(mono)
}

pub fn awake_notice(slept: Duration, now: SystemTime) -> Value {
    json!({"type": "power", "state": "awake", "at": rfc3339(now), "slept_seconds": slept.as_secs(), "slept_from": rfc3339(now - slept)})
}

/// Hold a sleep inhibitor; dropping the child releases it.
pub fn inhibit() -> Result<Option<std::process::Child>, String> {
    #[cfg(target_os = "linux")]
    {
        let c = std::process::Command::new("systemd-inhibit")
            .args(["--what=sleep:idle", "--who=Nightwatch agent", "--why=Watching cameras", "--mode=block", "sleep", "infinity"])
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn();
        let mut c = c.map_err(|e| format!("systemd-inhibit: {e}"))?;
        std::thread::sleep(Duration::from_millis(300));
        if let Ok(Some(st)) = c.try_wait() {
            return Err(format!("systemd-inhibit exited: {st}"));
        }
        Ok(Some(c))
    }
    #[cfg(target_os = "macos")]
    {
        let mut c = std::process::Command::new("caffeinate").args(["-i", "-s", "-w", &std::process::id().to_string()]).spawn().map_err(|e| format!("caffeinate: {e}"))?;
        std::thread::sleep(Duration::from_millis(300));
        if let Ok(Some(st)) = c.try_wait() {
            return Err(format!("caffeinate exited: {st}"));
        }
        Ok(Some(c))
    }
    #[cfg(windows)]
    {
        #[link(name = "kernel32")]
        extern "system" {
            fn SetThreadExecutionState(flags: u32) -> u32;
        }
        // ES_CONTINUOUS | ES_SYSTEM_REQUIRED, from a thread that lives as long as the process.
        std::thread::spawn(|| {
            unsafe { SetThreadExecutionState(0x8000_0000 | 0x0000_0001) };
            loop {
                std::thread::park();
            }
        });
        Ok(None)
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos", windows)))]
    Err("no sleep inhibitor on this OS".into())
}

#[cfg(target_os = "linux")]
async fn watch_logind(send: Send) {
    use futures::StreamExt;
    let Ok(conn) = zbus::Connection::system().await else {
        log::debug!("no system bus; sleep notices off");
        return;
    };
    let Ok(proxy) = zbus::Proxy::new(&conn, "org.freedesktop.login1", "/org/freedesktop/login1", "org.freedesktop.login1.Manager").await else { return };
    let take = || async {
        proxy.call::<_, _, zbus::zvariant::OwnedFd>("Inhibit", &("sleep", "Nightwatch agent", "Telling the dashboard", "delay")).await.ok()
    };
    let mut lock = take().await;
    let Ok(mut sigs) = proxy.receive_signal("PrepareForSleep").await else { return };
    while let Some(m) = sigs.next().await {
        let Ok(before) = m.body().deserialize::<bool>() else { continue };
        if before {
            send(json!({"type": "power", "state": "asleep", "at": rfc3339(SystemTime::now())}));
            tokio::time::sleep(Duration::from_secs(1)).await; // let the notice go out
            drop(lock.take());
        } else {
            lock = take().await;
        }
    }
}

pub async fn run(prevent: bool, send: Send, mut shutdown: tokio::sync::watch::Receiver<bool>) {
    let _guard = if prevent {
        match inhibit() {
            Ok(g) => {
                log::info!("keeping this computer awake while the agent runs (AGENT_PREVENT_SLEEP=off to allow sleep)");
                g
            }
            Err(e) => {
                log::warn!("could not keep this computer awake; cameras go unwatched while it sleeps: {e}");
                None
            }
        }
    } else {
        None
    };
    #[cfg(target_os = "linux")]
    let w = tokio::spawn(watch_logind(send.clone()));
    let (mut wall, mut mono) = (SystemTime::now(), Instant::now());
    let mut tick = tokio::time::interval(Duration::from_secs(5));
    loop {
        tokio::select! {
            _ = tick.tick() => {}
            _ = shutdown.changed() => break,
        }
        let (w2, m2) = (SystemTime::now(), Instant::now());
        let gap = sleep_gap(w2.duration_since(wall).unwrap_or_default(), m2 - mono);
        if gap >= Duration::from_secs(30) {
            log::info!("computer was asleep for {gap:?}; cameras were not watched");
            send(awake_notice(gap, w2));
        }
        (wall, mono) = (w2, m2);
    }
    #[cfg(target_os = "linux")]
    w.abort();
    send(json!({"type": "power", "state": "off", "at": rfc3339(SystemTime::now())}));
    if let Some(mut c) = _guard {
        let _ = c.kill();
        let _ = c.wait();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gaps_and_notices() {
        assert_eq!(sleep_gap(Duration::from_secs(100), Duration::from_secs(5)), Duration::from_secs(95));
        assert_eq!(sleep_gap(Duration::from_secs(5), Duration::from_secs(6)), Duration::ZERO);
        let n = awake_notice(Duration::from_secs(60), SystemTime::UNIX_EPOCH + Duration::from_secs(3600));
        assert_eq!(n["slept_seconds"], 60);
        assert_eq!(n["slept_from"], "1970-01-01T00:59:00Z");
    }
}
