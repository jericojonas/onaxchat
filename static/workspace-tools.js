(() => {
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => ChatUI.element(tag, cls, text);
  const tagPicker = $('tag-picker'), tagBar = $('thread-tag-bar');
  const tagSelect = $('tag-select'), tagSuggestions = $('tag-suggestions');
  const defaults = {message: true, assignment: true, queue: true, activity: true, whisper: true,
    desktop: true, sound: true, repeat: false, volume: 50};
  let options, identity = null, preferences = {...defaults}, audio = null, sequence = 0;
  let repeatTimer = null, unreadCount = null;
  let tagBusy = false, whisperBusy = false, whisperKey = '', pendingWhisper = null;
  let trafficTimer = null, trafficLoading = false, templatesTicket = 0, templateCache = null, templateLoading = false;
  let whisperCursor = -1, whisperLoading = false, tagChoices = [], tagCursor = -1;
  const whisperDrafts = new Map(), seenWhispers = new Set(), trafficRows = new Map();
  const current = () => options.current();
  const chatKey = chat => chat ? `${chat.id}:${chat.thread.id}:${chat.agent_id}` : '';
  const endpoint = chat => `/api/agent/chats/${encodeURIComponent(chat.id)}`;
  async function write(path, body, method = 'POST', thread = null, key = null) {
    return options.request(path, {method, headers: {'Content-Type': 'application/json',
      ...(thread ? {'X-Chat-Thread': thread} : {}), ...(key ? {'Idempotency-Key': key} : {})}, body: JSON.stringify(body)});
  }
  function populate(select, values) {
    const previous = select.value;
    select.replaceChildren(...values.map(([id, name]) => new Option(name, id)));
    if (values.some(([id]) => id === previous)) select.value = previous;
  }
  function notificationError(error) { $('notification-settings-error').textContent = error.message; options.error(error); }
  function stopRepeat() { if (repeatTimer !== null) clearTimeout(repeatTimer); repeatTimer = null; }
  function loadIdentity(me) {
    if (identity === me?.id) return;
    stopRepeat(); unreadCount = null;
    identity = me?.id || null; preferences = {...defaults}; templateCache = null; seenWhispers.clear();
    if (!identity) return;
    try {
      const saved = JSON.parse(localStorage.getItem(`backup-notifications:${identity}`) || 'null');
      if (saved) {
        if (typeof saved !== 'object' || Object.keys(saved).some(key => !(key in defaults)) ||
            Object.keys(saved).some(key => key === 'volume' ?
              typeof saved[key] !== 'number' || saved[key] < 0 || saved[key] > 100 : typeof saved[key] !== 'boolean')) {
          throw new Error('Pengaturan notifikasi tersimpan tidak valid.');
        }
        preferences = {...defaults, ...saved};
      }
    } catch (error) { notificationError(error); }
    for (const key of Object.keys(defaults)) {
      const input = $(`notify-${key}`);
      if (!input) continue;
      if (key === 'volume') input.value = preferences.volume;
      else input.checked = preferences[key];
    }
  }
  async function unlockAudio() {
    const Audio = window.AudioContext || window.webkitAudioContext;
    if (!Audio) throw new Error('Browser tidak mendukung suara notifikasi.');
    if (!audio) audio = new Audio();
    await audio.resume();
    if (audio.state !== 'running') throw new Error('Klik Uji suara untuk mengizinkan audio browser.');
  }
  async function sound() {
    if (preferences.volume === 0) return;
    await unlockAudio();
    const peak = preferences.volume / 100, start = audio.currentTime;
    // Dua nada naik seperti bunyi chat masuk LiveChat; slider 100% = gain penuh tanpa clipping.
    for (const [offset, frequency] of [[0, 880], [0.18, 1318.5]]) {
      const oscillator = audio.createOscillator(), gain = audio.createGain(), at = start + offset;
      oscillator.type = 'triangle'; oscillator.frequency.value = frequency;
      gain.gain.setValueAtTime(0, at);
      gain.gain.linearRampToValueAtTime(peak, at + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.001, at + 0.45);
      oscillator.connect(gain); gain.connect(audio.destination);
      oscillator.start(at); oscillator.stop(at + 0.5);
      oscillator.onended = () => { oscillator.disconnect(); gain.disconnect(); };
    }
  }
  function notify(events) {
    if (preferences.sound && events.length) sound().catch(notificationError);
    if (preferences.sound && preferences.repeat && preferences.message &&
        events.some(item => item.category === 'message') && repeatTimer === null) {
      repeatTimer = setTimeout(repeatMessage, 10000);
    }
  }
  function repeatMessage() {
    repeatTimer = null;
    if (!identity || !preferences.sound || !preferences.repeat || !preferences.message || unreadCount === 0) return;
    if (unreadCount !== null) sound().catch(notificationError);
    repeatTimer = setTimeout(repeatMessage, 10000);
  }
  async function whisperUpdates() {
    if (!identity || whisperLoading) return;
    whisperLoading = true; const stamp = sequence;
    try {
      const result = await (await options.request(`/api/agent/whisper-updates?after=${whisperCursor}`)).json();
      if (stamp !== sequence) return;
      whisperCursor = result.cursor; options.activity(result.events);
    } catch (error) { if (stamp === sequence) options.error(new Error(`Notifikasi whisper belum tersinkron: ${error.message}`)); }
    finally { whisperLoading = false; }
  }
  function expand(text) {
    const {chat, me} = current();
    if (!chat || !me) throw new Error('Pilih chat sebelum memakai variabel template.');
    return CannedResponses.expand(text, {customer_name: chat.name, login_id: chat.login_id,
      agent_name: me.name, group_name: chat.group_name});
  }
  function insert(text) {
    const chat = current().chat;
    if (!ChatUI.connection.current().canCompose || ChatUI.connection.current().privateMode || !chat) {
      throw new Error('Saran hanya tersedia untuk balasan publik pada chat milik sendiri.');
    }
    const input = $('message'), value = expand(text);
    if (input.value.length + value.length > input.maxLength) throw new Error('Draf beserta template melebihi 4000 karakter.');
    input.setRangeText(value, input.selectionStart, input.selectionEnd, 'end');
    input.dispatchEvent(new Event('input', {bubbles: true})); input.focus();
  }
  async function suggestions(chat, me) {
    const root = $('suggested-responses');
    if (root.hidden || !ChatUI.connection.current().canCompose || ChatUI.connection.current().privateMode) { root.replaceChildren(); return; }
    const key = `${me.id}:${chat.brand}`;
    if (templateCache?.key !== key) {
      root.replaceChildren();
      if (templateLoading) return;
      templateLoading = true; const stamp = sequence;
      try {
        const rows = await (await options.request(`/api/agent/canned-responses?group_id=${encodeURIComponent(chat.brand)}`)).json();
        if (stamp !== sequence || current().me?.id !== me.id || current().chat?.brand !== chat.brand) return;
        templateCache = {key, rows};
      } catch (error) { options.error(new Error(`Saran template belum tersedia: ${error.message}`)); return; }
      finally {
        templateLoading = false;
        const latest = current();
        if (latest.chat && latest.me && `${latest.me.id}:${latest.chat.brand}` !== key) {
          queueMicrotask(() => suggestions(latest.chat, latest.me));
        }
      }
    }
    if (current().chat?.id !== chat.id || !ChatUI.connection.current().canCompose ||
        ChatUI.connection.current().privateMode) return;
    const message = chat.events.findLast(item => item.sender_role === 'customer' && item.kind === 'message');
    const items = CannedResponses.suggest(templateCache.rows, message?.content || '');
    root.replaceChildren();
    for (const item of items) {
      const button = el('button', 'suggested-response', `#${item.shortcut}${item.scope === 'private' ? ' · Pribadi' : ''}`);
      button.type = 'button'; button.title = item.text;
      button.addEventListener('click', () => {
        try {
          if (current().chat?.id !== chat.id || current().chat?.thread.id !== chat.thread.id) throw new Error('Chat berubah; pilih saran terbaru.');
          insert(item.text);
        } catch (error) { options.error(error); }
      });
      root.append(button);
    }
  }
  function update(chat, me, team) {
    loadIdentity(me);
    if (!chat || !me) return;
    const changed = whisperKey !== chatKey(chat);
    if (changed) {
      whisperKey = chatKey(chat); $('whisper-text').value = whisperDrafts.get(whisperKey) || '';
      $('tag-name').value = ''; if (tagPicker) tagPicker.open = false; pendingWhisper = null;
    }
    const tags = $('thread-tags'); tags.replaceChildren();
    const availableTags = chat.available_tags || [], canCreateTags = me.role === 'admin';
    $('tag-name').hidden = !canCreateTags && !!tagSelect;
    $('tag-name').disabled = !canCreateTags && !!tagSelect;
    if (tagSelect) {
      tagSelect.hidden = canCreateTags; tagSelect.disabled = canCreateTags || !availableTags.length;
      populate(tagSelect, [['', availableTags.length ? 'Pilih tag' : 'Belum ada tag untuk grup ini'],
        ...availableTags.map(item => [item.tag, item.name])]);
      if (!availableTags.some(item => item.tag === tagSelect.value)) tagSelect.value = '';
    }
    $('tag-add').disabled = tagBusy || (!canCreateTags && !availableTags.length);
    for (const tag of chat.tags || []) {
      const name = chat.available_tags?.find(item => item.tag === tag)?.name || tag;
      const button = el('button', 'tag-chip', `${name}${chat.tag_editable ? ' ×' : ''}`);
      button.type = 'button'; button.disabled = !chat.tag_editable || tagBusy;
      button.setAttribute('aria-label', chat.tag_editable ? `Hapus tag ${tag}` : tag);
      button.addEventListener('click', () => changeTag(chat, tag, false));
      tags.append(button);
    }
    $('tag-form').hidden = !chat.tag_editable;
    if (tagPicker) tagPicker.hidden = !chat.tag_editable;
    if (tagBar) tagBar.hidden = !chat.tag_editable && !chat.tags?.length;
    const participants = team.filter(person => person.id !== me.id &&
      (person.role === 'admin' || person.groups.includes(chat.brand)) &&
      (chat.agent_id === me.id || person.id === chat.agent_id));
    populate($('whisper-recipient'), participants.map(person => [person.id, person.name]));
    $('whisper-form').hidden = !['active', 'inactive'].includes(chat.status) ||
      chat.thread.id !== chat.current_thread_id || !chat.agent_id || !participants.length;
    const list = $('whisper-list'); list.replaceChildren();
    for (const item of chat.whispers || []) {
      const node = el('article', 'whisper-message');
      node.append(el('strong', '', `${item.sender_name} → ${item.recipient_name}`),
        el('time', 'muted', ChatUI.time(item.created_at, true)), el('p', '', item.text));
      list.append(node);
      if (!seenWhispers.has(item.id) && !changed && item.recipient_id === me.id && preferences.whisper) {
        if (!document.getElementById('whisper-panel').open) options.error(new Error('Whisper baru diterima. Buka Whisper privat antaragen.'));
      }
      seenWhispers.add(item.id);
    }
    $('whisper-send').disabled = whisperBusy;
    renderTagSuggestions(false);
    suggestions(chat, me);
  }
  // Seperti LiveChat: ketikan menyaring katalog, saran pertama tersorot dan Enter memasang saran itu.
  // Tag baru (admin) hanya lewat opsi "Buat tag baru" yang dipilih eksplisit, bukan dari teks parsial.
  function matchTags() {
    const {chat, me} = current(), typed = $('tag-name').value.trim(), query = typed.toLocaleLowerCase();
    const applied = new Set(chat?.tags || []), catalog = chat?.available_tags || [];
    const starts = item => item.tag.toLocaleLowerCase().startsWith(query) || item.name.toLocaleLowerCase().startsWith(query);
    const choices = catalog.filter(item => !applied.has(item.tag) && (!query || starts(item) ||
      item.tag.toLocaleLowerCase().includes(query) || item.name.toLocaleLowerCase().includes(query)))
      .sort((left, right) => starts(right) - starts(left)).map(item => ({tag: item.tag, label: item.name}));
    if (me?.role === 'admin' && query && !catalog.some(item =>
      item.tag.toLocaleLowerCase() === query || item.name.toLocaleLowerCase() === query)) {
      choices.push({tag: typed, label: `Buat tag baru “${typed}”`, create: true});
    }
    return choices;
  }
  function renderTagSuggestions(reset) {
    const input = $('tag-name');
    tagChoices = current()?.me?.role === 'admin' || !tagSelect ? matchTags() : [];
    tagCursor = !tagChoices.length ? -1 : reset || tagCursor < 0 ? 0 : Math.min(tagCursor, tagChoices.length - 1);
    if (!tagSuggestions) return;
    tagSuggestions.replaceChildren(...tagChoices.map((item, index) => {
      const option = el('li', item.create ? 'tag-suggestion create' : 'tag-suggestion', item.label);
      option.id = `tag-suggestion-${index}`;
      option.setAttribute('role', 'option'); option.setAttribute('aria-selected', String(index === tagCursor));
      option.addEventListener('mousedown', event => event.preventDefault());
      option.addEventListener('click', () => chooseTag(index));
      return option;
    }));
    tagSuggestions.hidden = !tagChoices.length;
    input.setAttribute('aria-expanded', String(!!tagChoices.length));
    if (tagCursor < 0) { input.removeAttribute('aria-activedescendant'); return; }
    input.setAttribute('aria-activedescendant', `tag-suggestion-${tagCursor}`);
    tagSuggestions.children[tagCursor]?.scrollIntoView?.({block: 'nearest'});
  }
  function submitTag(tag) {
    const {chat, me} = current();
    if (!chat || !tag) return;
    if (me?.role !== 'admin' && !chat.available_tags?.some(item => item.tag === tag)) {
      options.error(new Error('Pilih tag yang tersedia pada grup ini.')); return;
    }
    return changeTag(chat, tag, true);
  }
  function chooseTag(index) {
    const item = tagChoices[index];
    if (!item) return;
    $('tag-name').value = item.tag;
    return submitTag(item.tag);
  }
  async function changeTag(chat, tag, active) {
    if (tagBusy) return;
    const key = chatKey(chat), stamp = sequence, before = [...(chat.tags || [])];
    const show = tags => {
      const latest = current();
      if (stamp !== sequence || chatKey(latest.chat) !== key) return;
      latest.chat.tags = tags; update(latest.chat, latest.me, latest.team || []);
    };
    tagBusy = true; $('tag-add').disabled = true;
    show(active ? [...new Set([...before, tag])] : before.filter(item => item !== tag));
    try {
      await write(`${endpoint(chat)}/tags`, {tag, active}, 'PUT', chat.thread.id);
      const input = current().me?.role === 'admin' || !tagSelect ? $('tag-name') : tagSelect;
      if (stamp === sequence && chatKey(current().chat) === key && active && input.value === tag) {
        input.value = '';
        if (tagPicker) tagPicker.open = false;
      }
      options.changed();
    } catch (error) { show(before); options.error(error); }
    finally {
      tagBusy = false;
      $('tag-add').disabled = current().me?.role !== 'admin' && !current().chat?.available_tags?.length;
      show(current().chat?.tags || []);
    }
  }
  async function refreshTraffic() {
    if (trafficLoading || !$('traffic-dialog').open) return;
    trafficLoading = true; const stamp = sequence;
    try {
      const visitors = await (await options.request('/api/agent/traffic')).json();
      if (stamp !== sequence || !$('traffic-dialog').open) return;
      $('traffic-error').textContent = '';
      const live = new Set(visitors.map(visitor => visitor.id));
      for (const [id, row] of trafficRows) if (!live.has(id)) { row.node.remove(); trafficRows.delete(id); }
      for (const visitor of visitors) {
        let row = trafficRows.get(visitor.id);
        if (!row) {
          const node = el('article', 'traffic-visitor'), title = el('strong', ''), meta = el('p', 'muted');
          const history = el('details', ''), summary = el('summary', '', 'Riwayat halaman'), pages = el('ol', '');
          history.append(summary, pages);
          const form = el('form', ''), input = el('textarea', '');
          input.maxLength = 4000; input.required = true; input.placeholder = 'Undangan chat proaktif';
          input.setAttribute('aria-label', 'Pesan undangan');
          const submit = el('button', '', 'Kirim undangan'); submit.type = 'submit';
          form.append(input, submit); node.append(title, meta, history, form);
          form.addEventListener('submit', async event => {
            event.preventDefault(); submit.disabled = true;
            try {
              await write(`/api/agent/traffic/${encodeURIComponent(visitor.id)}/invite`, {text: input.value});
              input.value = ''; $('traffic-error').textContent = ''; await refreshTraffic();
            } catch (error) { $('traffic-error').textContent = error.message; }
            finally { submit.disabled = false; }
          });
          row = {node, title, meta, pages, form, submit}; trafficRows.set(visitor.id, row);
        }
        row.title.textContent = `${visitor.title} · ${visitor.id.slice(0, 8)}`;
        row.meta.textContent = `${visitor.chat_id ? 'Pernah/memiliki chat' : 'Belum memulai chat'} · ${visitor.user_agent || 'Perangkat tidak diketahui'}`;
        row.pages.replaceChildren(...visitor.pages.map(page => {
          const li = el('li', ''), link = el('a', '', page.url);
          link.href = page.url; link.target = '_blank'; link.rel = 'noopener noreferrer'; li.append(link); return li;
        }));
        $('traffic-list').append(row.node);
      }
      if (!visitors.length && !$('traffic-list').querySelector('.traffic-empty')) $('traffic-list').append(el('p', 'traffic-empty', 'Belum ada pengunjung online.'));
      if (visitors.length) $('traffic-list').querySelector('.traffic-empty')?.remove();
    } catch (error) { if (stamp === sequence) $('traffic-error').textContent = error.message; }
    finally { trafficLoading = false; }
  }
  async function loadTemplates() {
    const ticket = ++templatesTicket, group = $('templates-group').value;
    const rows = await (await options.request(`/api/agent/canned-responses?group_id=${encodeURIComponent(group)}`)).json();
    if (ticket !== templatesTicket || !$('templates-dialog').open) return;
    $('templates-list').replaceChildren();
    for (const item of rows) {
      const row = el('article', 'template-row'), edit = el('button', 'template-edit', `#${item.shortcut} · ${item.scope === 'private' ? 'Pribadi' : item.group_id === '__general__' ? 'General' : 'Bersama'}`);
      edit.type = 'button'; edit.title = item.text;
      const editable = item.scope === 'private' || current().me.role === 'admin';
      edit.disabled = !editable;
      edit.addEventListener('click', () => {
        const changed = $('templates-group').value !== item.group_id;
        $('templates-group').value = item.group_id;
        templateScope();
        $('personal-canned-scope').value = item.scope === 'private' ? 'private' : 'shared';
        $('personal-canned-shortcut').value = item.shortcut; $('personal-canned-text').value = item.text;
        if (changed) loadTemplates().catch(error => { $('templates-error').textContent = error.message; });
      });
      row.append(edit, el('p', '', item.text));
      if (editable) {
        const remove = el('button', 'text-button', 'Hapus'); remove.type = 'button'; let confirmed = false;
        remove.addEventListener('click', async () => {
          if (!confirmed) { confirmed = true; remove.textContent = 'Konfirmasi hapus'; return; }
          remove.disabled = true;
          try {
            await options.request(`/api/${item.scope === 'private' ? 'agent' : 'admin'}/canned-responses/${encodeURIComponent(item.group_id)}/${encodeURIComponent(item.shortcut)}`, {method: 'DELETE'});
            CannedResponses.invalidate?.(); templateCache = null; await loadTemplates();
          } catch (error) { $('templates-error').textContent = error.message; }
          finally { remove.disabled = false; }
        });
        row.append(remove);
      }
      $('templates-list').append(row);
    }
  }
  function templateScope() {
    const general = $('templates-group').value === '__general__';
    $('personal-canned-scope').querySelector('[value="private"]').disabled = general;
    if (general) $('personal-canned-scope').value = 'shared';
  }
  function clear() {
    stopRepeat(); unreadCount = null;
    sequence++; templatesTicket++; identity = null; templateCache = null; whisperKey = ''; pendingWhisper = null; whisperCursor = -1;
    whisperDrafts.clear(); seenWhispers.clear(); trafficRows.clear(); clearInterval(trafficTimer);
    for (const id of ['traffic-dialog', 'templates-dialog', 'notification-settings']) if ($(id).open) $(id).close();
    for (const id of ['whisper-list', 'thread-tags', 'traffic-list', 'templates-list', 'suggested-responses']) $(id).replaceChildren();
    $('whisper-text').value = ''; $('personal-canned-text').value = ''; $('canned-import-file').value = '';
    if (tagPicker) tagPicker.open = false;
  }
  function init(configuration) {
    options = configuration;
    const unlockOnGesture = () => {
      if (!preferences.sound) return;
      unlockAudio().then(() => {
        document.removeEventListener('pointerdown', unlockOnGesture, true);
        document.removeEventListener('keydown', unlockOnGesture, true);
      }).catch(() => {});
    };
    document.addEventListener('pointerdown', unlockOnGesture, true);
    document.addEventListener('keydown', unlockOnGesture, true);
    tagPicker?.addEventListener('toggle', () => {
      if (!tagPicker.open) return;
      renderTagSuggestions(true);
      (current().me?.role === 'admin' || !tagSelect ? $('tag-name') : tagSelect).focus();
    });
    tagPicker?.addEventListener('keydown', event => {
      if (event.key === 'Escape') { event.preventDefault(); tagPicker.open = false; $('tag-toggle').focus(); }
    });
    $('tag-name').addEventListener('input', () => renderTagSuggestions(true));
    $('tag-name').addEventListener('keydown', event => {
      if (event.isComposing) return;
      if (['ArrowDown', 'ArrowUp'].includes(event.key) && tagChoices.length) {
        event.preventDefault();
        const step = event.key === 'ArrowDown' ? 1 : -1;
        tagCursor = (tagCursor + step + tagChoices.length) % tagChoices.length;
        renderTagSuggestions(false);
      } else if (event.key === 'Enter') {
        event.preventDefault();
        renderTagSuggestions(false);
        chooseTag(tagCursor);
      }
    });
    $('tag-form').addEventListener('submit', event => {
      event.preventDefault();
      if (current().me?.role !== 'admin' && tagSelect) return submitTag(tagSelect.value);
      renderTagSuggestions(true);
      return chooseTag(tagCursor);
    });
    $('whisper-text').addEventListener('input', () => whisperDrafts.set(whisperKey, $('whisper-text').value));
    $('whisper-form').addEventListener('submit', async event => {
      event.preventDefault(); if (whisperBusy) return;
      const {chat} = current(), text = $('whisper-text').value, recipient_id = $('whisper-recipient').value;
      const key = chatKey(chat), signature = JSON.stringify([key, text, recipient_id]);
      if (!pendingWhisper || pendingWhisper.signature !== signature) pendingWhisper = {signature, key: crypto.randomUUID()};
      const pending = pendingWhisper;
      whisperBusy = true; $('whisper-send').disabled = true;
      try {
        await write(`${endpoint(chat)}/whispers`, {text, recipient_id}, 'POST', chat.thread.id, pending.key);
        if (chatKey(current().chat) === key && $('whisper-text').value === text) {
          $('whisper-text').value = ''; whisperDrafts.delete(key); pendingWhisper = null;
        }
        await options.changed();
      } catch (error) { options.error(error); }
      finally { whisperBusy = false; $('whisper-send').disabled = false; }
    });
    $('open-traffic').addEventListener('click', () => {
      $('traffic-dialog').showModal(); refreshTraffic(); clearInterval(trafficTimer); trafficTimer = setInterval(refreshTraffic, 5000);
    });
    $('traffic-close').addEventListener('click', () => $('traffic-dialog').close());
    $('traffic-dialog').addEventListener('close', () => clearInterval(trafficTimer));
    $('open-notification-settings').addEventListener('click', () => { loadIdentity(current().me); $('notification-settings').showModal(); });
    $('notification-settings-close').addEventListener('click', () => $('notification-settings').close());
    for (const name of Object.keys(defaults)) $(`notify-${name}`)?.addEventListener('change', async () => {
      const value = name === 'volume' ? Number($('notify-volume').value) : $(`notify-${name}`).checked;
      try {
        if (name === 'sound' && value) await unlockAudio();
        preferences[name] = value;
        if (!preferences.sound || !preferences.repeat || !preferences.message) stopRepeat();
        localStorage.setItem(`backup-notifications:${identity}`, JSON.stringify(preferences));
        $('notification-settings-error').textContent = '';
      } catch (error) {
        if (name !== 'volume') $(`notify-${name}`).checked = preferences[name];
        notificationError(error);
      }
    });
    $('test-notification-sound').addEventListener('click', () => sound().catch(notificationError));
    $('open-templates').addEventListener('click', () => {
      if ($('open-templates').hidden) return;
      const {me} = current(); $('templates-error').textContent = ''; $('templates-status').textContent = '';
      populate($('templates-group'), [
        ...(me.role === 'admin' ? [['__general__', 'General']] : []),
        ...me.group_catalog.map(group => [group.id, group.name === 'General' ? 'General (grup chat)' : group.name])]);
      $('personal-canned-scope').querySelector('[value="shared"]').disabled = me.role !== 'admin';
      $('personal-canned-scope').value = 'private'; $('personal-canned-shortcut').value = ''; $('personal-canned-text').value = '';
      templateScope();
      $('templates-dialog').showModal(); loadTemplates().catch(error => { $('templates-error').textContent = error.message; });
    });
    $('open-suggested').addEventListener('click', () => $('open-templates').click());
    $('templates-close').addEventListener('click', () => $('templates-dialog').close());
    $('templates-dialog').addEventListener('close', () => { templatesTicket++; });
    $('templates-group').addEventListener('change', () => {
      templateScope(); loadTemplates().catch(error => { $('templates-error').textContent = error.message; });
    });
    $('personal-canned-form').addEventListener('submit', async event => {
      event.preventDefault(); const button = event.currentTarget.querySelector('button'); button.disabled = true;
      try {
        const scope = $('personal-canned-scope').value;
        await write(`/api/${scope === 'shared' ? 'admin' : 'agent'}/canned-responses/${encodeURIComponent($('templates-group').value)}/${encodeURIComponent($('personal-canned-shortcut').value)}`,
          {text: $('personal-canned-text').value}, 'PUT');
        CannedResponses.invalidate?.(); templateCache = null; $('templates-status').textContent = 'Template disimpan.';
        $('templates-error').textContent = ''; await loadTemplates();
      } catch (error) { $('templates-error').textContent = error.message; }
      finally { button.disabled = false; }
    });
    $('canned-import-form').addEventListener('submit', async event => {
      event.preventDefault(); const button = event.currentTarget.querySelector('button'); button.disabled = true;
      const stamp = sequence, group_id = $('templates-group').value, scope = $('personal-canned-scope').value;
      try {
        const file = $('canned-import-file').files[0];
        if (!file || file.size > 1024 * 1024) throw new Error('Pilih file JSON/CSV maksimal 1 MB.');
        const items = CannedResponses.parseImport(await file.text(), file.name);
        if (stamp !== sequence || !$('templates-dialog').open) return;
        if ($('templates-group').value !== group_id || $('personal-canned-scope').value !== scope) {
          throw new Error('Tujuan impor berubah; pilih kembali file dan tujuan impor.');
        }
        const result = await (await write('/api/agent/canned-import', {group_id, scope, items})).json();
        if (stamp !== sequence || !$('templates-dialog').open || $('templates-group').value !== group_id) return;
        CannedResponses.invalidate?.(); templateCache = null; $('templates-error').textContent = '';
        $('templates-status').textContent = `${result.imported} template diimpor.`; await loadTemplates();
      } catch (error) { if (stamp === sequence) $('templates-error').textContent = error.message; }
      finally { button.disabled = false; }
    });
  }
  ChatUI.workspace = {init, update, profile: me => { loadIdentity(me); whisperUpdates(); }, clear, expand, notify,
    syncUnread: count => { unreadCount = Number.isSafeInteger(count) && count >= 0 ? count : null; },
    notifications: () => preferences};
})();
