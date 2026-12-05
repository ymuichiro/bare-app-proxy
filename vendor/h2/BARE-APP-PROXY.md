# h2 source

This directory contains h2 0.4.20 from crates.io. The source revision is `b0e890842ac16d3c76836fd4fcc06421acb15fa7`. The published archive has SHA-256 `7d29020232d6aa3fb1daca64c1127cf662cf97f254ae16c18c05b8ab635fc118`.

BareAppProxy adds an optional receive deadline to the server decoder for an incomplete header block. The decoder preserves the deadline across continuation frames. The connection driver handles expiry before polling for write capacity and closes the connection as a transport timeout. The application applies the setting to downstream HTTP/2 servers.

When updating h2, run `cargo test --locked --test http2-header-deadline` from the application root and the direct TLS HTTP/2 suite against both storage fixtures. [Upstream source](https://github.com/hyperium/h2/tree/b0e890842ac16d3c76836fd4fcc06421acb15fa7) · [License](LICENSE)
