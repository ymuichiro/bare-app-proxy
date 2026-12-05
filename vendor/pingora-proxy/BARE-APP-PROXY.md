# Pingora proxy source

This directory contains Pingora `pingora-proxy` 0.9.1 from crates.io. The source revision is `f86ffda5d3ae5c3baf5125682138b33b26c01b08`. The published archive has SHA-256 `8e3d5670490740405ecc8c6f75c3fcbce4d24f7adaffb355ca44550e7918e358`.

BareAppProxy adds the optional `ProxyHttp::upstream_deadline` method in `src/proxy_trait.rs` and applies it around the upstream attempt in `src/lib.rs`. Dropping an expired attempt releases its upstream connection. The existing proxy error path retains the downstream response state and can send an error or close the individual stream.

The optional `ProxyHttp::downstream_h1_header_timeout` method adds a deadline around the complete HTTP/1 header read in `src/lib.rs`. An expired read drops the connection before request dispatch.

The optional `ProxyHttp::defer_upstream_read_timeout` method starts the HTTP/1 upstream response timeout after the request is sent. The proxy continues to read and forward early responses during upload. An expected 100 Continue and an early final response use the configured read timeout.

When updating Pingora, check support for these deadlines and run the timeout cases in both local integration suites. [Upstream release](https://github.com/cloudflare/pingora/releases/tag/0.9.1) · [License](LICENSE)
