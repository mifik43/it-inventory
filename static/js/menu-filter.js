(() => {
    const input = document.getElementById('menu-filter');
    const tree = document.getElementById('menu-tree');
    if (!input || !tree) return;
    const nav = tree.closest('nav');
    const entries = [...tree.querySelectorAll('li')].reverse();
    const groups = [...tree.querySelectorAll('details')];
    const favorites = document.getElementById('menu-favorites');
    const shortcuts = document.getElementById('menu-favorite-links');
    const key = 'inventory:favorites:' + tree.dataset.user;
    const links = new Map();
    const stars = new Map();
    let saved = null;
    let selected = new Set();

    document.getElementById('menu-search-wrap').hidden = false;

    function readFavorites() {
        try {
            const value = JSON.parse(localStorage.getItem(key));
            selected = new Set(Array.isArray(value) ? value.filter(path => typeof path === 'string') : []);
        } catch { /* Storage may be disabled. */ }
    }

    function renderFavorites() {
        shortcuts.replaceChildren();
        for (const [path, link] of links) {
            const pinned = selected.has(path);
            const star = stars.get(path);
            star.setAttribute('aria-pressed', String(pinned));
            star.setAttribute('aria-label', (pinned ? 'Убрать из избранного: ' : 'Добавить в избранное: ') + link.textContent.trim());
            star.title = star.getAttribute('aria-label');
            star.textContent = pinned ? '★' : '☆';
            if (!pinned) continue;
            const item = document.createElement('li');
            const shortcut = link.cloneNode(true);
            // The canonical link retains aria-current.
            shortcut.removeAttribute('aria-current');
            item.append(shortcut);
            shortcuts.append(item);
        }
        favorites.hidden = !shortcuts.childElementCount || Boolean(input.value.trim());
    }

    // Only server-rendered, currently authorized destinations can become shortcuts.
    for (const link of tree.querySelectorAll('a[href]')) {
        const path = link.getAttribute('href');
        if (!path.startsWith('/') || path.startsWith('//') || path === '/' || links.has(path)) continue;
        links.set(path, link);
        const star = document.createElement('button');
        star.type = 'button';
        star.className = 'menu-pin';
        star.addEventListener('click', () => {
            if (selected.has(path)) selected.delete(path);
            else { selected.add(path); favorites.open = true; }
            try { localStorage.setItem(key, JSON.stringify([...selected])); } catch { /* This page still works. */ }
            renderFavorites();
            window.dispatchEvent(new Event('inventory-favorites-changed'));
        });
        link.after(star);
        link.parentElement.classList.add('menu-pinnable');
        stars.set(path, star);
    }
    const breadcrumb = document.getElementById('workspace-breadcrumb');
    const active = tree.querySelector('[aria-current="page"]');
    if (breadcrumb && active && active.getAttribute('href') !== '/') {
        const labels = [];
        for (let group = active.closest('details'); group; group = group.parentElement.closest('details')) {
            labels.unshift(group.querySelector(':scope > summary').textContent.trim());
        }
        const home = document.createElement('a');
        home.href = '/';
        home.textContent = 'Главная';
        breadcrumb.append(home);
        for (const label of labels) {
            const item = document.createElement('span');
            item.textContent = label;
            breadcrumb.append(item);
        }
        const section = document.createElement('a');
        section.href = active.getAttribute('href');
        section.textContent = active.textContent.trim();
        breadcrumb.append(section);
        breadcrumb.hidden = false;
    }

    readFavorites();
    renderFavorites();
    favorites.open = Boolean(shortcuts.children.length && [...links].some(([path, link]) => selected.has(path) && link.hasAttribute('aria-current')));
    window.addEventListener('inventory-favorites-changed', () => { readFavorites(); renderFavorites(); });
    window.addEventListener('storage', event => {
        if (event.key === key) { readFavorites(); renderFavorites(); }
    });

    input.addEventListener('input', () => {
        const normalize = value => value.toLocaleLowerCase('ru').replace(/ё/g, 'е');
        const words = normalize(input.value).trim().split(/\s+/).filter(Boolean);
        if (words.length && !saved) saved = new Set(groups.filter(group => group.open));
        for (const entry of entries) {
            const child = entry.firstElementChild;
            if (child.tagName === 'DETAILS') {
                entry.hidden = !child.querySelector('li:not([hidden])');
                if (words.length) child.open = !entry.hidden;
                else if (saved) child.open = saved.has(child);
            } else {
                const labels = [child.textContent];
                for (let parent = entry.closest('details'); parent; parent = parent.parentElement.closest('details')) {
                    labels.push(parent.querySelector('summary').textContent);
                }
                const text = normalize(labels.join(' '));
                entry.hidden = !words.every(word => text.includes(word));
            }
        }
        if (!words.length) saved = null;
        favorites.hidden = Boolean(words.length) || !shortcuts.childElementCount;
        nav.querySelector('[role=status]').hidden = entries.some(entry => !entry.hidden);
    });
    input.addEventListener('keydown', event => {
        if (event.key === 'Escape' && input.value) {
            input.value = '';
            input.dispatchEvent(new Event('input'));
        }
    });
})();
