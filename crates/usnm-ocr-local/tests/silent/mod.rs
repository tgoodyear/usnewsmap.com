//! A queue database that takes connections and never answers.
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

pub struct Silent {
    /// A queue location with certificates that load.
    pub location: String,
    connections: Arc<AtomicUsize>,
}

impl Silent {
    /// Keeps its certificates in `dir`.
    pub fn start(dir: &Path) -> Self {
        let (cert, key) = (dir.join("cert.pem"), dir.join("key.pem"));
        let made = std::process::Command::new("openssl")
            .args(["req", "-x509", "-newkey", "ec", "-nodes", "-days", "2"])
            .args(["-pkeyopt", "ec_paramgen_curve:prime256v1"])
            .args(["-subj", "/CN=nobody", "-keyout"])
            .arg(&key)
            .arg("-out")
            .arg(&cert)
            .output()
            .expect("openssl");
        assert!(made.status.success(), "{made:?}");
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let location = format!(
            "postgres://127.0.0.1:{}/none?user=nobody&sslcert={cert}&sslkey={key}&sslrootcert={cert}",
            listener.local_addr().unwrap().port(),
            cert = cert.display(),
            key = key.display(),
        );
        let connections = Arc::new(AtomicUsize::new(0));
        let count = connections.clone();
        std::thread::spawn(move || {
            let mut open = Vec::new();
            for stream in listener.incoming() {
                count.fetch_add(1, Ordering::SeqCst);
                open.push(stream);
            }
        });
        Silent {
            location,
            connections,
        }
    }

    pub fn connections(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }
}
