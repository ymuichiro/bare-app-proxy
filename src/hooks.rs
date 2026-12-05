use crate::{
    config, crypto,
    error::{ApiError, ApiResult},
    input::FileId,
};
use serde::Serialize;
use std::{
    sync::Arc,
    time::{Duration, Instant},
};
use tokio::{
    sync::{mpsc, Semaphore},
    task::{AbortHandle, JoinSet},
};
use tokio_util::sync::CancellationToken;

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Completion {
    version: u32,
    #[serde(rename = "type")]
    kind: &'static str,
    event_id: String,
    file_id: String,
    size_bytes: u64,
    observed_at: String,
    request_id: String,
}
impl Completion {
    pub fn new(file_id: &FileId, size: u64, request_id: &str) -> Self {
        Self {
            version: 1,
            kind: "storage.upload.completed",
            event_id: crypto::random_id(),
            file_id: file_id.as_str().to_owned(),
            size_bytes: size,
            observed_at: chrono::Utc::now().to_rfc3339(),
            request_id: request_id.to_owned(),
        }
    }
}

#[derive(Clone)]
pub struct CompletionDrain {
    close: CancellationToken,
    finished: CancellationToken,
    worker: AbortHandle,
}

impl CompletionDrain {
    pub async fn drain(&self) {
        self.close.cancel();
        self.finished.cancelled().await;
    }

    pub fn abort(&self) {
        self.worker.abort();
    }
}

pub struct Hooks {
    client: reqwest::Client,
    authorize_url: String,
    secret: String,
    slots: Arc<Semaphore>,
    completions: mpsc::Sender<Completion>,
    completion_drain: CompletionDrain,
}
impl Hooks {
    pub fn new(cfg: &config::Hooks) -> anyhow::Result<Self> {
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_millis(cfg.timeout_ms))
            .connect_timeout(Duration::from_millis(cfg.timeout_ms))
            .pool_max_idle_per_host(cfg.max_in_flight)
            .build()?;
        let secret = config::env(&cfg.service_secret_env)?;
        Ok(Self::start(cfg, client, secret))
    }

    fn start(cfg: &config::Hooks, client: reqwest::Client, secret: String) -> Self {
        let (sender, mut receiver) = mpsc::channel::<Completion>(cfg.completion_queue);
        let max_in_flight = cfg.max_in_flight;
        let completion_url = cfg.complete_url.clone();
        let worker_client = client.clone();
        let worker_secret = secret.clone();
        let close = CancellationToken::new();
        let close_receiver = close.clone();
        let finished = CancellationToken::new();
        let worker_finished = finished.clone().drop_guard();
        let worker = tokio::spawn(async move {
            let _finished = worker_finished;
            let mut deliveries = JoinSet::new();
            loop {
                let event = tokio::select! {
                    biased;
                    _ = close_receiver.cancelled(), if !receiver.is_closed() => {
                        receiver.close();
                        continue;
                    }
                    _ = deliveries.join_next(), if !deliveries.is_empty() => continue,
                    // Leave queued events in the channel until a worker is available.
                    event = receiver.recv(), if deliveries.len() < max_in_flight => event,
                };
                let Some(event) = event else {
                    break;
                };
                let client = worker_client.clone();
                let secret = worker_secret.clone();
                let url = completion_url.clone();
                deliveries.spawn(async move {
                    let request_id = event.request_id.clone();
                    let start = Instant::now();
                    let result = client
                        .post(url)
                        .header("x-bap-service-token", secret)
                        .header("x-request-id", &request_id)
                        .json(&event)
                        .send()
                        .await;
                    let status = result.as_ref().map(|r| r.status().as_u16()).unwrap_or(0);
                    if status == 200 || status == 204 {
                        tracing::info!(event="completion_delivered", %request_id, duration_ms=start.elapsed().as_millis() as u64);
                    } else {
                        tracing::warn!(event="completion_failed", %request_id, status, duration_ms=start.elapsed().as_millis() as u64);
                    }
                    // Do not buffer or expose hook bodies. This delivery is best effort.
                });
            }
            while deliveries.join_next().await.is_some() {}
        });
        Self {
            client,
            authorize_url: cfg.authorize_url.clone(),
            secret,
            slots: Arc::new(Semaphore::new(max_in_flight)),
            completions: sender,
            completion_drain: CompletionDrain {
                close,
                finished,
                worker: worker.abort_handle(),
            },
        }
    }

    pub fn completion_drain(&self) -> CompletionDrain {
        self.completion_drain.clone()
    }
    pub async fn authorize(
        &self,
        principal: &str,
        file_id: &FileId,
        operation: &str,
        request_id: &str,
    ) -> ApiResult<(u16, u64)> {
        let _permit = self
            .slots
            .clone()
            .try_acquire_owned()
            .map_err(|_| ApiError::retry(503, "authorization_busy", 1))?;
        let start = Instant::now();
        let response = self
            .client
            .post(&self.authorize_url)
            .header("x-bap-service-token", &self.secret)
            .header("x-authenticated-user", principal)
            .header("x-storage-file-id", file_id.as_str())
            .header("x-storage-operation", operation)
            .header("x-request-id", request_id)
            .header("content-length", "0")
            .send()
            .await
            .map_err(|_| ApiError::new(503, "authorization_unavailable"))?;
        let status = response.status().as_u16();
        match status {
            200 | 204 => Ok((status, start.elapsed().as_millis() as u64)),
            403 => Err(ApiError::new(403, "storage_denied")),
            404 => Err(ApiError::new(404, "file_not_found")),
            _ => Err(ApiError::new(503, "authorization_contract_error")),
        }
    }
    pub fn completed(&self, event: Completion) {
        if let Err(error) = self.completions.try_send(event) {
            tracing::warn!(event="completion_dropped", request_id=%error.into_inner().request_id, reason="queue_full_or_closed");
        }
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use tokio::{
        io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
        net::{TcpListener, TcpStream},
        time,
    };

    async fn receive_completion(listener: &TcpListener, request_id: &str) -> TcpStream {
        let (socket, _) = listener.accept().await.unwrap();
        let mut reader = BufReader::new(socket);
        let mut content_length: Option<usize> = None;
        loop {
            let mut line = String::new();
            assert_ne!(reader.read_line(&mut line).await.unwrap(), 0);
            if line == "\r\n" {
                break;
            }
            if let Some((_, value)) = line
                .split_once(':')
                .filter(|(name, _)| name.eq_ignore_ascii_case("content-length"))
            {
                content_length = Some(value.trim().parse().unwrap());
            }
        }
        let mut body = vec![0; content_length.unwrap()];
        reader.read_exact(&mut body).await.unwrap();
        let event: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(event["requestId"], request_id);
        reader.into_inner()
    }

    #[tokio::test]
    async fn drain_finishes_running_and_queued_completions_after_http_is_idle() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let cfg = config::Hooks {
            authorize_url: url.clone(),
            authorize_url_env: None,
            complete_url: url,
            complete_url_env: None,
            service_secret_env: String::new(),
            timeout_ms: 10_000,
            max_in_flight: 1,
            completion_queue: 1,
        };
        let client = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_millis(cfg.timeout_ms))
            .build()
            .unwrap();
        let hooks = Hooks::start(&cfg, client, "fixture-secret".into());
        let active = Arc::new(Semaphore::new(1));
        let request = active.clone().acquire_owned().await.unwrap();
        let completion_drain = hooks.completion_drain();
        let drain = crate::DrainOnSignal {
            shutdown: CancellationToken::new(),
            startup_failed: CancellationToken::new(),
            active,
            completions: Some(completion_drain.clone()),
            capacity: 1,
            grace: Duration::from_secs(5),
        };
        let shutdown = drain.shutdown.clone();
        let file = FileId::parse("test_file").unwrap();
        let ok = b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n";
        time::timeout(Duration::from_secs(5), async {
            hooks.completed(Completion::new(&file, 10, "running"));
            let mut running = receive_completion(&listener, "running").await;
            let shutdown_task = tokio::spawn(async move { drain.drain().await });
            shutdown.cancelled().await;

            // The remaining HTTP request commits after SIGTERM, then makes HTTP idle.
            hooks.completed(Completion::new(&file, 10, "queued"));
            drop(request);
            completion_drain.close.cancelled().await;
            assert!(!shutdown_task.is_finished());

            running.write_all(ok).await.unwrap();
            let mut queued = receive_completion(&listener, "queued").await;
            assert!(!shutdown_task.is_finished());
            queued.write_all(ok).await.unwrap();
            assert!(shutdown_task.await.unwrap());
        })
        .await
        .unwrap();
    }

    #[tokio::test(start_paused = true)]
    async fn drain_aborts_completions_at_the_original_deadline() {
        let active = Arc::new(Semaphore::new(1));
        let request = active.clone().acquire_owned().await.unwrap();
        let worker = tokio::spawn(std::future::pending::<()>());
        let completion_drain = CompletionDrain {
            close: CancellationToken::new(),
            finished: CancellationToken::new(),
            worker: worker.abort_handle(),
        };
        let drain = crate::DrainOnSignal {
            shutdown: CancellationToken::new(),
            startup_failed: CancellationToken::new(),
            active,
            completions: Some(completion_drain.clone()),
            capacity: 1,
            grace: Duration::from_secs(5),
        };
        let shutdown = drain.shutdown.clone();
        let start = time::Instant::now();
        let shutdown_task = tokio::spawn(async move { drain.drain().await });
        shutdown.cancelled().await;
        time::advance(Duration::from_secs(4)).await;
        drop(request);
        completion_drain.close.cancelled().await;
        assert!(!shutdown_task.is_finished());

        assert!(!shutdown_task.await.unwrap());
        assert_eq!(start.elapsed(), Duration::from_secs(5));
        assert!(worker.await.unwrap_err().is_cancelled());
    }
}
