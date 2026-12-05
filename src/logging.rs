use std::{
    fs::File,
    io::{self, Write},
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::{self, Receiver, SyncSender},
        Arc, Mutex,
    },
    thread,
    time::Duration,
};

type LogSender = Arc<Mutex<Option<SyncSender<Vec<u8>>>>>;

#[derive(Clone)]
pub struct LogWriter {
    sender: LogSender,
    dropped: Arc<AtomicUsize>,
}

pub struct LogGuard {
    sender: LogSender,
    finished: Receiver<()>,
}

#[cfg(unix)]
pub fn duplicate(output: impl std::os::fd::AsFd) -> io::Result<File> {
    output.as_fd().try_clone_to_owned().map(File::from)
}

#[cfg(windows)]
pub fn duplicate(output: impl std::os::windows::io::AsHandle) -> io::Result<File> {
    output.as_handle().try_clone_to_owned().map(File::from)
}

pub fn start(mut output: File, capacity: usize) -> io::Result<(LogWriter, LogGuard)> {
    let (sender, receiver) = mpsc::sync_channel::<Vec<u8>>(capacity);
    let sender = Arc::new(Mutex::new(Some(sender)));
    let dropped = Arc::new(AtomicUsize::new(0));
    let worker_dropped = Arc::clone(&dropped);
    let (done, finished) = mpsc::channel();
    // Own the OS handle so a blocked write cannot hold a global stdio lock.
    thread::Builder::new()
        .name("bap-log".to_owned())
        .spawn(move || {
            for line in receiver {
                if output.write_all(&line).is_err() {
                    worker_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            let _ = done.send(());
        })?;
    let writer = LogWriter {
        sender: Arc::clone(&sender),
        dropped,
    };
    Ok((writer, LogGuard { sender, finished }))
}

impl LogWriter {
    pub fn dropped_lines(&self) -> usize {
        self.dropped.load(Ordering::Relaxed)
    }
}

impl Write for LogWriter {
    fn write(&mut self, line: &[u8]) -> io::Result<usize> {
        let entry = line.to_vec();
        let sender = self.sender.lock().expect("log sender mutex");
        if sender
            .as_ref()
            .is_some_and(|queue| queue.try_send(entry).is_err())
        {
            self.dropped.fetch_add(1, Ordering::Relaxed);
        }
        Ok(line.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl Drop for LogGuard {
    fn drop(&mut self) {
        // Close admission and give the worker a bounded chance to flush.
        // A stalled sink must never be written from the shutdown thread.
        self.sender.lock().expect("log sender mutex").take();
        let _ = self.finished.recv_timeout(Duration::from_secs(1));
    }
}
