# Thecla and Dorcas for stock bb

Stock bb 0.51.0 reads custom palettes from `<theme-dir>/<name>/theme.css`.
From this directory, run the following in a shell connected to your stock bb
instance. The commands create new theme directories and leave existing ones
alone.

```sh
(
  set -eu
  theme_dir=$(bb theme dir)
  mkdir -p "$theme_dir"
  font_data=$(base64 < IoskeleyMono-Regular.woff2 | tr -d '\n')
  for theme in thecla dorcas; do
    mkdir "$theme_dir/$theme"
    cp OFL.txt "$theme_dir/$theme/"
    {
      printf '@font-face { font-family: "Ioskeley Mono"; src: local("Ioskeley Mono"), local("IoskeleyMono"), url("data:font/woff2;base64,%s") format("woff2"); font-weight: 400; font-style: normal; font-display: swap; }\n' "$font_data"
      cat "$theme/theme.css"
    } > "$theme_dir/$theme/theme.css"
  done
)
```

Use `bb theme list` to see the installed palettes and `bb theme set thecla`
or `bb theme set dorcas` to activate one. Both follow bb's light and dark
appearance setting. Dorcas music and ambient screen care are available in Aleph.

The install embeds the unmodified regular WOFF2 from the
[Ioskeley Mono v2.1.0 web release](https://github.com/ahatem/IoskeleyMono/releases/tag/v2.1.0)
so stock can render it offline without a font endpoint. Ioskeley Mono is
copyright Ahmed Hatem and distributed under the [SIL Open Font License 1.1](OFL.txt).
