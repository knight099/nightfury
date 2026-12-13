//! One timeline for every observation on the box, and across boxes.
//!
//! Rules that fuse audio, video and sensors (`fuse: {within_ms}`) and journeys
//! across boxes need timestamps from the same clock. Sources, best first:
//! - **ptp**: `PTP_DEVICE` (e.g. `/dev/ptp0`) is a PTP hardware clock that
//!   `ptp4l` disciplines to the site's grandmaster; its offset from the
//!   system clock is read directly (Linux).
//! - **backend**: NTP-style exchange with `GET /internal/time` (t0 send, t1/t2
//!   server, t3 receive); the sample with the smallest round trip of the
//!   last 8 wins, uncertainty = rtt / 2.
//! - **system**: no correction.
//! `now_ms()` = system clock + offset. The heartbeat reports `clock`.

use std::collections::VecDeque;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};

pub fn system_ms() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64() * 1000.0).unwrap_or(0.0)
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Sample {
    pub offset_ms: f64,
    pub rtt_ms: f64,
}

/// NTP offset and delay from the four timestamps.
pub fn ntp_sample(t0: f64, t1: f64, t2: f64, t3: f64) -> Sample {
    Sample { offset_ms: ((t1 - t0) + (t2 - t3)) / 2.0, rtt_ms: ((t3 - t0) - (t2 - t1)).max(0.0) }
}

#[derive(Default)]
struct State {
    source: &'static str,
    offset_ms: f64,
    uncertainty_ms: f64,
    samples: VecDeque<Sample>,
    ptp_error: Option<String>,
}

pub struct Clock {
    state: Mutex<State>,
    ptp_device: String,
}

impl Clock {
    pub fn new(ptp_device: &str) -> Clock {
        Clock { state: Mutex::new(State { source: "system", ..Default::default() }), ptp_device: ptp_device.to_string() }
    }

    pub fn now_ms(&self) -> f64 {
        system_ms() + self.state.lock().unwrap().offset_ms
    }

    pub fn now_ms_i64(&self) -> i64 {
        self.now_ms() as i64
    }

    /// Fold in one backend exchange; keeps the best of the last 8.
    pub fn add_sample(&self, s: Sample) {
        let mut st = self.state.lock().unwrap();
        if st.source == "ptp" {
            return;
        }
        st.samples.push_back(s);
        while st.samples.len() > 8 {
            st.samples.pop_front();
        }
        let best = st.samples.iter().copied().min_by(|a, b| a.rtt_ms.total_cmp(&b.rtt_ms)).unwrap_or(s);
        st.offset_ms = best.offset_ms;
        st.uncertainty_ms = best.rtt_ms / 2.0;
        st.source = "backend";
    }

    /// Read the PTP hardware clock's offset from the system clock. True when used.
    pub fn refresh_ptp(&self) -> bool {
        if self.ptp_device.is_empty() {
            return false;
        }
        match phc_offset_ms(&self.ptp_device) {
            Ok((off, unc)) => {
                let mut st = self.state.lock().unwrap();
                st.source = "ptp";
                st.offset_ms = off;
                st.uncertainty_ms = unc;
                st.ptp_error = None;
                true
            }
            Err(e) => {
                let mut st = self.state.lock().unwrap();
                if st.source == "ptp" {
                    st.source = "system";
                    st.offset_ms = 0.0;
                }
                st.ptp_error = Some(e);
                false
            }
        }
    }

    pub fn status(&self) -> Value {
        let st = self.state.lock().unwrap();
        json!({"source": st.source, "offset_ms": (st.offset_ms * 10.0).round() / 10.0,
               "uncertainty_ms": (st.uncertainty_ms * 10.0).round() / 10.0, "ptp_error": st.ptp_error})
    }
}

/// PHC time minus system time, bracketed by two system reads (the bracket
/// width is the uncertainty).
#[cfg(target_os = "linux")]
pub fn phc_offset_ms(device: &str) -> Result<(f64, f64), String> {
    use std::os::fd::AsRawFd;
    let f = std::fs::File::open(device).map_err(|e| format!("{device}: {e}"))?;
    // FD_TO_CLOCKID(fd) = (~fd << 3) | 3 (CLOCKFD)
    let clk: libc::clockid_t = ((!f.as_raw_fd()) << 3) | 3;
    let read = |id: libc::clockid_t| -> Result<f64, String> {
        let mut ts = libc::timespec { tv_sec: 0, tv_nsec: 0 };
        // SAFETY: valid pointer to a timespec on the stack.
        let r = unsafe { libc::clock_gettime(id, &mut ts) };
        if r != 0 {
            return Err(format!("clock_gettime failed: {}", std::io::Error::last_os_error()));
        }
        Ok(ts.tv_sec as f64 * 1000.0 + ts.tv_nsec as f64 / 1e6)
    };
    let a = read(libc::CLOCK_REALTIME)?;
    let p = read(clk)?;
    let b = read(libc::CLOCK_REALTIME)?;
    // PHCs run TAI under ptp4l by default; `PTP_UTC_OFFSET_S` (37) converts.
    let tai = std::env::var("PTP_UTC_OFFSET_S").ok().and_then(|v| v.parse::<f64>().ok()).unwrap_or(37.0);
    Ok((p - tai * 1000.0 - (a + b) / 2.0, (b - a) / 2.0))
}

#[cfg(not(target_os = "linux"))]
pub fn phc_offset_ms(_device: &str) -> Result<(f64, f64), String> {
    Err("PTP hardware clocks are read on Linux only".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ntp_math_and_best_sample() {
        // Server 100 ms ahead, 20 ms each way, 5 ms in the server.
        let s = ntp_sample(1000.0, 1120.0, 1125.0, 1045.0);
        assert!((s.offset_ms - 100.0).abs() < 1e-9);
        assert!((s.rtt_ms - 40.0).abs() < 1e-9);
        let c = Clock::new("");
        assert_eq!(c.status()["source"], "system");
        c.add_sample(Sample { offset_ms: 90.0, rtt_ms: 300.0 });
        c.add_sample(s);
        c.add_sample(Sample { offset_ms: 50.0, rtt_ms: 200.0 });
        let st = c.status();
        assert_eq!(st["source"], "backend");
        assert_eq!(st["offset_ms"], 100.0);
        assert_eq!(st["uncertainty_ms"], 20.0);
        assert!((c.now_ms() - system_ms() - 100.0).abs() < 50.0);
        assert!(!c.refresh_ptp());
    }

    #[test]
    fn missing_ptp_device_falls_back() {
        let c = Clock::new("/dev/does-not-exist");
        assert!(!c.refresh_ptp());
        assert_eq!(c.status()["source"], "system");
        assert!(c.status()["ptp_error"].as_str().unwrap().contains("does-not-exist"));
    }
}
