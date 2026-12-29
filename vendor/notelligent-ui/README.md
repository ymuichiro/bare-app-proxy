# Notelligent UI source

The [retained stylesheet](../../public/vendor/notelligent-ui/notelligent-ui.css) is the unmodified stylesheet from [Notelligent UI 1.0.0](https://github.com/ymuichiro/notelligent-ui/tree/1.0.0/Web), commit `a35d4673d877dbb071a5ac4aeb6deaddf57a62db`. The standalone entry serves this file locally, and Vite builds the same source into the demo stylesheet.

From `public/vendor/notelligent-ui/`, verify the retained stylesheet with `shasum -a 256 -c ../../../vendor/notelligent-ui/SHA256SUMS` on macOS or `sha256sum -c ../../../vendor/notelligent-ui/SHA256SUMS` on Linux. The distribution image places this notice and checksum under `/app/build/licenses/notelligent-ui/` and the stylesheet under `/app/public/vendor/notelligent-ui/`. To update it, check out the intended upstream tag, verify its commit, replace the original file and update the checksum and this reference. Run both entry and demo checks.

The upstream stylesheet is identified separately from the application source. This copy does not assign an additional license to it.
