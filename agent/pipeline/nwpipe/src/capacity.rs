//! How many cameras this box can run, and whole-box load (`capacity.py`).

use serde_json::{json, Value};

pub const CAMERAS_PER_CORE: usize = 3;
pub const MB_PER_CAMERA: i64 = 350;
pub const RESERVED_MB: i64 = 1024;
pub const MIN_CAPACITY: usize = 1;
pub const HYSTERESIS_SAMPLES: u32 = 5;
pub const SATURATION_RATIO: f64 = 0.75;

fn cpu_count() -> usize {
    std::thread::available_parallelism().map(|n| n.get()).unwrap_or(1)
}

fn meminfo() -> Option<std::collections::HashMap<String, i64>> {
    let text = std::fs::read_to_string("/proc/meminfo").ok()?;
    Some(
        text.lines()
            .filter_map(|l| {
                let (k, v) = l.split_once(':')?;
                Some((k.to_string(), v.split_whitespace().next()?.parse().ok()?))
            })
            .collect(),
    )
}

pub fn declared_capacity(ceiling: usize) -> usize {
    declared_from(cpu_count(), meminfo().and_then(|m| m.get("MemAvailable").map(|k| k / 1024)), ceiling)
}

pub fn declared_from(cores: usize, available_mb: Option<i64>, ceiling: usize) -> usize {
    let by_cpu = cores * CAMERAS_PER_CORE;
    let by_mem = match available_mb {
        None => by_cpu,
        Some(mb) => (((mb - RESERVED_MB) / MB_PER_CAMERA).max(MIN_CAPACITY as i64)) as usize,
    };
    let cap = by_cpu.min(by_mem).min(ceiling).max(MIN_CAPACITY);
    log::info!("declared capacity={cap} (cpu={cores} cores -> {by_cpu}, mem={available_mb:?} MB -> {by_mem}, ceiling={ceiling})");
    cap
}

pub struct Capacity {
    pub ceiling: usize,
    pub capacity: usize,
    pub source: &'static str,
    over: u32,
    under: u32,
}

impl Capacity {
    pub fn new(ceiling: usize) -> Capacity {
        Capacity::with(ceiling, declared_capacity(ceiling))
    }

    pub fn with(ceiling: usize, capacity: usize) -> Capacity {
        Capacity { ceiling, capacity, source: "declared", over: 0, under: 0 }
    }

    pub fn observe(&mut self, active: usize, util: f64) {
        if active == 0 {
            return;
        }
        if util > SATURATION_RATIO {
            self.over += 1;
            self.under = 0;
        } else if util < SATURATION_RATIO / 2.0 && active >= self.capacity {
            self.under += 1;
            self.over = 0;
        } else {
            self.over = 0;
            self.under = 0;
        }
        if self.over >= HYSTERESIS_SAMPLES {
            let mut n = ((active as f64 * SATURATION_RATIO / util.max(0.01)) as usize).max(MIN_CAPACITY);
            n = n.min(self.capacity.saturating_sub(1)).min(self.ceiling);
            self.set(n.max(MIN_CAPACITY));
            self.over = 0;
        } else if self.under >= HYSTERESIS_SAMPLES {
            self.set((self.capacity + 1).min(self.ceiling));
            self.under = 0;
        }
    }

    fn set(&mut self, c: usize) {
        if c == self.capacity {
            return;
        }
        log::info!("capacity revised {} -> {c} (measured)", self.capacity);
        self.capacity = c;
        self.source = "measured";
    }

    pub fn load_state(&self, active: usize, rejected: usize) -> (&'static str, Option<String>) {
        if rejected > 0 {
            return ("over_capacity", Some(format!("{rejected} camera(s) could not be started — capacity is {}", self.capacity)));
        }
        if active > self.capacity {
            return (
                "degraded",
                Some(format!("running {active} cameras above capacity {}; sampling rates reduced across all cameras", self.capacity)),
            );
        }
        ("ok", None)
    }
}

/// Whole-box CPU% since the previous reading, and memory, from /proc.
#[derive(Default)]
pub struct SystemLoad {
    last: Option<(u64, u64)>,
}

impl SystemLoad {
    fn cpu_times() -> Option<(u64, u64)> {
        let text = std::fs::read_to_string("/proc/stat").ok()?;
        let fields: Vec<u64> = text.lines().next()?.split_whitespace().skip(1).filter_map(|x| x.parse().ok()).collect();
        if fields.len() < 4 {
            return None;
        }
        let idle = fields[3] + fields.get(4).copied().unwrap_or(0);
        Some((fields.iter().sum(), idle))
    }

    pub fn read(&mut self) -> Option<Value> {
        let times = Self::cpu_times()?;
        let m = meminfo()?;
        let (total, avail) = (*m.get("MemTotal")?, *m.get("MemAvailable")?);
        let last = self.last.replace(times);
        let last = last?;
        if times.0 <= last.0 {
            return None;
        }
        let span = (times.0 - last.0) as f64;
        let busy = span - (times.1 - last.1) as f64;
        let cpu = (100.0 * busy / span).clamp(0.0, 100.0);
        Some(json!({
            "cpu_percent": (cpu * 10.0).round() / 10.0,
            "memory_used_mb": (total - avail) / 1024,
            "memory_total_mb": total / 1024,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn declared() {
        assert_eq!(declared_from(4, Some(8000), 100), 12);
        assert_eq!(declared_from(4, Some(1500), 100), 1);
        assert_eq!(declared_from(4, None, 5), 5);
    }

    #[test]
    fn sheds_after_hysteresis_and_grows() {
        let mut c = Capacity::with(20, 10);
        for _ in 0..4 {
            c.observe(10, 1.5);
        }
        assert_eq!(c.capacity, 10);
        c.observe(10, 1.5);
        assert_eq!(c.capacity, 5);
        assert_eq!(c.source, "measured");
        for _ in 0..5 {
            c.observe(5, 0.1);
        }
        assert_eq!(c.capacity, 6);
        assert_eq!(c.load_state(7, 0).0, "degraded");
        assert_eq!(c.load_state(3, 1).0, "over_capacity");
    }
}
