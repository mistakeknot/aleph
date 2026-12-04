import ioskeleyMonoCss from "./ioskeley-mono.css?raw";
import paletteCss from "./portable/dorcas/theme.css?raw";

export const dorcasThemeCss =
  ioskeleyMonoCss +
  paletteCss +
  `
html {
  --dorcas-hue: var(--bb-music-hue, calc(350 - 125 * var(--bb-ambient-wave, 0)));
}
[data-sidebar="sidebar"],
header[data-app-page-header] {
  transition: opacity 600ms ease-out;
}
html[data-bb-ambient-rest] [data-sidebar="sidebar"]:not(:hover, :focus-within),
html[data-bb-ambient-rest] header[data-app-page-header]:not(:hover, :focus-within) {
  opacity: .3;
}
html[data-bb-ambient-idle]::after {
  content: "";
  position: fixed;
  inset: 0;
  z-index: 2147483647;
  background-color: rgb(0 0 0 / 65%);
  pointer-events: none;
  animation: dorcas-dusk 4s ease-out;
}
@keyframes dorcas-dusk {
  from { opacity: 0; }
  to { opacity: 1; }
}
html[data-bb-music] [data-sidebar="sidebar"] { position: relative; }
html[data-bb-music] [data-sidebar="sidebar"]::after {
  content: "";
  position: absolute;
  top: 0;
  bottom: 0;
  right: 0;
  width: 2px;
  background-color: var(--dorcas-line);
  box-shadow: 0 0 8px 2px var(--dorcas-line);
  opacity: var(--bb-music-glow, 0);
  pointer-events: none;
  will-change: opacity;
}
@media (prefers-reduced-motion: reduce) {
  html[data-bb-ambient-idle]::after { animation: none; }
  [data-sidebar="sidebar"],
  header[data-app-page-header] { transition: none; }
  html[data-bb-music] [data-sidebar="sidebar"]::after { display: none; }
}
@media (forced-colors: active) {
  html[data-bb-music] [data-sidebar="sidebar"]::after { display: none; }
  html[data-bb-ambient-idle]::after { display: none; }
  html[data-bb-ambient-rest] [data-sidebar="sidebar"]:not(:hover, :focus-within),
  html[data-bb-ambient-rest] header[data-app-page-header]:not(:hover, :focus-within) { opacity: 1; }
}
`;
