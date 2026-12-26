(() => {
  const connection = ChatUI.connection;
  const input = document.getElementById('message');
  const messages = document.getElementById('messages');
  const realtime = document.getElementById('realtime-status');
  const typing = document.getElementById('typing-status');
  let stream = null, streamPath = null, reconnect = null, retry = 1000, refreshTimer = null;
  let typingContext = null, typedAt = 0, typingTimer = null, reading = false;
  let typingPublishTimer = null, typingWrite = Promise.resolve(), typingVersion = 0;
  const acknowledged = new Map(), pendingReactions = new Set();
  const contextKey = context => `${context.chatId}:${context.threadId}`;
  const path = context => `/api/${connection.role}/chats/${encodeURIComponent(context.chatId)}`;
  const activeDocument = () => document.visibilityState === 'visible' && document.hasFocus();
  function writeTyping(context, body) {
    const version = ++typingVersion;
    typingWrite = typingWrite.then(() => {
      if (body.active && version !== typingVersion) return;
      return action(context, 'typing', body);
    }).catch(error => {
      if (contextKey(connection.current()) === contextKey(context)) {
        connection.error(new Error(`Status mengetik belum tersinkron: ${error.message}`));
      }
    });
    return typingWrite;
  }

  function changed(payload) {
    clearTimeout(refreshTimer);
    // Snapshot dari server langsung dipakai; tanpa snapshot, perubahan beruntun digabung 40 ms lalu diambil ulang.
    if (payload?.chat) connection.changed(payload);
    else refreshTimer = setTimeout(() => connection.changed(), 40);
  }
  async function action(context, suffix, body, method = 'POST') {
    return connection.request(`${path(context)}/${suffix}`, {
      method, headers: {'Content-Type': 'application/json', 'X-Chat-Thread': context.threadId},
      body: JSON.stringify(body)
    });
  }
  function disconnect() {
    clearTimeout(reconnect); reconnect = null;
    stream?.abort(); stream = null; streamPath = ''; connection.connected = false;
  }
  connection.disconnect = disconnect;
  async function consume(controller, target) {
    try {
      const response = await connection.request(target, {
        signal: controller.signal, headers: {Accept: 'text/event-stream'}
      });
      if (!response.headers.get('Content-Type')?.startsWith('text/event-stream') || !response.body) {
        throw new Error('Server tidak menyediakan stream chat yang valid.');
      }
      const reader = response.body.getReader(), decoder = new TextDecoder();
      let buffer = '';
      try {
        while (true) {
          const {value, done} = await reader.read();
          if (done) throw new Error('Koneksi realtime terputus.');
          buffer = (buffer + decoder.decode(value, {stream: true})).replace(/\r\n/g, '\n');
          if (buffer.length > 65536) throw new Error('Data stream chat melebihi batas.');
          let boundary;
          while ((boundary = buffer.indexOf('\n\n')) !== -1) {
            const block = buffer.slice(0, boundary); buffer = buffer.slice(boundary + 2);
            const event = block.split('\n').find(line => line.startsWith('event:'))?.slice(6).trim();
            if (event === 'denied') throw new Error('Sesi realtime dicabut. Muat ulang atau login kembali.');
            if (event === 'ready') {
              connection.connected = true; retry = 1000; realtime.textContent = ''; changed();
            } else if (event === 'changed') {
              const data = block.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trim()).join('\n');
              let payload = null;
              try { payload = data ? JSON.parse(data) : null; } catch { payload = null; }
              changed(payload);
            }
          }
        }
      } finally {
        await reader.cancel(); reader.releaseLock();
      }
    } catch (error) {
      if (controller.signal.aborted || stream !== controller) return;
      connection.connected = false;
      realtime.textContent = connection.role === 'agent' ? 'Halaman perlu di refresh'
        : `Realtime belum tersambung; pembaruan berkala tetap berjalan. ${error.message}`;
      reconnect = setTimeout(() => {
        if (stream === controller && connection.current().streamPath === target) {
          stream = new AbortController(); consume(stream, target);
        }
      }, retry);
      retry = Math.min(retry * 2, 15000);
    }
  }
  function ensureStream() {
    const target = connection.current().streamPath || '';
    if (target === streamPath) return;
    disconnect(); streamPath = target;
    if (target) { stream = new AbortController(); consume(stream, target); }
    else realtime.textContent = '';
  }
  async function stopTyping() {
    clearTimeout(typingTimer);
    clearTimeout(typingPublishTimer); typingPublishTimer = null;
    const context = typingContext;
    typingContext = null; typedAt = 0;
    if (!context) return;
    await writeTyping(context, {active: false});
  }
  function publishTyping() {
    typingPublishTimer = null;
    const context = connection.current();
    if (!typingContext || contextKey(typingContext) !== contextKey(context) ||
        !context.canCompose || context.privateMode || !input.value.trim() || !activeDocument()) {
      stopTyping(); return;
    }
    typedAt = Date.now();
    writeTyping(context, {active: true, ...(connection.role === 'customer' ? {text: input.value} : {})});
  }
  function type() {
    const context = connection.current();
    if (!context.canCompose || context.privateMode || !input.value.trim() || !activeDocument()) {
      stopTyping(); return;
    }
    if (typingContext && contextKey(typingContext) !== contextKey(context)) stopTyping();
    clearTimeout(typingTimer);
    typingTimer = setTimeout(stopTyping, 4500);
    typingContext = context;
    if (typingPublishTimer !== null) return;
    typingPublishTimer = setTimeout(publishTyping, Math.max(0, 350 - (Date.now() - typedAt)));
  }
  async function markRead() {
    const context = connection.current();
    if (reading || !context.canRead || document.visibilityState !== 'visible' || !context.snapshot ||
        document.querySelector('dialog[open]')) return;
    const bounds = messages.getBoundingClientRect();
    const candidate = context.snapshot.events.findLast(item => {
      const peer = connection.role === 'customer' ? ['agent', 'bot'].includes(item.sender_role) : item.sender_role === 'customer';
      if (item.private || !['message', 'file'].includes(item.kind) || !peer) return false;
      const node = messages.querySelector(`[data-event-id="${item.id}"]`);
      if (!node) return false;
      const box = node.getBoundingClientRect();
      return box.bottom > bounds.top && box.bottom <= bounds.bottom + 2 && box.top < bounds.bottom;
    });
    const key = contextKey(context);
    if (!candidate || acknowledged.get(key) === candidate.id ||
        context.snapshot.read_state?.last_event_id === candidate.id) return;
    reading = true;
    try {
      await action(context, 'read', {event_id: candidate.id});
      acknowledged.set(key, candidate.id);
      if (!connection.connected) changed();
    } catch (error) { connection.error(new Error(`Status dibaca belum tersinkron: ${error.message}`)); }
    finally { reading = false; }
  }
  connection.stopTyping = stopTyping;
  connection.react = async (item, emoji, active) => {
    const context = connection.current();
    const key = `${contextKey(context)}:${item.id}:${emoji}`;
    if (!context.canCompose || item.thread_id !== context.threadId) {
      connection.error(new Error('Reaksi hanya dapat diubah pada kunjungan aktif yang dapat Anda balas.'));
      return;
    }
    if (pendingReactions.has(key)) return;
    pendingReactions.add(key);
    try {
      await action(context, `reactions/${encodeURIComponent(item.id)}`, {emoji, active}, 'PUT');
      if (!connection.connected) changed();
    } catch (error) { connection.error(new Error(`Reaksi belum tersimpan: ${error.message}`)); }
    finally { pendingReactions.delete(key); }
  };
  connection.update = () => {
    ensureStream();
    const context = connection.current();
    typing.textContent = context.canRead && context.snapshot?.typing?.length ?
      `${context.snapshot.typing.map(person => person.name).join(', ')} sedang mengetik…` : '';
    if (typing.textContent && connection.role === 'agent') {
      const preview = context.snapshot.typing.filter(person => person.role === 'customer' && person.text)
        .map(person => person.text).join('\n');
      if (preview) typing.textContent += `\n${preview}`;
    }
    if (!context.canCompose || context.privateMode ||
        typingContext && contextKey(context) !== contextKey(typingContext)) stopTyping();
    markRead();
  };

  const viewer = ChatUI.element('dialog', 'image-viewer');
  viewer.setAttribute('aria-label', 'Gambar ukuran penuh');
  const closeImage = ChatUI.element('button', 'viewer-close', 'Tutup gambar ×');
  closeImage.type = 'button';
  const fullImage = ChatUI.element('img', '');
  fullImage.alt = 'Gambar di percakapan';
  const downloadImage = ChatUI.element('a', 'viewer-download', 'Unduh gambar');
  viewer.append(closeImage, fullImage, downloadImage); document.body.append(viewer);
  let sourceUrl = null;
  connection.openImage = (blob, source) => {
    if (viewer.open) return;
    sourceUrl = URL.createObjectURL(blob);
    fullImage.src = sourceUrl; downloadImage.href = sourceUrl;
    downloadImage.download = `gambar.${blob.type === 'image/png' ? 'png' : blob.type === 'image/webp' ? 'webp' : 'jpg'}`;
    viewer.returnFocus = source;
    viewer.showModal(); closeImage.focus();
  };
  closeImage.addEventListener('click', () => viewer.close());
  viewer.addEventListener('click', event => { if (event.target === viewer) viewer.close(); });
  viewer.addEventListener('close', () => {
    fullImage.removeAttribute('src'); downloadImage.removeAttribute('href');
    if (sourceUrl) URL.revokeObjectURL(sourceUrl);
    sourceUrl = null;
    if (viewer.returnFocus?.isConnected) viewer.returnFocus.focus();
    markRead();
  });
  viewer.addEventListener('keydown', event => event.stopPropagation());

  const picker = ChatUI.element('dialog', 'emoji-dialog');
  picker.setAttribute('aria-label', 'Pilih emoji');
  const heading = ChatUI.element('strong', '', 'Pilih emoji');
  const grid = ChatUI.element('div', 'emoji-grid');
  const closePicker = ChatUI.element('button', 'secondary', 'Tutup');
  closePicker.type = 'button';
  let selection = [0, 0];
  for (const emoji of ['😀', '😊', '🙂', '😁', '😂', '🥰', '😍', '😎', '🤔', '😮', '😢', '😭',
    '😅', '😔', '🙏', '👍', '👎', '👌', '👏', '🤝', '❤️', '💙', '💚', '💛', '🎉', '✅', '❌',
    '⏳', '👋', '💪', '🔥', '⭐', '💯', '📌', '💬', '✨']) {
    const button = ChatUI.element('button', '', emoji);
    button.type = 'button'; button.setAttribute('aria-label', `Sisipkan ${emoji}`);
    button.addEventListener('click', () => {
      if (connection.current().canCompose && input.value.length + emoji.length <= input.maxLength) {
        input.setRangeText(emoji, ...selection, 'end');
        input.dispatchEvent(new Event('input', {bubbles: true}));
      }
      picker.close(); input.focus();
    });
    grid.append(button);
  }
  picker.append(heading, grid, closePicker); document.body.append(picker);
  document.getElementById('emoji-toggle').addEventListener('click', () => {
    if (!connection.current().canCompose) return;
    selection = [input.selectionStart, input.selectionEnd]; picker.showModal();
  });
  closePicker.addEventListener('click', () => picker.close());
  picker.addEventListener('keydown', event => event.stopPropagation());
  picker.addEventListener('close', () => { input.focus(); markRead(); });
  input.addEventListener('input', type);
  input.addEventListener('blur', stopTyping);
  document.getElementById('message-form').addEventListener('submit', stopTyping);
  messages.addEventListener('scroll', markRead);
  document.addEventListener('visibilitychange', () => {
    if (!activeDocument()) stopTyping();
    else { ensureStream(); changed(); markRead(); }
  });
  window.addEventListener('focus', () => { changed(); markRead(); });
  window.addEventListener('pagehide', () => {
    disconnect(); clearTimeout(typingTimer); clearTimeout(typingPublishTimer);
  });
  window.addEventListener('pageshow', ensureStream);
  setInterval(() => { ensureStream(); if (connection.connected) connection.changed(); }, 30000);
  connection.update();
})();
