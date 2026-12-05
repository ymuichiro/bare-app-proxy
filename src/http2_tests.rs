use crate::error::ApiError;
use bytes::Bytes;
use pingora::{
    connectors::http::v2::{handshake, H2HandshakeSettings},
    http::{RequestHeader, ResponseHeader},
    protocols::{
        http::{
            v2::server::{self, H2Accept},
            ServerSession,
        },
        l4::stream::Stream,
        Digest,
    },
    ErrorSource, ErrorType,
};
use std::{future::Future, sync::Arc, time::Duration};
use tokio::{net::UnixStream, sync::mpsc, time};

fn request_header(method: &str, path: &[u8]) -> Box<RequestHeader> {
    let mut request = RequestHeader::build(method, path, None).unwrap();
    request.insert_header("host", "localhost").unwrap();
    Box::new(request)
}

async fn fixture_io<T>(operation: impl Future<Output = T>) -> T {
    time::timeout(Duration::from_secs(2), operation)
        .await
        .expect("local fixture I/O did not complete")
}

async fn fixture_sessions() -> (
    pingora::connectors::http::v2::ConnectionRef,
    mpsc::Receiver<ServerSession>,
    tokio::task::JoinHandle<()>,
) {
    let (client, server) = UnixStream::pair().unwrap();
    let (accepted_tx, accepted) = mpsc::channel(2);
    let driver = tokio::spawn(async move {
        let mut connection = server::handshake(Box::new(Stream::from(server)), None)
            .await
            .unwrap();
        let digest = Arc::new(Digest::default());
        while let Some(next) = server::HttpSession::from_h2_conn(&mut connection, digest.clone())
            .await
            .unwrap()
        {
            let H2Accept::Session(session) = next else {
                panic!("fixture request was rejected");
            };
            if accepted_tx
                .send(ServerSession::new_http2(session))
                .await
                .is_err()
            {
                break;
            }
        }
    });

    let mut settings = H2HandshakeSettings::new();
    settings.max_streams = 2;
    let connection = fixture_io(handshake(Box::new(Stream::from(client)), settings))
        .await
        .unwrap();
    (connection, accepted, driver)
}

#[tokio::test]
async fn storage_reads_require_an_ended_http2_request_stream() {
    let (connection, mut accepted, driver) = fixture_sessions().await;
    for (method, length, ended) in [
        ("GET", None, true),
        ("HEAD", Some(0), true),
        ("GET", None, false),
        ("HEAD", Some(0), false),
    ] {
        let mut client = connection.spawn_stream().await.unwrap().unwrap();
        let mut header = request_header(method, b"/storage/files/fixture");
        if let Some(length) = length {
            header
                .insert_header("content-length", length.to_string())
                .unwrap();
        }
        client.write_request_header(header, ended).unwrap();
        let session = fixture_io(accepted.recv()).await.unwrap();
        let checked = crate::gateway::check_storage_read_body(&session, length);
        if ended {
            checked.unwrap();
        } else {
            assert_eq!(checked.unwrap_err().code, "body_not_allowed");
        }
        drop(session);
        drop(client);
    }
    driver.abort();
}

#[tokio::test]
async fn body_idle_deadline_tracks_progress_and_leaves_sibling_stream_open() {
    let (connection, mut accepted, driver) = fixture_sessions().await;
    let mut upload = connection.spawn_stream().await.unwrap().unwrap();
    upload
        .write_request_header(request_header("POST", b"/api/echo"), false)
        .unwrap();
    let mut receiving = fixture_io(accepted.recv()).await.unwrap();
    let mut other = connection.spawn_stream().await.unwrap().unwrap();
    other
        .write_request_header(request_header("GET", b"/health/live"), true)
        .unwrap();
    let mut sibling = fixture_io(accepted.recv()).await.unwrap();

    let idle = Duration::from_secs(10);
    receiving.set_read_timeout(Some(idle));
    assert_eq!(receiving.get_read_timeout(), Some(idle));
    let short_wait = Duration::from_secs(6);

    time::pause();
    assert!(
        time::timeout(short_wait, receiving.read_body_or_idle(false))
            .await
            .is_err()
    );
    time::resume();
    let chunk = Bytes::from_static(b"fixture data");
    upload
        .write_request_body(chunk.clone(), false)
        .await
        .unwrap();
    assert_eq!(
        fixture_io(receiving.read_body_or_idle(false))
            .await
            .unwrap(),
        Some(chunk),
    );

    // A new wait gets the full budget after a nonempty body read.
    time::pause();
    assert!(
        time::timeout(short_wait, receiving.read_body_or_idle(false))
            .await
            .is_err()
    );
    time::resume();
    upload
        .write_request_body(Bytes::new(), false)
        .await
        .unwrap();
    receiving.set_read_timeout(Some(idle));

    // The canceled read and an empty write leave the existing deadline in force.
    // An h2 client may discard an empty write locally.
    time::pause();
    let failure = time::timeout(Duration::from_secs(5), async {
        match receiving.read_body_or_idle(false).await {
            Err(failure) => failure,
            Ok(Some(data)) if data.is_empty() => {
                receiving.read_body_or_idle(false).await.unwrap_err()
            }
            _ => panic!("no body progress was expected"),
        }
    })
    .await
    .expect("the earlier idle deadline should expire first");
    assert_eq!(failure.etype(), &ErrorType::ReadTimedout);
    assert_eq!(failure.esource, ErrorSource::Downstream);
    time::resume();

    let api_error = ApiError::from_proxy_failure(&failure, None);
    let body = Bytes::from(api_error.json("r_fixture"));
    let mut header = ResponseHeader::build(api_error.status, None).unwrap();
    header
        .insert_header("content-length", body.len().to_string())
        .unwrap();
    receiving
        .write_response_header(Box::new(header))
        .await
        .unwrap();
    receiving
        .write_response_body(body.clone(), true)
        .await
        .unwrap();
    drop(receiving);
    fixture_io(upload.read_response_header()).await.unwrap();
    assert_eq!(
        upload.response_header().unwrap().status,
        http::StatusCode::REQUEST_TIMEOUT
    );
    assert_eq!(
        fixture_io(upload.read_response_body()).await.unwrap(),
        Some(body),
    );

    let header = ResponseHeader::build(200, None).unwrap();
    sibling
        .write_response_header(Box::new(header))
        .await
        .unwrap();
    sibling
        .write_response_body(Bytes::new(), true)
        .await
        .unwrap();
    fixture_io(other.read_response_header()).await.unwrap();
    assert_eq!(
        other.response_header().unwrap().status,
        http::StatusCode::OK
    );
    driver.abort();
}
