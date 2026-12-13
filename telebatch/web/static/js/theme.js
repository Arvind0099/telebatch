/* Runs before the first paint, so the saved look never flashes. */
(function () {
  try {
    var t = JSON.parse(localStorage.getItem('telebatch.theme') || '{}'), root = document.documentElement;
    if (t.mode === 'dark' || t.mode === 'light') root.dataset.theme = t.mode;
    if (t.accent && t.accent !== 'aurora') root.dataset.accent = t.accent;
  } catch (e) { /* private window */ }
})();
