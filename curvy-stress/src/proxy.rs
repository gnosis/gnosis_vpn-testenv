//! One local HTTP proxy per payer in front of the Curvy relayer: the pool reports no per-request timing.

use std::{
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

use axum::{
    Router,
    body::{Body, Bytes},
    extract::{Request, State},
    http::{HeaderMap, StatusCode, header::CONTENT_TYPE},
    response::{IntoResponse, Response},
};
use serde::Serialize;

/// Below the pool's own 30 s, so that a stalled relayer is recorded here and not only dropped by the pool.
const UPSTREAM_TIMEOUT: Duration = Duration::from_secs(28);
const MAX_REQUEST_BYTES: usize = 4 << 20;

#[derive(Clone, Debug, Serialize)]
pub struct Call {
    #[serde(skip)]
    pub started: Instant,
    #[serde(skip)]
    pub ended: Instant,
    pub path: String,
    /// `None`: no HTTP answer at all.
    pub status: Option<u16>,
    pub error: Option<String>,
}

impl Call {
    pub fn is_submit(&self) -> bool {
        self.path == "/relay/submit"
    }

    /// The pool treats 404 and 409 as answers: an unknown intent and a spend already held.
    pub fn error_class(&self) -> Option<&'static str> {
        let paymaster = self.path.starts_with("/relay/paymaster");
        match self.status {
            None | Some(408 | 500..) if paymaster => Some("paymaster_timeout"),
            None | Some(408 | 500..) => Some("relayer_unreachable"),
            Some(429) => Some("rate_limited"),
            Some(404) if !self.is_submit() => None,
            Some(409) => Some("relayer_conflict"),
            Some(400..) => Some("relayer_refusal"),
            _ => None,
        }
    }
}

pub type Calls = Arc<Mutex<Vec<Call>>>;

#[derive(Clone)]
struct Proxy {
    upstream: String,
    http: reqwest::Client,
    calls: Calls,
}

pub async fn start(upstream: &str) -> anyhow::Result<(String, Calls)> {
    let calls = Calls::default();
    let proxy = Proxy {
        upstream: upstream.trim_end_matches('/').to_owned(),
        http: reqwest::Client::builder().timeout(UPSTREAM_TIMEOUT).build()?,
        calls: calls.clone(),
    };
    let listener = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await?;
    let url = format!("http://{}", listener.local_addr()?);
    tokio::spawn(async move { axum::serve(listener, Router::new().fallback(forward).with_state(proxy)).await });
    Ok((url, calls))
}

async fn forward(State(proxy): State<Proxy>, request: Request) -> Response {
    let (parts, body) = request.into_parts();
    let path = parts.uri.path().to_owned();
    let url = format!("{}{}", proxy.upstream, parts.uri);
    let started = Instant::now();
    let answer = async {
        let body = axum::body::to_bytes(body, MAX_REQUEST_BYTES).await?;
        let mut upstream = proxy.http.request(parts.method, url).body(body);
        if let Some(content_type) = parts.headers.get(CONTENT_TYPE) {
            upstream = upstream.header(CONTENT_TYPE, content_type);
        }
        let answer = upstream.send().await?;
        let (status, content_type) = (answer.status(), answer.headers().get(CONTENT_TYPE).cloned());
        anyhow::Ok((status, content_type, answer.bytes().await?))
    }
    .await;

    let (status, error) = match &answer {
        Ok((status, _, body)) => (Some(status.as_u16()), (status.as_u16() >= 400).then(|| excerpt(body))),
        Err(error) => (None, Some(format!("{error:#}"))),
    };
    let call = Call { started, ended: Instant::now(), path, status, error };
    proxy.calls.lock().expect("not poisoned").push(call);

    match answer {
        Ok((status, content_type, body)) => {
            let headers: HeaderMap = content_type.map(|value| (CONTENT_TYPE, value)).into_iter().collect();
            (status, headers, Body::from(body)).into_response()
        }
        Err(error) => (StatusCode::BAD_GATEWAY, format!("{error:#}")).into_response(),
    }
}

fn excerpt(body: &Bytes) -> String {
    String::from_utf8_lossy(body).chars().take(300).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn requests_pass_through_and_failures_are_recorded() -> anyhow::Result<()> {
        let relayer = tokio::net::TcpListener::bind(("127.0.0.1", 0)).await?;
        let address = relayer.local_addr()?;
        let echo = |request: Request| async move {
            let query = request.uri().query().unwrap_or("").to_owned();
            let body = axum::body::to_bytes(request.into_body(), 1024).await.expect("a short body");
            (StatusCode::UNPROCESSABLE_ENTITY, format!("{query}:{}", String::from_utf8_lossy(&body)))
        };
        let server = tokio::spawn(async move { axum::serve(relayer, Router::new().fallback(echo)).await });

        let (url, calls) = start(&format!("http://{address}/")).await?;
        let http = reqwest::Client::new();
        let answer = http.post(format!("{url}/relay/submit?a=1")).body("proof").send().await?;
        assert_eq!((answer.status().as_u16(), answer.text().await?.as_str()), (422, "a=1:proof"));

        server.abort();
        let _ = server.await;
        let unreachable = reqwest::Client::new().get(format!("{url}/relay/paymaster")).send().await?;
        assert_eq!(unreachable.status(), 502);

        let classes = calls.lock().expect("not poisoned").iter().map(Call::error_class).collect::<Vec<_>>();
        assert_eq!(classes, [Some("relayer_refusal"), Some("paymaster_timeout")]);
        Ok(())
    }
}
