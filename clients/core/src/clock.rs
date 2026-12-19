//! One process-wide clock, for timestamps that cross threads.
//!
//! A UI event is marked on its UIA callback thread and read on the capture
//! thread, so its time cannot be an `Instant` held in a struct: only
//! differences of this clock are meaningful, and any thread can read them.
//! Milliseconds since the Unix epoch keep the value far from zero even in a
//! short-lived process; a wall-clock step shows up as a clamped age, never a
//! panic.

use std::time::{SystemTime, UNIX_EPOCH};

/// Milliseconds on the wall clock. Only differences between two reads matter.
pub fn process_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_clock_is_shared_and_moves_forward() {
        let a = process_ms();
        std::thread::sleep(std::time::Duration::from_millis(2));
        assert!(process_ms() >= a);
        assert!(a > 1_000_000_000_000, "a real wall-clock millisecond count");
    }
}
