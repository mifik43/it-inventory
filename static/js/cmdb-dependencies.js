(() => {
    'use strict';
    const form = document.getElementById('cmdb-connection-form');
    if (!form) return;
    const direction = form.elements.direction;
    const item = form.elements.other_id;
    const submit = form.querySelector('button[type="submit"]');
    const choices = Array.from(item.options).filter(option => option.value !== '');

    function updateSubmit() {
        const selected = item.selectedOptions[0];
        submit.disabled = !selected || selected.disabled || !selected.value;
    }

    function filterChoices(clearSelection) {
        const previous = clearSelection ? '' : item.value;
        for (const option of choices) {
            const allowed = option.dataset.directions.split(' ').includes(direction.value);
            option.hidden = !allowed;
            option.disabled = !allowed;
        }
        // Never silently switch to another element when changing direction.
        item.value = choices.some(option => option.value === previous && !option.disabled)
            ? previous : '';
        updateSubmit();
    }

    direction.addEventListener('change', () => filterChoices(true));
    item.addEventListener('change', updateSubmit);
    // Browser history can restore form values; re-evaluate them without mutation.
    window.addEventListener('pageshow', () => filterChoices(false));
    filterChoices(false);
})();
