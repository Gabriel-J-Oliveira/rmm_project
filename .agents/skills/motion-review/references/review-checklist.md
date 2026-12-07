# Motion Review Checklist

Use only the sections relevant to the reported issue.

- **Behavior:** correct trigger, stable final state, latest input wins, no stale callback or duplicate event handler.
- **Continuity:** origin/destination make sense; related elements move together; no unexplained jump, flash, or timing race.
- **Responsiveness:** feedback begins promptly; animation does not block a useful action; no excessive dwell or repeated decorative motion.
- **Rendering:** look for layout shifts, forced reflow patterns, dropped frames, oversized paint areas, and unnecessary continuous work. Verify suspected problems with a trace before labeling them performance defects.
- **Accessibility:** keyboard and focus remain usable; reduced motion removes or simplifies movement; state remains clear without animation; text retains sufficient contrast during transitions.
- **Coverage:** representative desktop/mobile sizes, repeated clicks, interruption, and browser fallback when those paths are in scope.
- **Evidence:** include steps and screenshot/trace only when they support the conclusion. Distinguish reproducible defect from preference (for example, “could feel softer”).
