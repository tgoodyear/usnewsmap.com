//! Starting `llama-server` so that it can't outlive the app.
//!
//! An app that is killed, crashes or gets a plain SIGTERM doesn't stop its server. The server
//! then keeps the GPU's memory, and the restarted task finds the card full. On Linux the kernel
//! kills the server with the app ([`kill_with_parent`]). It does so when the *thread* that
//! started the server ends, and page mode restarts servers from reader threads that end while
//! others still read. So one thread that lasts as long as the app starts every server.
use std::{
    io,
    process::{Child, Command},
};

#[cfg(target_os = "linux")]
pub(crate) fn spawn(mut cmd: Command) -> io::Result<Child> {
    use std::sync::{
        mpsc::{channel, Sender},
        Mutex, PoisonError,
    };
    type Request = (Command, Sender<io::Result<Child>>);
    static SPAWNER: Mutex<Option<Sender<Request>>> = Mutex::new(None);

    usnm_ocr_quality::slot::kill_with_parent(&mut cmd);
    let gone = || io::Error::other("the thread that starts programs has ended");
    let (reply, started) = channel();
    {
        let mut spawner = SPAWNER.lock().unwrap_or_else(PoisonError::into_inner);
        if spawner.is_none() {
            let (requests, queue) = channel::<Request>();
            std::thread::Builder::new()
                .name("spawner".into())
                .spawn(move || {
                    for (mut cmd, reply) in queue {
                        let _ = reply.send(cmd.spawn());
                    }
                })?;
            *spawner = Some(requests);
        }
        let requests = spawner.as_ref().ok_or_else(gone)?;
        requests.send((cmd, reply)).map_err(|_| gone())?;
    }
    started.recv().map_err(|_| gone())?
}

#[cfg(not(target_os = "linux"))]
pub(crate) fn spawn(mut cmd: Command) -> io::Result<Child> {
    cmd.spawn()
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;
    use std::time::Duration;

    /// A page-mode reader thread that restarted the server may end while others still read.
    #[test]
    fn a_server_outlives_the_thread_that_asked_for_it() {
        let mut child = std::thread::spawn(|| {
            let mut cmd = Command::new("sleep");
            cmd.arg("60");
            spawn(cmd).unwrap()
        })
        .join()
        .unwrap();
        std::thread::sleep(Duration::from_millis(300));
        let status = child.try_wait().unwrap();
        let _ = child.kill();
        let _ = child.wait();
        assert!(status.is_none(), "ended with the thread: {status:?}");
    }

    #[test]
    fn a_program_that_is_missing_gives_the_usual_error() {
        let error = spawn(Command::new("/nonexistent/llama-server")).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::NotFound);
    }
}
