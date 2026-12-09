(() => {
  const page = document.querySelector('.orders-page');
  if (!page || page.dataset.motionReady === '1') return;
  page.dataset.motionReady = '1';
  const targets = [...page.querySelectorAll('.orders-header,.order-stat,.payment-info-banner,.order-card,.empty-orders,.orders-pagination')];
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  targets.forEach((el, i) => {
    el.classList.add('serva-reveal');
    el.style.transitionDelay = reduce ? '0ms' : (Math.min(i % 6, 5) * 65) + 'ms';
  });
  if (reduce || !('IntersectionObserver' in window)) {
    targets.forEach(el => el.classList.add('is-visible'));
    return;
  }
  const observer = new IntersectionObserver(entries => {
    entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      entry.target.classList.add('is-visible');
      observer.unobserve(entry.target);
    });
  }, { threshold: .08, rootMargin: '0px 0px -28px 0px' });
  targets.forEach(el => observer.observe(el));
})();
