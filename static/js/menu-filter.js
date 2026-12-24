(() => {
    const input = document.getElementById('menu-filter');
    const nav = input.nextElementSibling;
    const entries = [...nav.querySelectorAll('li')].reverse();
    const groups = [...nav.querySelectorAll('details')];
    let saved = null;
    input.hidden = false;
    input.addEventListener('input', () => {
        const words = input.value.toLowerCase().trim().split(/\s+/).filter(Boolean);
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
                const text = labels.join(' ').toLowerCase();
                entry.hidden = !words.every(word => text.includes(word));
            }
        }
        if (!words.length) saved = null;
        nav.querySelector('[role=status]').hidden = entries.some(entry => !entry.hidden);
    });
})();
