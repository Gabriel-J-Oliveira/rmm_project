---
name: motion-review
description: "Use when asked to inspect, audit, or diagnose existing interface motion, including jank, layout shifts, conflicting transitions, or accessibility concerns. Separate reproducible defects from subjective refinement suggestions."
---

# Motion Review

Review the rendered behavior and its implementation, not just the declared duration. Keep findings actionable and distinguish defects from aesthetic options.

## Review

1. Establish the exact trigger, start/end state, expected behavior, target browsers/viewports, and reduced-motion expectation.
2. Inspect relevant CSS/JS and the owning component lifecycle. Identify overlapping writers, stale completion handlers, layout measurements, or removed targets.
3. Reproduce in a browser when available. Use Playwright for repeatable interaction, keyboard/reduced-motion, viewport, and before/after evidence; use browser performance tools when a performance claim needs proof.
4. Check perceived response, continuity, easing, pauses, clipping, contrast/legibility, focus, repeated input, and whether animation delays access to the result.
5. Report only observed issues as findings, ordered by user impact, with a concise reproduction and code location. Put subjective refinements in a separate, clearly labeled section.
6. Do not edit during a read-only review. If asked to fix, hand implementation detail to `motion-engineering` while preserving the review evidence.

## References

- Read [review-checklist.md](references/review-checklist.md) when performing a full motion audit.
- For a known product, inspect that product's own motion profile; do not transfer another project's profile by default.
