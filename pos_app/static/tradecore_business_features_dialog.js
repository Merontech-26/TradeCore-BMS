(function () {
  const dialog = document.getElementById('businessFeaturesDialog');
  if (!dialog) return;
  const form = document.getElementById('businessFeaturesForm');
  const choices = document.getElementById('businessFeaturesChoices');
  const status = document.getElementById('businessFeaturesStatus');
  const save = document.getElementById('businessFeaturesSave');
  const complete = document.getElementById('businessFeaturesComplete');
  const actions = document.getElementById('businessFeaturesActions');
  const completeMessage = document.getElementById('businessFeaturesCompleteMessage');
  let trigger = null;
  let generation = 0;
  let saving = false;
  const headers = {'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json'};
  window.tradeCoreOpenBusinessFeatures = async function (button) {
    trigger = button;
    const current = ++generation;
    choices.replaceChildren();
    choices.hidden = false;
    actions.hidden = false;
    complete.hidden = true;
    completeMessage.textContent = '';
    status.textContent = dialog.dataset.loading;
    save.disabled = true;
    dialog.showModal();
    try {
      const response = await fetch(dialog.dataset.url, {headers, credentials: 'same-origin'});
      if (!response.ok || response.redirected) throw new Error();
      const data = await response.json();
      if (current !== generation) return;
      choices.innerHTML = data.html;
      status.textContent = '';
      save.disabled = false;
    } catch (_) {
      if (current === generation) status.textContent = dialog.dataset.error;
    }
  };
  window.tradeCoreCloseBusinessFeatures = function () {
    if (!saving) dialog.close();
  };
  dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
  dialog.addEventListener('close', () => { ++generation; trigger?.focus(); });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving || save.disabled) return;
    saving = true;
    save.disabled = true;
    try {
      const response = await fetch(dialog.dataset.url, {
        method: 'POST', headers, credentials: 'same-origin', body: new FormData(form)
      });
      if (!response.ok || response.redirected) throw new Error();
      const data = await response.json();
      if (!data.ok) throw new Error();
      status.textContent = '';
      choices.hidden = true;
      actions.hidden = true;
      completeMessage.textContent = data.message;
      complete.hidden = false;
      complete.querySelector('h3').focus();
    } catch (_) {
      status.textContent = dialog.dataset.error;
    } finally {
      saving = false;
      save.disabled = false;
    }
  });
})();
