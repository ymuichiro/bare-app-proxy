use std::future::Future;
use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::Duration;

use tokio::time::{self, Instant, Sleep};

#[derive(Debug, Default)]
pub(crate) struct HeaderReadDeadline(Option<Pin<Box<Sleep>>>);

impl HeaderReadDeadline {
    pub(crate) fn watch(&mut self, incomplete: Option<Duration>) {
        match incomplete {
            Some(limit) => {
                self.0.get_or_insert_with(|| Box::pin(time::sleep(limit)));
            }
            None => self.0 = None,
        }
    }

    pub(crate) fn expired(&self) -> bool {
        matches!(self.0.as_ref(), Some(timer) if Instant::now() >= timer.deadline())
    }

    pub(crate) fn poll(&mut self, cx: &mut Context<'_>) -> Poll<()> {
        self.0
            .as_mut()
            .map_or(Poll::Pending, |timer| timer.as_mut().poll(cx))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::future::poll_fn;

    #[tokio::test(start_paused = true)]
    async fn unfinished_header_keeps_its_original_deadline() {
        let limit = Duration::from_secs(10);
        let mut deadline = HeaderReadDeadline::default();

        deadline.watch(Some(limit));
        time::advance(Duration::from_secs(6)).await;
        deadline.watch(Some(limit));
        time::advance(Duration::from_secs(3)).await;
        assert!(!deadline.expired());
        deadline.watch(Some(limit));
        time::timeout(Duration::from_secs(2), poll_fn(|cx| deadline.poll(cx)))
            .await
            .expect("the first receive deadline must wake the decoder");
        assert!(deadline.expired());
    }

    #[tokio::test(start_paused = true)]
    async fn completing_a_header_clears_its_deadline_before_the_next_one() {
        let limit = Duration::from_secs(10);
        let mut deadline = HeaderReadDeadline::default();

        deadline.watch(Some(limit));
        time::advance(Duration::from_secs(4)).await;
        deadline.watch(None);
        time::advance(Duration::from_secs(20)).await;
        assert!(!deadline.expired());

        deadline.watch(Some(limit));
        time::advance(Duration::from_secs(9)).await;
        assert!(!deadline.expired());
        time::advance(Duration::from_secs(1)).await;
        assert!(deadline.expired());
    }
}
