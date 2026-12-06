# NightOwl Motion Profile: Precision Corporate

This profile guides motion in the NightOwl operations console. It is specific to NightOwl and does not replace its design system or authorize a visual redesign.

## Product intent

NightOwl is a dense operational RMM interface. Motion should make state changes legible, preserve orientation, and reduce perceived latency without delaying access to endpoint, telemetry, campaign, policy, or administration data. Prefer calm, precise feedback over decorative movement.

## Existing visual language

- The application uses the Night Owl dark palette with near-black surfaces, purple brand accents, and distinct semantic colors for online, offline, unknown, informational, and critical states. Light-theme and module-specific tokens also exist; use the owning component's tokens rather than hard-coded replacements.
- The UI is Django templates with plain JavaScript and CSS. Lucide icons and Bootstrap Icons are present; no general motion library is installed at the project root.
- Existing transitions commonly fall around 130-220 ms. Drawers and feedback generally use brief opacity/transform entrances. Preserve established behavior unless a reviewed interaction demonstrates a problem.
- Reduced-motion handling exists in several modules but is not yet uniformly applied across the large shared stylesheet; new motion must always honor `prefers-reduced-motion`.

## Motion rules

- Use motion only when it clarifies a user-triggered transition, changing status, or newly available result. Keep operational content usable immediately; never delay a control or result for an animation.
- For simple state changes, prefer CSS transitions on opacity, color, border, and small transforms. Use height/layout animation only when necessary and verify that it does not shift dense tables or dashboard content unexpectedly.
- Keep routine interactions brief and consistent with the existing 130-220 ms range. Treat this as a starting point, not a blanket duration. Continuous motion is reserved for genuinely active work and must stop when the state changes.
- Make repeated input deterministic. Interrupt or retarget the affected element so the latest user action wins; do not let stale timers or callbacks restore an obsolete state.
- Do not use motion as the only signal for success, failure, selection, availability, or progress. Pair it with text, iconography, or semantic state styling.
- Respect reduced motion at the point of use: remove nonessential animation and smooth scrolling while retaining state, focus, and feedback. Handle preference changes during long-running motion where applicable.
- Keep focus visible, avoid flashing/pulsing urgency, and check keyboard and mobile behavior for drawers, dialogs, status updates, and dynamically replaced content.

## Review checklist

Before adding motion, state the trigger and what information the movement communicates. Inspect the owning template, JavaScript lifecycle, existing CSS, theme tokens, and relevant browser tests. Validate the interaction at representative desktop/mobile sizes, with keyboard use and reduced motion. Report observed defects separately from subjective refinements.
