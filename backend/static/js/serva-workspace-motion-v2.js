(() => {
  const root = document.querySelector('.restaurant-admin-main');
  if (!root || root.dataset.servaMotionV2 === '1') return;
  root.dataset.servaMotionV2 = '1';
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const selectors = '.analytics-card,.order-stat,.metric-card,.dashboard-card,.panel-card,.form-panel,.settings-panel,.allergen-section,.conversation-item,.order-card,.customer-card,.quick-card,.empty-panel,.empty-orders,.live-order-desk,.restaurant-overview-context,.page-heading,.orders-header,.customers-header,.settings-page-heading';
  const items = [...root.querySelectorAll(selectors)].filter(el => !el.closest('.restaurant-sidebar'));
  items.forEach((el, index) => {
    el.classList.add('serva-reveal');
    el.style.transitionDelay = reduce ? '0ms' : (Math.min(index % 5, 4) * 55) + 'ms';
  });
  if (reduce || !('IntersectionObserver' in window)) {
    items.forEach(el => el.classList.add('is-visible'));
    return;
  }
  const observer = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      entry.target.classList.add('is-visible');
      observer.unobserve(entry.target);
    });
  }, { threshold: .08, rootMargin: '0px 0px -25px 0px' });
  items.forEach(el => observer.observe(el));
})();
