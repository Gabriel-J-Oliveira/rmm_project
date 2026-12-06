# Harness Engineering 09A — NightOwl Design System

## Scope and state

This change establishes a repository-local `nightowl-design-system` Skill and updates the shared Skills consumer to Controlsul AI Toolkit 1.1.0. It changes development guidance only: no application UI, behavior, database, Windows agent, merge, or deployment was changed.

## Toolkit adoption

- Toolkit source: `controlsul-ai-toolkit` v1.1.0, commit `b9ab22b52948daf36d95e78d184d558eedc29006`.
- The three existing shared Skills remain installed: `motion-design`, `motion-engineering`, and `motion-review`.
- Added external `fixing-motion-performance`, pinned in `.agents/controlsul-ai-toolkit.lock.json` to `ibelick/skills`, path `skills/fixing-motion-performance`, commit `aa3806d9817883d1c9d7a0a31d14d22d2da06571`, MIT license.
- Toolkit sync/check uses the official `scripts/sync_skills.py`; do not hand-edit lock hashes.
- `.gitattributes` pins project Skills and the consumer lock to LF so SHA-256 validation survives Windows checkouts with `core.autocrlf=true`.
- GSAP assessment: no GSAP usage or general animation package was found in the inspected frontend. Do not install `gsap-core`, `gsap-timeline`, `gsap-plugins`, or `gsap-performance` until the project actually adopts GSAP or a task specifically requires it. No animation dependency was added.

## NightOwl Design System Skill

Location: `.agents/skills/nightowl-design-system/`.

The Skill points to its focused `references/visual-system.md`, `.agents/motion-profile.md`, and root `AGENTS.md`. It distinguishes implemented patterns, observed inconsistencies, and future proposals. The reference is a curated inventory, not a second token source: current tokens remain in the owning CSS.

### Evidence used

- `templates/base.html`: shared shell, Inter and JetBrains Mono font loading, Bootstrap Icons, Lucide, collapsible sidebar and persisted sidebar state.
- `static/css/nightowl.css`: primary dark palette, typography and semantic state tokens; shared panels, metric cards, tables and module-specific CSS.
- `templates/dashboard/index.html`, `templates/dashboard/noc.html`, `templates/dashboard/endpoint_list.html`, `templates/dashboard/endpoint_detail.html`: Pulse, NOC wallboard, endpoint list and contextual endpoint views.
- `static/js/endpoint_live.js` and `static/js/capacity.js`: inline SVG and native CSS/SVG data visualizations; no general chart framework was established in this inspection.
- `.agents/motion-profile.md`: NightOwl-specific Precision Corporate movement guidance.

### Consolidated direction

NightOwl remains visually distinct from the ERP: dark operational surfaces, restrained purple brand accents, semantic operational colors, compact high-information layouts, and contextual endpoint workflows. Inter is the UI/display family; JetBrains Mono is available for technical values. Lucide is the dominant icon pattern, though Bootstrap Icons remain in use.

### Observed inconsistencies and proposals

- A global light/dark switch and complete light theme were not found. Isolated `color-scheme` and `prefers-color-scheme` rules do not establish a global theme system.
- Night Owl Desk has a scoped green accent and overrides several surface tokens; it remains a module variant, not the RMM-wide primary accent.
- Shared and module CSS overlap. Audit selector scope before modifying shared tokens.
- Reduced-motion support exists in some areas but is not uniform; the Skill requires new motion to honor the preference without claiming global remediation.
- Future proposals (not implemented here): coherent global light theme; consolidation of repeated CSS tokens/components; chart contract if duplication warrants it; icon dependency policy; broad accessibility/reduced-motion audit.

## Validation and boundaries

Validated the Skill structure/frontmatter using the official skill-creator validator; verified Toolkit lock integrity and local discovery. The root references this document, and the 08A foundation record now marks the Skill opportunity complete. No UI, backend, database, Windows agent, or production changes are included.
