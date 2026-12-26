(() => {
  const script = document.currentScript;
  const widget = script?.dataset.widget;
  if (!widget || !/^[a-z0-9][a-z0-9_-]{0,63}$/.test(widget)) throw new Error('data-widget tidak valid.');
  if (window.matchMedia('(max-width: 1023px), (pointer: coarse)').matches) return;
  if (document.querySelector(`iframe[data-backup-widget="${widget}"]`)) return;
  const origin = new URL(script.src).origin;
  const css = document.createElement('link');
  css.rel = 'stylesheet'; css.href = `${origin}/static/embed.css`; document.head.append(css);
  const frame = document.createElement('iframe');
  frame.dataset.backupWidget = widget;
  frame.className = 'backup-chat-frame backup-chat-loading';
  frame.title = 'Chat layanan pelanggan';
  frame.setAttribute('sandbox', 'allow-scripts allow-same-origin allow-forms allow-popups allow-downloads');
  frame.referrerPolicy = 'strict-origin-when-cross-origin';
  frame.src = `${origin}/widget/${encodeURIComponent(widget)}?embed=1&parent_origin=${encodeURIComponent(location.origin)}`;
  document.body.append(frame);
  const failure = document.createElement('p');
  failure.className = 'backup-chat-load-error';
  failure.setAttribute('role', 'alert');
  failure.textContent = 'Chat belum dapat dimuat. Periksa izin origin website dan akses server chat.';
  const timeout = setTimeout(() => { frame.classList.remove('backup-chat-loading'); document.body.append(failure); }, 15000);
  function context() {
    const url = new URL(location.href); url.search = ''; url.hash = '';
    frame.contentWindow.postMessage({type: 'backup-chat:page', url: url.href}, origin);
  }
  window.addEventListener('message', event => {
    if (event.origin !== origin || event.source !== frame.contentWindow || !event.data) return;
    if (event.data.type === 'backup-chat:ready') {
      clearTimeout(timeout); failure.remove(); frame.classList.remove('backup-chat-loading'); context();
    } else if (event.data.type === 'backup-chat:popup' && typeof event.data.open === 'boolean') {
      frame.classList.toggle('backup-chat-open', event.data.open);
    }
  });
  let previous = location.href;
  setInterval(() => {
    if (location.href !== previous) { previous = location.href; context(); }
  }, 3000);
})();
