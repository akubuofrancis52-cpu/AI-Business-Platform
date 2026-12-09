/* Serva overview progressive motion: reveal on scroll, gentle counters, safe reduced-motion fallback. */
(() => {
  const root = document.querySelector('.business-dashboard');
  if (!root || root.dataset.servaMotionReady === '1') return;
  root.dataset.servaMotionReady = '1';
  const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const revealTargets = root.querySelectorAll('.live-order-desk,.analytics-card,.restaurant-overview-context,.dashboard-grid>.dashboard-card,.dashboard-lower>.dashboard-card,.quick-title,.quick-card,.menu-section');
  revealTargets.forEach((el, index) => {
    el.classList.add('serva-reveal');
    if (index % 4 === 1) el.classList.add('serva-reveal-delay-1');
    if (index % 4 === 2) el.classList.add('serva-reveal-delay-2');
    if (index % 4 === 3) el.classList.add('serva-reveal-delay-3');
  });
  if (reduceMotion || !('IntersectionObserver' in window)) {
    revealTargets.forEach(el => el.classList.add('is-visible'));
  } else {
    const observer = new IntersectionObserver(entries => {
      entries.forEach(entry => {
        if (!entry.isIntersecting) return;
        entry.target.classList.add('is-visible');
        observer.unobserve(entry.target);
      });
    }, { threshold: 0.12, rootMargin: '0px 0px -35px 0px' });
    revealTargets.forEach(el => observer.observe(el));
  }
  // Animate KPI figures only once when first entering view; preserve server-rendered values.
  const numberNodes = root.querySelectorAll('.analytics-value');
  const animateNumber = node => {
    if (node.dataset.counted === '1') return;
    node.dataset.counted = '1';
    const original = node.textContent.trim();
    const match = original.match(/^([\d,]+)(.*)$/);
    if (!match || reduceMotion) return;
    const target = Number(match[1].replace(/,/g, ''));
    if (!Number.isFinite(target) || target <= 0 || target > 1e9) return;
    const suffix = match[2];
    const duration = 850;
    const start = performance.now();
    node.classList.add('serva-counting');
    const tick = now => {
      const progress = Math.min(1, (now - start) / duration);
      const eased = 1 - Math.pow(1 - progress, 4);
      node.textContent = Math.round(target * eased).toLocaleString() + suffix;
      if (progress < 1) requestAnimationFrame(tick);
      else node.textContent = original;
    };
    requestAnimationFrame(tick);
  };
  if ('IntersectionObserver' in window && !reduceMotion) {
    const counterObserver = new IntersectionObserver(entries => entries.forEach(entry => {
      if (!entry.isIntersecting) return;
      animateNumber(entry.target);
      counterObserver.unobserve(entry.target);
    }), { threshold: 0.6 });
    numberNodes.forEach(node => counterObserver.observe(node));
  }
  // Draw revenue line in softly after its card is revealed.
  const line = root.querySelector('.chart-line');
  if (line && !reduceMotion) {
    try {
      const length = line.getTotalLength();
      line.style.strokeDasharray = String(length);
      line.style.strokeDashoffset = String(length);
      line.style.transition = 'stroke-dashoffset 1.15s cubic-bezier(.16,1,.3,1) 180ms';
      const chartCard = line.closest('.dashboard-card');
      const draw = () => { line.style.strokeDashoffset = '0'; };
      if (chartCard && chartCard.classList.contains('is-visible')) draw();
      else chartCard?.addEventListener('transitionend', draw, { once: true });
      setTimeout(() => { if (chartCard?.classList.contains('is-visible')) draw(); }, 800);
    } catch (_) {}
  }
})();
