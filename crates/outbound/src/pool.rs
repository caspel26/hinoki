//! Bounded per-origin HTTP/1.1 connection pool.

use std::collections::HashMap;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, SocketAddr};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use hyper::client::conn::http1;
use hyper_util::rt::TokioIo;
use rustls::pki_types::ServerName;
use rustls::ClientConfig;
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
    /// This client's own TLS configuration: pools are never shared between clients.
    tls: Arc<ClientConfig>,
    allow_private_addresses: bool,
}

#[derive(Debug)]
pub enum ConnectErr {
    Connect,
    Tls,
    Timeout,
    Closed,
    BlockedAddress,
}

impl Pool {
    pub fn new(max_per_origin: usize) -> Self {
        Self::with_tls(max_per_origin, crate::tls::default_config())
    }

    pub fn with_tls(max_per_origin: usize, tls: Arc<ClientConfig>) -> Self {
        Self::with_config(max_per_origin, tls, false)
    }

    pub fn with_config(
        max_per_origin: usize,
        tls: Arc<ClientConfig>,
        allow_private_addresses: bool,
    ) -> Self {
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
            tls,
            allow_private_addresses,
        }
    }

    pub async fn close(&self) {
        let _ = self.cleanup_stop.send(true);
        *self.closed.lock().await = true;
        let mut origins = self.origins.lock().await;
        for pool in origins.values() {
            // Fails the requests still waiting for a slot.
            pool.slots.close();
        }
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
        let conn = open_conn(origin, deadline, &self.tls, self.allow_private_addresses).await?;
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

pub fn is_disallowed_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => is_disallowed_v4(v4),
        IpAddr::V6(v6) => is_disallowed_v6(v6),
    }
}

fn is_disallowed_v4(v4: Ipv4Addr) -> bool {
    let octets = v4.octets();
    let is_this_network = octets[0] == 0;
    let is_cgnat = octets[0] == 100 && (octets[1] & 0b1100_0000) == 64;
    let is_ietf_protocol = octets[0] == 192 && octets[1] == 0 && octets[2] == 0;
    let is_benchmarking = octets[0] == 198 && (octets[1] & 0xfe) == 18;
    let is_reserved = octets[0] >= 240;
    v4.is_loopback()
        || v4.is_private()
        || v4.is_link_local()
        || v4.is_multicast()
        || v4.is_unspecified()
        || v4.is_broadcast()
        || v4.is_documentation()
        || is_this_network
        || is_cgnat
        || is_ietf_protocol
        || is_benchmarking
        || is_reserved
}

fn embedded_ipv4(v6: Ipv6Addr) -> Option<Ipv4Addr> {
    if let Some(v4) = v6.to_ipv4() {
        return Some(v4);
    }
    let seg = v6.segments();
    // NAT64 well-known prefix 64:ff9b::/96 carries the target IPv4 in the last 32 bits.
    if seg[0] == 0x0064 && seg[1] == 0xff9b && seg[2..6] == [0, 0, 0, 0] {
        return Some(Ipv4Addr::from(((seg[6] as u32) << 16) | (seg[7] as u32)));
    }
    // 6to4 prefix 2002::/16 carries the IPv4 address in segments 1..=2.
    if seg[0] == 0x2002 {
        return Some(Ipv4Addr::from(((seg[1] as u32) << 16) | (seg[2] as u32)));
    }
    None
}

fn is_disallowed_v6(v6: Ipv6Addr) -> bool {
    if let Some(v4) = embedded_ipv4(v6) {
        return is_disallowed_v4(v4);
    }
    let seg = v6.segments();
    let is_nat64_local = seg[0] == 0x0064 && seg[1] == 0xff9b && seg[2] == 0x0001;
    let is_teredo = seg[0] == 0x2001 && seg[1] == 0;
    let is_documentation = seg[0] == 0x2001 && seg[1] == 0x0db8;
    let is_discard = seg[0] == 0x0100 && seg[1..4] == [0, 0, 0];
    let is_site_local = (seg[0] & 0xffc0) == 0xfec0;
    v6.is_loopback()
        || v6.is_unspecified()
        || v6.is_multicast()
        || v6.is_unique_local()
        || v6.is_unicast_link_local()
        || is_nat64_local
        || is_teredo
        || is_documentation
        || is_discard
        || is_site_local
}

async fn resolve_and_check(
    host: &str,
    port: u16,
    deadline: Instant,
    allow_private_addresses: bool,
) -> Result<Vec<SocketAddr>, ConnectErr> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    let addrs: Vec<SocketAddr> =
        tokio::time::timeout(remaining, tokio::net::lookup_host((host, port)))
            .await
            .map_err(|_| ConnectErr::Timeout)?
            .map_err(|_| ConnectErr::Connect)?
            .collect();
    if addrs.is_empty() {
        return Err(ConnectErr::Connect);
    }
    if !allow_private_addresses && addrs.iter().any(|addr| is_disallowed_ip(addr.ip())) {
        return Err(ConnectErr::BlockedAddress);
    }
    Ok(addrs)
}

async fn open_conn(
    origin: &Origin,
    deadline: Instant,
    config: &Arc<ClientConfig>,
    allow_private_addresses: bool,
) -> Result<PooledConn, ConnectErr> {
    let remaining = || deadline.saturating_duration_since(Instant::now());
    // An IPv6 literal is bracketed in a URL, not in an address or a server name.
    let host = origin.host.trim_start_matches('[').trim_end_matches(']');
    let addrs = resolve_and_check(host, origin.port, deadline, allow_private_addresses).await?;
    let tcp = tokio::time::timeout(remaining(), TcpStream::connect(addrs.as_slice()))
        .await
        .map_err(|_| ConnectErr::Timeout)?
        .map_err(|_| ConnectErr::Connect)?;
    if origin.is_https() {
        let server_name = ServerName::try_from(host.to_owned()).map_err(|_| ConnectErr::Tls)?;
        let tls = tokio::time::timeout(
            remaining(),
            TlsConnector::from(Arc::clone(config)).connect(server_name, tcp),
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
            let pool = Pool::with_config(1, crate::tls::default_config(), true);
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

    fn runtime() -> tokio::runtime::Runtime {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
    }

    #[test]
    fn a_bracketed_ipv6_host_connects() {
        let Ok(listener) = std::net::TcpListener::bind("[::1]:0") else {
            return; // no IPv6 loopback on this machine
        };
        let origin = Origin {
            scheme: "http".into(),
            host: "[::1]".into(),
            port: listener.local_addr().unwrap().port(),
        };
        runtime().block_on(async {
            let pool = Pool::with_config(1, crate::tls::default_config(), true);
            assert!(pool.acquire(&origin, Duration::from_secs(1)).await.is_ok());
            pool.close().await;
        });
    }

    #[test]
    fn closing_fails_a_request_waiting_for_a_slot() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let origin = Origin {
            scheme: "http".into(),
            host: "127.0.0.1".into(),
            port: listener.local_addr().unwrap().port(),
        };
        runtime().block_on(async {
            let pool = Arc::new(Pool::with_config(1, crate::tls::default_config(), true));
            let active = pool.acquire(&origin, Duration::from_secs(1)).await.unwrap();
            let (waiting_pool, waiting_origin) = (Arc::clone(&pool), origin.clone());
            let waiting = tokio::spawn(async move {
                waiting_pool
                    .acquire(&waiting_origin, Duration::from_secs(1))
                    .await
                    .map(|_| ())
            });
            tokio::time::sleep(Duration::from_millis(30)).await;
            pool.close().await;
            drop(active);
            assert!(matches!(waiting.await.unwrap(), Err(ConnectErr::Closed)));
        });
    }

    #[test]
    fn is_disallowed_ip_blocks_non_public_ranges() {
        let blocked = [
            "127.0.0.1",
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "169.254.169.254",
            "100.64.0.1",
            "100.127.255.254",
            "0.0.0.0",
            "0.0.0.1",
            "192.0.0.1",
            "192.0.2.1",
            "198.18.0.1",
            "224.0.0.1",
            "240.0.0.1",
            "255.255.255.255",
            "::1",
            "::",
            "fc00::1",
            "fd12:3456::1",
            "fe80::1",
            "fec0::1",
            "ff02::1",
            "100::1",
            "2001::1",
            "2001:db8::1",
            "64:ff9b::169.254.169.254",
            "64:ff9b::10.0.0.1",
            "64:ff9b:1::1",
            "2002:7f00:0001::1",
            "2002:a9fe:a9fe::1",
            "::127.0.0.1",
            "::169.254.169.254",
            "::ffff:127.0.0.1",
            "::ffff:10.0.0.1",
            "::ffff:169.254.169.254",
            "::ffff:100.64.0.1",
        ];
        for raw in blocked {
            let ip: IpAddr = raw.parse().unwrap();
            assert!(is_disallowed_ip(ip), "expected {raw} to be disallowed");
        }
        let allowed = ["93.184.216.34", "1.1.1.1", "2606:2800:220:1::1"];
        for raw in allowed {
            let ip: IpAddr = raw.parse().unwrap();
            assert!(!is_disallowed_ip(ip), "expected {raw} to be allowed");
        }
    }
}
