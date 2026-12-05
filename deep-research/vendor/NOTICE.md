# Vendored third-party assets

This directory ships prebuilt third-party files so reports render fully
offline. Each file's upstream license applies; the full texts live next to
the files (and inline, for Chart.js).

## `chart.umd.js` — Chart.js v4.4.9

- Upstream: <https://www.chartjs.org> / <https://github.com/chartjs/Chart.js>
- License: MIT — © 2025 Chart.js Contributors. The license notice is
  embedded verbatim in the file header; inlined into rendered reports by
  `report.py`.
- The bundle also embeds `@kurkle/color` v0.3.2 (MIT, © kurkle); its license
  notice is embedded in the same file.

## `fonts/jetbrains-nerd-mono-regular.ttf`, `fonts/jetbrains-nerd-mono-bold.ttf`

- Upstream: JetBrains Mono (<https://www.jetbrains.com/lp/mono/>, © JetBrains
  s.r.o.) with Nerd Fonts glyph patches
  (<https://github.com/ryanoasis/nerd-fonts>).
- License: SIL Open Font License 1.1 — see [`fonts/OFL-1.1.txt`](fonts/OFL-1.1.txt).
  The OFL requires this license text to accompany any redistribution of the
  fonts; keep it next to the TTFs. The Nerd Fonts patch sets embed upstream
  icon glyphs under their own licenses; see the upstream overview:
  <https://github.com/ryanoasis/nerd-fonts/blob/master/doc/license.md>.
