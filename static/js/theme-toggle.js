(() => {
    const html = document.documentElement;
    const toggle = document.getElementById('themeToggle');
    if (!toggle) return;
    function apply(theme, persist=false) {
        html.dataset.theme = theme === 'dark' ? 'dark' : 'light';
        const dark = html.dataset.theme === 'dark';
        const icon = document.getElementById('themeIcon');
        if (icon?.hasAttribute('data-text-icon')) icon.textContent = dark ? '☀' : '☾';
        else if (icon) icon.className = dark ? 'bi bi-sun' : 'bi bi-moon-stars';
        toggle.setAttribute('aria-label', dark ? 'Включить светлую тему' : 'Включить тёмную тему');
        toggle.setAttribute('title', toggle.getAttribute('aria-label'));
        if (persist) {
            try { localStorage.setItem('theme', html.dataset.theme); } catch { /* Keep theme in this tab. */ }
        }
    }
    apply(html.dataset.theme);
    toggle.addEventListener('click', () => apply(html.dataset.theme === 'dark' ? 'light' : 'dark', true));
    window.addEventListener('storage', event => {
        if (event.key === 'theme' && ['light', 'dark'].includes(event.newValue)) apply(event.newValue);
    });
})();
