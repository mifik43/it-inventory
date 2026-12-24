(() => {
    const panel = document.getElementById('dashboard-favorites');
    const links = new Map();
    for (const link of document.querySelectorAll('.inventory-nav a[href]')) {
        const path = link.getAttribute('href');
        if (path.startsWith('/') && path !== '/' && !links.has(path)) {
            links.set(path, link.textContent.trim());
        }
    }
    if (!links.size) return;

    const key = 'inventory:favorites:' + panel.dataset.user;
    let selected = new Set();
    try {
        const saved = JSON.parse(localStorage.getItem(key));
        if (Array.isArray(saved)) selected = new Set(saved);
    } catch { /* Storage may be disabled in this browser. */ }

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
        checkbox.addEventListener('change', () => {
            if (checkbox.checked) selected.add(path);
            else selected.delete(path);
            try {
                localStorage.setItem(key, JSON.stringify([...selected]));
            } catch { /* Keep the current selection usable until navigation. */ }
            render();
        });
        label.append(checkbox, ' ' + name);
        choices.append(label);
    }
    render();
    panel.hidden = false;
})();
