# LYRA Design System

Owner: Agent 6 (Web). Source: `web/src/styles/` (tokens + CSS) and `web/src/components/ui/` (React).
No UI framework. Everything is plain CSS custom properties and small accessible components.

## 1. Principles
- **Dark and quiet.** Black and charcoal surfaces, white type, one subtle blue accent (`#4C8DFF`).
  The artwork supplies the colour. The UI does not compete with it.
- **Restrained geometry.** Corner radii are 4–20 px. Spacing sits on a 4 px grid. Surfaces are
  separated by hairline borders (`rgba(255,255,255,.08)`) rather than heavy shadows.
- **Fast and calm motion.** Transitions are 120–320 ms with an ease-out curve. Under
  `prefers-reduced-motion: reduce`, every duration drops to about 0 (see `tokens.css` and `global.css`).
- **Accessible by default.** Every interactive element has a visible focus ring, a label
  (IconButton requires `label`), and correct roles. Text contrast is at least 4.5:1 on all surfaces.

## 2. Tokens (`web/src/styles/tokens.css`)
| Group | Tokens | Notes |
|---|---|---|
| Surfaces | `--c-bg` #000, `--c-bg-elevated` #0b0b0d, `--c-surface-1..3` #121214 / #1a1a1d / #232327, `--c-surface-hover`, `--c-surface-active`, `--c-glass` | Glass (78 % + `backdrop-filter`) is used for the dock, tab bar, menus and toasts |
| Text | `--c-text` #f5f5f7, `--c-text-2` (68 %), `--c-text-3` (46 %) | `-3` is for metadata and captions only |
| Accent | `--c-accent` #4c8dff, `-hover`, `-press`, `-soft` (14 %), `--c-accent-text` #8db6ff | Primary buttons, active nav, progress bars, focus ring, lossless badge |
| Status | `--c-success` #30d158, `--c-warning` #ffb340, `--c-danger` #ff453a + `-soft` variants | Online dot, sync results, destructive actions |
| Type | `--font-sans` / `--font-display` (system stack: SF Pro → Inter → Segoe UI Variable → Roboto), `--font-mono`; sizes `--fs-xs` 12 … `--fs-3xl` 36 | Body is 15 px. Headings use −0.02 em tracking |
| Space | `--sp-1` 4 … `--sp-16` 64 | `--gutter` is 32 px on desktop and 16 px on screens ≤ 860 px |
| Radius | `--r-xs` 4, `--r-sm` 6, `--r-md` 10, `--r-lg` 14, `--r-xl` 20, `--r-full` | Cards use `lg`, dialogs `xl`, buttons `full` (pill) |
| Elevation | `--shadow-1..3` | |
| Motion | `--dur-fast` 120, `--dur-base` 200, `--dur-slow` 320, `--ease-out`, `--ease-in-out` | |
| Layout | `--sidebar-w` 240, `--topbar-h` 60, `--tabbar-h` 64, `--dock-h` 64, `--content-max` 1280 | |
| Z-index | sticky 10 · dock 20 · nav 30 · menu 40 · modal 50 · toast 60 | |
| Focus | `--focus-ring` (2 px bg gap + 2 px accent) | Applied on `:focus-visible` globally |

## 3. Components (`web/src/components/ui`)
| Component | API (main props) | Accessibility |
|---|---|---|
| `Button` / `ButtonLink` | `variant` primary·secondary·ghost·danger, `size` sm·md·lg, `icon`, `iconRight`, `loading`, `block` | `aria-busy` while loading. Disabled while loading |
| `IconButton` | `icon`, **`label`** (required), `size`, `variant` ghost·filled·accent·danger, `active`, `loading` | `aria-label` and `title` from `label` |
| `Field` | `label`, `hint`, `error`, `hideLabel` and one child control | Generates the id and wires `aria-describedby` / `aria-invalid`. The error has `role=alert` |
| `Input`, `Textarea` | `icon`, `trailing`, `inputSize` | |
| `Select` | `options[]`, `selectSize` | Native `<select>` with a custom chevron |
| `Checkbox` | `checked`, `onChange(checked, shiftKey)`, `indeterminate`, `label` | Native input that stays visually hidden but keeps focus |
| `Segmented` | `value`, `options[]`, `label` | Radio group (`role=radiogroup`) |
| `Slider` | `value`, `onChange`, `onCommit` (fires on release or key up), `label` | Native range with `aria-valuetext` |
| `Modal` / `Sheet` / `ConfirmDialog` | `open`, `onClose`, `title`, `description`, `footer`, `size`, `dismissible`, `initialFocus` | Portal, `aria-modal`, labelled by the title, focus trap, Esc closes, focus returns to the trigger, body scroll lock. `ConfirmDialog` is an `alertdialog` and focuses *Cancel* when the action is dangerous. On screens ≤ 640 px every dialog becomes a bottom sheet. `Sheet` is a side panel on desktop |
| `ToastProvider` / `useToast()` | `.success/.error/.info/.warning(title, desc?)` | `aria-live=polite` region. Errors use `role=alert` and stay 6 s, others 3.5 s |
| `Card`, `CardHeader` | `padded`, `as` | |
| `Badge`, `StatusDot`, `EqBars` | `tone`. Status: online·offline·warning·error·idle, `pulse` | Dot plus text label (status is never shown by colour alone) |
| `ProgressBar` | `value`, `max`, `tone`, `size`, `indeterminate`, `label` | `role=progressbar` with value attributes |
| `Skeleton`, `SkeletonRows`, `SkeletonCards`, `Spinner` | | `aria-busy` |
| `EmptyState`, `ErrorState` | `icon`, `title`, children, `action`, `onRetry` | Error state uses `role=alert` |
| `Tabs` | `tabs[]`, `value`, `onChange`, `idBase` | ARIA tabs. ←/→/Home/End move with automatic activation |
| `Menu` | `trigger(props)`, `items[]` (`danger`, `disabled`, `separatorBefore`) | Menu-button pattern: ↑/↓/Home/End move, Esc closes and refocuses the trigger, closes on outside click or scroll |
| `Artwork` | `src`, `seed`, `size`, `rounded`, `icon`, `showInitials` | With no image, or when the image fails, it draws a deterministic two-tone gradient from `seed` (FNV hash → hues) |
| `Icon` | `name` (about 70 icons), `size`, `title` | Inline SVG set drawn for LYRA: 24 grid, 1.75 stroke, round caps. Decorative (`aria-hidden`) unless `title` is set |
| `Logo`, `LogoMark` | `size`, `wordmark` | Four rising "sound bars" in a rounded tile, plus the LYRA wordmark |

Composite patterns live in `styles/layout.css` and `styles/pages.css`: app shell, dock (mini
player), search palette, list rows and track grid, tiles (album and playlist cards), hero, drop
zone, bulk bar, chips, and key/value lists (`.kv`).

## 4. Layout and responsiveness
- **≥ 861 px:** a 240 px sticky sidebar (nav, ⌘K search, account) next to the content
  (max 1280 px). The dock is fixed at the bottom.
- **≤ 860 px:** a sticky glass top bar (logo, search, settings), a bottom tab bar (Dashboard,
  Library, Playlists, Devices, Upload), and the dock floating above the tab bar. The track table
  collapses to title/time/menu. Safe-area insets are respected.
- Grids use `auto-fill`/`minmax`, flex children use `min-width: 0`, long text truncates or wraps
  with `overflow-wrap:anywhere`, and `body { overflow-x: hidden }` is only a safety net. Layouts
  were designed for 375 px and 1440 px widths.

## 5. Writing style
Sentence case everywhere. Buttons say what they do ("Link device", "Delete playlist"). Errors say
what happened and what to do next. Offline states remind users that their devices keep playing locally.
