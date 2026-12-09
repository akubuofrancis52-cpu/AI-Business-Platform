/* Small progressive-enhancement layer. Business state remains server-owned. */
(() => {
  const shell = document.querySelector('.restaurant-admin-shell');
  if (!shell) return;
  document.documentElement.classList.add('serva-workspace-ready');
  // Keep HTMX requests safe for Flask-WTF CSRF. Forms should still include their token.
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content;
  if (csrf && window.htmx) {
    document.body.addEventListener('htmx:configRequest', (event) => {
      event.detail.headers['X-CSRFToken'] = csrf;
    });
  }
  // Native details/summary navigation or menus remain keyboard accessible; no fake interactions.
  shell.querySelectorAll('a.is-active[aria-current="page"]').forEach((link) => {
    link.setAttribute('aria-current', 'page');
  });
})();
