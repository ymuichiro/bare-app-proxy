use crate::error::{ApiError, ApiResult};
use pingora::prelude::HttpPeer;
use std::{
    future::Future,
    net::SocketAddr,
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{
    sync::{watch, Mutex},
    time::{self, Instant as TokioInstant},
};
use url::{Host, Url};

const DNS_CACHE_TTL: Duration = Duration::from_secs(60);

#[derive(Default)]
struct DnsState {
    cached: Option<(TokioInstant, SocketAddr)>,
    pending: Option<watch::Receiver<Option<ApiResult<SocketAddr>>>>,
}

#[derive(Default)]
struct DnsCache(Arc<Mutex<DnsState>>);

impl DnsCache {
    async fn address<F>(
        &self,
        timeout: Duration,
        lookup: impl FnOnce() -> F,
    ) -> ApiResult<SocketAddr>
    where
        F: Future<Output = ApiResult<SocketAddr>> + Send + 'static,
    {
        let mut state = self.0.lock().await;
        if let Some((expires, address)) = state.cached {
            if TokioInstant::now() < expires {
                return Ok(address);
            }
        }
        let mut pending = match &state.pending {
            Some(pending) if pending.has_changed().is_ok() => pending.clone(),
            _ => {
                let (sender, receiver) = watch::channel(None);
                state.pending = Some(receiver.clone());
                let shared = self.0.clone();
                let resolve = lookup();
                // Keep the OS lookup registered even when individual requests time out.
                tokio::spawn(async move {
                    let result = resolve.await;
                    let mut state = shared.lock().await;
                    state.cached = result
                        .as_ref()
                        .ok()
                        .map(|address| (TokioInstant::now() + DNS_CACHE_TTL, *address));
                    sender.send_replace(Some(result));
                    state.pending = None;
                });
                receiver
            }
        };
        drop(state);
        let result = time::timeout(timeout, pending.wait_for(Option::is_some))
            .await
            .map_err(|_| ApiError::new(504, "dns_timeout"))?
            .map_err(|_| ApiError::new(502, "dns_failed"))?;
        result.as_ref().expect("lookup result is present").clone()
    }
}

pub struct Endpoint {
    pub url: Url,
    host: String,
    port: u16,
    literal_address: Option<SocketAddr>,
    dns: DnsCache,
    connect: Duration,
    read: Duration,
    total: Duration,
}
impl Endpoint {
    pub fn new(url: Url, connect_ms: u64, read_seconds: u64, total_seconds: u64) -> Self {
        let port = url.port_or_known_default().expect("validated HTTP scheme");
        let (host, literal_address) = match url.host().expect("validated endpoint host") {
            Host::Domain(name) => (name.to_owned(), None),
            Host::Ipv4(ip) => (ip.to_string(), Some(SocketAddr::new(ip.into(), port))),
            Host::Ipv6(ip) => (ip.to_string(), Some(SocketAddr::new(ip.into(), port))),
        };
        Self {
            url,
            host,
            port,
            literal_address,
            dns: DnsCache::default(),
            connect: Duration::from_millis(connect_ms),
            read: Duration::from_secs(read_seconds),
            total: Duration::from_secs(total_seconds),
        }
    }
    async fn address(&self) -> ApiResult<SocketAddr> {
        if let Some(address) = self.literal_address {
            return Ok(address);
        }
        self.dns
            .address(self.connect, || {
                let host = self.host.clone();
                let port = self.port;
                async move {
                    tokio::net::lookup_host((host, port))
                        .await
                        .ok()
                        .and_then(|mut addresses| addresses.next())
                        .ok_or_else(|| ApiError::new(502, "dns_failed"))
                }
            })
            .await
    }
    pub async fn peer(&self, deadline: Instant) -> ApiResult<Box<HttpPeer>> {
        remaining_time(deadline)?;
        let address = time::timeout_at(deadline.into(), self.address())
            .await
            .map_err(|_| ApiError::request_deadline())??;
        let remaining = remaining_time(deadline)?;
        let connect = self.connect.min(remaining);
        let read_write = self.read.min(remaining);
        let mut peer = HttpPeer::new(address, self.url.scheme() == "https", self.host.clone());
        peer.options.connection_timeout = Some(connect);
        peer.options.read_timeout = Some(read_write);
        peer.options.write_timeout = Some(read_write);
        peer.options.total_connection_timeout = Some(connect);
        peer.options.idle_timeout = Some(self.read);
        // Certificate and hostname verification remain enabled.
        Ok(Box::new(peer))
    }
    pub fn total_timeout(&self) -> Duration {
        self.total
    }
    pub fn authority(&self) -> &str {
        self.url.authority()
    }
}

pub fn remaining_time(deadline: Instant) -> ApiResult<Duration> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err(ApiError::request_deadline());
    }
    Ok(remaining)
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::sync::oneshot;

    const WAIT: Duration = Duration::from_secs(1);

    async fn unexpected_lookup() -> ApiResult<SocketAddr> {
        panic!("a lookup was already available")
    }

    #[tokio::test(start_paused = true)]
    async fn an_active_lookup_is_retained_after_all_waiting_requests_time_out() {
        let cache = DnsCache::default();
        let address = "127.0.0.1:8000".parse().unwrap();
        let (resolve, wait) = oneshot::channel();
        let first = cache.address(WAIT, || async move { Ok(wait.await.unwrap()) });
        let overlapping = cache.address(WAIT, unexpected_lookup);
        let later = async {
            time::sleep(WAIT * 2).await;
            cache.address(WAIT * 2, unexpected_lookup).await
        };
        let finish = async {
            time::sleep(WAIT * 3).await;
            resolve.send(address).unwrap();
        };

        let (first, overlapping, later, ()) = tokio::join!(first, overlapping, later, finish);
        for result in [first, overlapping] {
            let error = result.unwrap_err();
            assert_eq!((error.status, error.code), (504, "dns_timeout"));
        }
        assert_eq!(later.unwrap(), address);
    }

    #[tokio::test(start_paused = true)]
    async fn failed_resolution_is_shared_and_the_next_request_can_recover() {
        let cache = DnsCache::default();
        let (first, second) = tokio::join!(
            cache.address(WAIT, || async {
                time::sleep(Duration::from_millis(10)).await;
                Err(ApiError::new(502, "dns_failed"))
            }),
            cache.address(WAIT, unexpected_lookup),
        );
        for result in [first, second] {
            let error = result.unwrap_err();
            assert_eq!((error.status, error.code), (502, "dns_failed"));
        }
        let address = "127.0.0.1:8000".parse().unwrap();
        let result = cache.address(WAIT, || async move { Ok(address) }).await;
        assert_eq!(result.unwrap(), address);
    }

    #[tokio::test(start_paused = true)]
    async fn cached_resolution_expires_and_adopts_the_rotated_address() {
        let cache = DnsCache::default();
        let first = "127.0.0.1:8000".parse().unwrap();
        let rotated = "127.0.0.2:8000".parse().unwrap();
        let address = cache.address(WAIT, || async move { Ok(first) }).await;
        assert_eq!(address.unwrap(), first);

        time::advance(DNS_CACHE_TTL - WAIT).await;
        let cached = cache.address(WAIT, unexpected_lookup).await;
        assert_eq!(cached.unwrap(), first);

        time::advance(WAIT).await;
        let address = cache.address(WAIT, || async move { Ok(rotated) }).await;
        assert_eq!(address.unwrap(), rotated);
    }

    #[tokio::test]
    async fn peer_uses_the_shorter_of_the_phase_timeout_and_remaining_budget() {
        let endpoint = Endpoint::new("http://127.0.0.1:8000".parse().unwrap(), 2_000, 10, 60);

        let long = endpoint
            .peer(Instant::now() + Duration::from_secs(30))
            .await
            .unwrap();
        assert_eq!(
            long.options.connection_timeout,
            Some(Duration::from_secs(2))
        );
        assert_eq!(long.options.read_timeout, Some(Duration::from_secs(10)));
        assert_eq!(long.options.write_timeout, long.options.read_timeout);

        let budget = Duration::from_secs(1);
        let short = endpoint.peer(Instant::now() + budget).await.unwrap();
        let connect = short.options.connection_timeout.unwrap();
        assert!(!connect.is_zero() && connect <= budget);
        assert_eq!(short.options.total_connection_timeout, Some(connect));
        assert_eq!(short.options.read_timeout, Some(connect));
        assert_eq!(short.options.write_timeout, Some(connect));
        assert_eq!(short.options.idle_timeout, long.options.idle_timeout);
    }

    #[tokio::test]
    async fn no_peer_is_returned_for_an_expired_budget() {
        let endpoint = Endpoint::new(
            "http://backend.invalid:8000".parse().unwrap(),
            2_000,
            10,
            60,
        );
        let error = endpoint.peer(Instant::now()).await.unwrap_err();
        assert_eq!((error.status, error.code), (504, "request_deadline"));
        assert!(endpoint.dns.0.lock().await.pending.is_none());
    }

    #[tokio::test]
    async fn ip_literals_keep_the_url_authority_and_use_the_parsed_address() {
        for (url, address, identity) in [
            ("https://127.0.0.1:8443", "127.0.0.1:8443", "127.0.0.1"),
            ("https://[::1]:8443", "[::1]:8443", "::1"),
        ] {
            let endpoint = Endpoint::new(url.parse().unwrap(), 2_000, 10, 60);
            let peer = endpoint
                .peer(Instant::now() + Duration::from_secs(1))
                .await
                .unwrap();

            assert_eq!(endpoint.authority(), address);
            assert_eq!(peer._address.to_string(), address);
            assert_eq!(peer.sni, identity);
            assert!(peer.is_tls() && peer.options.verify_cert && peer.options.verify_hostname);
        }
    }
}
