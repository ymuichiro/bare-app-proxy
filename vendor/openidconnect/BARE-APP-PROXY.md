# OpenID Connect 4.1.0 integration

The source is from the crates.io package for OpenID Connect 4.1.0, upstream
commit `e20ddbb01ca68356f2979bc125f5613ab45b4e7e`. The crate archive SHA-256
is `df0d098a59353679624d406825940139e2b2d554a52b64c9fb1b1bc42a11fe5c`.
The upstream license is in [LICENSE](LICENSE). Cargo.toml.orig records the
upstream manifest. The root lockfile resolves dependencies for BareAppProxy.

The local patch selects stable `rsa` 0.10.0 for RUSTSEC-2023-0071. It adapts
RSA key parsing, padding types and the CSPRNG trait while preserving the
4096-bit public modulus limit. RSA 0.10 enforces a 1024-bit minimum. The
upstream signing and verification tests include public test fixtures. The
upper-bound regression test uses a synthetic modulus.

Remove the local patch after a published upstream release can select an
unaffected RSA version and passes the BareAppProxy OIDC acceptance tests.

[Upstream package](https://docs.rs/crate/openidconnect/4.1.0) · [RustSec advisory](https://rustsec.org/advisories/RUSTSEC-2023-0071.html)
