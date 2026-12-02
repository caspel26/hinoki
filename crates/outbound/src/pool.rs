//! Bounded per-origin HTTP/1.1 connection pool.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

use hyper::client::conn::http1;
use hyper_util::rt::TokioIo;
use rustls::pki_types::ServerName;
use rustls::{ClientConfig, RootCertStore};
use tokio::net::TcpStream;
use tokio::sync::{watch, Mutex, Semaphore};
use tokio_rustls::TlsConnector;

const IDLE_TIMEOUT: Duration = Duration::from_secs(60);
const MAX_IDLE_CONNECTIONS: usize = 256;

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
    origins: Arc<Mutex<HashMap<Origin, Arc<OriginPool>>>>,
    closed: Arc<Mutex<bool>>,
    cleanup_started: AtomicBool,
    cleanup_stop: watch::Sender<bool>,
    idle_count: Arc<AtomicUsize>,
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
        let origins = Arc::new(Mutex::new(HashMap::<Origin, Arc<OriginPool>>::new()));
        let closed = Arc::new(Mutex::new(false));
        let (cleanup_stop, _) = watch::channel(false);
        let idle_count = Arc::new(AtomicUsize::new(0));
        Self {
            max_per_origin: max_per_origin.max(1),
            origins,
            closed,
            cleanup_started: AtomicBool::new(false),
            cleanup_stop,
            idle_count,
        }
    }

    pub async fn close(&self) {
        let _ = self.cleanup_stop.send(true);
        *self.closed.lock().await = true;
        let mut origins = self.origins.lock().await;
        origins.clear();
        self.idle_count.store(0, Ordering::Release);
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

    fn start_cleanup(&self) {
        if self.cleanup_started.swap(true, Ordering::AcqRel) {
            return;
        }
        let origins = Arc::clone(&self.origins);
        let closed = Arc::clone(&self.closed);
        let max_per_origin = self.max_per_origin;
        let idle_count = Arc::clone(&self.idle_count);
        let stop = self.cleanup_stop.subscribe();
        tokio::spawn(async move {
            let mut tick = tokio::time::interval(Duration::from_secs(10));
            loop {
                tick.tick().await;
                if *stop.borrow() {
                    break;
                }
                if *closed.lock().await {
                    break;
                }
                let mut map = origins.lock().await;
                let pools: Vec<_> = map.values().cloned().collect();
                let now = Instant::now();
                for pool in &pools {
                    let mut idle = pool.idle.lock().await;
                    let before = idle.len();
                    idle.retain(|conn| {
                        now.duration_since(conn.last_used) < IDLE_TIMEOUT
                            && !conn.sender.is_closed()
                    });
                    decrement_idle(&idle_count, before - idle.len());
                }
                drop(pools);
                map.retain(|_, pool| {
                    Arc::strong_count(pool) > 1
                        || pool.slots.available_permits() < max_per_origin
                        || pool
                            .idle
                            .try_lock()
                            .map(|idle| !idle.is_empty())
                            .unwrap_or(true)
                });
            }
        });
    }

    pub async fn acquire(
        &self,
        origin: &Origin,
        connect_timeout: Duration,
    ) -> Result<(PooledConn, tokio::sync::OwnedSemaphorePermit), ConnectErr> {
        self.start_cleanup();
        let opool = self.origin_pool(origin).await?;
        let permit = Arc::clone(&opool.slots)
            .acquire_owned()
            .await
            .map_err(|_| ConnectErr::Closed)?;
        let now = Instant::now();
        while let Some(conn) = {
            let mut guard = opool.idle.lock().await;
            let conn = guard.pop();
            if conn.is_some() {
                decrement_idle(&self.idle_count, 1);
            }
            conn
        } {
            if now.duration_since(conn.last_used) < IDLE_TIMEOUT && !conn.sender.is_closed() {
                return Ok((conn, permit));
            }
        }
        let deadline = Instant::now() + connect_timeout;
        let conn = open_conn(origin, deadline).await?;
        Ok((conn, permit))
    }

    pub async fn release(&self, origin: &Origin, mut conn: PooledConn) {
        if *self.closed.lock().await || conn.sender.is_closed() {
            return;
        }
        if let Ok(opool) = self.origin_pool(origin).await {
            conn.last_used = Instant::now();
            let mut idle = opool.idle.lock().await;
            idle.push(conn);
            self.idle_count.fetch_add(1, Ordering::AcqRel);
            drop(idle);
            if self.idle_count.load(Ordering::Acquire) > MAX_IDLE_CONNECTIONS {
                self.prune_idle().await;
            }
        }
    }

    async fn prune_idle(&self) {
        let origins = self.origins.lock().await;
        let now = Instant::now();
        let mut idle = Vec::new();
        for (origin, pool) in origins.iter() {
            let mut conns = pool.idle.lock().await;
            let before = conns.len();
            conns.retain(|conn| {
                now.duration_since(conn.last_used) < IDLE_TIMEOUT && !conn.sender.is_closed()
            });
            decrement_idle(&self.idle_count, before - conns.len());
            for conn in conns.iter() {
                idle.push((conn.last_used, origin.clone()));
            }
        }
        let excess = idle.len().saturating_sub(MAX_IDLE_CONNECTIONS);
        idle.sort_by_key(|(last_used, _)| *last_used);
        for (last_used, origin) in idle.into_iter().take(excess) {
            if let Some(pool) = origins.get(&origin) {
                let mut conns = pool.idle.lock().await;
                if let Some(index) = conns.iter().position(|conn| conn.last_used == last_used) {
                    conns.swap_remove(index);
                    decrement_idle(&self.idle_count, 1);
                }
            }
        }
    }
}

fn decrement_idle(count: &AtomicUsize, amount: usize) {
    let mut current = count.load(Ordering::Acquire);
    loop {
        let next = current.saturating_sub(amount);
        match count.compare_exchange_weak(current, next, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return,
            Err(actual) => current = actual,
        }
    }
}

impl Drop for Pool {
    fn drop(&mut self) {
        let _ = self.cleanup_stop.send(true);
    }
}

async fn open_conn(origin: &Origin, deadline: Instant) -> Result<PooledConn, ConnectErr> {
    let remaining = || deadline.saturating_duration_since(Instant::now());
    let addr = (origin.host.as_str(), origin.port);
    let tcp = tokio::time::timeout(remaining(), TcpStream::connect(addr))
        .await
        .map_err(|_| ConnectErr::Timeout)?
        .map_err(|_| ConnectErr::Connect)?;
    if origin.is_https() {
        let server_name = ServerName::try_from(origin.host.clone()).map_err(|_| ConnectErr::Tls)?;
        let tls = tokio::time::timeout(
            remaining(),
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

    #[test]
    fn pool_waits_for_the_active_origin_permit() {
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let address = listener.local_addr().unwrap();
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap();
        runtime.block_on(async {
            let pool = Pool::new(1);
            let origin = Origin {
                scheme: "http".into(),
                host: address.ip().to_string(),
                port: address.port(),
            };
            let active = pool.acquire(&origin, Duration::from_secs(1)).await.unwrap();
            let queued = tokio::time::timeout(
                Duration::from_millis(30),
                pool.acquire(&origin, Duration::from_secs(1)),
            )
            .await;
            assert!(
                queued.is_err(),
                "pool opened another connection over its cap"
            );
            drop(active);
            pool.close().await;
        });
    }
}
