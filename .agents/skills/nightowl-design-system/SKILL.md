---
name: nightowl-design-system
description: Use when designing, implementing, reviewing, or refining the NightOwl product UI, visual identity, components, navigation, dashboards, endpoint views, or responsive behavior. Skip backend-only work without interface impact.
---

# NightOwl Design System

Use this Skill for NightOwl's own operational interface. Preserve its identity; do not import ControlSul ERP aesthetics or assume the ERP's components, colors, or product conventions apply here.

Before a visual change, inspect the owning template, module stylesheet, and existing reusable components. Treat the live code as the source of truth when documentation and implementation differ. Keep domain behavior, authorization, and data contracts in their existing owners.

For the curated product inventory, read [references/visual-system.md](references/visual-system.md). For motion, consult `.agents/motion-profile.md` and the shared `motion-design`, `motion-engineering`, or `motion-review` Skills when relevant. The project-wide engineering constraints remain in the root `AGENTS.md`.

Distinguish established patterns from inconsistencies and proposals. Do not present a proposed theme, component, chart library, icon migration, or visual redesign as already implemented. Preserve semantic operational states, keyboard access, readable dense data, responsive behavior, and `prefers-reduced-motion`; validate the actual interaction at a proportionate scope.
