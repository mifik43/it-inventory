(() => {
    const site = document.getElementById('site_id');
    const device = document.getElementById('device_id');
    if (!site || !device) return;
    function filterDevices() {
        for (const option of device.querySelectorAll('option[data-sites]')) {
            const matches = !site.value || option.dataset.sites.split(',').includes(site.value);
            option.hidden = option.disabled = !matches;
            if (!matches && option.selected) device.value = '';
        }
    }
    site.addEventListener('change', filterDevices);
    filterDevices();
})();
