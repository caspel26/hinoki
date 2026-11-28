//! Cross-thread wake pipe for the asyncio event loop.
//!
//! Tokio threads ring the wake descriptor when a queue transitions from empty
//! to non-empty; the asyncio loop watches the read descriptor with
//! `add_reader` and calls [`WakeReceiver::clear`] before draining.
//!
//! On Linux this uses a single `eventfd(EFD_NONBLOCK | EFD_CLOEXEC)` (no
//! socket buffer allocation; one 8-byte read drains all accumulated wakes).
//! On other Unix targets (macOS) it uses a non-blocking `UnixStream::pair()`.

#[cfg(target_os = "linux")]
mod imp {
    use std::io;
    use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::Arc;

    struct Shared {
        fd: OwnedFd,
        closed: AtomicBool,
    }

    impl Shared {
        #[allow(unsafe_code)]
        fn write_one(&self) {
            let val: u64 = 1;
            // SAFETY: `self.fd` is a valid open eventfd owned by `Shared` for
            // the lifetime of `&self`, and `val` points to 8 readable bytes.
            let _ = unsafe {
                libc::write(
                    self.fd.as_raw_fd(),
                    (&val as *const u64).cast::<libc::c_void>(),
                    std::mem::size_of::<u64>(),
                )
            };
        }
    }

    struct SenderGuard {
        shared: Arc<Shared>,
    }

    impl Drop for SenderGuard {
        fn drop(&mut self) {
            self.shared.closed.store(true, Ordering::Release);
            self.shared.write_one();
        }
    }

    #[derive(Clone)]
    pub(crate) struct WakeSender {
        guard: Arc<SenderGuard>,
    }

    pub(crate) struct WakeReceiver {
        shared: Arc<Shared>,
    }

    #[allow(unsafe_code)]
    pub(crate) fn pair() -> io::Result<(WakeReceiver, WakeSender)> {
        // SAFETY: `eventfd` with valid flags creates a fresh file descriptor
        // or returns -1 with errno set.
        let raw = unsafe { libc::eventfd(0, libc::EFD_NONBLOCK | libc::EFD_CLOEXEC) };
        if raw < 0 {
            return Err(io::Error::last_os_error());
        }
        // SAFETY: `raw` is a newly created, owned eventfd descriptor.
        let fd = unsafe { OwnedFd::from_raw_fd(raw) };
        let shared = Arc::new(Shared {
            fd,
            closed: AtomicBool::new(false),
        });
        let receiver = WakeReceiver {
            shared: Arc::clone(&shared),
        };
        let sender = WakeSender {
            guard: Arc::new(SenderGuard { shared }),
        };
        Ok((receiver, sender))
    }

    impl WakeSender {
        pub(crate) fn ring(&self) {
            self.guard.shared.write_one();
        }
    }

    impl WakeReceiver {
        pub(crate) fn as_raw_fd(&self) -> RawFd {
            self.shared.fd.as_raw_fd()
        }

        /// Drain pending wakes. Returns `false` once all senders have dropped.
        #[allow(unsafe_code)]
        pub(crate) fn clear(&self) -> bool {
            let mut buf: u64 = 0;
            loop {
                // SAFETY: `self.shared.fd` is a valid open eventfd and `buf`
                // provides 8 writable bytes.
                let res = unsafe {
                    libc::read(
                        self.shared.fd.as_raw_fd(),
                        (&mut buf as *mut u64).cast::<libc::c_void>(),
                        std::mem::size_of::<u64>(),
                    )
                };
                if res >= 0 {
                    break;
                }
                let err = io::Error::last_os_error();
                if err.kind() != io::ErrorKind::Interrupted {
                    break;
                }
            }
            !self.shared.closed.load(Ordering::Acquire)
        }
    }
}

#[cfg(not(target_os = "linux"))]
mod imp {
    use std::io::{self, ErrorKind, Read, Write};
    use std::os::fd::{AsRawFd, RawFd};
    use std::os::unix::net::UnixStream;
    use std::sync::Arc;

    struct SenderInner {
        writer: UnixStream,
        /// Keeps the read end open while senders exist so a late wake never
        /// hits `EPIPE` if the receiver dropped first.
        _reader_keepalive: UnixStream,
    }

    #[derive(Clone)]
    pub(crate) struct WakeSender {
        inner: Arc<SenderInner>,
    }

    pub(crate) struct WakeReceiver {
        reader: UnixStream,
    }

    pub(crate) fn pair() -> io::Result<(WakeReceiver, WakeSender)> {
        let (reader, writer) = UnixStream::pair()?;
        reader.set_nonblocking(true)?;
        writer.set_nonblocking(true)?;
        let keepalive = reader.try_clone()?;
        Ok((
            WakeReceiver { reader },
            WakeSender {
                inner: Arc::new(SenderInner {
                    writer,
                    _reader_keepalive: keepalive,
                }),
            },
        ))
    }

    impl WakeSender {
        pub(crate) fn ring(&self) {
            // `WouldBlock` means a wake is already pending, which is as good as ours.
            let mut writer = &self.inner.writer;
            let _ = writer.write(&[1]);
        }
    }

    impl WakeReceiver {
        pub(crate) fn as_raw_fd(&self) -> RawFd {
            self.reader.as_raw_fd()
        }

        /// Drain pending wakes. Returns `false` once all senders have dropped (EOF).
        pub(crate) fn clear(&self) -> bool {
            let mut buf = [0u8; 64];
            let mut reader = &self.reader;
            loop {
                match reader.read(&mut buf) {
                    Ok(0) => return false,
                    Ok(n) if n < buf.len() => return true,
                    Ok(_) => {}
                    Err(e) if e.kind() == ErrorKind::Interrupted => {}
                    Err(_) => return true,
                }
            }
        }
    }
}

pub(crate) use imp::{pair, WakeReceiver, WakeSender};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ring_clear_and_shutdown_signal() {
        let (rx, tx) = pair().unwrap();
        assert!(rx.as_raw_fd() >= 0);
        tx.ring();
        tx.ring();
        assert!(rx.clear());
        // Clearing again when idle still reports open.
        assert!(rx.clear());
        let tx2 = tx.clone();
        drop(tx);
        assert!(rx.clear());
        drop(tx2);
        assert!(!rx.clear());
    }
}
