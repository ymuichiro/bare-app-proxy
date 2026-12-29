# Licenses and notices

BareAppProxy is available under the [MIT License](LICENSE).

The retained [Notelligent UI stylesheet](vendor/notelligent-ui/README.md) is identified separately from the MIT-licensed application source. Its inclusion does not assign a license to the upstream stylesheet.

Third-party dependencies and container images retain their own licenses. The vendored Pingora core and proxy crates and their modifications are covered by the Apache 2.0 license. The vendored h2 and OpenID Connect crates and their modifications are covered by the MIT license. [Pingora core license](vendor/pingora-core/LICENSE) · [Pingora proxy license](vendor/pingora-proxy/LICENSE) · [h2 license](vendor/h2/LICENSE) · [OpenID Connect license](vendor/openidconnect/LICENSE)

The distribution image includes the BareAppProxy license at `/app/build/licenses/bare-app-proxy.txt` and the license and notice files from the locked Rust dependencies under `/app/build/licenses/rust/`. The index records the crate versions, declared licenses, paths and SHA-256 of the included files. Debian's package copyright files are under `/usr/share/doc/` in the image. Verify the notices for the final distribution artifacts before redistribution. [License text supplied from upstream](scripts/rust-notices/README.md)
