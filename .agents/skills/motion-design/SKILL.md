---
name: motion-design
description: "Use when planning, specifying, or choreographing interface motion, including microinteractions, transitions, and multi-element sequences. Skip implementation-only bug fixes and motion audits unless design direction is requested."
---

# Motion Design

Shape the movement before choosing its API. Decide what should attract attention, what should remain still, how state changes spatially, and what the motion should communicate.

## Workflow

1. Identify the user action, state change, importance, context, and any approved visual reference.
2. Check whether the target project has a `motion-profile.md` or equivalent. Treat it as project-specific guidance; this toolkit does not provide a default profile or assume the project's stack.
3. Describe the motion in terms of origin, destination, leading/following elements, overlap, duration range, easing character, and interruption behavior.
4. Give elements distinct roles: lead with the most meaningful change, group related changes, and leave unrelated content still.
5. Prefer continuity that helps users preserve orientation. Use shared geometry only when it clarifies that two states belong together.
6. Remove motion that adds waiting, repeats information, competes with the task, or merely decorates a static state.
7. Hand off concrete implementation constraints to `motion-engineering`; request `motion-review` when an existing result needs an audit.

Keep timing and easing as hypotheses until tested in context. Honor the user's chosen tone, existing approved motion, reduced-motion preference, and interaction latency. Do not prescribe a library.

## References

- Read [motion-brief.md](references/motion-brief.md) when translating a vague aesthetic goal into a motion specification.
- Read [research-sources.md](references/research-sources.md) for curated inspiration provenance and license notes.
- For timing and implementation preferences, consult the target project's own motion profile when one exists. Do not transfer a profile between projects without validation.
