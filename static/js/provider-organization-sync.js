(() => {
    'use strict';
    const form = document.getElementById('provider-org-sync');
    if (!form) return;
    function select(checked) {
        form.querySelectorAll('.provider-org-choice').forEach(box => { box.checked = checked; });
    }
    document.getElementById('provider-org-select-all').addEventListener('click', () => select(true));
    document.getElementById('provider-org-select-none').addEventListener('click', () => select(false));
})();
