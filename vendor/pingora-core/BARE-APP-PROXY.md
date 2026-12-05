# Pingora core source

This directory contains Pingora `pingora-core` 0.9.1 from crates.io. The source revision is `f86ffda5d3ae5c3baf5125682138b33b26c01b08`. The published archive has SHA-256 `a535f47f65fdcb003f9e1df04cd18e614c128dfe9388acce3f211ae38ac14d68`.

BareAppProxy adds an optional downstream HTTP/2 handshake deadline in `src/apps/mod.rs`. When an established HTTP/2 connection reaches its idle deadline, `src/protocols/http/v2/server.rs` sends a GOAWAY with a bounded flush before closing it.

The downstream server also passes its header receive deadline to the vendored h2 decoder and retains Pingora's default decoded header size and concurrency limits.

BareAppProxy also routes the downstream read timeout to HTTP/2 sessions. The request-body read deadline persists across canceled reads and resets after receipt of nonempty data or the end of the body. Storage reads inspect the actual stream end state independently of Content-Length before routing.

When updating Pingora, check these behaviors with the Rust tests and the local HTTP/2 integration suite. [Upstream release](https://github.com/cloudflare/pingora/releases/tag/0.9.1) · [License](LICENSE)
