# Serva Uiverse component sources

The Galaxy archive is vendored at `static/vendor/uiverse/` from https://github.com/uiverse-io/galaxy (MIT license). It contains thousands of sourced HTML/CSS components, organized by category. Serva uses adapted pieces, not a full browser-loaded library.

Adapted design references:
- **Button hover lift/floater motion:** `Buttons/AKAspidey01_selfish-puma-31.html` — simplified to Serva's accessible action hover/lift and restrained purple focus state.
- **Rounded layered card depth:** `Cards/0senno_warm-cheetah-38.html` — adapted for consistent workspace cards, border and hover shadow (without importing its social links or astronaut content).
- **Animated toggle state:** `Toggle-switches/AbanoubMagdy1_fluffy-octopus-90.html` — source kept in archive; use the adapted reduced-motion-friendly switch treatment where toggles exist.
- **Inputs, notification, tooltip, loader and checkbox samples:** browse the corresponding Galaxy folders and use their original HTML/CSS as references; Serva applies shared sizing, contrast, focus and layout conventions.

Original archive creators and Uiverse are credited in each component's HTML comments where present. Archive license: MIT. Uiverse states its components are free for personal and commercial use. Serva keeps the source archive local for browsing/reuse and doesn't include it in the page's runtime bundle.

Sources:
- Uiverse component gallery: https://uiverse.io/
- Galaxy archive + licensing: https://github.com/uiverse-io/galaxy
