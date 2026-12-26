(() => {
  const el = (tag, cls, text) => ChatUI.element(tag, cls, text);
  let configuration = null, visitor = null, pageUrl = null, timer = null, running = false;
  let dismissInvitation = false, parentOrigin = null, generation = 0, lastHeartbeat = 0;
  const key = () => `backup-visitor:${configuration.id}`;
  const status = text => { document.getElementById('traffic-status').textContent = text; };
  const invitation = el('aside', 'widget-invitation');
  invitation.hidden = true;
  const invitationText = el('p', ''), accept = el('button', 'primary', 'Mulai chat');
  const dismiss = el('button', 'text-button', 'Nanti');
  accept.type = dismiss.type = 'button';
  invitation.append(invitationText, accept, dismiss);
  const trafficStatus = el('p', 'widget-traffic-status'); trafficStatus.id = 'traffic-status';
  trafficStatus.setAttribute('role', 'status');
  document.getElementById('widget').prepend(invitation);
  document.querySelector('.widget-alerts').append(trafficStatus);
  accept.addEventListener('click', () => {
    dismissInvitation = true; invitation.hidden = true; showWidget(true);
    if (ChatUI.connection?.current().snapshot?.status === 'closed') document.getElementById('new-chat').click();
  });
  dismiss.addEventListener('click', () => { dismissInvitation = true; invitation.hidden = true; });
  function post(message) { if (parentOrigin) window.parent.postMessage(message, parentOrigin); }
  function popup(open) { post({type: 'backup-chat:popup', open}); }
  function renderFields(fields) {
    const root = document.getElementById('custom-fields'); root.replaceChildren();
    for (const field of fields) {
      const label = el('label', '', `${field.label}${field.required ? ' *' : ''}`);
      const input = el(field.type === 'select' ? 'select' : field.type === 'textarea' ? 'textarea' : 'input', '');
      input.id = `question-${field.id}`; input.dataset.questionId = field.id;
      input.required = field.required;
      if (!['select', 'textarea'].includes(field.type)) input.type = field.type;
      if (field.type === 'select') input.append(new Option('Pilih jawaban', ''), ...field.options.map(value => new Option(value, value)));
      else if (field.type !== 'checkbox') input.maxLength = 1000;
      label.htmlFor = input.id;
      if (field.type === 'checkbox') { label.className = 'checkbox-label'; label.prepend(input); root.append(label); }
      else root.append(label, input);
    }
  }
  function answers() {
    return Object.fromEntries([...document.querySelectorAll('[data-question-id]')].map(input =>
      [input.dataset.questionId, input.type === 'checkbox' ? input.checked : input.value]));
  }
  async function heartbeat() {
    if (running || !configuration || document.visibilityState !== 'visible') return;
    if (window.parent !== window && !pageUrl) return;
    if (Date.now() - lastHeartbeat < 2500) return;
    lastHeartbeat = Date.now();
    running = true;
    const stamp = generation;
    try {
      const visit = {page_url: pageUrl || pageContext(location.href)};
      if (!visitor) {
        const result = await (await request(`/api/widgets/${encodeURIComponent(configuration.id)}/visitors`, {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({visit})
        })).json();
        if (stamp !== generation) return;
        visitor = result; localStorage.setItem(key(), JSON.stringify(visitor));
        status('');
      } else {
        const result = await (await request(`/api/visitors/${encodeURIComponent(visitor.id)}/visit`, {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({visit, token: visitor.token, dismiss_invitation: dismissInvitation,
            ...(ChatUI.connection?.current().chatId ? {chat_id: ChatUI.connection.current().chatId} : {})})
        })).json();
        if (stamp !== generation) return;
        dismissInvitation = false; status('');
        invitation.hidden = !result.invitation;
        if (result.invitation) { invitationText.textContent = result.invitation; showWidget(true); }
      }
    } catch (error) {
      if (error.status === 404 && visitor) {
        localStorage.removeItem(key()); visitor = null;
      }
      console.warn('Sinkronisasi traffic kunjungan gagal', {name: error.name, status: error.status});
    } finally { running = false; }
  }
  function configure(config) {
    generation++; configuration = config; clearInterval(timer);
    renderFields(config.form_fields || []);
    const candidate = new URLSearchParams(location.search).get('parent_origin');
    parentOrigin = window.parent !== window && config.embed_origins.includes(candidate) ? candidate : null;
    if (window.parent !== window && !parentOrigin) {
      status('Origin website belum diizinkan pada pengaturan widget.'); return;
    }
    document.body.classList.toggle('widget-embedded', !!parentOrigin);
    visitor = null;
    try {
      const saved = JSON.parse(localStorage.getItem(key()) || 'null');
      if (saved && (typeof saved.id !== 'string' || typeof saved.token !== 'string')) throw new Error('Identitas traffic tidak valid.');
      visitor = saved;
    } catch (error) { console.warn('Identitas traffic tidak dapat dipulihkan', {name: error.name}); }
    post({type: 'backup-chat:ready'}); popup(document.body.dataset.widgetOpen === 'true');
    timer = setInterval(heartbeat, 15000); heartbeat();
  }
  window.addEventListener('message', event => {
    if (!parentOrigin || event.origin !== parentOrigin || event.source !== window.parent || event.data?.type !== 'backup-chat:page') return;
    try {
      const url = new URL(event.data.url);
      if (url.origin !== parentOrigin || !['http:', 'https:'].includes(url.protocol)) throw new Error('Origin halaman tidak sesuai website.');
      url.search = ''; url.hash = ''; pageUrl = url.href;
      heartbeat();
    } catch (error) { console.warn('Halaman kunjungan ditolak', {name: error.name}); }
  });
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') heartbeat(); });
  const menu = el('details', 'widget-menu'), toggle = el('summary', '', '···');
  toggle.setAttribute('aria-label', 'Menu percakapan');
  const options = el('div', 'widget-menu-options');
  for (const [label, action] of [
    ['Riwayat percakapan', () => {
      showWidget(true); const history = document.getElementById('history-controls');
      if (history.hidden) { status('Riwayat belum tersedia pada kunjungan ini.'); return; }
      history.open = true; history.querySelector('summary').focus();
    }],
    ['Akhiri obrolan', () => {
      const close = document.getElementById('close-chat');
      if (close.hidden) { status('Tidak ada obrolan aktif yang dapat diakhiri.'); return; }
      close.click();
    }],
    ...(document.body.dataset.chatPage === 'true' ? [] : [['Minimalkan', () => showWidget(false)]])
  ]) {
    const button = el('button', '', label); button.type = 'button';
    button.addEventListener('click', () => { menu.open = false; action(); }); options.append(button);
  }
  menu.append(toggle, options); document.querySelector('.widget-header').insertBefore(menu, document.getElementById('minimize'));
  ChatUI.widget = {configure, answers, popup, pageUrl: () => pageUrl, visitor: () => visitor ?
    {visitor_id: visitor.id, visitor_token: visitor.token} : {}};
})();
