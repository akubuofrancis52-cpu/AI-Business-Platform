# Watermelon UI registry components for Serva

Requested registry sources were fetched from https://registry.watermelon.sh/r/ and retained here as the original React/shadcn TSX components for reference.

Included registry components:
- split-button
- edit-profile
- activities-card
- switch-disclosure
- macos-sidebar
- tree-menu
- switch-mode
- avatar-15
- avatar-4
- form-3
- input-otp-9
- table-1
- switch-1
- morphing-sidebar-controls

Serva's active dashboard is a Flask + Jinja application, not a React component tree. These TSX registry files therefore remain source references rather than being imported into the live Flask templates. Their design patterns have been adapted into:
- static/css/serva-watermelon-dashboard.css
- static/js/serva-watermelon-dashboard.js

The adapted implementation styles the existing multi-page restaurant workspace and its forms, tables, KPI cards, action buttons and sidebar. It adds a working desktop sidebar collapse control and a saved light/dark appearance toggle without replacing routes or dashboard data flows.
