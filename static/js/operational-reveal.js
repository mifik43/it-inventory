document.addEventListener('click', async event => {
  const button = event.target.closest('.operational-reveal');
  if (!button) return;
  const output = button.nextElementSibling;
  if (!output.hidden) { output.textContent = ''; output.hidden = true; button.textContent = 'Показать'; return; }
  button.disabled = true;
  try {
    const response = await fetch(button.dataset.revealUrl, {method:'POST', credentials:'same-origin', cache:'no-store', headers:{'X-Vault-Action':'reveal'}});
    if (!response.ok) throw Error();
    const {secret} = await response.json();
    output.textContent = secret; output.hidden = false; button.textContent = 'Скрыть';
    setTimeout(() => { output.textContent = ''; output.hidden = true; button.textContent = 'Показать'; }, 30000);
  } catch (_) { button.textContent = 'Не удалось открыть'; }
  finally { button.disabled = false; }
});
