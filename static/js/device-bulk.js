(() => {
    'use strict';
    const form = document.getElementById('device-bulk-form');
    if (!form) return;
    const boxes = Array.from(document.querySelectorAll('input[name="device_id"][form="device-bulk-form"]'));
    const max = Number(form.dataset.max);
    const controls = form.querySelector('[data-bulk-controls]');
    const count = controls.querySelector('[data-bulk-count]');
    const submit = Array.from(form.querySelectorAll('button[name="operation"]'));
    const update = () => {
        const checked = boxes.filter(box => box.checked).length;
        count.textContent = `Выбрано: ${checked} / ${max}`;
        boxes.forEach(box => { box.disabled = !box.checked && checked >= max; });
        submit.forEach(button => { button.disabled = !checked || checked > max; });
    };
    controls.querySelector('[data-bulk-select]').addEventListener('click', () => {
        boxes.forEach((box, i) => { box.checked = i < max; });
        update();
    });
    controls.querySelector('[data-bulk-clear]').addEventListener('click', () => {
        boxes.forEach(box => { box.checked = false; });
        update();
    });
    boxes.forEach(box => box.addEventListener('change', update));
    controls.classList.remove('d-none');
    controls.classList.add('d-flex');
    controls.hidden = false;
    update();
})();
