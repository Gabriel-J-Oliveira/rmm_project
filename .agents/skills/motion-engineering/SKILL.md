---
name: motion-engineering
description: "Use when implementing or fixing interface animation code, coordinating animation lifecycle, or integrating motion with DOM updates. Choose APIs already present in the target project; skip conceptual-only briefs and review-only audits."
---

# Motion Engineering

Implement the requested movement with the smallest technique that fits the existing stack and state model. Inspect actual markup, styles, event lifecycle, and installed libraries before choosing an API.

## Workflow

1. Find the source of truth for state, trigger, and current transitions. Check for a target-project motion profile, if one exists, and preserve its approved behavior.
2. Prefer CSS transitions/animations for simple state changes; use Web Animations API when imperative playback/cancellation is useful; use GSAP Timeline/Flip only when GSAP is already present and its coordination or geometry features materially help.
3. For SVG, verify viewBox, transform origin/box, responsive geometry, and accessible meaning; choose path drawing or geometry interpolation that the current stack can actually support.
4. Design interruption around the latest user intent: cancel or retarget only the relevant animation, settle into the authoritative state, and clean up listeners/timelines when targets are removed.
5. Keep repeated input deterministic. Avoid stale asynchronous callbacks, competing animations, forced layout reads between writes, and unnecessary layout-affecting properties.
6. Integrate with the actual lifecycle: Bootstrap events, HTMX swaps, or Alpine initialization/disposal only when those are present. Rebind safely and prevent duplicate handlers.
7. Honor `prefers-reduced-motion` (including changes while a motion is active) without changing functionality. Validate the important interruption, keyboard, and responsive paths proportionally to risk.

Prefer opacity and transforms where appropriate, but measure before making performance claims. Do not add a library, polyfill, or global animation framework without a concrete need and user authorization.

## References

- Read [implementation-notes.md](references/implementation-notes.md) for API selection, lifecycle, and interruption patterns.
- Consult the target project's own motion profile when available. This shared Skill contains no product-specific profile or stack assumptions.
- For design intent not yet specified, use `motion-design`; for auditing an existing animation, use `motion-review`.
