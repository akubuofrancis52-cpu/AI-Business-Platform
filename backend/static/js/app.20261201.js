/* Shared, non-blocking form protection for application pages. */
document.body.classList.add("loaded");
document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  const button = form.querySelector('button[type="submit"]');
  if (!button || button.disabled) return;
  button.disabled = true;
  button.dataset.originalText = button.innerHTML;
  button.textContent = "Processing...";
});
