//! BareAppProxy: transport and authentication, never application business logic.
mod admission;
mod auth;
mod config;
mod crypto;
mod error;
mod gateway;
mod headers;
mod hooks;
#[cfg(test)]
mod http2_header_tests;
#[cfg(all(test, unix))]
mod http2_tests;
mod input;
mod logging;
mod static_files;
mod storage;
mod store;
mod transport;

use anyhow::{bail, Context};
use pingora::{
    apps::HttpServerOptions,
    listeners::{tls::TlsSettings, TcpSocketOptions},
    proxy::ProxyServiceBuilder,
    server::{configuration::ServerConf, Server},
    tls::{
        error::ErrorStack,
        pkey::PKey,
        ssl::{SslAcceptor, SslMethod},
    },
};
use std::{io::Write, path::PathBuf, time::Duration};
use tokio_util::sync::CancellationToken;
use tracing_subscriber::EnvFilter;

#[cfg(unix)]
struct DrainOnSignal {
    shutdown: CancellationToken,
    startup_failed: CancellationToken,
    active: std::sync::Arc<tokio::sync::Semaphore>,
    completions: Option<hooks::CompletionDrain>,
    capacity: u32,
    grace: Duration,
}

#[cfg(unix)]
impl DrainOnSignal {
    async fn drain(&self) -> bool {
        self.shutdown.cancel();
        let drained = tokio::time::timeout(self.grace, async {
            let _active = self.active.acquire_many(self.capacity).await?;
            // Committed uploads enqueue their completions before releasing admission.
            if let Some(completions) = &self.completions {
                completions.drain().await;
            }
            Ok::<(), tokio::sync::AcquireError>(())
        })
        .await;
        let success = matches!(drained, Ok(Ok(())));
        if !success {
            if let Some(completions) = &self.completions {
                completions.abort();
            }
        }
        success
    }
}

#[cfg(unix)]
#[async_trait::async_trait]
impl pingora::server::ShutdownSignalWatch for DrainOnSignal {
    async fn recv(&self) -> pingora::server::ShutdownSignal {
        use pingora::server::{ShutdownSignal, UnixShutdownSignalWatch};
        let signal = tokio::select! {
            biased;
            _ = self.startup_failed.cancelled() => return ShutdownSignal::FastShutdown,
            signal = UnixShutdownSignalWatch.recv() => signal,
        };
        if matches!(signal, ShutdownSignal::GracefulUpgrade) {
            return signal;
        }
        tracing::info!(event = "shutdown_started");
        if self.drain().await {
            tracing::info!(event = "shutdown_drained");
        } else {
            tracing::warn!(event = "shutdown_deadline");
        }
        ShutdownSignal::GracefulTerminate
    }
}

fn report_configuration_rejected() {
    // Configuration, including the logging level, is not yet trusted.
    eprintln!(r#"{{"event":"configuration_rejected"}}"#);
}

fn listener_tls(server: &config::Server) -> anyhow::Result<Option<TlsSettings>> {
    let Some((cert, key)) = server.tls_cert.as_ref().zip(server.tls_key.as_ref()) else {
        return Ok(None);
    };
    // Keep the Pingora Intermediate profile and load the key without an interactive prompt.
    let mut acceptor = SslAcceptor::mozilla_intermediate_v5(SslMethod::tls())
        .map_err(|_| anyhow::anyhow!("cannot initialize listener TLS"))?;
    acceptor
        .set_certificate_chain_file(cert)
        .map_err(|_| anyhow::anyhow!("invalid or unreadable TLS certificate chain"))?;
    let key = std::fs::read(key).map_err(|_| anyhow::anyhow!("cannot read TLS private key"))?;
    let key = PKey::private_key_from_pem_callback(&key, |_| Err(ErrorStack::get()))
        .map_err(|_| anyhow::anyhow!("TLS private key must be unencrypted PEM"))?;
    acceptor
        .set_private_key(&key)
        .and_then(|_| acceptor.check_private_key())
        .map_err(|_| anyhow::anyhow!("TLS certificate and private key do not match"))?;
    let mut settings = TlsSettings::from(acceptor);
    if server.http2 {
        settings.enable_h2();
    }
    Ok(Some(settings))
}

fn main() -> anyhow::Result<()> {
    let mut args = std::env::args().skip(1);
    let mut path = PathBuf::from("bare-app-proxy.toml");
    let mut check = false;
    let mut peers = Vec::new();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--config" | "-c" => path = args.next().context("--config needs a path")?.into(),
            "--check-config" => check = true,
            "--check-session-peer" => {
                peers.push(PathBuf::from(
                    args.next().context("--check-session-peer needs a path")?,
                ));
                check = true;
            }
            "--version" | "-V" => {
                println!("BareAppProxy {}", env!("CARGO_PKG_VERSION"));
                return Ok(());
            }
            "--help" | "-h" => {
                println!("bare-app-proxy [--config FILE] [--check-config | --check-session-peer FILE ...]\nConfig is validated once at startup. Use --check-session-peer to compare session settings, shared session keys and the Redis key prefix offline. Secrets are referenced by environment variable.");
                return Ok(());
            }
            _ => bail!("unknown argument; use --help"),
        }
    }
    let (cfg, redis_client) =
        config::Config::load(&path).inspect_err(|_| report_configuration_rejected())?;
    let tls = listener_tls(&cfg.server).inspect_err(|_| report_configuration_rejected())?;
    if check {
        for (index, peer) in peers.iter().enumerate() {
            (|| {
                let (peer, _) = config::Config::load(peer)?;
                listener_tls(&peer.server)?;
                cfg.check_session_peer(&peer)
            })()
            .with_context(|| format!("session peer configuration {}", index + 1))
            .inspect_err(|_| report_configuration_rejected())?;
        }
        if !peers.is_empty() {
            println!("session verification settings match on all supplied configurations");
        }
        println!("configuration valid (network dependencies not contacted)");
        return Ok(());
    }

    let stdout = logging::duplicate(std::io::stdout())?;
    let stderr = logging::duplicate(std::io::stderr())?;
    let (writer, log_guard) = logging::start(stdout, cfg.logging.buffer_lines)?;
    let (mut drop_reporter, report_guard) = logging::start(stderr, 1)?;
    let log_counter = writer.clone();
    // Dependency trace output may contain URLs/tokens. Only our allowlisted events go to stdout.
    let level = cfg.logging.level.as_str();
    let filter = EnvFilter::try_new(format!("off,bare_app_proxy={level}"))?;
    tracing_subscriber::fmt()
        .json()
        .with_target(false)
        .with_current_span(false)
        .with_span_list(false)
        .with_writer(move || writer.clone())
        .with_env_filter(filter)
        .init();
    let control = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .thread_name("bap-control")
        .build()?;
    let shutdown = CancellationToken::new();
    let listen = cfg.server.listen.clone();
    let http2 = cfg.server.http2;
    let mut http_options = HttpServerOptions::default();
    if http2 {
        http_options.h2_handshake_timeout = Some(Duration::from_secs(
            cfg.server.http2_handshake_timeout_seconds,
        ));
        http_options.h2_header_timeout =
            Some(Duration::from_secs(cfg.server.http2_header_timeout_seconds));
        http_options.h2_idle_timeout = Some(Duration::from_secs(cfg.server.http2_idle_seconds));
    }
    #[cfg(unix)]
    let (grace, capacity) = (
        Duration::from_secs(cfg.server.shutdown_grace_seconds),
        cfg.server.max_active_requests as u32,
    );
    let conf = ServerConf {
        threads: cfg.server.threads,
        grace_period_seconds: Some(0),
        // The signal watcher has already drained application requests and completions
        // or reached their deadline before it returns control to Pingora.
        graceful_shutdown_timeout_seconds: Some(1),
        max_retries: 1, // Pingora counts the first attempt in this limit.
        ..Default::default()
    };
    let gateway = control.block_on(gateway::Gateway::new(cfg, redis_client, shutdown.clone()))
        .map_err(|_| anyhow::anyhow!("startup dependency initialization failed; check OIDC, Redis and configuration (secrets suppressed)"))?;
    let keys = &gateway.config.auth.session;
    tracing::info!(
        event = "session_keys_loaded",
        signing_key_id = %keys.signing_key_id,
        verification_key_count = 1 + keys.previous_signing_keys.len(),
    );
    #[cfg(unix)]
    let startup_failed = CancellationToken::new();
    #[cfg(unix)]
    let run_args = pingora::server::RunArgs {
        shutdown_signal: Box::new(DrainOnSignal {
            active: gateway.active_requests(),
            completions: gateway.completion_drain(),
            shutdown: shutdown.clone(),
            startup_failed: startup_failed.clone(),
            capacity,
            grace,
        }),
    };
    #[cfg(not(unix))]
    let run_args = pingora::server::RunArgs::default();
    control.spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(30));
        loop {
            interval.tick().await;
            let dropped = log_counter.dropped_lines();
            if dropped > 0 {
                let report = format!("{{\"event\":\"log_buffer_dropped\",\"total\":{dropped}}}\n");
                let _ = drop_reporter.write_all(report.as_bytes());
            }
        }
    });
    let mut server = Server::new_with_opt_and_conf(None, conf);
    server.bootstrap();
    let mut service = ProxyServiceBuilder::new(&server.configuration, gateway)
        .server_options(http_options)
        .build();
    let mut socket_options = TcpSocketOptions::default();
    if cfg!(unix) {
        socket_options.bind_attempts = Some(std::num::NonZeroUsize::MIN);
    }
    match tls {
        Some(settings) => service.add_tls_with_settings(&listen, Some(socket_options), settings),
        None => service.add_tcp_with_settings(&listen, socket_options),
    }
    #[cfg(unix)]
    service.set_listener_startup_callback({
        let startup_failed = startup_failed.clone();
        move |result| {
            if result.is_ok() {
                tracing::info!(event = "proxy_start", version = env!("CARGO_PKG_VERSION"), listen = %listen);
            } else {
                tracing::error!(event = "listener_startup_failed");
                startup_failed.cancel();
            }
        }
    });
    server.add_service(service);
    #[cfg(not(unix))]
    tracing::info!(event = "proxy_start", version = env!("CARGO_PKG_VERSION"), listen = %listen);
    // Return after Pingora's finite drain so the log guard can flush normally.
    // Daemon mode remains disabled; container lifecycle owns this process.
    server.run(run_args);
    shutdown.cancel();
    control.shutdown_timeout(Duration::from_secs(2));
    drop(log_guard);
    drop(report_guard);
    #[cfg(unix)]
    if startup_failed.is_cancelled() {
        bail!("proxy listener startup failed");
    }
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::sync::Arc;
    use tokio::sync::Semaphore;

    struct UnusedApp;

    #[async_trait::async_trait]
    impl pingora::apps::ServerApp for UnusedApp {
        async fn process_new(
            self: &Arc<Self>,
            _stream: pingora::protocols::Stream,
            _shutdown: &pingora::server::ShutdownWatch,
        ) -> Option<pingora::protocols::Stream> {
            panic!("the occupied listener must not start accepting connections")
        }
    }

    #[tokio::test]
    async fn occupied_listener_reports_failure_and_ends_service() {
        let occupied = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let mut service = pingora::services::listening::Service::new("occupied".into(), UnusedApp);
        let mut options = TcpSocketOptions::default();
        options.bind_attempts = Some(std::num::NonZeroUsize::MIN);
        service.add_tcp_with_settings(&occupied.local_addr().unwrap().to_string(), options);
        let (reported, result) = tokio::sync::oneshot::channel();
        service.set_listener_startup_callback(move |bound| {
            reported.send(bound.is_err()).unwrap();
        });
        let (_send_shutdown, shutdown) = tokio::sync::watch::channel(false);
        tokio::time::timeout(
            Duration::from_secs(2),
            pingora::services::Service::start_service(&mut service, None, shutdown, 1),
        )
        .await
        .unwrap();
        assert!(result.await.unwrap());
    }

    #[tokio::test]
    async fn listener_failure_requests_fast_shutdown() {
        let drain = DrainOnSignal {
            shutdown: CancellationToken::new(),
            startup_failed: CancellationToken::new(),
            active: Arc::new(Semaphore::new(1)),
            completions: None,
            capacity: 1,
            grace: Duration::from_secs(2),
        };
        drain.startup_failed.cancel();
        let signal = pingora::server::ShutdownSignalWatch::recv(&drain).await;
        assert!(matches!(
            signal,
            pingora::server::ShutdownSignal::FastShutdown
        ));
        assert!(!drain.shutdown.is_cancelled());
    }

    #[tokio::test]
    async fn drain_closes_admission_and_waits_for_active_requests() {
        let active = Arc::new(Semaphore::new(2));
        let capacity = 2;
        let in_flight = active.clone().acquire_owned().await.unwrap();
        let shutdown = CancellationToken::new();
        let drain = DrainOnSignal {
            shutdown: shutdown.clone(),
            startup_failed: CancellationToken::new(),
            active,
            completions: None,
            capacity,
            grace: Duration::from_secs(2),
        };
        let task = tokio::spawn(async move { drain.drain().await });
        shutdown.cancelled().await;
        assert!(!task.is_finished());
        drop(in_flight);
        assert!(task.await.unwrap());
    }

    #[tokio::test]
    async fn drain_returns_when_grace_expires() {
        let active = Arc::new(Semaphore::new(1));
        let _in_flight = active.clone().acquire_owned().await.unwrap();
        let drain = DrainOnSignal {
            shutdown: CancellationToken::new(),
            startup_failed: CancellationToken::new(),
            active,
            completions: None,
            capacity: 1,
            grace: Duration::from_millis(10),
        };
        assert!(!drain.drain().await);
        assert!(drain.shutdown.is_cancelled());
    }
}
