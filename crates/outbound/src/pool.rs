//! Bounded per-origin HTTP/1.1 connection pool.

use std::collections::HashMap;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

use hyper::client::conn::http1;
use hyper_util::rt::TokioIo;
use rustls::pki_types::ServerName;
use rustls::{ClientConfig, RootCertStore};
use tokio::net::TcpStream;
use tokio::sync::{Mutex, Semaphore};
use tokio_rustls::TlsConnector;

const IDLE_TIMEOUT: Duration = Duration::from_secs(60);

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct Origin {
    pub scheme: String,
    pub host: String,
    pub port: u16,
}

impl Origin {
    pub fn is_https(&self) -> bool {
        self.scheme == "https"
    }

    pub fn host_header(&self) -> String {
        let default_port = if self.is_https() { 443 } else { 80 };
        if self.port == default_port {
            self.host.clone()
        } else {
            format!("{}:{}", self.host, self.port)
        }
    }
}

pub struct PooledConn {
    pub sender: http1::SendRequest<http_body_util::Full<bytes::Bytes>>,
    last_used: Instant,
}

struct OriginPool {
    idle: Mutex<Vec<PooledConn>>,
    slots: Arc<Semaphore>,
}

pub struct Pool {
    max_per_origin: usize,
    origins: Mutex<HashMap<Origin, Arc<OriginPool>>>,
    closed: Mutex<bool>,
}

fn tls_config() -> &'static Arc<ClientConfig> {
    static CONFIG: OnceLock<Arc<ClientConfig>> = OnceLock::new();
    CONFIG.get_or_init(|| {
        let mut roots = RootCertStore::empty();
        roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
        Arc::new(
            ClientConfig::builder()
                .with_root_certificates(roots)
                .with_no_client_auth(),
        )
    })
}

#[derive(Debug)]
pub enum ConnectErr {
    Connect,
    Tls,
    Timeout,
    Closed,
}

impl Pool {
    pub fn new(max_per_origin: usize) -> Self {
        Self {
            max_per_origin: max_per_origin.max(1),
            origins: Mutex::new(HashMap::new()),
            closed: Mutex::new(false),
        }
    }

    pub async fn close(&self) {
        *self.closed.lock().await = true;
        let mut origins = self.origins.lock().await;
        origins.clear();
    }

    async fn origin_pool(&self, origin: &Origin) -> Result<Arc<OriginPool>, ConnectErr> {
        if *self.closed.lock().await {
            return Err(ConnectErr::Closed);
        }
        let mut map = self.origins.lock().await;
        Ok(map
            .entry(origin.clone())
            .or_insert_with(|| {
                Arc::new(OriginPool {
                    idle: Mutex::new(Vec::new()),
                    slots: Arc::new(Semaphore::new(self.max_per_origin)),
                })
            })
            .clone())
    }

    pub async fn acquire(
        &self,
        origin: &Origin,
        connect_timeout: Duration,
    ) -> Result<(PooledConn, tokio::sync::OwnedSemaphorePermit), ConnectErr> {
        let opool = self.origin_pool(origin).await?;
        let permit = Arc::clone(&opool.slots)
            .acquire_owned()
            .await
            .map_err(|_| ConnectErr::Closed)?;
        let now = Instant::now();
        while let Some(conn) = {
            let mut guard = opool.idle.lock().await;
            guard.pop()
        } {
            if now.duration_since(conn.last_used) < IDLE_TIMEOUT && !conn.sender.is_closed() {
                return Ok((conn, permit));
            }
        }
        let conn = open_conn(origin, connect_timeout).await?;
        Ok((conn, permit))
    }

    pub async fn release(&self, origin: &Origin, mut conn: PooledConn) {
        if *self.closed.lock().await || conn.sender.is_closed() {
            return;
        }
        if let Ok(opool) = self.origin_pool(origin).await {
            conn.last_used = Instant::now();
            opool.idle.lock().await.push(conn);
        }
    }
}

async fn open_conn(origin: &Origin, timeout: Duration) -> Result<PooledConn, ConnectErr> {
    let addr = (origin.host.as_str(), origin.port);
    let tcp = tokio::time::timeout(timeout, TcpStream::connect(addr))
        .await
        .map_err(|_| ConnectErr::Timeout)?
        .map_err(|_| ConnectErr::Connect)?;
    if origin.is_https() {
        let server_name = ServerName::try_from(origin.host.clone()).map_err(|_| ConnectErr::Tls)?;
        let tls = tokio::time::timeout(
            timeout,
            TlsConnector::from(Arc::clone(tls_config())).connect(server_name, tcp),
        )
        .await
        .map_err(|_| ConnectErr::Timeout)?
        .map_err(|_| ConnectErr::Tls)?;
        let (sender, conn) = http1::handshake(TokioIo::new(tls))
            .await
            .map_err(|_| ConnectErr::Tls)?;
        tokio::spawn(async move {
            let _ = conn.await;
        });
        return Ok(PooledConn {
            sender,
            last_used: Instant::now(),
        });
    }
    let (sender, conn) = http1::handshake(TokioIo::new(tcp))
        .await
        .map_err(|_| ConnectErr::Connect)?;
    tokio::spawn(async move {
        let _ = conn.await;
    });
    Ok(PooledConn {
        sender,
        last_used: Instant::now(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn origin_host_header_omits_default_ports() {
        let http_default = Origin {
            scheme: "http".into(),
            host: "example.com".into(),
            port: 80,
        };
        assert_eq!(http_default.host_header(), "example.com");
        let custom = Origin {
            scheme: "https".into(),
            host: "example.com".into(),
            port: 8443,
        };
        assert_eq!(custom.host_header(), "example.com:8443");
    }
}
