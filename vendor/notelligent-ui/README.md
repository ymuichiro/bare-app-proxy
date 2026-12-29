# Notelligent UI source

The [retained stylesheet](../../public/vendor/notelligent-ui/notelligent-ui.css), ECMAScript module and adjacent TypeScript declaration are the unmodified sources from [Notelligent UI 1.1.0](https://github.com/ymuichiro/notelligent-ui/tree/1.1.0/Web), commit `bc6574917ded762ba2972c5ffc0548f282183a02`. The standalone entry serves only the stylesheet. Vite bundles the stylesheet and module into the demo assets. The declaration is available at build time.

From the repository root, verify all sources with `shasum -a 256 -c vendor/notelligent-ui/SHA256SUMS` on macOS or `sha256sum -c vendor/notelligent-ui/SHA256SUMS` on Linux. The distribution image retains this notice and source checksum under `/app/build/licenses/notelligent-ui/`. It contains the standalone stylesheet under `/app/public/vendor/notelligent-ui/`; the demo image additionally contains the bundled frontend assets. To update, check out the intended upstream tag, verify its commit, replace the original files and update the checksum and this reference. Run both entry and demo checks.

The upstream sources are identified separately from the application source. This copy does not assign an additional license to them.
