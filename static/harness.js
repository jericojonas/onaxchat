const Harness = (() => {
  const $ = id => document.getElementById(id);
  let call = null, page = null, ticket = 0, data = null, selectedConnection = '';
  const editing = {connection: null};
  const authLabels = {none: 'Tanpa autentikasi', bearer: 'Bearer token', header: 'Header khusus'};
  const statusLabels = {ok: 'Berhasil', error: 'Gagal', uncertain: 'Belum pasti', pending: 'Berjalan', test: 'Uji admin'};

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null || value === false) continue;
      if (key === 'class') node.className = value;
      else if (key === 'text') node.textContent = value;
      else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value === true ? '' : value);
    }
    for (const child of children.flat()) if (child !== null && child !== undefined) node.append(child);
    return node;
  }
  const field = (label, input, hint) => el('label', {class: 'harness-field'}, el('span', {text: label}), input,
    hint ? el('small', {class: 'muted', text: hint}) : null);
  const date = value => value ? new Date(value * 1000).toLocaleString('id-ID') : '-';

  async function api(path, method = 'GET', body) {
    const options = {method};
    if (body !== undefined) { options.headers = {'Content-Type': 'application/json'}; options.body = JSON.stringify(body); }
    const response = await call(path, options);
    return response.status === 204 ? null : response.json();
  }

  async function show(id, request) {
    page = id; call = request;
    await reload();
  }
  function hide() { page = null; ticket++; editing.connection = null; selectedConnection = ''; }

  async function reload(message = '') {
    const stamp = ++ticket, card = $(`settings-${page}-card`);
    if (!card) return;
    if (!data) card.replaceChildren(el('p', {role: 'status', text: 'Memuat...'}));
    try {
      const result = await api('/api/admin/harness');
      if (stamp !== ticket) return;
      data = result;
      render(message);
    } catch (error) {
      if (stamp === ticket) card.replaceChildren(el('p', {class: 'error', role: 'alert', text: error.message}));
    }
  }

  function render(message) {
    const card = $(`settings-${page}-card`);
    card.replaceChildren(...renderPanels(), toolListForm(), runsLog());
    if (message) card.prepend(el('p', {class: 'harness-status', role: 'status', text: message}));
  }

  function feedback(error) {
    const card = $(`settings-${page}-card`);
    card.querySelector('.harness-error')?.remove();
    card.prepend(el('p', {class: 'error harness-error', role: 'alert', text: error.message || String(error)}));
    card.scrollIntoView({block: 'start'});
  }

  async function guarded(button, action) {
    button.disabled = true;
    try { await action(); } catch (error) { feedback(error); } finally { button.disabled = false; }
  }

  // ---------- Integrasi panel ----------
  function renderPanels() {
    const intro = el('div', {class: 'harness-intro'},
      el('h3', {text: 'Koneksi panel/dashboard admin'}),
      el('p', {class: 'muted', text: 'Simpan alamat dasar API panel dan kredensialnya. Kredensial dienkripsi di server, ' +
        'tidak pernah dikirim ke browser atau ke AI.'}),
      el('p', {class: 'muted', text: 'LCID belum membaca tool otomatis dari endpoint. ' +
        'Isi daftar tool baca di bawah dan minta owner menyetujuinya.'}),
      data.tools.some(tool => data.connections.some(item => item.id === tool.connection_id)) ?
        el('p', {class: 'muted', text: 'Koneksi yang masih memiliki tool tersimpan tidak dapat dihapus. ' +
          'Hubungi operator untuk menangani tool tersebut sebelum menghapus koneksi.'}) : null,
      data.private_hosts_configured ? null : el('p', {class: 'muted', text: 'Panel di jaringan privat/localhost atau ' +
        'tanpa HTTPS memerlukan izin operator melalui CHAT_HARNESS_PRIVATE_HOSTS.'}));
    const rows = data.connections.map(item => el('tr', {},
      el('td', {}, el('strong', {text: item.name})),
      el('td', {class: 'harness-mono', text: item.base_url}),
      el('td', {text: authLabels[item.auth_type] + (item.auth_type === 'header' ? ` (${item.header_name})` : '')}),
      el('td', {text: item.auth_type === 'none' ? '-' : item.secret_suffix ? `••••${item.secret_suffix}` : 'Tersimpan'}),
      el('td', {class: 'harness-actions'},
        el('button', {type: 'button', text: 'Edit', onclick: () => { editing.connection = item; render(); }}),
        el('button', {type: 'button', text: 'Uji koneksi', onclick: event => testConnection(event.currentTarget, item)}),
        el('button', {type: 'button', class: 'danger', text: 'Hapus',
          disabled: data.tools.some(tool => tool.connection_id === item.id),
          onclick: event => removeConnection(event.currentTarget, item)}))));
    const table = data.connections.length ? el('table', {class: 'harness-table'},
      el('thead', {}, el('tr', {}, ...['Nama', 'Base URL', 'Autentikasi', 'Kredensial', 'Aksi'].map(text => el('th', {text})))),
      el('tbody', {}, rows)) : el('p', {class: 'muted', text: 'Belum ada koneksi panel.'});
    return [intro, table, connectionForm(), el('div', {id: 'harness-connection-test'})];
  }

  function connectionForm() {
    const item = editing.connection;
    const name = el('input', {maxlength: 80, required: true, value: item?.name || ''});
    const url = el('input', {type: 'url', maxlength: 500, required: true, placeholder: 'https://panel.example/api',
      value: item?.base_url || ''});
    const auth = el('select', {}, ...Object.entries(authLabels).map(([value, label]) =>
      el('option', {value, text: label, selected: (item?.auth_type || 'bearer') === value})));
    const header = el('input', {maxlength: 64, placeholder: 'X-API-Key', value: item?.header_name || ''});
    const secret = el('input', {type: 'password', maxlength: 4096, autocomplete: 'new-password',
      placeholder: item && item.auth_type !== 'none' ? 'Kosongkan untuk mempertahankan kredensial' : 'Token/API key'});
    const headerField = field('Nama header', header), secretField = field('Kredensial', secret,
      'Hanya disimpan terenkripsi; tidak ditampilkan kembali.');
    const sync = () => { headerField.hidden = auth.value !== 'header'; secretField.hidden = auth.value === 'none'; };
    auth.addEventListener('change', sync); sync();
    const submit = el('button', {type: 'submit', class: 'primary', text: item ? 'Simpan perubahan' : 'Tambah koneksi'});
    const form = el('form', {class: 'harness-form'},
      el('h3', {text: item ? `Edit koneksi: ${item.name}` : 'Tambah koneksi panel'}),
      field('Nama koneksi', name), field('Base URL API panel', url, 'Contoh: https://panel.example/api'),
      field('Autentikasi', auth), headerField, secretField,
      el('div', {class: 'harness-buttons'}, submit,
        item ? el('button', {type: 'button', text: 'Batal', onclick: () => { editing.connection = null; render(); }}) : null));
    if (item) form.append(el('p', {class: 'muted', text: 'Mengubah alamat, autentikasi, atau kredensial menonaktifkan ' +
      'tool tersimpan yang memakai koneksi ini.'}));
    form.addEventListener('submit', event => {
      event.preventDefault();
      guarded(submit, async () => {
        const body = {name: name.value.trim(), base_url: url.value.trim(), auth_type: auth.value,
          header_name: auth.value === 'header' ? header.value.trim() : '', secret: auth.value === 'none' ? '' : secret.value.trim()};
        if (item) await api(`/api/admin/harness/connections/${item.id}`, 'PUT', {...body, revision: item.revision});
        else await api('/api/admin/harness/connections', 'POST', body);
        editing.connection = null;
        await reload('Koneksi panel disimpan.');
      });
    });
    return form;
  }

  async function testConnection(button, item) {
    await guarded(button, async () => {
      const result = await api(`/api/admin/harness/connections/${item.id}/test`, 'POST');
      const target = $('harness-connection-test');
      target.replaceChildren(el('h3', {text: `Hasil uji ${item.name}`}),
        el('p', {text: result.ok ? `Terhubung (HTTP ${result.status}).` :
          result.error || `Panel merespons HTTP ${result.status}.`}),
        result.data !== undefined ? el('pre', {class: 'harness-result', text: JSON.stringify(result.data, null, 2)}) : null);
    });
  }

  async function removeConnection(button, item) {
    if (!confirm(`Hapus koneksi ${item.name}? Kredensialnya ikut dihapus.`)) return;
    await guarded(button, async () => {
      await api(`/api/admin/harness/connections/${item.id}`, 'DELETE');
      await reload('Koneksi dihapus.');
    });
  }

  function toolListForm() {
    const form = el('form', {class: 'harness-form'}, el('h3', {text: 'Daftar tool baca untuk AI'}));
    if (!data.connections.length) {
      form.append(el('p', {class: 'muted', text: 'Tambahkan koneksi panel terlebih dahulu.'}));
      return form;
    }
    if (!data.connections.some(item => item.id === selectedConnection)) selectedConnection = data.connections[0].id;
    const connection = el('select', {}, ...data.connections.map(item =>
      el('option', {value: item.id, text: item.name, selected: item.id === selectedConnection})));
    const tools = el('textarea', {rows: 14, spellcheck: 'false', class: 'harness-mono', required: true});
    const status = el('p', {class: 'muted'});
    const example = [{
      name: 'cek_akun', description: 'Baca status akun pelanggan berdasarkan Login ID.',
      method: 'GET', path: '/members/{login_id}',
      parameters: {type: 'object', properties: {login_id: {type: 'string'}}, required: ['login_id']}
    }];
    const submit = el('button', {type: 'submit', class: 'primary', text: 'Simpan daftar tool'});
    let dirty = false;
    const selected = () => data.connections.find(item => item.id === connection.value);
    const currentTools = () => data.tools.filter(tool => tool.connection_id === connection.value && tool.access === 'read');
    const snapshot = () => ({connection_revision: selected().revision,
      revisions: Object.fromEntries(currentTools().map(tool => [tool.name, tool.revision]))});
    function sync() {
      selectedConnection = connection.value;
      const current = currentTools();
      tools.value = JSON.stringify(current.map(({name, description, method, path, parameters}) =>
        ({name, description, method, path, parameters})), null, 2);
      tools.placeholder = JSON.stringify(example, null, 2);
      status.textContent = `${current.length} tool baca tersimpan; ${current.filter(tool => tool.enabled).length} aktif.`;
      dirty = false;
    }
    connection.addEventListener('change', () => {
      if (dirty && !confirm('Perubahan daftar belum disimpan. Ganti koneksi?')) {
        connection.value = selectedConnection;
        return;
      }
      sync();
    });
    tools.addEventListener('input', () => { dirty = true; });
    form.append(field('Koneksi panel', connection),
      field('Daftar tool (JSON)', tools,
        'Isi array JSON seperti contoh. Hanya GET; pastikan endpoint benar-benar hanya membaca data. ' +
        'Kirim ulang untuk menambah atau memperbarui nama yang disebut. ' +
        'Tool lain tidak dihapus atau dinonaktifkan. Tool yang disimpan perlu persetujuan owner.'),
      el('details', {}, el('summary', {text: 'Contoh format JSON'}),
        el('pre', {class: 'harness-result', text: JSON.stringify(example, null, 2)})),
      status);
    const buttons = el('div', {class: 'harness-buttons'}, submit);
    if (data.is_owner) {
      for (const [enabled, label] of [[true, 'Setujui dan aktifkan tool baca'], [false, 'Nonaktifkan tool baca']]) {
        const button = el('button', {type: 'button', text: label});
        button.addEventListener('click', () => guarded(button, async () => {
          if (dirty) throw new Error('Simpan perubahan daftar sebelum mengubah status tool.');
          if (!currentTools().length) throw new Error('Belum ada tool baca yang tersimpan.');
          if (!confirm(`${label} untuk ${selected().name}? Tindakan ini berlaku untuk semua tool baca dalam daftar tersimpan.`)) return;
          await api(`/api/admin/harness/connections/${connection.value}/read-tools/enabled`, 'POST',
            {enabled, ...snapshot()});
          await reload(enabled ? 'Tool baca disetujui dan aktif.' : 'Tool baca dinonaktifkan.');
        }));
        buttons.append(button);
      }
    }
    form.append(buttons);
    form.addEventListener('submit', event => {
      event.preventDefault();
      guarded(submit, async () => {
        let value;
        try { value = JSON.parse(tools.value); } catch { throw new Error('Daftar tool bukan JSON yang valid.'); }
        await api(`/api/admin/harness/connections/${connection.value}/read-tools`, 'POST', {tools: value, ...snapshot()});
        await reload('Daftar disimpan. Owner perlu meninjau dan mengaktifkan tool baca.');
      });
    });
    sync();
    return form;
  }

  function runsLog() {
    const section = el('section', {class: 'harness-runs'}, el('h3', {text: 'Riwayat eksekusi tool (50 terbaru)'}));
    if (!data.runs.length) { section.append(el('p', {class: 'muted', text: 'Belum ada eksekusi.'})); return section; }
    section.append(el('table', {class: 'harness-table'},
      el('thead', {}, el('tr', {}, ...['Waktu', 'Tool', 'Chat', 'Oleh', 'Status', 'HTTP', 'Detail'].map(text => el('th', {text})))),
      el('tbody', {}, data.runs.map(run => el('tr', {},
        el('td', {text: date(run.created_at)}),
        el('td', {class: 'harness-mono', text: run.tool_name + (run.access === 'write' ? ' (tulis)' : '')}),
        el('td', {class: 'harness-mono', text: run.chat_id || '-'}),
        el('td', {text: run.agent_name}),
        el('td', {text: statusLabels[run.status] || run.status}),
        el('td', {text: run.http_status ?? '-'}),
        el('td', {}, el('details', {}, el('summary', {text: 'Lihat'}),
          el('pre', {class: 'harness-result', text: JSON.stringify({argumen: run.arguments, hasil: run.result,
            persetujuan: run.consent_event_id || undefined}, null, 2)}))))))));
    return section;
  }

  return {show, hide};
})();
