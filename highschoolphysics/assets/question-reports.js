(() => {
  const dialog = document.querySelector('#question-report-dialog');
  if (!dialog) return;

  // Unicode White_Space, matching question_reports.py.
  const edgeSpace = /^\p{White_Space}+|\p{White_Space}+$/gu;
  const form = dialog.querySelector('form');
  const category = form.elements.category;
  const detail = form.elements.detail;
  const other = dialog.querySelector('[data-report-other]');
  const count = dialog.querySelector('[data-report-count]');
  const status = dialog.querySelector('[role=status]');
  const submit = dialog.querySelector('[type=submit]');
  const cancel = dialog.querySelector('[data-report-cancel]');
  let opener;
  let saving = false;

  function update() {
    const isOther = category.value === 'other';
    other.hidden = !isOther;
    detail.disabled = saving || !isOther;
    const length = Array.from(detail.value.replace(edgeSpace, '')).length;
    count.textContent = length + ' / 20';
    submit.disabled = saving || !category.value || (isOther && (length < 1 || length > 20));
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('[data-question-report]');
    if (!button || dialog.open) return;
    opener = button;
    form.reset();
    status.textContent = '';
    update();
    dialog.showModal();
  });
  form.addEventListener('input', update);
  cancel.addEventListener('click', () => dialog.close());
  dialog.addEventListener('cancel', event => {
    if (saving) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    if (opener?.isConnected) opener.focus();
  });
  form.addEventListener('submit', async event => {
    event.preventDefault();
    event.stopPropagation();
    if (submit.disabled) return;
    saving = true;
    cancel.disabled = true;
    category.disabled = true;
    update();
    status.textContent = '正在提交…';
    try {
      const response = await fetch(form.action, {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          ticket: opener.dataset.questionReport,
          category: category.value,
          detail: category.value === 'other' ? detail.value.replace(edgeSpace, '') : '',
        }),
      });
      const result = await response.json();
      if (!response.ok || !result.ok) throw new Error(result.message || '保存失败，请重试');
      opener.parentElement.querySelector('[data-report-receipt]')?.remove();
      const receipt = document.createElement('span');
      receipt.dataset.reportReceipt = '';
      receipt.setAttribute('role', 'status');
      receipt.textContent = '报错已提交';
      opener.after(receipt);
      dialog.close();
    } catch (error) {
      status.textContent = error.message || '保存失败，请重试';
    } finally {
      saving = false;
      cancel.disabled = false;
      category.disabled = false;
      update();
    }
  });
})();
