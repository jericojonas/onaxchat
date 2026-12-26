const ChatUI = {
  statuses: {queued: 'Menunggu agen', active: 'Aktif', inactive: 'Inactive', closed: 'Ditutup'},
  operationalAgents(people) {
    return people.filter(person => !/^QA TEST (?:workspace_b|workspace_a) qa-\d{8}-\d{4}(?: R\d+)? A[1-9]\d*$/.test(person.login_name || person.name));
  },
  initials(name) { return name.trim().split(/\s+/).slice(0, 2).map(part => part[0]).join('').toUpperCase(); },
  avatar(node, name, url, failureMessage = 'Foto agen gagal dimuat') {
    const key = `${name}\n${url || ''}`;
    if (node.dataset.avatarKey === key) return;
    node.dataset.avatarKey = key;
    node.title = '';
    node.textContent = ChatUI.initials(name);
    if (url) {
      const image = document.createElement('img');
      image.alt = ''; image.src = url;
      image.addEventListener('error', () => {
        image.remove(); delete node.dataset.avatarKey; node.title = failureMessage;
      });
      node.append(image);
    }
  },
  time(value, seconds = false) {
    return new Intl.DateTimeFormat('id-ID', {hour: '2-digit', minute: '2-digit',
      ...(seconds ? {second: '2-digit'} : {})}).format(new Date(value));
  },
  date(value) { return new Intl.DateTimeFormat('id-ID', {day: 'numeric', month: 'short', year: 'numeric'}).format(new Date(value)); },
  element(tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  },
  sendOnEnter(input, form, send) {
    input.addEventListener('keydown', event => {
      if (event.key !== 'Enter' || event.defaultPrevented || event.isComposing || event.keyCode === 229 ||
          event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (!event.repeat && !send.disabled) form.requestSubmit();
    });
  },
  messageText(node, content, {bareDomains = false} = {}) {
    const pattern = bareDomains ?
      /(https?:\/\/[^\s<>"']+)|(^|[^\p{L}\p{N}_@./:-])((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?::\d{1,5})?(?:[/?#][^\s<>"']*)?)/giu :
      /https?:\/\/[^\s<>"']+/gi;
    const matches = [...content.matchAll(pattern)];
    if (!matches.length) { node.textContent = content; return; }
    let position = 0;
    for (const match of matches) {
      const bare = bareDomains && !match[1];
      const raw = bare ? match[3] : bareDomains ? match[1] : match[0];
      const start = match.index + (bare ? match[2].length : 0);
      if (bare && /[\p{L}\p{N}_@-]/u.test(content[start + raw.length] || '')) continue;
      const value = raw.replace(/[.,!?;:)\]}]+$/, '');
      let url;
      try { url = new URL(bare ? `https://${value}` : value); }
      catch (error) { if (error instanceof TypeError) continue; throw error; }
      if (url.username || url.password) continue;
      node.append(ChatUI.element('span', '', content.slice(position, start)));
      const link = ChatUI.element('a', 'message-link', value);
      link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer';
      node.append(link);
      position = start + value.length;
    }
    node.append(ChatUI.element('span', '', content.slice(position)));
  },
  videoType(bytes) {
    const text = (start, end) => String.fromCharCode(...bytes.slice(start, end));
    if (bytes.length >= 16 && text(4, 8) === 'ftyp') {
      const size = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(0);
      if (size >= 16 && size <= Math.min(bytes.length, 4096) && size % 4 === 0) {
        const brand = text(8, 12);
        if (brand === 'qt  ') return 'video/quicktime';
        if (['isom', 'iso2', 'mp41', 'mp42', 'avc1', 'M4V ', 'MSNV', 'dash'].includes(brand)) return 'video/mp4';
      }
    }
    if (bytes[0] === 26 && bytes[1] === 69 && bytes[2] === 223 && bytes[3] === 163 &&
        text(4, 4096).includes('\x42\x82\x84webm')) return 'video/webm';
    return null;
  },
  async imagePreview(file, {allowVideo = false} = {}) {
    if (file.size > 10 * 1024 * 1024) throw new Error('Lampiran terlalu besar (maksimal 10 MB).');
    const bytes = new Uint8Array(await file.slice(0, 4096).arrayBuffer());
    if (allowVideo && ChatUI.videoType(bytes)) return null;
    const starts = signature => signature.every((value, index) => bytes[index] === value);
    if (starts([37, 80, 68, 70, 45, 49, 46]) || starts([37, 80, 68, 70, 45, 50, 46])) {
      const tail = new TextDecoder().decode(await file.slice(-1024).arrayBuffer()).trimEnd();
      if (!tail.endsWith('%%EOF')) throw new Error('Dokumen PDF tidak lengkap atau tidak valid.');
      return null;
    }
    const mime = starts([137, 80, 78, 71, 13, 10, 26, 10]) ? 'image/png' :
      starts([255, 216, 255]) ? 'image/jpeg' :
        starts([82, 73, 70, 70]) && [87, 69, 66, 80].every((value, index) => bytes[index + 8] === value) ? 'image/webp' : null;
    if (!mime) throw new Error(allowVideo ?
      'Hanya gambar PNG, JPEG, WebP, PDF, atau video MP4, MOV, WebM yang didukung.' :
      'Hanya gambar PNG, JPEG, WebP, atau PDF yang didukung.');
    const url = URL.createObjectURL(new Blob([file], {type: mime}));
    try {
      const preview = new Image(); preview.src = url;
      await preview.decode();
      return url;
    } catch (_) {
      URL.revokeObjectURL(url);
      throw new Error('Gambar tidak dapat dibaca. Pilih file gambar yang valid.');
    }
  },
  timeline(container, viewerRole, download, videoSource) {
    const records = new Map();
    let revision = 0;
    function release(record) {
      if (record.player) {
        record.player.pause();
        record.player.removeAttribute('src');
        record.player.load();
      }
      if (record.url) URL.revokeObjectURL(record.url);
    }
    function clear() {
      revision++;
      for (const record of records.values()) release(record);
      records.clear(); container.replaceChildren();
    }
    async function render(events, isCurrent, {preserveScroll = false} = {}) {
      const version = revision;
      const atBottom = !preserveScroll && container.scrollHeight - container.scrollTop - container.clientHeight <= 2;
      const anchor = atBottom ? null : Array.from(container.children).find(node =>
        node.dataset.eventId && node.getBoundingClientRect().bottom > container.getBoundingClientRect().top);
      const anchorTop = anchor?.getBoundingClientRect().top;
      let scrollTop = container.scrollTop;
      function restorePosition() {
        if (revision !== version || !isCurrent() || Math.abs(container.scrollTop - scrollTop) > 1) return;
        if (atBottom) container.scrollTop = container.scrollHeight;
        else if (anchor?.parentNode === container) container.scrollTop += anchor.getBoundingClientRect().top - anchorTop;
        scrollTop = container.scrollTop;
      }
      const ids = new Set(events.map(item => item.id));
      for (const [id, record] of records) {
        if (!ids.has(id)) {
          release(record);
          records.delete(id);
        }
      }
      let previousDay = '', previous = null;
      const lastOutgoing = events.findLast(item => !item.private && ['message', 'file'].includes(item.kind) &&
        (item.sender_role === viewerRole || viewerRole === 'agent' && item.sender_role === 'bot'))?.id;
      const downloads = [], nodes = [];
      for (const item of events) {
        if (item.kind === 'delivery') {
          let record = records.get(item.id);
          if (!record) {
            const node = ChatUI.element('article', `message ${item.private ? 'private' : 'outgoing'}`);
            if (item.private) {
              node.setAttribute('aria-label', 'Catatan internal agen');
              node.append(ChatUI.element('div', 'message-meta', 'Catatan internal'));
            }
            const text = ChatUI.element('div', 'message-text', item.content);
            const status = ChatUI.element('span', 'message-receipt');
            status.setAttribute('aria-live', 'polite');
            const retry = ChatUI.element('button', '', 'Coba lagi');
            retry.type = 'button'; retry.addEventListener('click', () => record.item.retry());
            node.append(text, status, retry);
            record = {node, status, retry}; records.set(item.id, record);
          }
          record.item = item;
          record.status.textContent = item.status === 'failed' ? 'Belum terkonfirmasi terkirim' :
            item.status === 'confirmed' ? 'Terkirim' : 'Mengirim...';
          record.retry.hidden = item.status !== 'failed';
          nodes.push(record.node); previous = null;
          continue;
        }
        if (item.kind === 'activity') {
          let record = records.get(item.id);
          if (!record) {
            const node = ChatUI.element('details', 'thread-activity');
            const summary = ChatUI.element('summary', '');
            const list = ChatUI.element('ol', 'activity-list');
            node.append(summary, list);
            record = {node, summary, list}; records.set(item.id, record);
          }
          record.summary.textContent = `Aktivitas percakapan (${item.events.length})`;
          const signature = item.events.map(event => event.id).join(',');
          if (record.signature !== signature) {
            record.list.replaceChildren(...item.events.map(event => {
              const row = ChatUI.element('li', event.private ? 'activity-private' : '');
              const time = ChatUI.element('time', '', ChatUI.time(event.created_at, true));
              time.dateTime = event.created_at;
              time.title = ChatUI.date(event.created_at);
              row.append(time, ChatUI.element('span', '', event.content));
              if (event.private) row.setAttribute('aria-label', 'Audit internal');
              return row;
            }));
            record.signature = signature;
          }
          nodes.push(record.node); previous = null;
          continue;
        }
        if (item.kind === 'thread' || item.kind === 'history') {
          let record = records.get(item.id);
          if (!record) {
            const node = ChatUI.element(item.kind === 'history' ? 'button' : 'div',
              item.kind === 'history' ? 'history-load' : 'thread-divider');
            if (item.kind === 'history') { node.type = 'button'; node.addEventListener('click', item.load); }
            else { node.setAttribute('role', 'separator'); node.dataset.threadId = item.thread_id; }
            record = {node}; records.set(item.id, record);
          }
          record.node.textContent = item.content;
          if (item.kind === 'thread') {
            record.node.title = item.description;
            previousDay = ChatUI.date(item.created_at);
          }
          if (item.kind === 'history') record.node.disabled = item.disabled;
          nodes.push(record.node); previous = null;
          continue;
        }
        if (item.kind === 'filled_form') {
          if (viewerRole !== 'agent') continue;
          let record = records.get(item.id);
          if (!record) {
            const node = ChatUI.element('article', 'prechat-card');
            node.dataset.eventId = item.id;
            node.append(ChatUI.element('strong', '', 'Pre-chat form'));
            const list = ChatUI.element('dl', 'detail-list');
            for (const field of item.fields || []) {
              list.append(ChatUI.element('dt', '', field.label), ChatUI.element('dd', '', field.answer || '—'));
            }
            node.append(list); record = {node}; records.set(item.id, record);
          }
          nodes.push(record.node); previous = null;
          continue;
        }
        const day = ChatUI.date(item.created_at);
        let record = records.get(item.id);
        if (!record) {
          const system = item.kind === 'system';
          const style = system ? `system${item.private ? ' internal-system' : ''}` : item.private ? 'private' :
            item.sender_role === viewerRole || viewerRole === 'agent' && (item.sender_role === 'bot' || item.kind === 'welcome') ? 'outgoing' :
              item.sender_role === 'legacy' ? 'legacy' : 'incoming';
          const node = ChatUI.element('article', `message ${style}`);
          node.dataset.eventId = item.id;
          if (item.private) node.setAttribute('aria-label', system ? 'Audit sistem internal' : 'Catatan internal agen');
          const meta = ChatUI.element('div', 'message-meta');
          const author = `${item.author}${item.sender_role === 'bot' ? ' · Bot' : ''}`;
          const displayTime = ChatUI.time(item.created_at, viewerRole === 'agent');
          node.title = `${author} · ${ChatUI.date(item.created_at)} · ${displayTime}${item.private ? ' · Internal' : ''}`;
          const authorNode = ChatUI.element('strong', '', item.private ? `${author} · ${system ? 'Audit internal' : 'Catatan internal'}` : author);
          meta.append(authorNode);
          const time = ChatUI.element('time', '', displayTime);
          time.dateTime = item.created_at;
          meta.append(time);
          const text = ChatUI.element('div', 'message-text');
          ChatUI.messageText(text, item.content, {bareDomains: viewerRole === 'customer'});
          node.append(meta, text);
          record = {node, meta, authorNode, url: null};
          if (['message', 'file'].includes(item.kind)) {
            record.receipt = ChatUI.element('span', 'message-receipt');
            record.receipt.setAttribute('aria-live', 'polite');
            record.reactions = ChatUI.element('div', 'message-reactions');
            node.append(record.receipt, record.reactions);
          }
          records.set(item.id, record);
          if (item.kind === 'file') {
            const image = ChatUI.element('img', 'chat-image');
            image.alt = 'Gambar di percakapan';
            const loading = ChatUI.element('p', 'muted', 'Memuat lampiran...');
            node.append(loading);
            const currentRecord = record;
            const streamUrl = item.content_type?.startsWith('video/') ? videoSource?.(item.id) : null;
            // Gangguan jaringan/5xx sesaat dicoba ulang; 4xx (akses/tidak ada) langsung ditampilkan.
            const fetchFile = attempt => download(item.id).catch(error => {
              if (attempt >= 2 || (error.status >= 400 && error.status < 500)) throw error;
              return new Promise(resolve => setTimeout(resolve, 600 * (attempt + 1))).then(() => fetchFile(attempt + 1));
            });
            const show = blob => {
              if (revision !== version || !isCurrent() || records.get(item.id) !== currentRecord) return;
              if (blob) currentRecord.url = URL.createObjectURL(blob);
              const video = item.content_type?.startsWith('video/');
              if (video) {
                const player = ChatUI.element('video', 'chat-video');
                player.controls = true; player.preload = streamUrl ? 'metadata' : 'none'; player.playsInline = true;
                player.src = streamUrl || currentRecord.url;
                currentRecord.player = player;
                player.setAttribute('aria-label', 'Video lampiran pelanggan');
                const link = ChatUI.element('a', 'document-link', 'Unduh video jika tidak dapat diputar');
                link.href = player.src;
                link.download = `video.${item.content_type === 'video/quicktime' ? 'mov' :
                  item.content_type === 'video/webm' ? 'webm' : 'mp4'}`;
                const holder = ChatUI.element('div', 'video-attachment');
                const warning = ChatUI.element('p', 'muted');
                player.addEventListener('error', () => {
                  warning.textContent = 'Video gagal dimuat atau tidak dapat diputar di browser ini. ' +
                    'Periksa koneksi/sesi login, lalu coba lagi atau gunakan Unduh video.';
                  const retry = ChatUI.element('button', 'text-button', 'Coba lagi');
                  retry.type = 'button';
                  retry.addEventListener('click', () => { warning.textContent = ''; player.load(); });
                  warning.append(retry);
                });
                player.addEventListener('loadeddata', restorePosition, {once: true});
                holder.append(player, link, warning);
                loading.replaceWith(holder);
                restorePosition();
                return;
              }
              const pdf = item.content_type === 'application/pdf' || blob.type === 'application/pdf';
              const link = ChatUI.element(pdf ? 'a' : 'button', 'image-link');
              if (pdf) {
                link.href = currentRecord.url; link.target = '_blank'; link.rel = 'noopener';
                link.download = 'document.pdf'; link.textContent = '↓ Unduh dokumen PDF';
                link.className = 'document-link';
              } else {
                link.type = 'button';
                image.src = currentRecord.url;
                link.setAttribute('aria-label', 'Buka gambar ukuran penuh');
                link.addEventListener('click', event => {
                  event.preventDefault();
                  if (ChatUI.connection?.openImage) {
                    loading.remove(); ChatUI.connection.openImage(blob, link);
                  } else {
                    loading.textContent = 'Pembuka gambar belum tersedia. Muat ulang halaman untuk mencoba lagi.';
                    node.append(loading);
                  }
                });
                image.addEventListener('load', restorePosition, {once: true});
                link.append(image);
              }
              loading.replaceWith(link);
            };
            const failed = error => {
              if (revision !== version || !isCurrent() || records.get(item.id) !== currentRecord) return;
              loading.textContent = `Lampiran gagal dimuat: ${error.message} `;
              const retry = ChatUI.element('button', 'text-button', 'Coba lagi');
              retry.type = 'button';
              retry.addEventListener('click', () => {
                loading.textContent = 'Memuat lampiran...';
                fetchFile(0).then(show).catch(failed);
              });
              loading.append(retry);
            };
            if (item.content_type?.startsWith('video/')) {
              const open = ChatUI.element('button', 'text-button', 'Buka video');
              open.type = 'button';
              open.addEventListener('click', async () => {
                if (open.disabled) return;
                open.disabled = true; loading.textContent = 'Memuat video...';
                if (streamUrl) show();
                else await fetchFile(0).then(show).catch(failed);
              });
              loading.textContent = 'Video pelanggan (maksimal 10 MB). ';
              loading.append(open);
            } else {
              downloads.push(fetchFile(0).then(show).catch(failed));
            }
          }
        }
        record.item = item;
        if (record.receipt) {
          record.receipt.textContent = item.id === lastOutgoing && typeof item.read_by_other === 'boolean' ?
            item.read_by_other ? 'Dibaca' : 'Terkirim' : '';
          const signature = JSON.stringify(item.reactions || []);
          if (record.reactionSignature !== signature) {
            record.reactions.replaceChildren(...(item.reactions || []).map(reaction => {
              const button = ChatUI.element('button', 'reaction-pill', `${reaction.emoji} ${reaction.count}`);
              button.type = 'button';
              button.disabled = true;
              button.setAttribute('aria-pressed', String(!!reaction.mine));
              button.setAttribute('aria-label', `${reaction.emoji}, ${reaction.count} reaksi`);
              return button;
            }));
            record.reactionSignature = signature;
          }
        }
        if (day !== previousDay) {
          record.divider ||= ChatUI.element('div', 'day-divider', day);
          nodes.push(record.divider);
        }
        nodes.push(record.node);
        const gap = previous ? Date.parse(item.created_at) - Date.parse(previous.created_at) : -1;
        const continuation = !!previous && !!item.author_id && item.author_id === previous.author_id &&
          item.author === previous.author && item.sender_role === previous.sender_role &&
          ['customer', 'agent', 'bot'].includes(item.sender_role) &&
          !item.private && !previous.private && ['message', 'file'].includes(item.kind) &&
          ['message', 'file'].includes(previous.kind) && day === previousDay && gap >= 0 && gap < 60000 &&
          ChatUI.time(item.created_at) === ChatUI.time(previous.created_at);
        record.node.classList.toggle('continuation', continuation);
        record.meta.classList.toggle('sr-only', continuation && viewerRole !== 'agent');
        record.authorNode.classList.toggle('sr-only', continuation && viewerRole === 'agent');
        previous = item;
        previousDay = day;
      }
      const wanted = new Set(nodes);
      for (const node of Array.from(container.children)) if (!wanted.has(node)) node.remove();
      nodes.forEach((node, index) => {
        if (container.children[index] !== node) container.insertBefore(node, container.children[index] || null);
      });
      restorePosition();
      await Promise.all(downloads);
      restorePosition();
    }
    return {clear, render};
  },
  threadTimeline(container, viewerRole, download, loadThread, onError, videoSource) {
    const timeline = ChatUI.timeline(container, viewerRole, download, videoSource);
    const deliveries = new Map();
    let current = null, older = [], generation = 0, pending = false, failed = false;
    let isCurrent = () => false;
    function clear() {
      generation++; current = null; older = []; pending = false; failed = false; deliveries.clear(); timeline.clear();
    }
    function previousThread() {
      const first = older[0] || current;
      return current?.threads.filter(thread => thread.sequence < first.thread.sequence)
        .sort((a, b) => b.sequence - a.sequence)[0];
    }
    async function paint(preserveScroll = false) {
      if (!current || !isCurrent()) return;
      const events = [];
      if (previousThread()) events.push({
        id: `history:${current.id}`, kind: 'history', load: loadOlder, disabled: pending,
        content: pending ? 'Memuat kunjungan sebelumnya...' :
          failed ? 'Gagal memuat riwayat. Klik untuk mencoba lagi.' : 'Muat kunjungan sebelumnya · scroll ke atas'
      });
      for (const snapshot of [...older, current]) {
        const thread = snapshot.thread, latest = thread.id === current.current_thread_id;
        events.push({
          id: `thread:${thread.id}`, kind: 'thread', thread_id: thread.id, created_at: thread.created_at,
          content: `Kunjungan #${thread.sequence} · ${ChatUI.date(thread.created_at)} · ${ChatUI.time(thread.created_at)}`,
          description: `${latest ? 'Kunjungan terbaru' : 'Riwayat kunjungan'} · ` +
            `${latest && current.status !== 'closed' ? 'Berlangsung' : 'Ditutup · Hanya baca'}`
        }, ...snapshot.events.filter(event => event.kind !== 'system'));
        const activity = snapshot.events.filter(event => event.kind === 'system');
        if (viewerRole === 'agent' && activity.length) events.push({
          id: `activity:${thread.id}`, kind: 'activity', events: activity
        });
      }
      for (const [id, item] of deliveries) {
        if (current.events.some(event => event.id === item.eventId || event.client_request_id === item.requestId)) {
          deliveries.delete(id);
        } else if (item.chatId === current.id && item.threadId === current.thread.id) events.push(item);
      }
      const valid = isCurrent;
      timeline.render(events, valid, {preserveScroll}).catch(error => { if (valid()) onError(error); });
    }
    async function loadOlder() {
      const thread = previousThread();
      if (!thread || pending || !isCurrent()) return;
      const version = generation, chatId = current.id;
      pending = true; failed = false;
      try {
        await paint(true);
        const snapshot = await loadThread(chatId, thread.id);
        if (version !== generation || !isCurrent()) return;
        if (snapshot.id !== chatId || snapshot.thread.id !== thread.id) throw new Error('Riwayat tidak sesuai percakapan yang diminta.');
        older.unshift(snapshot);
      } catch (error) {
        if (version === generation && isCurrent()) { failed = true; onError(error); }
      } finally {
        if (version === generation) { pending = false; await paint(true); }
      }
    }
    container.addEventListener('scroll', () => {
      if (container.scrollTop < 60 && !failed) loadOlder();
    });
    async function render(data, valid) {
      if (current && (current.id !== data.id || current.thread.id !== data.thread.id)) clear();
      current = data; isCurrent = valid;
      await paint();
    }
    function delivery(item) {
      if (!current || !isCurrent() || item.chatId !== current.id || item.threadId !== current.thread.id) return;
      deliveries.set(item.requestId, {...item, id: `delivery:${item.requestId}`, kind: 'delivery'});
      paint().catch(onError);
    }
    return {clear, render, delivery};
  }
};
