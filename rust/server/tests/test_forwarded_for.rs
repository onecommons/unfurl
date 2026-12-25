// Copyright (c) 2026 Adam Souzis
// SPDX-License-Identifier: MIT
//! The `X-Forwarded-For` the backend receives, from the running server: the
//! client's address comes from the connection, which a router called
//! directly doesn't have.

use axum::http::HeaderMap;
use std::process::{Child, Command, Stdio};
use std::time::Duration;

struct Server(Child);

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

/// A backend that answers with the `X-Forwarded-For` headers it was sent.
async fn echo_backend() -> String {
    let app = axum::Router::new().fallback(|headers: HeaderMap| async move {
        headers
            .get_all("x-forwarded-for")
            .iter()
            .map(|v| v.to_str().unwrap().to_owned())
            .collect::<Vec<_>>()
            .join(" | ")
    });
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    url
}

fn free_port() -> u16 {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    listener.local_addr().unwrap().port()
}

async fn sent_to_backend(client: &reqwest::Client, url: &str, received: &[&str]) -> String {
    let mut request = client.get(url);
    for value in received {
        request = request.header("x-forwarded-for", *value);
    }
    request.send().await.unwrap().text().await.unwrap()
}

#[tokio::test]
async fn the_backend_is_sent_the_clients_address() {
    let backend = echo_backend().await;
    let port = free_port();
    let _server = Server(
        Command::new(env!("CARGO_BIN_EXE_unfurl-server"))
            .env_clear()
            .env("UNFURL_HOST", "127.0.0.1")
            .env("UNFURL_PORT", port.to_string())
            .env("UNFURL_BACKEND_URL", backend)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
            .expect("unfurl-server"),
    );
    let url = format!("http://127.0.0.1:{port}/health");
    let client = reqwest::Client::builder().no_proxy().build().unwrap();
    for _ in 0..100 {
        if client.get(&url).send().await.is_ok() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }

    assert_eq!(sent_to_backend(&client, &url, &[]).await, "127.0.0.1");
    assert_eq!(
        sent_to_backend(&client, &url, &["192.0.2.7"]).await,
        "192.0.2.7, 127.0.0.1"
    );
    // one header per proxy is the same list as one header with commas
    assert_eq!(
        sent_to_backend(&client, &url, &["192.0.2.7", "198.51.100.2"]).await,
        "192.0.2.7, 198.51.100.2, 127.0.0.1"
    );
}
