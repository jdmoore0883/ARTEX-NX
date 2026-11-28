# ARTEX-NX — WebUI theming

The WebUI is themeable through small CSS files. **A theme only defines a colour
palette; it never touches layout.** Structural CSS (spacing, borders, the grid)
lives in the app and references CSS variables — so a theme is just a set of
variable values. Two ship by default (**dark**, **light**) and a toggle + selector
sit in the header. Your choice is remembered per browser (localStorage).

## How it works

```
webui/themes/
  dark.css      <- :root { --bg: …; --accent: …; … }
  light.css
  <yours>.css   <- drop a file here and it appears automatically
```

- At page load the app lists `webui/themes/*.css`, builds the header **selector**
  from them, and loads the saved (or default) theme via `<link id="theme-css">`.
- The **◐ button** flips between `dark` and `light`; the **dropdown** picks any
  theme. Selection is saved in `localStorage` under `artexnx_theme` and applied
  before first paint (no flash).
- The default theme is `dark`, or set `ARTEXNX_WEB_THEME=<name>` (env / service
  file) to change it.

No build step, no restart: add or edit a `.css` and reload the page.

## Create your own theme

1. Copy an existing one:

   ```bash
   cp webui/themes/dark.css webui/themes/solarized.css
   # on an all-in-one install: /opt/artexnx/webui/themes/
   ```

2. Edit the variable values (see the table). Keep **all** variables defined —
   missing ones fall back to nothing and can make text invisible.

3. Reload the WebUI. `Solarized` now appears in the selector. That's it.

To make it the default for everyone:

```bash
# env, or add to the artexnx-web service:  Environment=ARTEXNX_WEB_THEME=solarized
sudo systemctl edit --full artexnx-web   # add/edit the ARTEXNX_WEB_THEME line
sudo systemctl restart artexnx-web
```

## The variable contract

Every theme must define these on `:root`:

| Variable | Controls |
|----------|----------|
| `--bg` | page background |
| `--panel` | cards, header, surfaces |
| `--line` | borders / dividers |
| `--txt` | primary text |
| `--muted` | secondary / label text |
| `--accent` | links, primary buttons, brand highlights |
| `--accent-txt` | text drawn **on** an accent button |
| `--input-bg` | text-input background |
| `--ghost` | secondary ("ghost") button background |
| `--flash-bg` | flash / notice banner background |
| `--ok` | success / healthy state |
| `--hi` | high & critical severity |
| `--warn` | medium severity / warnings |

Example (minimal theme):

```css
/* webui/themes/mono.css */
:root{
  --bg:#111; --panel:#1b1b1b; --line:#333; --txt:#eee; --muted:#999;
  --accent:#4ea1ff; --accent-txt:#001; --input-bg:#0c0c0c; --ghost:#262626;
  --flash-bg:#1e2a38; --ok:#39d98a; --hi:#ff5c5c; --warn:#ffb020;
}
```

## Adding a new variable (for deeper customization)

If you want a theme to control something the current variables don't cover:

1. Use `var(--your-new-var)` in the structural CSS — that's the `STRUCTURAL_CSS`
   string in `webui/app.py`.
2. Define `--your-new-var` in **every** theme file (including `dark.css` /
   `light.css`) so no theme is left blank.

Keep structure in `STRUCTURAL_CSS` and colour in the theme files; that separation
is what keeps custom themes a one-file, no-code job.

## Notes

- Themes are served by the app at `/themes/<name>.css`; the name is validated
  against the on-disk list, so stray paths can't be requested.
- Theme selection is a per-browser preference (localStorage), not a server
  setting — different operators can each pick their own. `ARTEXNX_WEB_THEME` only
  sets the default shown before anyone chooses.
