use crate::{
    config,
    error::{ApiError, ApiResult},
};
use pingora::proxy::Session;
use std::{
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, TryAcquireError};
use tokio_util::sync::CancellationToken;

pub struct Pool {
    active: Arc<Semaphore>,
    waiting: Arc<Semaphore>,
    wait: Duration,
    pub queued: Arc<AtomicUsize>,
}
struct QueueCount(Arc<AtomicUsize>);
impl Drop for QueueCount {
    fn drop(&mut self) {
        self.0.fetch_sub(1, Ordering::Relaxed);
    }
}
impl Pool {
    pub fn new(cfg: &config::Pool) -> Self {
        Self {
            active: Arc::new(Semaphore::new(cfg.max_in_flight)),
            waiting: Arc::new(Semaphore::new(cfg.max_queued)),
            wait: Duration::from_millis(cfg.max_wait_ms),
            queued: Arc::new(AtomicUsize::new(0)),
        }
    }
    fn try_acquire(&self) -> Result<OwnedSemaphorePermit, TryAcquireError> {
        self.active.clone().try_acquire_owned()
    }
    /// v0.1 queues bodyless HTTP requests only. Body-bearing requests are never
    /// secretly buffered: they either obtain an immediate permit or receive 503.
    pub async fn acquire(
        &self,
        session: &mut Session,
        queue: bool,
        session_exp: Option<i64>,
        shutdown: &CancellationToken,
    ) -> ApiResult<(OwnedSemaphorePermit, u64)> {
        if let Ok(permit) = self.try_acquire() {
            return Ok((permit, 0));
        }
        if !queue || !session.is_body_empty() || session.is_upgrade_req() {
            return Err(ApiError::retry(503, "concurrency_limit", 1));
        }
        let _waiting = self
            .waiting
            .clone()
            .try_acquire_owned()
            .map_err(|_| ApiError::retry(503, "queue_full", 1))?;
        self.queued.fetch_add(1, Ordering::Relaxed);
        let _count = QueueCount(self.queued.clone());
        let start = Instant::now();
        let expiry_wait = session_exp
            .map(|e| Duration::from_secs((e - chrono::Utc::now().timestamp()).max(0) as u64))
            .unwrap_or(self.wait);
        let timeout = self.wait.min(expiry_wait);
        let acquisition = self.active.clone().acquire_owned();
        tokio::pin!(acquisition);
        // Pingora monitors downstream EOF without reading a body in this mode.
        let permit = tokio::select! {
            biased;
            _ = shutdown.cancelled() => return Err(ApiError::retry(503, "shutting_down", 1)),
            _ = session.read_body_or_idle(true) => return Err(ApiError::new(499, "client_closed")),
            _ = tokio::time::sleep(timeout) => {
                if session_exp.is_some_and(|e| e <= chrono::Utc::now().timestamp()) { return Err(ApiError::new(401, "session_expired")); }
                return Err(ApiError::retry(503, "queue_timeout", 1));
            },
            result = &mut acquisition => result.map_err(|_| ApiError::new(503, "shutting_down"))?,
        };
        // Time changed while queued. This is not duplicate signature validation.
        if session_exp.is_some_and(|e| e <= chrono::Utc::now().timestamp()) {
            return Err(ApiError::new(401, "session_expired"));
        }
        Ok((permit, start.elapsed().as_millis() as u64))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn active_permits_are_bounded_and_released() {
        let p = Pool::new(&config::Pool {
            id: "test".into(),
            max_in_flight: 1,
            max_queued: 2,
            max_wait_ms: 100,
        });
        let first = p.try_acquire().unwrap();
        assert!(p.try_acquire().is_err());
        drop(first);
        assert!(p.try_acquire().is_ok());
    }
    #[tokio::test]
    async fn queue_slots_are_bounded() {
        let p = Pool::new(&config::Pool {
            id: "test".into(),
            max_in_flight: 1,
            max_queued: 1,
            max_wait_ms: 100,
        });
        let waiting = p.waiting.clone().try_acquire_owned().unwrap();
        assert!(p.waiting.clone().try_acquire_owned().is_err());
        drop(waiting);
        assert!(p.waiting.clone().try_acquire_owned().is_ok());
    }
}
