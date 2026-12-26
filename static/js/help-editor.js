(() => {
    const container = document.getElementById('blocksContainer');
    const template = document.getElementById('helpBlockTemplate');
    const button = document.getElementById('addHelpBlock');
    if (!container || !template || !button) return;
    function updateLimit() {
        button.disabled = container.querySelectorAll('.block-item').length >= 50;
    }
    button.addEventListener('click', () => {
        if (button.disabled) return;
        const clone = template.content.cloneNode(true);
        const first = clone.querySelector('input');
        container.appendChild(clone);
        if (first) first.focus();
        updateLimit();
    });
    container.addEventListener('click', event => {
        const remove = event.target.closest('[data-remove-block]');
        if (!remove) return;
        remove.closest('.block-item')?.remove();
        updateLimit();
    });
    updateLimit();
})();
