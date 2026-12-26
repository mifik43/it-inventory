(() => {
    'use strict';
    const form = document.getElementById('kkm-approve-form');
    if (!form) return;
    function select(checked) {
        form.querySelectorAll('input[name=object_id]').forEach(box => { box.checked = checked; });
    }
    document.getElementById('kkm-select-targets').addEventListener('click', () => select(true));
    document.getElementById('kkm-clear-targets').addEventListener('click', () => select(false));
})();
