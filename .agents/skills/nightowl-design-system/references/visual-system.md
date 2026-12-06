# NightOwl Visual System

Use this as a code-informed map, not as permission to redesign unrelated modules. Verify values and ownership in the current templates and stylesheets before editing; the large shared stylesheet contains legacy and module-specific rules.

## Product character

NightOwl is an internal RMM and operations console. The established direction is a dark, high-contrast workspace with a restrained violet brand accent, compact operational summaries, dense endpoint data, and contextual actions. Favor fast scanning, clear status, and efficient handling over decorative dashboard chrome.

## Established implementation

- **Primary source files:** `templates/base.html`, `static/css/nightowl.css`, module CSS under `static/css/`, templates under `templates/dashboard/`, and page-specific JavaScript under `static/js/`.
- **Typography:** Inter is loaded for UI/display; JetBrains Mono is available for technical identifiers and measurements. Prefer the existing `--font-sans`, `--font-display`, and `--font-mono` tokens.
- **Shared dark tokens:** `static/css/nightowl.css` defines near-black page surfaces, purple brand/accent tokens, layered sidebar/card surfaces, borders, primary/secondary/muted text, and semantic online/offline/unknown/info/critical colors. Reuse these tokens; do not create a competing palette for a local component without a demonstrated module need.
- **Navigation:** the base shell has a collapsible, sticky sidebar with grouped navigation, brand area, Lucide icons, and persisted collapsed state. Keep navigation predictable and preserve the existing responsive shell.
- **Reusable surfaces:** `.metric-card`, `.panel`, `.table-wrap`, `.endpoint-table`, status badges, buttons, and shared layout primitives live in the shared CSS. Module styles may specialize them; inspect selector scope before changing a shared rule.
- **Operational views:** `templates/dashboard/index.html` (NightOwl Pulse) organizes health filters, recommended actions, and endpoint context. `templates/dashboard/noc.html` and its partials provide a live wallboard with compact operational KPIs and a context drawer. Endpoint list/detail templates provide searchable/filterable tables, technical summaries, telemetry, and contextual actions.
- **Telemetry and charts:** current examples include inline SVG time series in `static/js/endpoint_live.js` and SVG/canvas-free capacity visualizations in `static/js/capacity.js` (including conic-gradient donuts and SVG series). Confirm the specific module before choosing a chart technique; no global charting framework is established by this inventory.
- **Iconography:** Lucide is loaded and used broadly via `data-lucide`. Bootstrap Icons is also loaded and appears in some ticket templates. This coexistence is an observed inconsistency, not a mandate to migrate icons; use the prevailing icon system of the owning component and avoid adding a third system.
- **Surfaces and overlays:** panels, popovers, modals, and drawers exist across modules, with differing lifecycles and local styles. Reuse the owning module's component and focus/close behavior rather than inventing a global overlay abstraction.
- **Responsive behavior:** shared and module CSS contains breakpoints and overflow handling, including horizontally scrollable endpoint tables and mobile drawer rules. Keep critical labels and actions available at narrow widths; verify real affected breakpoints.
- **Operational semantics:** semantic colors communicate online, offline, unknown/stale, informational, warning, critical, success, and security states. Preserve text/icon/state cues; color alone must not carry the meaning.

## Current inconsistencies and evidence limits

- A **global light/dark theme switch was not found** in the inspected base templates or shared stylesheet. `color-scheme: dark` is scoped to endpoint detail, while printer-profile CSS has a limited `prefers-color-scheme: dark` rule. Do not claim a complete light theme exists or add one as incidental design cleanup.
- The shared root palette is not the only surface palette: `body.page-tickets` overrides several tokens for Night Owl Desk and uses a green module accent. Treat it as a module-specific variant, not a change to the RMM's purple brand.
- Some visual rules are accumulated in `nightowl.css`; module CSS may override or refine them. Before editing shared selectors, establish which pages consume them and whether an existing page-level scope is safer.
- Reduced-motion rules exist in some modules, not uniformly across all CSS. New or changed motion must honor `prefers-reduced-motion`; avoid turning partial existing coverage into a claim of site-wide compliance.
- Inter and JetBrains Mono are externally loaded in `base.html`; Lucide is loaded from a CDN there, with a pinned local Lucide copy on endpoint detail. Bootstrap Icons is also loaded from a CDN. Preserve current loading boundaries unless dependency policy is explicitly in scope.

## Precision Corporate profile

The NightOwl-specific motion direction is recorded in `.agents/motion-profile.md` under **Precision Corporate**. It favors calm, short, purposeful movement that clarifies state and does not delay operational access. That profile is motion guidance, not a complete color/theme specification. Use the shared motion Skills for design, implementation, or review instead of duplicating their general guidance here.

## Future proposals, not current contracts

The following may be explored only when a task calls for them and after reviewing the owning modules:

- A coherent global light theme and explicit theme preference.
- Consolidation of repeated tokens/components across the shared stylesheet and module CSS.
- A documented chart/telemetry component contract if repeated implementations justify it.
- A considered icon-loading policy to reduce duplicate icon dependencies.
- A broader accessibility/reduced-motion audit across legacy views.

Do not implement these proposals merely because this reference lists them.
