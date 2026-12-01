//! Bounded retry policy with full-jitter exponential backoff.

use std::collections::HashSet;
use std::time::{Duration, Instant};

const BASE_DELAY_MS: f64 = 100.0;
const MAX_DELAY_MS: f64 = 2_000.0;

#[derive(Debug, Clone)]
pub struct RetryPolicy {
    pub attempts: u32,
    pub on_status: HashSet<u16>,
    pub methods: HashSet<String>,
}

impl Default for RetryPolicy {
    fn default() -> Self {
        Self {
            attempts: 1,
            on_status: [502, 503, 504].into_iter().collect(),
            methods: ["GET", "HEAD", "OPTIONS", "PUT", "DELETE"]
                .into_iter()
                .map(str::to_owned)
                .collect(),
        }
    }
}

impl RetryPolicy {
    pub fn should_retry_method(&self, method: &str) -> bool {
        self.attempts > 1 && self.methods.contains(&method.to_ascii_uppercase())
    }

    pub fn should_retry_status(&self, status: u16) -> bool {
        self.on_status.contains(&status)
    }
}

pub fn next_delay(attempt: u32, deadline: Instant) -> Option<Duration> {
    let now = Instant::now();
    if now >= deadline {
        return None;
    }
    let cap_ms = (BASE_DELAY_MS * 2.0_f64.powi(attempt as i32)).min(MAX_DELAY_MS);
    let jitter = random_unit();
    let delay = Duration::from_secs_f64((cap_ms * jitter) / 1000.0);
    let remaining = deadline.saturating_duration_since(now);
    Some(delay.min(remaining))
}

fn random_unit() -> f64 {
    let mut buf = [0u8; 8];
    if getrandom::fill(&mut buf).is_err() {
        return 0.5;
    }
    let val = u64::from_le_bytes(buf) >> 11;
    (val as f64) / ((1u64 << 53) as f64)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn delay_is_bounded_by_cap_and_deadline() {
        let deadline = Instant::now() + Duration::from_millis(50);
        let delay = next_delay(4, deadline).expect("before deadline");
        assert!(delay <= Duration::from_millis(50));
        let expired = Instant::now() - Duration::from_millis(1);
        assert!(next_delay(0, expired).is_none());
    }
}
