//! PyO3 bindings for ``hinoki-outbound``.

use std::collections::HashSet;
use std::sync::Arc;
use std::time::Duration;

use hinoki_outbound::{
    check_base_url, redact_header_value, redact_url, request_headers, resolve_request_url,
    ClientConfig, OutboundClient as RustClient, OutboundError as RustErr, RequestSpec, RetryPolicy,
    Timeouts, TlsSettings,
};
use pyo3::create_exception;
use pyo3::exceptions::{PyException, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;

create_exception!(hinoki.core, HTTPClientError, PyException);
create_exception!(hinoki.core, ClientTimeoutError, HTTPClientError);
create_exception!(hinoki.core, ClientConnectError, HTTPClientError);
create_exception!(hinoki.core, ClientTLSError, HTTPClientError);
create_exception!(hinoki.core, ClientResponseTooLargeError, HTTPClientError);
create_exception!(hinoki.core, ClientRedirectError, HTTPClientError);
create_exception!(hinoki.core, ClientProtocolError, HTTPClientError);

#[pyclass(module = "hinoki.core", name = "NativeHTTPClient")]
pub struct PyHttpClient {
    inner: Arc<RustClient>,
    default_retry: RetryPolicy,
    default_timeouts: Timeouts,
}

#[pymethods]
impl PyHttpClient {
    #[new]
    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (
        base_url=None,
        default_headers=Vec::new(),
        connect_timeout_ms=5_000,
        read_timeout_ms=30_000,
        total_timeout_ms=60_000,
        retry_attempts=1,
        retry_statuses=vec![502, 503, 504],
        retry_methods=vec!["GET".to_owned(), "HEAD".to_owned(), "OPTIONS".to_owned(), "PUT".to_owned(), "DELETE".to_owned()],
        max_per_origin=16,
        follow_redirects=false,
        max_redirects=5,
        max_response_bytes=16 * 1024 * 1024,
        tls_cert=None,
        tls_key=None,
        tls_ca=None,
        tls_verify=true,
        allow_private_addresses=false,
    ))]
    fn new(
        base_url: Option<String>,
        default_headers: Vec<(String, String)>,
        connect_timeout_ms: u64,
        read_timeout_ms: u64,
        total_timeout_ms: u64,
        retry_attempts: u32,
        retry_statuses: Vec<u16>,
        retry_methods: Vec<String>,
        max_per_origin: usize,
        follow_redirects: bool,
        max_redirects: usize,
        max_response_bytes: usize,
        tls_cert: Option<String>,
        tls_key: Option<String>,
        tls_ca: Option<String>,
        tls_verify: bool,
        allow_private_addresses: bool,
    ) -> PyResult<Self> {
        let timeouts = Timeouts {
            connect: Duration::from_millis(connect_timeout_ms.max(1)),
            read: Duration::from_millis(read_timeout_ms.max(1)),
            total: Duration::from_millis(total_timeout_ms.max(1)),
        };
        let retry = RetryPolicy {
            attempts: retry_attempts.max(1),
            on_status: retry_statuses.into_iter().collect::<HashSet<u16>>(),
            methods: retry_methods
                .into_iter()
                .map(|m| m.to_ascii_uppercase())
                .collect::<HashSet<String>>(),
        };
        if let Some(base) = &base_url {
            check_base_url(base).map_err(map_outbound_err)?;
        }
        let config = ClientConfig {
            base_url,
            default_headers,
            timeouts,
            retry: retry.clone(),
            max_per_origin: max_per_origin.max(1),
            follow_redirects,
            max_redirects,
            max_response_bytes: max_response_bytes.max(1),
            allow_private_addresses,
        };
        let tls = TlsSettings {
            cert_pem: tls_cert,
            key_pem: tls_key,
            ca_pem: tls_ca,
            verify: tls_verify,
        };
        let client = RustClient::with_tls(config, &tls)
            .map_err(|err| PyValueError::new_err(err.to_string()))?;
        Ok(Self {
            inner: Arc::new(client),
            default_retry: retry,
            default_timeouts: timeouts,
        })
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (
        method,
        url,
        headers=Vec::new(),
        body=Vec::new(),
        host=None,
        connect_timeout_ms=None,
        read_timeout_ms=None,
        total_timeout_ms=None,
        retry_attempts=None,
        retry_statuses=None,
        retry_methods=None,
        follow_redirects=None,
        max_response_bytes=None,
    ))]
    fn request<'py>(
        &self,
        py: Python<'py>,
        method: String,
        url: String,
        headers: Vec<(String, String)>,
        body: Vec<u8>,
        host: Option<String>,
        connect_timeout_ms: Option<u64>,
        read_timeout_ms: Option<u64>,
        total_timeout_ms: Option<u64>,
        retry_attempts: Option<u32>,
        retry_statuses: Option<Vec<u16>>,
        retry_methods: Option<Vec<String>>,
        follow_redirects: Option<bool>,
        max_response_bytes: Option<usize>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let timeouts = if connect_timeout_ms.is_some()
            || read_timeout_ms.is_some()
            || total_timeout_ms.is_some()
        {
            Some(Timeouts {
                connect: connect_timeout_ms
                    .map(|ms| Duration::from_millis(ms.max(1)))
                    .unwrap_or(self.default_timeouts.connect),
                read: read_timeout_ms
                    .map(|ms| Duration::from_millis(ms.max(1)))
                    .unwrap_or(self.default_timeouts.read),
                total: total_timeout_ms
                    .map(|ms| Duration::from_millis(ms.max(1)))
                    .unwrap_or(self.default_timeouts.total),
            })
        } else {
            None
        };
        let retry =
            if retry_attempts.is_some() || retry_statuses.is_some() || retry_methods.is_some() {
                Some(RetryPolicy {
                    attempts: retry_attempts.unwrap_or(self.default_retry.attempts).max(1),
                    on_status: retry_statuses
                        .unwrap_or_else(|| self.default_retry.on_status.iter().copied().collect())
                        .into_iter()
                        .collect(),
                    methods: retry_methods
                        .unwrap_or_else(|| self.default_retry.methods.iter().cloned().collect())
                        .into_iter()
                        .map(|m| m.to_ascii_uppercase())
                        .collect(),
                })
            } else {
                None
            };
        let spec = RequestSpec {
            method,
            url,
            headers,
            body,
            host,
            timeouts,
            retry,
            follow_redirects,
            max_response_bytes,
        };
        let client = Arc::clone(&self.inner);
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            let resp = client.execute(spec).await.map_err(map_outbound_err)?;
            Python::attach(|py| {
                let py_body = PyBytes::new(py, &resp.body).unbind();
                Ok((resp.status, resp.headers, py_body, resp.url))
            })
        })
    }

    fn close<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let client = Arc::clone(&self.inner);
        pyo3_async_runtimes::tokio::future_into_py(py, async move {
            client.close().await;
            Ok(())
        })
    }
}

#[pyfunction]
fn redact_url_text(raw: &str) -> String {
    redact_url(raw)
}

#[pyfunction]
fn redact_header_text(name: &str, value: &str) -> String {
    redact_header_value(name, value)
}

/// What a request would send, for the in-process fake: the URL and headers.
#[pyfunction]
#[pyo3(signature = (base_url, url, default_headers, headers))]
#[allow(clippy::type_complexity)]
fn prepare_request(
    base_url: Option<&str>,
    url: &str,
    default_headers: Vec<(String, String)>,
    headers: Vec<(String, String)>,
) -> PyResult<(String, Vec<(String, String)>)> {
    let url = resolve_request_url(base_url, url).map_err(map_outbound_err)?;
    let headers = request_headers(&default_headers, &headers).map_err(map_outbound_err)?;
    Ok((url, headers))
}

fn map_outbound_err(err: RustErr) -> PyErr {
    let msg = err.to_string();
    match err {
        RustErr::InvalidUrl(_) => PyValueError::new_err(msg),
        RustErr::ConnectTimeout | RustErr::ReadTimeout | RustErr::TotalTimeout => {
            ClientTimeoutError::new_err(msg)
        }
        RustErr::TlsError => ClientTLSError::new_err(msg),
        RustErr::ConnectError | RustErr::ClientClosed | RustErr::BlockedAddress => {
            ClientConnectError::new_err(msg)
        }
        RustErr::ResponseTooLarge { .. } => ClientResponseTooLargeError::new_err(msg),
        RustErr::TooManyRedirects { .. } => ClientRedirectError::new_err(msg),
        RustErr::InvalidResponse(_) => ClientProtocolError::new_err(msg),
    }
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<PyHttpClient>()?;
    m.add("HTTPClientError", m.py().get_type::<HTTPClientError>())?;
    m.add(
        "ClientTimeoutError",
        m.py().get_type::<ClientTimeoutError>(),
    )?;
    m.add(
        "ClientConnectError",
        m.py().get_type::<ClientConnectError>(),
    )?;
    m.add("ClientTLSError", m.py().get_type::<ClientTLSError>())?;
    m.add(
        "ClientResponseTooLargeError",
        m.py().get_type::<ClientResponseTooLargeError>(),
    )?;
    m.add(
        "ClientRedirectError",
        m.py().get_type::<ClientRedirectError>(),
    )?;
    m.add(
        "ClientProtocolError",
        m.py().get_type::<ClientProtocolError>(),
    )?;
    m.add_function(wrap_pyfunction!(redact_url_text, m)?)?;
    m.add_function(wrap_pyfunction!(redact_header_text, m)?)?;
    m.add_function(wrap_pyfunction!(prepare_request, m)?)?;
    Ok(())
}
