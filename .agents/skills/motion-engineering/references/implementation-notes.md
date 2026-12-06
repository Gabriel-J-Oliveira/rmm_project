# Implementation Notes

## Choose by job

- **CSS:** hover/focus/pressed states and declarative open/closed transitions. Keep final state in classes/attributes and preserve browser/Bootstrap ownership of display and focus where applicable.
- **Web Animations API:** imperative one-off motion, explicit playback controls, or cancellation when a state machine needs it. Resolve `finished` cancellation deliberately; do not let an old completion callback overwrite newer state.
- **GSAP:** coordinated sequences, labels, complex interruption, or Flip geometry when the dependency and required plugins already exist. Use timelines for choreography and overwrite/kill only the affected target/tween. Revert scoped state and detach observers on teardown.
- **SVG:** animate the properties the chosen engine can interpolate. Keep geometry scalable and avoid changing document-wide SVG defaults to solve one icon.

These are selection cues, not mandates. Prefer the project's established implementation.

## DOM lifecycle

For Bootstrap, use documented component events rather than inferring state from animation completion. For HTMX, account for nodes being replaced; for Alpine, initialize and dispose with the component lifecycle. A node leaving the DOM must not retain timers, observers, or callbacks that can later mutate a replacement. Make initialization idempotent.

## Interruption and performance

Treat each new interaction as the latest intent. Retarget from the current rendered state when useful, but ensure only one owner writes a given property. Batch layout measurements before writes; avoid read/write loops. Prefer animating compositor-friendly properties when that preserves visual quality, and verify with browser tooling before claiming a bottleneck.

## Accessibility

The reduced-motion path should preserve state change, focus, and feedback while removing or simplifying movement. Test a preference change during an active animation where the interaction is long-lived. Do not communicate success, error, or selection only through movement.
