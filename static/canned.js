const CannedResponses = (() => {
  function parseImport(text, filename) {
    text = text.replace(/^\uFEFF/, '');
    let items;
    if (filename.toLowerCase().endsWith('.json')) items = JSON.parse(text);
    else {
      const rows = [], row = []; let cell = '', quoted = false, closed = false;
      const saveCell = () => { row.push(cell); cell = ''; closed = false; };
      const saveRow = () => { saveCell(); if (row.some(value => value.trim())) rows.push([...row]); row.length = 0; };
      for (let index = 0; index < text.length; index++) {
        const character = text[index];
        if (quoted) {
          if (character === '"' && text[index + 1] === '"') { cell += '"'; index++; }
          else if (character === '"') { quoted = false; closed = true; }
          else cell += character;
        } else if (character === ',') saveCell();
        else if (character === '\n' || character === '\r') {
          saveRow(); if (character === '\r' && text[index + 1] === '\n') index++;
        } else if (character === '"') {
          if (cell || closed) throw new Error('Tanda kutip CSV tidak valid.');
          quoted = true;
        } else {
          if (closed) throw new Error('Karakter setelah penutup kutip CSV tidak valid.');
          cell += character;
        }
      }
      if (quoted) throw new Error('Kutip CSV belum ditutup.');
      if (cell || row.length || closed) saveRow();
      const header = (rows.shift() || []).map(value => value.replace(/^\uFEFF/, '').trim().toLowerCase());
      if (header.length !== 2 || !header.includes('shortcut') || !header.includes('text')) {
        throw new Error('Header CSV harus shortcut,text.');
      }
      items = rows.map(values => {
        if (values.length !== 2) throw new Error('Setiap baris CSV harus berisi dua kolom.');
        return {shortcut: values[header.indexOf('shortcut')], text: values[header.indexOf('text')]};
      });
    }
    if (!Array.isArray(items) || !items.length || items.length > 200 ||
        items.some(item => !item || typeof item !== 'object' || Object.keys(item).sort().join(',') !== 'shortcut,text' ||
          typeof item.shortcut !== 'string' || typeof item.text !== 'string')) {
      throw new Error('Impor harus berisi 1-200 template dengan properti shortcut dan text.');
    }
    return items;
  }
  function expand(text, values) {
    return text.replace(/\{\{\s*(customer_name|login_id|agent_name|group_name)\s*\}\}/g, (_, key) => {
      if (typeof values[key] !== 'string') throw new Error(`Variabel ${key} belum tersedia pada chat ini.`);
      return values[key];
    });
  }
  function suggest(items, text) {
    const words = new Set(text.toLowerCase().match(/[\p{L}\p{N}]{3,}/gu) || []);
    return items.map(item => {
      const tokens = new Set(`${item.shortcut} ${item.text}`.toLowerCase().match(/[\p{L}\p{N}]{3,}/gu) || []);
      return {item, score: [...words].filter(word => tokens.has(word)).length};
    }).filter(row => row.score > 0).sort((a, b) => b.score - a.score ||
      a.item.shortcut.localeCompare(b.item.shortcut)).slice(0, 3).map(row => row.item);
  }
  const field = id => document.getElementById(id);
  const cache = new Map(), inflight = new Map(), STALE_MS = 60000;
  let options, key = null, rows = null, revision = 0, loading = false, generation = 0;
  let matches = [], index = 0, range = null, opened = null, tagIndex = 0, consumed = null;
  const groupKey = current => `${current.key.split(':')[0]}:${current.groupId}`;
  function fetchRows(current) {
    const group = groupKey(current), started = generation;
    if (!inflight.has(group)) {
      inflight.set(group, options.request(`/api/agent/canned-responses?group_id=${encodeURIComponent(current.groupId)}`)
        .then(response => response.json())
        .then(data => { if (started === generation) cache.set(group, {rows: data, at: Date.now()}); return data; })
        .finally(() => inflight.delete(group)));
    }
    return inflight.get(group);
  }
  function close() {
    field('canned-popup').hidden = true;
    field('message').setAttribute('aria-expanded', 'false');
    field('message').removeAttribute('aria-activedescendant');
    matches = []; range = null; index = 0; opened = null; tagIndex = 0;
  }
  function clear() {
    revision++; key = null; rows = null; loading = false; close();
    field('canned-list').replaceChildren(); field('canned-status').textContent = '';
  }
  function invalidate() { generation++; cache.clear(); inflight.clear(); clear(); }
  function sync() {
    const current = options?.current();
    if (key !== (current?.key || null)) { clear(); key = current?.key || null; }
    field('canned-toggle').disabled = !current;
    if (!current) close();
    else {
      const session = `${current.key.split(':')[0]}:`;
      for (const group of cache.keys()) if (!group.startsWith(session)) cache.delete(group);
      if (!cache.has(groupKey(current))) fetchRows(current).catch(() => {});
    }
    return current;
  }
  function token() {
    const input = field('message'), end = input.selectionStart;
    if (end !== input.selectionEnd) return null;
    const match = /(?:^|\s)#([a-z0-9_-]*)$/i.exec(input.value.slice(0, end));
    return match ? {start: end - match[1].length - 1, end,
      query: match[1].toLowerCase(), value: input.value} : null;
  }
  function highlight() {
    for (const [position, item] of [...field('canned-list').children].entries()) {
      item.setAttribute('aria-selected', String(position === index));
      item.classList.toggle('selected', position === index);
    }
    if (matches.length) {
      field('message').setAttribute('aria-activedescendant', `canned-option-${index}`);
      field('canned-list').children[index].scrollIntoView({block: 'nearest'});
    } else field('message').removeAttribute('aria-activedescendant');
  }
  function choose(item) {
    const current = options.current(), fresh = token();
    if (!current || current.key !== key || !fresh || !range || fresh.value !== range.value ||
        fresh.start !== range.start || fresh.end !== range.end || !item) {
      close(); options.error(new Error('Chat atau draf berubah. Ketik # lagi untuk memilih template.')); return;
    }
    const input = field('message');
    let template;
    try { template = ChatUI.workspace?.expand(item.text) ?? item.text; }
    catch (error) { options.error(error); return; }
    const text = input.value.slice(0, range.start) + template + input.value.slice(range.end);
    if (text.length > input.maxLength) {
      options.error(new Error('Template tidak dimasukkan: balasan melebihi 4000 karakter.')); return;
    }
    const caret = range.start + template.length;
    input.value = text; close(); options.changed(); input.focus();
    input.setSelectionRange(caret, caret);
  }
  function tags(query) {
    const found = new Map();
    for (const item of rows || []) {
      const name = item.shortcut.toLowerCase();
      if (!name.startsWith(query)) continue;
      if (!found.has(name)) found.set(name, {shortcut: item.shortcut, items: []});
      found.get(name).items.push(item);
    }
    return [...found.values()].sort((a, b) => a.shortcut.localeCompare(b.shortcut, 'id', {numeric: true}));
  }
  function origin(item) {
    return item.scope === 'private' ? 'Pribadi' : item.group_id === '__general__' ? 'General' : options.current()?.groupName || 'Grup';
  }
  function option(position, className, activate) {
    const button = ChatUI.element('button', `canned-option ${className}`);
    button.type = 'button'; button.id = `canned-option-${position}`; button.tabIndex = -1;
    button.setAttribute('role', 'option');
    button.addEventListener('click', () => { index = position; activate(); });
    field('canned-list').append(button);
    return button;
  }
  function draw() {
    field('canned-list').replaceChildren();
    field('canned-popup-back').hidden = !opened;
    field('canned-title').textContent = opened ? `#${opened.shortcut}` : `Canned responses · ${options.current()?.groupName || ''}`;
    field('canned-status').textContent = loading && !matches.length ? 'Memuat template...' : opened ?
      'Atas/bawah memilih, Enter memasukkan, panah kiri kembali, Escape batal.' : matches.length ?
      'Atas/bawah memilih, panah kanan melihat respons, Enter memasukkan, Escape batal.' :
      rows?.length ? 'Tidak ada shortcut yang diawali teks ini.' : 'Belum ada template untuk grup ini. Admin dapat menambahkannya di Automate > Canned responses.';
    for (const [position, entry] of matches.entries()) {
      if (opened) {
        option(position, 'canned-response', () => choose(entry))
          .append(ChatUI.element('strong', '', origin(entry)), ChatUI.element('span', '', entry.text));
      } else {
        const button = option(position, 'canned-tag', activate);
        button.title = entry.items[0].text;
        button.append(ChatUI.element('strong', '', entry.shortcut));
        if (entry.items.length > 1) button.append(ChatUI.element('span', 'canned-count', String(entry.items.length)));
        button.append(ChatUI.element('span', 'canned-chevron', '›'));
      }
    }
    highlight();
  }
  function openTag() {
    const tag = matches[index];
    if (opened || !tag) return;
    tagIndex = index; opened = tag; matches = tag.items; index = 0; draw();
  }
  function back() {
    if (!opened) return;
    opened = null; matches = tags(range?.query ?? ''); index = Math.min(tagIndex, Math.max(matches.length - 1, 0)); draw();
    field('message').focus();
  }
  function activate() {
    if (opened) { choose(matches[index]); return; }
    const tag = matches[index];
    if (tag?.items.length === 1) choose(tag.items[0]); else openTag();
  }
  function render(keep = false) {
    if (field('canned-popup').hidden) return;
    const previous = range;
    range = token();
    if (!range || !options.current() || options.current().key !== key) { close(); return; }
    if (keep && opened && previous && previous.value === range.value && previous.start === range.start) {
      const tag = tags(range.query).find(entry => entry.shortcut.toLowerCase() === opened.shortcut.toLowerCase());
      if (tag) { opened = tag; matches = tag.items; index = Math.min(index, matches.length - 1); draw(); return; }
    }
    opened = null; matches = tags(range.query); index = 0; tagIndex = 0;
    draw();
  }
  async function update() {
    const current = sync();
    if (!current || !token()) { close(); return; }
    const cached = cache.get(groupKey(current));
    rows = cached?.rows ?? null; loading = !cached;
    field('canned-popup').hidden = false;
    field('message').setAttribute('aria-expanded', 'true');
    field('canned-new').hidden = Boolean(field('open-templates')?.hidden);
    field('canned-manage').hidden = Boolean(field('nav-automate')?.hidden);
    render();
    if (cached && Date.now() - cached.at < STALE_MS) return;
    const stamp = revision;
    try {
      const data = await fetchRows(current);
      if (stamp !== revision || options.current()?.key !== current.key) return;
      rows = data; loading = false; options.recovered(); render(true);
    } catch (error) {
      if (cached || stamp !== revision || options.current()?.key !== current.key) return;
      loading = false;
      field('canned-status').textContent = `Template gagal dimuat: ${error.message}. Ketik # lagi untuk mencoba lagi.`;
      options.error(new Error(`Template gagal dimuat: ${error.message}`));
    }
  }
  function init(configuration) {
    options = configuration;
    const input = field('message');
    input.addEventListener('input', update);
    input.addEventListener('click', update);
    input.addEventListener('keyup', event => {
      if (consumed === event.key) { consumed = null; return; }
      if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) update();
    });
    input.addEventListener('keydown', event => {
      if (field('canned-popup').hidden || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); close(); return; }
      if (!matches.length || !['ArrowDown', 'ArrowUp', 'ArrowRight', 'ArrowLeft', 'Enter', 'Tab'].includes(event.key) ||
          event.key === 'ArrowLeft' && !opened) return;
      event.preventDefault(); event.stopPropagation(); consumed = event.key;
      if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
        index = (index + (event.key === 'ArrowDown' ? 1 : matches.length - 1)) % matches.length; highlight();
      } else if (event.key === 'ArrowRight') openTag();
      else if (event.key === 'ArrowLeft') back();
      else activate();
    });
    field('canned-popup-back').addEventListener('click', back);
    field('canned-new').addEventListener('click', () => { close(); field('open-templates')?.click(); });
    field('canned-manage').addEventListener('click', () => { close(); field('nav-automate')?.click(); });
    field('canned-toggle').addEventListener('click', () => {
      if (!field('canned-popup').hidden) { close(); input.focus(); return; }
      if (!sync()) { options.error(new Error('Template hanya tersedia pada balasan chat milik sendiri.')); return; }
      if (!token()) {
        const start = input.selectionStart, end = input.selectionEnd;
        const insertion = (start && !/\s/.test(input.value[start - 1]) ? ' ' : '') + '#';
        if (input.value.length - (end - start) + insertion.length > input.maxLength) {
          options.error(new Error('Balasan sudah mencapai batas 4000 karakter.')); return;
        }
        input.setRangeText(insertion, start, end, 'end'); options.changed();
      }
      input.focus(); update();
    });
    document.addEventListener('click', event => {
      if (event.target !== input && !field('canned-popup').contains(event.target) &&
          !field('canned-toggle').contains(event.target)) close();
    });
    sync();
  }
  return {init, clear, invalidate, sync, parseImport, expand, suggest};
})();
