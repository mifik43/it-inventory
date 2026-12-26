(() => {
    const panel = document.getElementById('dashboard-favorites');
    const links = new Map();
    for (const link of document.querySelectorAll('#menu-tree a[href]')) {
        const path = link.getAttribute('href');
        if (path.startsWith('/') && path !== '/' && !links.has(path)) {
            links.set(path, link.textContent.trim());
        }
    }
    if (!links.size) return;

    const key = 'inventory:favorites:' + panel.dataset.user;
    let selected = new Set();
    function readFavorites() {
        try {
            const saved = JSON.parse(localStorage.getItem(key));
            selected = new Set(Array.isArray(saved) ? saved : []);
        } catch { /* Storage may be disabled in this browser. */ }
    }
    readFavorites();
    const inputs = new Map();

    const nav = panel.querySelector('nav');
    function render() {
        nav.replaceChildren();
        for (const [path, name] of links) {
            if (!selected.has(path)) continue;
            const shortcut = document.createElement('a');
            shortcut.className = 'btn btn-outline-primary btn-sm';
            shortcut.href = path;
            shortcut.textContent = name;
            nav.append(shortcut);
        }
    }

    const choices = panel.querySelector('details div');
    for (const [path, name] of links) {
        const label = document.createElement('label');
        const checkbox = document.createElement('input');
        checkbox.type = 'checkbox';
        checkbox.checked = selected.has(path);
        inputs.set(path, checkbox);
        checkbox.addEventListener('change', () => {
            if (checkbox.checked) selected.add(path);
            else selected.delete(path);
            try {
                localStorage.setItem(key, JSON.stringify([...selected]));
            } catch { /* Keep the current selection usable until navigation. */ }
            render();
            window.dispatchEvent(new Event('inventory-favorites-changed'));
        });
        label.append(checkbox, ' ' + name);
        choices.append(label);
    }
    function refresh() {
        readFavorites();
        inputs.forEach((checkbox, path) => { checkbox.checked = selected.has(path); });
        render();
    }
    window.addEventListener('inventory-favorites-changed', refresh);
    window.addEventListener('storage', event => { if (event.key === key) refresh(); });
    render();
    panel.hidden = false;
})();
