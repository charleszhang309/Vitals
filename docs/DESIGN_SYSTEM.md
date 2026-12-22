# Vitals Design System

This guide is the single reference for how Vitals looks and behaves. Anyone adding a page, card, modal, or Deck feature (Antigravity, Codex, or a human) should be able to match the existing UI from this file alone.

Source of truth for values: `frontend/src/styles.css` (`:root` and `:root[data-theme="dark"]`). If this document and the CSS disagree, the CSS wins and this document should be fixed.

## 1. Aesthetic direction

Vitals is a calm, instrument-grade control surface. Two materials carry the whole app:

- **Frosted glass** for the everyday app (Overview, Control, Scratchpad, Settings, dialogs). Surfaces are translucent panels with a bright top rim, a soft bottom rim, and a diffuse shadow. Content sits on top of an ambient tinted background or the user's wallpaper.
- **Acrylic Deck** for Vitals Deck. The Deck is a standalone piece of hardware and does **not** use the app's frosted glass or `--glass-sheen`. It has an aluminium or graphite chassis, a recessed key well, thick translucent acrylic keycaps with real press travel, and a Touch Strip for audio and playback.

Core principles:

1. **Numbers first.** Readings are the largest element in a card, always tabular (`font-variant-numeric: tabular-nums`), and never shift width when they update.
2. **Quiet chrome.** Card titles are small and muted; the data is loud. Borders are 1px and low-contrast.
3. **One accent.** System blue (`--blue` / `--link`) is the only interactive color. Semantic tones (green, orange, red, purple) describe data, not actions.
4. **Motion confirms, never decorates.** Short ease-out transitions (150–240 ms) on state change; no looping animation except the live-status pulse and the digital clock breathe, both disabled under `prefers-reduced-motion`.
5. **Bilingual by construction.** Every layout must survive `zh-CN` (short, dense) and `en-US` (long, wide) strings without clipping.

### Kept vs. rebuilt (v3.1 pass)

Kept, because it already worked well:

- The glass surface recipe (`.surface`), ambient background, and wallpaper overlay mechanics.
- `Segmented` with its container-local highlight (measured with `offsetLeft/offsetTop` inside the group). This avoids the Framer Motion `layoutId` drift inside height-changing modals and must stay this way.
- The `Modal` component built on native `<dialog>` with a modal stack, focus return, and Escape routing.
- The Bento grid model (`1×1` and `2×1` wide cards with `data-width="wide"` and `.preview-split`).
- The fullscreen Now Playing / AMLL lyrics and Focus Clock layouts.

Rebuilt or tightened:

- **Tokens** cover spacing, radius, motion, type scale, accent fills, and focus rings. Shared rules reference these values.
- **Deck console** uses its own `--deck-*` and `--cap-*` tokens (see "Acrylic Deck"), never `.surface` or `--glass-sheen`. The eight key colors tint the printed glyph, the light bleeding through the acrylic, and the lit fill.
- **Bento cards:** larger 24px radius, muted small-caps-style titles, a hairline ring on the icon tile, and a little more breathing room.
- **Reduced motion:** a global `prefers-reduced-motion: reduce` guard now neutralizes every animation and transition, including those in feature CSS files that previously had no guard.
- **Numerals:** tabular figures are applied by default to every reading class, not only to elements that remembered to add `.numeric`.
- **Modal header:** layout moved from Tailwind utility classes into `.modal-header` so the primitive has no hidden utility dependency.

## 2. Token reference

All tokens live on `:root`. Dark mode overrides a subset on `:root[data-theme="dark"]`. The `system` theme resolves to one of these two at runtime (see `appearance.jsx`). Never hard-code a color that has a token.

### Color and surface

| Token | Light | Dark | Use |
|---|---|---|---|
| `--background` | `#f5f5f7` | `#000` | Page canvas |
| `--surface` / `--surface-rgb` | `#fff` / `255 255 255` | `#1c1c1e` / `32 32 36` | Opaque fills; `rgb(var(--surface-rgb) / α)` for glass |
| `--text` | `#181a23` | `#f5f5f7` | Primary text |
| `--muted` | `#686a76` | `#b0b0b6` | Secondary text, card titles |
| `--unit` | `#8e8e93` | (same) | Units after numbers (`%`, `°C`, `RPM`) |
| `--border` | 8% slate | 12% white | Card and divider hairlines |
| `--field-border` | 12% slate | 14% white | Inputs, buttons |
| `--track` | 12% gray | 9% white | Progress tracks, segmented background, quiet fills |
| `--selected` | 92% white | 16% white | Active segment pill |
| `--blue` / `--link` | `#007aff` / `#0069d9` | — / `#66aaff` | The single interactive accent |
| `--accent-solid` / `-hover` | `#0074f3` / `#0069df` | `#0a84ff` / `#2b95ff` | Filled primary buttons |
| `--on-accent` | `#fff` | `#fff` | Text on solid accent |
| `--green` `--orange` `--red` `--purple` | iOS system tones | (same) | Data tones only |
| `--error` | `#b9231e` | `#ff8178` | Error text |
| `--amber-text` / `--amber-fill` | | | Warnings and notices |
| `--focus-ring` | 64% blue | | `:focus-visible` outline |

Tone classes set `--accent` for a subtree: `.tone-blue`, `.tone-green`, `.tone-orange`, `.tone-red`, `.tone-purple`. Icon tiles and progress fills read `--accent`.

### Glass

| Token | Purpose |
|---|---|
| `--glass-alpha` | Surface opacity (0.76 light, 0.72 dark; the user's Appearance opacity slider overrides it) |
| `--glass-edge`, `--glass-edge-soft` | Bright top inner rim |
| `--glass-rim-bottom` | Dark bottom inner rim |
| `--glass-sheen`, `--glass-pill-sheen` | Diagonal and vertical highlight gradients |
| `--backdrop-blur`, `--backdrop-saturation` | Backdrop filter (user's "strength" slider overrides) |
| `--ambient-bg` | Tinted radial wash behind content when there is no wallpaper |
| `--shadow`, `--shadow-hover` | Three-layer elevation |
| `--shadow-modal` | Floating dialogs (Settings, AI Chat, base `.modal`) |
| `--shadow-thumb` | Slider thumbs, toggle knobs, QR tile |
| `--shadow-accent` | Glow under solid-accent fills (primary button, user chat bubble, send button) |
| `--well`, `--well-border` | Inset fill and border for inputs, textareas, nested panels |

The canonical surface is:

```css
background-color: rgb(var(--surface-rgb) / var(--glass-alpha));
background-image: var(--glass-sheen);
border: 1px solid var(--border);
box-shadow: inset 0 1px 0 var(--glass-edge), inset 0 -1px 0 var(--glass-rim-bottom), var(--shadow);
backdrop-filter: blur(var(--backdrop-blur)) saturate(var(--backdrop-saturation));
```

Use the `.surface` class rather than copying this.

### Wallpaper mode

`.app-frame.has-wallpaper` disables `--ambient-bg`, puts the image in `.wallpaper`, and darkens or lightens it with `--overlay-opacity` over `--backdrop-rgb`. Under a wallpaper:

- Every `.surface` and `.app-header` keeps a backdrop blur, and falls back to 88% opacity when `backdrop-filter` is unsupported.
- Free-floating text that is not on a surface (page headings, `.source-note`) gets its own small glass chip. Any new free-floating text must do the same, or it will be unreadable on a busy image.

### Acrylic Deck (standalone)

The Deck has its own visual language and never matches the app's glass cards. Light mode is frosted white acrylic on a pale aluminium chassis (think Stream Deck Neo). Dark mode is smoked translucent acrylic on graphite. **No diagonal sheen anywhere:** every highlight is vertical (lit from above).

All tokens are declared on `.deck-view`, with dark values under `:root[data-theme="dark"] .deck-view`:

| Token | Use |
|---|---|
| `--deck-room` | Full-screen background behind the console |
| `--deck-chassis`, `--deck-chassis-border`, `--deck-chassis-shadow` | Toolbar, board, Touch Strip, and Zen corner |
| `--deck-well`, `--deck-well-shadow` | Recessed key well and Touch Strip modules |
| `--deck-control`, `--deck-control-hover` | Toolbar buttons, target picker, and scene track |
| `--deck-pill`, `--deck-pill-shadow` | Raised scene pill and folder crumb |
| `--deck-text`, `--deck-muted` | Deck chrome text |
| `--cap-top`, `--cap-bottom`, `--cap-glow` | Keycap body gradient and top light |
| `--cap-rim`, `--cap-refract`, `--cap-edge` | Top bevel, inner refraction hairline, and outer edge |
| `--cap-skirt`, `--cap-depth`, `--cap-drop` | Keycap thickness (hard-offset shadow), travel distance, and drop shadow |
| `--cap-tint` | How much `--deck-accent` bleeds up through the acrylic (higher on live keys) |
| `--cap-label`, `--cap-print`, `--cap-meter-track` | Key labels, glyph print filter, and meter track |
| `--deck-accent` / `--deck-ink` | Key hue from `[data-deck-color]` and the glyph ink derived from it |

**Keycap anatomy.** The background stacks a vertical top light, an accent glow from below, and the body gradient. `::before` draws the inner refraction rim, a masked gradient hairline inset 3px. `::after` adds a short caustic line along the lower inner edge. The box shadow adds a top bevel, a hard-offset `--cap-skirt` that reads as acrylic thickness, and a soft drop. Pressing sets `--press` to `--cap-depth - 1px`, so the cap sinks onto its skirt. Hover lifts it 1px on `(hover: hover)` devices only.

**Lit keys** (`data-active="true"`) glow with the accent like an LED under the acrylic. They use white ink, a brighter top bevel, an accent skirt, and an outer halo sized from `--unit`.

**Sizing.** Every `.deck-slot` is an inline-size container. `.deck-key` sets `--unit: 100cqi` (a wide key uses half its width minus the gap), and all sizes inside a key derive from `--unit`. Glyphs use 40% (46% on wide keys), labels `clamp(10.5px, 10.5%, 15px)`, and the radius 20%. Never size key content with `vw` or `vmin`.

**Icons.** Keys use bold strokes (`strokeWidth` 2.1) and the two-tone custom icons in `deckIcons.js`: a faint filled plane plus a stroke. Examples are `desktop-left/right`, `display-off`, `screen-peek`, `snap-left/right`, `task-view`, `volume-up/down`, `open-url`, `launch-app`, and `system`. Legacy text glyphs stored by older layouts (`← → ◉ ▣ ⏮ ⏯ ⏭ − +` and the old emoji set) count as placeholders, and the key derives its icon from the action (`deckTiles.jsx` → `autoIcon`). Map new presets in `PRESET_ICONS`.

**Live instrument keys** (`data-rich`) for `cpu`, `gpu`, `ai`, and `system`:
- A head row holds the icon, title, and a thermal chip (`°C`, tones `cool < 70`, `warm < 85`, `hot`).
- The large value is a percentage with a small unit.
- A `.deck-meter` bar takes `--meter` as its width and colors itself from `data-tone` or the accent.
- AI quota keys show the remaining percentage, a reserve tone (`hot ≤ 15`, `warm ≤ 35`), and a hint for the 5-hour or 7-day window.
- The 1×1 AI Tasks key (`ai_tasks`) prioritizes requests for input, errors, running tasks, then unseen completions from the last 30 minutes. Tap to open the task list. When exactly one task needs input and it is managed and accessible, open its detail sheet directly. The tap never approves a request.
- `system` is a 2×2 grid on 1×1 keys and four columns on 2×1 keys (CPU, GPU, memory, network ↓). The editor recommends 2×1.

Deck palette (`data-deck-color`): `slate #8290a6`, `blue #3b8ef5`, `teal #22b8c7`, `green #2ec273`, `amber #f0972c`, `pink #ec68a5`, `purple #9b6ef3`, `red #ef5868`. Add new colors here and in `deck.css` together.

## 3. Typography, numbers, spacing, radius, motion

**Font stack:** `-apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", "Microsoft YaHei UI", sans-serif`. Do not add web fonts; native fonts keep CJK and Latin metrics consistent per platform.

| Token | Size | Use |
|---|---|---|
| `--text-caption` | 12px | Labels, `dt`, timestamps |
| `--text-body` | 14px | Default UI text, buttons |
| `--text-title` | 16px | Card and section titles |
| `--text-heading` | clamp(17–21px) | Panel headers |
| `--text-display` | clamp(30–42px) | Page `h1` |

Weights: 650 for buttons and labels, 700–745 for titles, 760–780 for readings and page headings. Large readings use negative tracking (`-0.04em` to `-0.055em`); units after them drop to `--unit` color, 600 weight, and normal tracking.

**Numbers:** every reading class gets tabular figures automatically. For anything new that shows a changing number, add `.numeric`. Format through `format.js` (`measure`, `number`, `time`, `sleepTime`) and `localizedNumber` / `localizedDate` from `i18n/messages.js`, never `toFixed` plus string concatenation. Missing values render as `—`.

**Spacing (8px base):** `--space-xs 4`, `--space-sm 8`, `--space-md 12`, `--space-lg 16`, `--space-xl 24`, `--space-2xl 32`. Grid gaps are 12px (Bento) to 16px (panels); card padding is 14–20px; mobile drops one step.

**Radius:** `--radius-sm 8` (inputs, small chips), `--radius-md 12` (buttons, icon tiles, list rows), `--radius-lg 18` (panels, dialogs), `--radius-xl 24` (Bento cards, detail dialogs, AI chat), `--radius-pill 999` (segments, badges, pills). The Deck console uses 32px with a 24px recessed well.

**Motion:**

| Token | Value | Use |
|---|---|---|
| `--ease-out` | `cubic-bezier(.22, 1, .36, 1)` | Default for everything |
| `--ease-in-out` | `cubic-bezier(.25, .75, .25, 1)` | Layout shifts (lyrics split) |
| `--duration-fast` | 150ms | Hover, color |
| `--duration-standard` | 180ms | Toggles, small transforms |
| `--duration-modal` | 180ms | Dialog enter and exit (matches `modalDuration` in `ui.jsx`) |
| `--duration-page` | 220ms | Page and tab transitions |

Press feedback is `scale: 0.97` (Framer `whileTap` on `Button` and `IconButton`). Cards lift `translate: 0 -3px` on hover only on `(hover: hover)` devices. Deck keys lift 1px on hover and travel down onto their acrylic skirt (`--press`) when pressed. They never scale.

**Reduced motion:** a global rule in `styles.css` collapses all animation and transition durations when `prefers-reduced-motion: reduce` is set. JS-driven motion must also check `useReducedMotion()` (as `Modal` and `Segmented` do).

**Scrollbars:** thin, transparent track, thumb at 18% `--text` (34% on hover). This is global; do not restyle per component.

## 4. Component recipes

### `ui.jsx` primitives

| Component | Use | Notes |
|---|---|---|
| `Button` | Any text button | Adds `.button` and press scale. Variants by class: `primary-button`, `quiet-button`, `delete-button`. |
| `IconButton` | Icon-only button or link | `label` is required and becomes `aria-label` and `title`. Pass `href` for a link. |
| `Segmented` | 2–5 mutually exclusive options; `tabs` for tablists | Highlight is measured inside the group. Never replace it with `layoutId`. Options use `get label()` so they re-translate on locale change. |
| `Modal` | Every dialog | Native `<dialog>` and stack-aware. Must sit inside `<AnimatePresence>`. Needs a unique `id`; title becomes `aria-labelledby`. Put extra header controls in `headerActions`. |
| `DetailLink` | Makes a whole card open a detail dialog | Absolutely fills the card; the card needs `.detail-tile`. |
| `DetailValues` | Label/value grid inside dialogs | Values are tabular automatically. |
| `ProgressBar` | Linear meter | `tone` picks the accent; non-finite values hide it from assistive tech. |

### Workspace navigation (3.6.0-beta.1)

- The header keeps the three main views in a single `Segmented` control. Quick jump lists the available views and visible Overview cards. Its settings destinations are Edit layout, Appearance settings, Wallpaper, and System status. Keep the shortcut inactive while editing, in other dialogs and in Deck. Navigation must never dispatch a device command.
- Page headings use `.workspace-heading` with a date or title and a separate `.page-actions` group. Both sit on their own backing when wallpaper is on. Control always identifies the target. Scratchpad filters apply to the displayed items only.
- Overview uses the existing local telemetry window. Draw each percentage trace from the latest contiguous samples at their actual time offsets on a 0–100 scale and provide a localized trend description. Break the trace at missing readings or gaps greater than 2.5 times the slower advertised cadence of the adjacent samples. A single sample or an agent snapshot uses a meter. Offline remote snapshots show last-known readings and an offline label without a monitoring action. Show a dash for missing values.
- New and reset layouts use wide Weather and Calendar cards. Preserve existing preferences on upgrade and keep visibility separate from order and width. Size and center the Edit layout dialog within all four safe-area insets, including in landscape.

### Bento card (Overview)

```jsx
<section className="surface overview-widget detail-tile" data-widget="mywidget" data-width={wide ? 'wide' : undefined}>
  <header>
    <span className="metric-icon tone-purple"><Icon size={16} aria-hidden="true" /></span>
    <h2>{t('我的卡片')}</h2>
  </header>
  <div className="widget-content">
    {wide
      ? <div className="preview-split"><div className="preview-primary">…</div><div className="preview-secondary">…</div></div>
      : <p className="widget-value numeric">42<small> {t('单位')}</small></p>}
  </div>
  <DetailLink title={t('我的卡片')} onClick={open} />
</section>
```

Rules:

- Grid rows are a fixed 188px (168px on phones). Content must fit or truncate; never let a card grow.
- `1×1` shows one hero value and at most two supporting lines. `2×1` uses `.preview-split` with the hero on the left and a list or chart on the right.
- Register the card in `overviewCards.js` so it shows up in the Settings ordering and width controls.
- Fetch with `useOverviewResource(path, intervalMs)` and render `—` while loading. Do not show spinners inside cards.

### Panels (Control, Monitor)

`<section className="surface panel">` with `<div className="panel-header"><h2>…</h2>…</div>`. Two-column layouts use `.host-control-grid` or `.media-control-grid` and collapse to one column at 720px.

### Deck board, keys, and Touch Strip

- `.deck-board` is a chassis, centered and capped at `min(92vw, 1120px)`, with a 10px-inset `::before` well. Grid heights stay consistent, including rows that contain only wide keys.
- Idle keys show an accent-tinted glyph printed beneath frosted or smoked acrylic, with muted labels. Lit keys glow with their accent. Cover images fill the cap and use a dark lower scrim behind white labels. Empty slots are recessed and gain a dashed border and plus in edit mode.
- The layout retains indexed `tiles` slots. A `span: 2` key occupies its index and the empty slot immediately to the right on that scene row. The occupied right slot remains `null` or omitted in JSON. At 440px and below, CSS reflows the visual grid to two columns while actions and edits still address the stored indices.
- **Scene switcher** (`SceneRail` in `DeckPage.jsx`): a recessed `--deck-control` track with a raised `--deck-pill` highlight. The highlight is positioned from the active pill's container-local `offsetLeft/offsetWidth`, the same technique as `Segmented`. Never use Framer `layoutId` here.
- `.deck-touch-strip` follows the board on the same chassis. It uses three columns above 720px, two through tablet widths, and one at 440px and below. The speaker and microphone faders coalesce rapid changes and display them immediately. The playback module follows the same target host.
- **Zen mode** replaces the old fullscreen button because iOS Safari has no element fullscreen. It is pure layout, so it behaves the same in the iPad PWA, the browser, and the desktop shells. `data-zen="true"` on `.deck-view` removes the toolbar, enlarges the board (`--deck-cell` up to 240px), and shows scene dots under the board. A small `.deck-zen-corner` restore button sits top-right and fades to 32% after three idle seconds. The state persists in `localStorage` (`vitals.deck.zen`). Escape, the restore button, and entering edit mode all exit Zen.
- **Per-device profiles:** each target host has its own layout. Switching the target reloads `GET /api/deck?device=<id>`, and keys stay disabled until the shown layout matches the target. The **Device Layouts** dialog (`DeckProfiles.jsx`, toolbar Layers button) holds Export JSON, Import JSON, Copy From Another Device, and Restore Shared Layout. Import and Copy open the result in the editor as a draft and never save directly. On services older than v3.2 (no `device` in the response), the dialog says all devices share one layout and disables copying.
- **Device permission status:** a macOS agent reports `snapshot.permissions.keyboard_control_enabled` (the Mac-local opt-in switch) and `post_event` (the macOS grant). `keyboardBlockReason()` returns `disabled` before `permission`, and the notice and tooltip name the matching fix. The opt-in itself lives only in the bundled desktop settings window (`desktop/startup/settings.html`), because its IPC is unavailable to network pages. While the switch is off, that window shows an amber risk card and requires a consent checkbox before "Turn on" is enabled; once on, it shows setup steps (until macOS allows it) and revoke guidance. Only an explicit `false` counts as blocked, and a missing value means unknown, which never blocks. Keys whose steps include `hotkey`, `preset` or `text` then show a warm dot (`data-tone="warm"`) at the `.deck-key-led` position, plus the server's message as a tooltip. They stay pressable, and a 409 still lands in `.deck-toast`. One plain `.feedback` notice under the toolbar names the host; it is hidden in Zen mode and disappears once the heartbeat reports `true`. Don't add a new accent, a banner, or `.surface`. On the Control page, `MacPermissions` lists screen recording only while it is explicitly not granted (amber `未允许`); a granted or unknown value renders nothing, so healthy hosts show no permission row. In the main settings (System), a Mac desktop app shows `KeyboardControlEntry`: a read-only state (On / Off / On, waiting for macOS permission in amber / Unknown) taken from this Mac's own report to the Hub (the hub entry in hub mode, its agent `device_id` from `get_desktop_mode` in remote mode), a one-line reason, and "Manage in desktop settings", which calls `open_keyboard_settings` to open the bundled window at `#keyboard`. Never put a switch or consent there.
- The tile editor is a bottom sheet below 1024px and a right-hand panel at wider widths. A fixed scrim softens the background, unselected keys dim to 50%, and the selected key gets the blue focus ring. Actions are grouped (Common / Desktop & Windows / Audio & Media / System & Automation / plugins). Platform-specific presets group by OS (the target's OS first), each option labeled with that OS's keys from the catalog `shortcuts` (macOS symbols such as `⌃↑`, Windows `Ctrl+Win+←`), and warn when the target doesn't support them. URL fields validate `http(s)`. Horizontal board swipes over 60px switch scenes without firing a key.

### Host capabilities (v3.3)

Features that depend on a host are shown only where that host supports them. `controlDevice.js` provides the helpers:
- `supports(target, capability)` treats an unknown capability list (an older hub or agent) as supported, so existing features never disappear. The tile editor uses it: unsupported actions stay listed but disabled with "(not on this device)", and an already-saved action shows a warning instead of being dropped.
- `reports(target, capability)` needs the capability to be listed explicitly. Use it for UI that exists only on v3.3+ hosts: the Peripherals panel, the Touch Strip Brightness module, App Mixer entry points, and per-app volume on the Control page.
- `targetState(target)` reads `appearance` and `dnd` from the hub's `/api/system/info` or an agent snapshot. Appearance and DND toggle keys light up from it.
- The hub object carries `capabilities`, `permissions`, `appearance` and `dnd`, so a Mac hub gets the same keyboard-control notice as a Mac agent.

### Deck v3.3 additions

- **Launch App:** the `app` field opens `AppPicker` (`deckApps.jsx`), a searchable grid of the target's installed apps with native icons and a green running dot. Picking an app fills the app id, an empty title and the icon `app:<id>`. Keycaps render `app:<id>` as the native icon at 46% of `--unit` (52% on wide keys), with a soft drop shadow and no tint.
- **Live tiles:** Memory (percent, bar, used/total), Network (↓ as the value, ↑ as the hint), Peripherals (lowest battery or a chosen device; the AirPods case is excluded from "lowest"; tones red <15%, amber <25%; a ⚡ chip while charging; L/R/Case as the hint), AI Tasks (`ai_tasks`, 1×1, tap for the list or a single accessible managed request), and AI Quota (`ai`) with a provider picker (`live_source`). The provider's name replaces the quota tile title so 1×1 keys never truncate. The keystroke screenshot preset is labeled 「区域截图」 (Screenshot Area), because 「截图」 already means Screen Peek. "Auto" prefers the first provider with a quota window, then shows today's tokens.
- System Overview widens to 2×1 automatically when the slot to the right is free. On 1×1 it uses smaller values (12% of `--unit`) so readings never clip.
- **Touch Strip:** a fourth Brightness module appears when the target reports `brightness` (four columns above 1100px, two below, one at 440px). An "App Mixer" link in the Speaker label opens the per-app mixer dialog when the target reports `app_audio`.
- **Action groups:** Common (Launch App first) / Desktop & Windows (presets, Always on Top, Open Folder) / Display & Appearance (Brightness, Light/Dark, DND) / Audio & Media (incl. per-app volume and mute) / System & Automation.

### Peripherals, App Mixer, screenshots

- `Peripherals.jsx`: rows sort lowest first, with a kind icon on a tinted 32px tile, the name and kind (or L/R/Case), the percent and a 5px bar. The tone colors the icon tile, the bar, and the percent once it drops below 25%. The Overview card is **opt-in** (`optInCards`), even for saved preferences: 1×1 shows the two lowest in compact rows, 2×1 up to four.
- `AppMixer.jsx` (labeled 「应用音量」/App Volume; actions 「应用音量」/「应用静音」): one row per session (name · mute · slider · percent). On the Control page it renders as a `panel` that stays hidden while no app has an audio session and appears on its own once one does. The Touch Strip dialog always shows, with an empty-state line. Active sessions come first and inactive names are muted. Drag changes apply optimistically and are coalesced at 160ms. Below 440px the slider wraps to its own line.
- The screenshot dialog has a zoom toggle (header button or click the image): fit ↔ actual pixels, scrolling inside the preview so the dialog itself never widens.
- **About:** desktop shells show their own version and platform via `app_info`, plus "Connected hub: vX · OS" when that differs (a remote-client Mac connected to a Windows hub).
- **Bundled Mac settings:** a blue re-grant card (`#kb-regrant`) above the keyboard status appears when `keyboard_control_status.regrant_hint` is true. It gives the remove-and-re-add steps for both privacy panes.

### Where styles live

| File | Contents |
|---|---|
| `styles.css` | Tokens, base elements, primitives, Overview, Monitor, fullscreen views |
| `views.css` | v3.1 restyle layer for Control, Scratchpad, Settings, AI Chat, plus shared form controls. Imported after `styles.css` in `main.jsx`, so it wins by source order. |
| `deck.css`, `deckPlugins.css` | Vitals Deck console, editor, plugin store |
| `setupWizard.css` | First-run wizard (lazy-loaded, styled in its own file so it isn't overridden by load order) |
| `overviewWidgets.css`, `expensesWidget.css`, `launchers.css`, `desktopChrome.css`, `ScreenshotControl.css` | Feature-scoped rules |

Put view-level overrides in the file that owns the view. Don't add new global overrides to `styles.css` after `views.css` has been introduced.

### Inputs (the "well")

Every text input, select and textarea uses the well recipe: `--well` background, `--well-border` 1px border, `--radius-sm` (12–18px for big composers), a 1px inner top shadow, and a focus state of a blue border plus a 3px `color-mix(--blue 22%)` ring instead of the outline. `views.css` applies this to all known form containers; new forms should use `.widget-form`, `.host-setup-field` or `.settings-row` to inherit it.

### Tiles and chat

- **Action tiles** (quick controls, launchers): 44px tall, `--radius-md`, `--track` fill, no border; hover adds 10% text tint; pressed/active uses a 14% blue fill with a 28% blue hairline. Destructive tiles use `--error` text on a 10% red fill.
- **Chat bubbles:** assistant bubbles are `--track` with an 18/18/18/6 radius; user bubbles are solid `--accent-solid` with `--on-accent` text and an 18/18/6/18 radius. The send button is a round solid-accent button.

### Modals and forms

- Standard dialog: default `.modal` (480px wide). Detail dialog: `className="overview-dialog detail-dialog"` (695px, or 850px for weather and health). Fullscreen: `.monitor-dialog`, `.clock-dialog`, `.now-playing-dialog`. In `.monitor-dialog` the title scrolls away with the content and only the close button floats (fixed, round, translucent surface with blur). Don't add a sticky opaque header bar; it covers cards while scrolling. The body drops `backdrop-filter`, which would otherwise make it the containing block for the fixed button.
- Forms: `.widget-form` with `<label>` wrapping the text and the input. Paired fields use `.widget-form-pair`, which collapses at 370px. Inputs are at least 38px tall and use `font-size: 16px` on touch (prevents iOS zoom).
- Settings rows: `.settings-row` (label left, control right; wraps when it holds a `Segmented`). Switches use `<input type="checkbox" role="switch" className="toggle-switch">`.

### Empty, loading, error

- Empty: `.section-empty` (muted 13px) or `.overview-empty` (icon plus text plus an optional action link). Say what will appear and how to make it appear.
- Loading: `—` in values; `.chart-loading` for chart slots; `Suspense` fallbacks are plain muted text.
- Error: `.feedback.error` with `role="alert"`, placed directly below the control that failed. Notices that need attention but are not errors use `.overview-notice` (amber).

### Error recovery

Wrap each tab and overlay in `SectionBoundary`. An overlay uses the shared `Modal` for focus, Escape, and Back. Keep the original presence key on its boundary. Use `ChartBoundary` around a chart’s `Suspense` so the surrounding readings stay accessible.

`CrashNotice` uses a centered glass panel with wrapping actions. Retry remounts the affected section. A missing chunk makes Reload the primary action. The root notice fills the viewport and offers Reload in both languages.

## 5. Responsive and bilingual guardrails

Breakpoints used across the app include **1120** (weather three-column), **1024** (Deck editor becomes a bottom sheet below this width), **1000**, **850** (Bento to 2 columns), **720** (most grids to 1 column and Deck Touch Strip to 2 columns), **700** (header tabs wrap to a second row, AI chat becomes a bottom sheet), **620** (Bento to 1 column), **530**, **440** (Deck keys to two columns and the Touch Strip to one), and **390/370/365** (tightest phone tweaks).

Platform chrome:

- **Windows** (`data-desktop="windows"`): header reserves 146px on the right for `.desktop-caption-controls` (— □ ✕, 45px each, close turns `#c42b1c`). The header and its inner grid carry `data-tauri-drag-region`.
- **macOS** (`data-desktop="macos"`): header reserves 94px on the left for the traffic lights; the Deck adds 42px top padding.
- **Compact desktop windows:** at widths up to 550px the controls get a dedicated 44px top row instead of an inline reservation.
- **iOS/iPadOS:** respect `env(safe-area-inset-*)` on every fixed or fullscreen surface. Use `100dvh`, not `100vh`.

Bilingual rules:

1. Every user-visible string goes through `t('中文原文')`. The Chinese source string is the key. Add the English translation to the message catalog in the same change.
2. Static option arrays use getters (`get label() { return t('…'); }`) so they update without a reload.
3. Design for English width. English strings run 1.5–2.5× wider than Chinese. Test both locales at 375px, 768px, and 1280px.
4. Text containers get `min-width: 0` plus either `overflow-wrap: anywhere` (body) or ellipsis (single-line titles and names). Buttons in rows either wrap (`white-space: normal`, as in `:root:lang(en) .quick-control-row .button`) or sit in an `auto-fit` grid.
5. Never set a fixed width on a button or pill that contains text.

## 6. Do / Don't checklist

**Do**

- [ ] Use `.surface` for every card and panel, and `Modal` for every dialog.
- [ ] Reference tokens (`var(--…)`) for color, radius, shadow, and motion.
- [ ] Make readings the largest text in the card and give them tabular figures.
- [ ] Use the `tone-*` classes for data color and `--link` for anything clickable.
- [ ] Wrap every string in `t()` and check both locales at phone, iPad, and desktop widths.
- [ ] Add `min-width: 0` to grid and flex children that contain text.
- [ ] Give icon-only buttons a `label`.
- [ ] Respect `prefers-reduced-motion` in any JS animation (`useReducedMotion`).
- [ ] Use the active theme’s glass surface for app UI. Deck chrome uses only `--deck-*` and `--cap-*` tokens, and its state colors stay readable in both themes.
- [ ] Run `npm --prefix frontend run build` before finishing.

**Don't**

- [ ] Don't hard-code hex colors, `cubic-bezier` literals, or one-off shadows in shared rules.
- [ ] Don't use Framer Motion `layoutId` for selection highlights; it drifts inside modals that change height.
- [ ] Don't add a second accent color for actions.
- [ ] Don't let Bento cards change height or show spinners.
- [ ] Don't place free-floating text over a wallpaper without a glass chip.
- [ ] Don't use `100vh` or ignore safe-area insets on fullscreen views.
- [ ] Don't use the accent palette for non-Deck form actions or animate the glass blur.
- [ ] Don't put `.surface`, `--glass-sheen`, or any diagonal gradient on Deck keys or the Deck chassis.
- [ ] Don't add web fonts or icon sets other than `lucide-react` (Deck icons come from `deckIcons.js`).
- [ ] Don't change API paths, SSE/WebSocket payload handling, or the telemetry sampling hooks from the UI layer.
