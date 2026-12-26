(() => {
    let theme = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    try { theme = localStorage.getItem('theme') || theme; } catch (_) { /* storage disabled */ }
    document.documentElement.dataset.theme = theme === 'dark' ? 'dark' : 'light';
})();
