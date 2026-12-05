use std::{
    io,
    pin::Pin,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    task::{ready, Context, Poll},
    time::Duration,
};
use tokio::{
    io::{duplex, AsyncRead, AsyncWrite, DuplexStream, ReadBuf},
    time,
};

struct TestTransport {
    stream: DuplexStream,
    interrupt_next_read: Arc<AtomicBool>,
    interrupted: bool,
}

impl AsyncRead for TestTransport {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buffer: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        if self.interrupted {
            return Poll::Pending;
        }
        if !self.interrupt_next_read.load(Ordering::Relaxed) || buffer.remaining() == 0 {
            return Pin::new(&mut self.stream).poll_read(cx, buffer);
        }
        // Model a stalled read in a memory-only transport. The HTTP/2 client
        // still generates a complete, ordinary request through its public API.
        let mut sample = [0];
        let mut part = ReadBuf::new(&mut sample);
        ready!(Pin::new(&mut self.stream).poll_read(cx, &mut part))?;
        buffer.put_slice(part.filled());
        self.interrupted = !part.filled().is_empty();
        Poll::Ready(Ok(()))
    }
}

impl AsyncWrite for TestTransport {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buffer: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.stream).poll_write(cx, buffer)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_flush(cx)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(cx)
    }
}

fn request() -> http::Request<()> {
    http::Request::get("https://fixture.invalid/api/echo")
        .body(())
        .unwrap()
}

#[tokio::test(start_paused = true)]
async fn server_expires_a_stalled_receive_after_accepting_complete_requests() {
    let limit = Duration::from_millis(100);
    let (client, stream) = duplex(4096);
    let interrupt = Arc::new(AtomicBool::new(false));
    let transport = TestTransport {
        stream,
        interrupt_next_read: interrupt.clone(),
        interrupted: false,
    };
    let server = tokio::spawn(async move {
        let mut connection = h2::server::Builder::new()
            .header_receive_timeout(limit)
            .handshake::<_, bytes::Bytes>(transport)
            .await
            .unwrap();
        for _ in 0..2 {
            let (request, mut respond) = connection.accept().await.unwrap().unwrap();
            assert_eq!(request.uri().path(), "/api/echo");
            respond
                .send_response(http::Response::new(()), true)
                .unwrap();
        }
        let failure = connection
            .accept()
            .await
            .expect("a stalled receive should return an error")
            .expect_err("the incomplete request must stay undispatched");
        assert_eq!(failure.get_io().unwrap().kind(), io::ErrorKind::TimedOut);
    });

    let (mut client, driver) = h2::client::handshake(client).await.unwrap();
    let driver = tokio::spawn(driver);
    for _ in 0..2 {
        client = client.ready().await.unwrap();
        let (response, _) = client.send_request(request(), true).unwrap();
        assert_eq!(response.await.unwrap().status(), http::StatusCode::OK);
        time::advance(limit * 2).await;
    }
    // An idle connection remains reusable. The receive deadline starts only
    // after the transport has exposed some input to the decoder.
    client = client.ready().await.unwrap();
    interrupt.store(true, Ordering::Relaxed);
    let (_response, _body) = client.send_request(request(), true).unwrap();
    time::timeout(Duration::from_secs(1), server)
        .await
        .expect("the decoder's timer must wake a stalled read")
        .unwrap();
    driver.abort();
}
