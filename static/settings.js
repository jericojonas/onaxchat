const KnowledgeDiff = (() => {
  function compare(before, after) {
    const a = before.split('\n'), b = after.split('\n');
    let frontier = new Map([[1, 0]]), work = 0;
    const trace = [], limit = 500000;
    for (let distance = 0; distance <= a.length + b.length; distance++) {
      trace.push(new Map(frontier));
      for (let diagonal = -distance; diagonal <= distance; diagonal += 2) {
        if (++work > limit) return null;
        const left = frontier.get(diagonal - 1) ?? -Infinity;
        const right = frontier.get(diagonal + 1) ?? -Infinity;
        let x = diagonal === -distance || (diagonal !== distance && left < right) ? right : left + 1;
        let y = x - diagonal;
        while (x < a.length && y < b.length && a[x] === b[y]) {
          if (++work > limit) return null;
          x++; y++;
        }
        frontier.set(diagonal, x);
        if (x < a.length || y < b.length) continue;
        const changes = [];
        for (let d = distance; d >= 0; d--) {
          const previous = trace[d], k = x - y;
          const l = previous.get(k - 1) ?? -Infinity, r = previous.get(k + 1) ?? -Infinity;
          const previousK = k === -d || (k !== d && l < r) ? k + 1 : k - 1;
          const previousX = previous.get(previousK) ?? 0, previousY = previousX - previousK;
          while (x > previousX && y > previousY) changes.push({kind: 'same', text: a[--x]}), y--;
          if (d) {
            if (x === previousX) changes.push({kind: 'add', text: b[--y]});
            else changes.push({kind: 'remove', text: a[--x]});
          }
        }
        return changes.reverse();
      }
    }
    return null;
  }

  function render(before, after, beforeLabel, afterLabel) {
    const root = ChatUI.element('div', 'knowledge-diff');
    const headings = ChatUI.element('div', 'knowledge-diff-headings');
    headings.append(ChatUI.element('strong', '', beforeLabel), ChatUI.element('strong', '', afterLabel));
    root.append(headings);
    const changes = compare(before, after);
    if (!changes) {
      root.append(ChatUI.element('p', 'muted',
        'Perubahan terlalu besar untuk ditandai otomatis. Bandingkan kedua dokumen lengkap di bawah.'));
      const documents = ChatUI.element('div', 'knowledge-diff-fallback');
      for (const [label, content] of [[beforeLabel, before], [afterLabel, after]]) {
        const box = ChatUI.element('textarea');
        box.value = content; box.readOnly = true; box.rows = 20;
        box.setAttribute('aria-label', label);
        documents.append(box);
      }
      root.append(documents);
      return root;
    }
    const body = ChatUI.element('div', 'knowledge-diff-body');
    let oldLine = 0, newLine = 0;
    function cell(item, kind, other) {
      const result = ChatUI.element('div', `knowledge-diff-cell ${kind}`);
      const number = ChatUI.element('span', 'knowledge-diff-number', item ? String(item.number) : '');
      const text = ChatUI.element('span', 'knowledge-diff-text');
      if (item && other && kind !== 'same') {
        let start = 0, end = 0;
        while (start < item.text.length && start < other.text.length && item.text[start] === other.text[start]) start++;
        while (end < item.text.length - start && end < other.text.length - start &&
               item.text[item.text.length - 1 - end] === other.text[other.text.length - 1 - end]) end++;
        text.append(ChatUI.element('span', '', item.text.slice(0, start)),
          ChatUI.element('mark', '', item.text.slice(start, item.text.length - end)),
          ChatUI.element('span', '', end ? item.text.slice(-end) : ''));
      } else if (item) text.textContent = item.text;
      result.append(number, text);
      return result;
    }
    function row(left, right, kind) {
      const element = ChatUI.element('div', 'knowledge-diff-row');
      element.append(cell(left, left ? kind === 'same' ? 'same' : 'removed' : 'empty', right),
        cell(right, right ? kind === 'same' ? 'same' : 'added' : 'empty', left));
      return element;
    }
    for (let i = 0; i < changes.length;) {
      if (changes[i].kind === 'same') {
        const lines = [];
        while (i < changes.length && changes[i].kind === 'same') {
          const text = changes[i++].text;
          lines.push([{text, number: ++oldLine}, {text, number: ++newLine}]);
        }
        const head = lines.length > 8 ? 3 : lines.length;
        for (const [left, right] of lines.slice(0, head)) body.append(row(left, right, 'same'));
        if (lines.length > 8) {
          const hidden = lines.slice(3, -3);
          const fold = ChatUI.element('details', 'knowledge-diff-fold');
          fold.append(ChatUI.element('summary', '', `${hidden.length} baris tidak berubah`));
          fold.addEventListener('toggle', () => {
            if (!fold.open || fold.children.length > 1) return;
            for (const [left, right] of hidden) fold.append(row(left, right, 'same'));
          });
          body.append(fold);
          for (const [left, right] of lines.slice(-3)) body.append(row(left, right, 'same'));
        }
      } else {
        const removed = [], added = [];
        while (i < changes.length && changes[i].kind !== 'same') {
          const change = changes[i++];
          if (change.kind === 'remove') removed.push({text: change.text, number: ++oldLine});
          else added.push({text: change.text, number: ++newLine});
        }
        for (let j = 0; j < Math.max(removed.length, added.length); j++)
          body.append(row(removed[j] || null, added[j] || null, 'changed'));
      }
    }
    root.append(body);
    return root;
  }
  return {compare, render};
})();

const Settings = (() => {
  const field = id => document.getElementById(id);
  const aiHelp = field('ai-help-toggle');
  if (aiHelp) {
    aiHelp.addEventListener('click', () =>
      aiHelp.setAttribute('aria-expanded', aiHelp.getAttribute('aria-expanded') === 'true' ? 'false' : 'true'));
    document.addEventListener('click', event => {
      if (!aiHelp.parentElement.contains(event.target)) aiHelp.setAttribute('aria-expanded', 'false');
    });
  }
  let state = null, call = null, account = null, accountChanged = null, revision = 0, deleteCanned = null;
  let section = 'settings', editorTicket = 0, editingGroupId = null, groupLogoPreviewUrl = null;
  let questions = [];
  let settingsPage = 'install';
  let officeTicket = 0, officeTimer;
  let knowledgeTicket = 0, knowledgeRevision = null, knowledgeDraftRevision = null, knowledgeDraftBase = '', knowledgeEditing = false;
  let knowledgeSourceTicket = 0;
  let aiTicket = 0, aiRevision = null, aiDraftRevision = null;
  let aiRosterTicket = 0, aiRosterRevision = null, aiRosterActive = [], aiPendingModels = {};
  let aiOverviewTicket = 0, aiCandidateTicket = 0, aiOverviewRows = [], aiDraftSnapshot = '', aiOverviewEditing = false;
  let aiVaultTicket = 0, aiVault = null;
  const aiAgentKey = 'chat-platform-ai-agent';
  const rememberedAIAgent = () => { try { return sessionStorage.getItem(aiAgentKey) || ''; } catch { return ''; } };
  const aiModelTickets = [0, 0, 0, 0];
  let tagsTicket = 0, tagRows = [], tagSort = 'created_at', tagDirection = 1, tagLinks = null, deleteTag = null;
  const pages = {
    install: ['Install widget', 'channels', 'Pasang widget pada website yang sudah diizinkan.'],
    chatpage: ['Chat page', 'channels', 'Tautan chat langsung untuk setiap grup, seperti Chat page di LiveChat.'],
    customization: ['Customization', 'widget', 'Atur identitas dan judul widget pelanggan.'],
    language: ['Language', 'widget', 'Atur Welcome message yang otomatis dikirim saat kunjungan chat baru dimulai.'],
    welcome: ['Welcome screen', 'widget', 'Atur teks pembuka yang tampil sebelum percakapan dimulai.'],
    prechat: ['Pre-chat form', 'forms', 'Atur pertanyaan yang diisi pelanggan sebelum memulai chat.'],
    tags: ['Tags', null, ''],
    assignment: ['Chat assignment', 'chat', 'Atur akses grup dan kapasitas akun agen tanpa mengubah status penerimaan secara otomatis.'],
    routing: ['Routing rules', 'chat', 'Tentukan grup tujuan untuk setiap widget.'],
    groups: ['Groups', 'chat', 'Kelola nama grup tujuan routing pada platform cadangan.'],
    timeouts: ['Inactivity timeouts', 'chat', 'Atur transfer respons pertama, status inactive, dan penutupan otomatis chat seperti di LiveChat.'],
    knowledge: ['Knowledge Base', 'extension', 'Ajukan panduan tambahan untuk disetujui owner.'],
    ai: ['Setup AI', 'extension', 'Atur provider dan model AI Karyawan untuk OnaxChat.'],
    api: ['Dokumentasi API', 'extension', 'Panduan integrasi bot eksternal dengan OnaxChat.'],
    panels: ['Integrasi panel', 'extension', 'Atur koneksi panel dan daftar tool baca untuk AI.'],
    domains: ['Trusted domains', 'security', 'Izinkan pemasangan widget pada origin website tertentu.'],
    access: ['Access restrictions', 'security', 'Batasi akses agen berdasarkan IP, seperti di LiveChat.'],
    office: ['Pendaftaran Chrome Workspace A', 'security', 'Daftarkan browser baru tanpa membagikan password panel.']
  };
  const officeAvailable = ['settings-nav-office', 'settings-office-card', 'office-create',
    'office-code', 'office-result', 'office-feedback', 'office-copy'].every(id => field(id));
  if (!officeAvailable) delete pages.office;
  const timeoutKeys = ['first-response', 'inactive', 'close'];
  const timeoutsAvailable = ['settings-nav-timeouts', 'settings-timeouts-card', 'timeouts-form', 'timeouts-status',
    'save-timeouts', 'discard-timeouts', ...timeoutKeys.flatMap(key => [`timeouts-${key}-enabled`, `timeouts-${key}-minutes`])]
    .every(id => field(id));
  if (!timeoutsAvailable) delete pages.timeouts;
  const knowledgeAvailable = ['settings-nav-knowledge', 'settings-knowledge-card', 'knowledge-active',
    'knowledge-active-info', 'knowledge-content', 'knowledge-form', 'knowledge-submit',
    'knowledge-proposals'].every(id => field(id));
  if (!knowledgeAvailable) delete pages.knowledge;
  const extensionAvailable = ['settings-menu-normal', 'settings-menu-extension', 'settings-sidebar-title',
    'settings-nav-api', 'settings-api-card'].every(id => field(id));
  const aiAvailable = ['settings-nav-ai', 'settings-ai-card', 'ai-active-info', 'ai-form',
    'ai-submit', 'ai-reload', 'ai-proposals', ...[1, 2, 3].flatMap(n => [`ai-provider-${n}`, `ai-model-${n}`, `ai-key-${n}`])]
    .every(id => field(id));
  const aiRosterAvailable = ['ai-roster-section', 'ai-roster-info', 'ai-roster-form', 'ai-roster-choices',
    'ai-roster-submit', 'ai-roster-proposals', 'ai-agent'].every(id => field(id));
  const aiOverviewAvailable = ['ai-filter-agent', 'ai-filter-slot', 'ai-filter-provider',
    'ai-overview-status', 'ai-overview-rows'].every(id => field(id));
  const aiVaultAvailable = ['ai-vault-section', 'ai-vault-provider-form', 'ai-vault-provider-name',
    'ai-vault-token-form', 'ai-vault-token-name', 'ai-vault-token-provider', 'ai-vault-token-protocol',
    'ai-vault-token-endpoint', 'ai-vault-token-key', 'ai-vault-status', 'ai-token-1', 'ai-token-2', 'ai-token-3']
    .every(id => field(id));
  const inlineAI = () => Boolean(state?.ai_vault_enabled && aiVaultAvailable && aiOverviewAvailable && field('ai-agent-picker'));
  if (!aiAvailable) delete pages.ai;
  const harnessAvailable = typeof Harness !== 'undefined' && ['settings-nav-panels',
    'settings-panels-card'].every(id => field(id));
  const harnessPages = ['panels'];
  if (!harnessAvailable || !extensionAvailable) delete pages.panels;
  if (!extensionAvailable) {
    delete pages.api;
    delete pages.ai;
    if (knowledgeAvailable) pages.knowledge[1] = 'chat';
  }
  const knowledgeSourceAvailable = ['knowledge-source-status', 'knowledge-source-content'].every(id => field(id));
  const knowledgeEditAvailable = ['knowledge-edit', 'knowledge-cancel', 'knowledge-active-label'].every(id => field(id));
  const knowledgeDiffAvailable = !!field('knowledge-preview');
  function clearOffice() {
    officeTicket++;
    clearTimeout(officeTimer);
    if (!officeAvailable) return;
    field('office-code').value = '';
    field('office-result').hidden = true;
    field('office-feedback').textContent = '';
    field('office-create').disabled = false;
  }
  function showSettingsPage(id) {
    if (account && account.role !== 'admin' && id !== 'tags') {
      feedback('error').textContent = 'Hanya admin yang dapat mengubah pengaturan.';
      return;
    }
    if (settingsPage === 'office' && id !== 'office') clearOffice();
    if (settingsPage === 'ai' && id !== 'ai') clearAI();
    if (harnessPages.includes(settingsPage) && !harnessPages.includes(id) && harnessAvailable) Harness.hide();
    if (settingsPage === 'tags' && id !== 'tags') { tagsTicket++; cancelDeleteTag(); }
    settingsPage = id;
    field('settings-page-title').textContent = pages[id][0];
    field('settings-page-description').textContent = id === 'tags' && account?.role !== 'admin' ?
      'Daftar tag General dan grup yang dapat Anda akses. Hanya admin yang dapat mengubah tag.' :
      id === 'knowledge' && state?.knowledge_document_enabled ?
        'Lihat dan ajukan perubahan dokumen KB untuk disetujui owner.' : pages[id][2];
    for (const key of Object.keys(pages)) {
      const selected = key === id, button = field(`settings-nav-${key}`);
      button.classList.toggle('selected', selected);
      if (selected) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
    }
    if (pages[id][1]) field(`settings-menu-${pages[id][1]}`).open = true;
    field('settings-panel').classList.toggle('tags-settings', id === 'tags');
    field('settings-tags-card').hidden = id !== 'tags';
    const widgetPage = !['groups', 'assignment', 'access', 'chatpage', 'office', 'tags', 'knowledge', 'api', 'ai', 'timeouts', ...harnessPages].includes(id);
    if (harnessAvailable) for (const key of harnessPages) field(`settings-${key}-card`).hidden = id !== key;
    if (timeoutsAvailable) field('settings-timeouts-card').hidden = id !== 'timeouts';
    if (knowledgeAvailable) field('settings-knowledge-card').hidden = id !== 'knowledge';
    if (extensionAvailable) field('settings-api-card').hidden = id !== 'api';
    if (aiAvailable) field('settings-ai-card').hidden = id !== 'ai';
    if (officeAvailable) field('settings-office-card').hidden = id !== 'office';
    field('settings-chatpage-card').hidden = id !== 'chatpage';
    field('settings-access-card').hidden = id !== 'access';
    field('settings-groups-card').hidden = id !== 'groups';
    field('settings-assignment-card').hidden = id !== 'assignment';
    field('settings-widget-card').hidden = !widgetPage;
    for (const key of ['install', 'customization', 'language', 'welcome', 'routing', 'prechat', 'domains']) {
      field(`settings-widget-${key}`).hidden = key !== id &&
        !(key === 'welcome' && id === 'customization' && !field('widget-editor').value);
    }
    field('save-widget').hidden = !widgetPage || id === 'install';
    field('settings-widget-save-note').hidden = !widgetPage || id === 'install';
    if (id === 'tags' && state) loadTags();
    if (id === 'knowledge' && state?.knowledge_enabled) {
      loadKnowledge();
      if (knowledgeSourceAvailable && !state?.knowledge_document_enabled) loadKnowledgeSource();
    }
    if (id === 'ai' && state?.ai_settings_enabled) {
      if (state.multi_ai_enabled && aiRosterAvailable) { renderAIAgents(); loadAIRoster(); }
      loadAI();
    }
    if (harnessPages.includes(id) && harnessAvailable && state?.harness_enabled) Harness.show(id, call);
    tagLinks?.settings?.(id);
  }
  function tagsBusy(busy) {
    const readOnly = account?.role !== 'admin';
    field('tags-create').disabled = busy || readOnly; field('tags-remind').disabled = busy || readOnly;
    field('tags-list').setAttribute('aria-busy', String(busy));
    field('tags-list').inert = busy;
  }
  function renderTags() {
    const root = field('tags-list'); root.replaceChildren();
    for (const column of ['name', 'author', 'created_at']) {
      field(`tags-column-${column}`).setAttribute('aria-sort',
        tagSort === column ? tagDirection === 1 ? 'ascending' : 'descending' : 'none');
    }
    const rows = [...tagRows].sort((a, b) => {
      if (!a[tagSort] || !b[tagSort]) return Number(!a[tagSort]) - Number(!b[tagSort]);
      return String(a[tagSort]).localeCompare(String(b[tagSort])) * tagDirection;
    });
    for (const item of rows) {
      const row = ChatUI.element('tr'), tag = ChatUI.element('td'), author = ChatUI.element('td', 'tags-author');
      tag.append(ChatUI.element('span', 'tags-name', item.name));
      if (item.author) author.append(ChatUI.element('span', 'tags-avatar', ChatUI.initials(item.author)));
      author.append(ChatUI.element('span', '', item.author || 'Not recorded'));
      const date = ChatUI.element('td', 'tags-date', item.created_at ?
        new Date(item.created_at).toLocaleDateString('en-GB', {day: 'numeric', month: 'long', year: 'numeric'}) : '-');
      const actions = ChatUI.element('td', 'tags-actions'), reports = ChatUI.element('button', 'tags-link', 'Reports');
      reports.type = 'button'; reports.disabled = !tagLinks;
      reports.addEventListener('click', () => tagLinks.reports(field('tags-group').value === '__general__' ? '' : field('tags-group').value, item.tag));
      const menu = ChatUI.element('details', 'tags-menu'), toggle = ChatUI.element('summary', '', '\u22ef');
      toggle.setAttribute('aria-label', `Actions for ${item.name}`);
      const options = ChatUI.element('div'), archives = ChatUI.element('button', '', 'Archives');
      archives.type = 'button'; archives.disabled = !tagLinks;
      archives.addEventListener('click', () => tagLinks.archives(field('tags-group').value === '__general__' ? '' : field('tags-group').value, item.tag));
      const remove = ChatUI.element('button', 'tags-delete', 'Delete'); remove.type = 'button';
      remove.addEventListener('click', () => {
        menu.open = false;
        deleteTag = {group: field('tags-group').value, tag: item.tag};
        field('delete-tag-description').textContent = field('tags-group').value === '__general__' ?
          `"${item.name}" will be removed from General and will no longer be shared with all groups. Existing chat tags are kept.` :
          `"${item.name}" will be removed from this group's tag list.`;
        field('delete-tag-error').textContent = '';
        field('delete-tag-dialog').showModal(); field('cancel-delete-tag').focus();
      });
      options.append(archives);
      if (account?.role === 'admin') options.append(remove);
      menu.append(toggle, options); actions.append(reports, menu);
      row.append(tag, author, date, actions); root.append(row);
    }
    if (!rows.length) {
      const row = ChatUI.element('tr'), cell = ChatUI.element('td', 'tags-empty', 'No tags in this group yet.');
      cell.colSpan = 4; row.append(cell); root.append(row);
    }
  }
  function cancelDeleteTag() {
    deleteTag = null;
    if (field('delete-tag-dialog').open) field('delete-tag-dialog').close();
  }
  async function loadTags() {
    const ticket = ++tagsTicket, stamp = revision, group = field('tags-group').value, request = call;
    const current = () => stamp === revision && ticket === tagsTicket && settingsPage === 'tags' &&
      field('tags-group').value === group;
    let loaded = false;
    tagRows = []; field('tags-list').replaceChildren(); tagsBusy(true);
    field('tags-error').textContent = ''; field('tags-status').textContent = 'Loading tags...';
    try {
      const namespace = account.role === 'admin' ? 'admin' : 'agent';
      const data = await (await request(`/api/${namespace}/tags/${encodeURIComponent(group)}`)).json();
      if (!current()) return;
      tagRows = data.items; renderTags(); field('tags-remind').checked = data.remind;
      loaded = true;
      field('tags-status').textContent = '';
    } catch (error) {
      if (current()) { field('tags-error').textContent = error.message; field('tags-status').textContent = ''; }
    } finally { if (current()) tagsBusy(!loaded); }
  }
  async function mutateTags(path, method, body, after) {
    if (account?.role !== 'admin') {
      field('tags-error').textContent = 'Tag hanya dapat diubah oleh admin.';
      return;
    }
    if (field('tags-create').disabled) return;
    const ticket = ++tagsTicket, stamp = revision, group = field('tags-group').value, request = call;
    const current = () => stamp === revision && ticket === tagsTicket && settingsPage === 'tags' &&
      field('tags-group').value === group;
    tagsBusy(true); field('tags-error').textContent = '';
    field('confirm-delete-tag').disabled = true;
    try {
      await request(`/api/admin/tags/${encodeURIComponent(group)}${path}`, {
        method, headers: {'Content-Type': 'application/json'}, ...(body ? {body: JSON.stringify(body)} : {})});
      if (!current()) return;
      if (after) after();
      await loadTags();
    } catch (error) {
      if (current()) {
        field('tags-error').textContent = error.message;
        if (field('delete-tag-dialog').open) field('delete-tag-error').textContent = error.message;
        if (method === 'PUT') field('tags-remind').checked = !body.remind;
      }
    } finally {
      if (current()) tagsBusy(false);
      if (stamp === revision) field('confirm-delete-tag').disabled = false;
    }
  }
  function feedback(kind) { return field(`${section}-${kind}`); }
  function clear() {
    tagsTicket++; cancelDeleteTag(); tagRows = []; tagLinks = null;
    knowledgeTicket++; knowledgeRevision = null; knowledgeDraftRevision = null; knowledgeEditing = false;
    clearAI();
    if (knowledgeAvailable) {
      field('knowledge-active').value = ''; field('knowledge-content').value = '';
      field('knowledge-active-info').textContent = ''; field('knowledge-proposals').replaceChildren();
    }
    field('confirm-delete-tag').disabled = false;
    clearOffice();
    if (officeAvailable) field('settings-nav-office').hidden = true;
    revision++; state = null; call = null; account = null; accountChanged = null;
    questions = []; field('widget-form-fields').replaceChildren();
    for (const id of ['group-list', 'policy-agent', 'policy-groups', 'widget-editor', 'widget-group', 'widget-groups', 'canned-group', 'canned-editor-group', 'canned-settings-list', 'chatpage-group', 'chatpage-links']) field(id).replaceChildren();
    for (const id of ['group-form', 'policy-form', 'widget-form', 'canned-form', 'tags-create-form']) field(id).reset();
    leaveCanned(); field('canned-shortcut').readOnly = false;
    field('group-id').readOnly = false; field('widget-id').readOnly = false;
    field('group-editor-title').textContent = 'Grup baru';
    field('settings-error').textContent = ''; field('settings-status').textContent = '';
    field('canned-page-error').textContent = ''; field('canned-page-status').textContent = '';
    field('canned-search').value = ''; field('canned-total').textContent = '';
    field('settings-content').inert = false; field('settings-content').removeAttribute('aria-busy');
    renderAccess();
    showSettingsPage('install');
  }
  function accessMode() {
    const config = state?.access_restrictions;
    field('access-ips').disabled = !config?.configured || config.pending || !field('access-restricted').checked;
    const address = config?.current_ip, suffix = address?.includes(':') ? '/128' : '/32';
    const listed = field('access-ips').value.split('\n').map(value => value.trim());
    field('access-add-ip').disabled = field('access-ips').disabled ||
      listed.includes(address) || listed.includes(address + suffix);
  }
  function renderAccess(config) {
    field('access-current-ip').textContent = config?.current_ip || '-';
    field('access-restricted').checked = config?.enabled !== false;
    field('access-unrestricted').checked = config?.enabled === false;
    field('access-ips').value = (config?.ips || []).join('\n');
    for (const id of ['access-restricted', 'access-unrestricted']) field(id).disabled = !config?.configured || config.pending;
    field('save-access').disabled = !config?.configured;
    field('access-sync-status').textContent = !config?.configured ? 'Sinkronisasi Cloudflare belum dikonfigurasi; pembatasan yang sudah ada tidak diubah.' :
      config.pending ? 'Sinkronisasi tertunda. Klik Save changes lagi untuk menyelesaikan. Akses tetap dibatasi selama proses ini.' :
      config.updated_at ? `Terakhir tersinkron ke Cloudflare: ${new Date(config.updated_at).toLocaleString('id-ID')}.` : 'Belum ada konfirmasi sinkronisasi.';
    accessMode();
  }
  function choices(id, selected = []) {
    const box = field(id), legend = ChatUI.element('legend', '', id === 'policy-groups' ? 'Akses dan keanggotaan grup' : 'Grup yang boleh dipilih pelanggan');
    box.replaceChildren(legend);
    for (const group of state.groups) {
      const label = ChatUI.element('label', 'checkbox-label'), input = document.createElement('input');
      input.type = 'checkbox'; input.value = group.id; input.checked = selected.includes(group.id);
      label.append(input, document.createTextNode(group.name)); box.append(label);
    }
  }
  function checked(id) { return [...field(id).querySelectorAll('input:checked')].map(input => input.value); }
  function editGroup(group) {
    editingGroupId = group?.id || null;
    field('group-id').value = group?.id || ''; field('group-id').readOnly = !!group;
    field('group-name').value = group?.name || '';
    field('group-editor-title').textContent = group ? 'Ubah nama grup' : 'Grup baru';
    field('group-logo-panel').hidden = !group;
    field('group-logo-file').value = '';
    if (groupLogoPreviewUrl) URL.revokeObjectURL(groupLogoPreviewUrl);
    groupLogoPreviewUrl = null;
    field('group-logo-preview').hidden = !group?.logo_url;
    if (group?.logo_url) field('group-logo-preview').src = group.logo_url;
    else field('group-logo-preview').removeAttribute('src');
    field('group-logo-status').textContent = !group ? '' : group.has_custom_logo ?
      'Logo khusus grup sedang digunakan.' : group.logo_url ? 'Logo bawaan sedang digunakan.' : 'Logo belum diatur.';
    field('save-group-logo').disabled = !group;
    field('remove-group-logo').disabled = !group?.has_custom_logo;
  }
  function editPolicy() {
    const agent = state.agents.find(item => item.id === field('policy-agent').value);
    choices('policy-groups', agent?.groups || []); field('policy-limit').value = agent?.chat_limit || 20;
  }
  function editWidget() {
    const widget = state.widgets.find(item => item.id === field('widget-editor').value);
    field('widget-id').value = widget?.id || ''; field('widget-id').readOnly = !!widget;
    field('widget-name').value = widget?.title || ''; field('widget-greeting').value = widget?.greeting || '';
    field('widget-welcome-message').value = widget?.welcome_message || '';
    field('widget-group').value = widget?.group_id || state.groups[0].id;
    field('widget-select-group').checked = !!widget?.select_group;
    field('widget-groups').hidden = !widget?.select_group; choices('widget-groups', widget?.allowed_groups || []);
    field('widget-categories').value = (widget?.categories || [
      'Pertanyaan umum', 'Bantuan produk/layanan', 'Dukungan teknis', 'Lainnya'
    ]).join('\n');
    field('widget-category-required').checked = widget ? widget.category_required : true;
    field('widget-preview-link').hidden = !widget;
    field('widget-preview-link').href = widget ? `/widget/${encodeURIComponent(widget.id)}` : '/';
    questions = (widget?.form_fields || []).map(item => ({...item, options: [...item.options]}));
    renderQuestions();
    field('widget-origins').value = (widget?.embed_origins || []).join('\n');
    field('widget-embed').value = widget ?
      `<script defer src="${location.origin}/static/embed.js" data-widget="${widget.id}"></script>` : 'Simpan widget untuk mendapatkan snippet.';
    field('copy-widget-embed').disabled = !widget;
    showSettingsPage(settingsPage);
  }
  function renderChatPages() {
    const root = field('chatpage-links'); root.replaceChildren();
    const group = field('chatpage-group').value;
    const widgets = state.widgets.filter(widget => widget.select_group ?
      widget.allowed_groups.includes(group) : widget.group_id === group);
    if (!widgets.length) {
      root.append(ChatUI.element('p', 'muted', 'Belum ada widget untuk grup ini. Buat widget dan atur Routing rules terlebih dahulu.'));
    }
    for (const widget of widgets) {
      const url = new URL(`/chat/${encodeURIComponent(widget.id)}`, location.origin);
      if (widget.select_group) url.searchParams.set('group', group);
      const row = ChatUI.element('div', 'settings-card');
      row.append(ChatUI.element('h3', '', widget.title));
      const link = document.createElement('input'); link.readOnly = true; link.value = url.href;
      link.setAttribute('aria-label', `Chat page link ${widget.title}`);
      const actions = ChatUI.element('div', 'settings-actions');
      const copy = ChatUI.element('button', 'secondary', 'Copy link'); copy.type = 'button';
      copy.addEventListener('click', async () => {
        const stamp = revision;
        try {
          await navigator.clipboard.writeText(url.href);
          if (stamp === revision) { feedback('error').textContent = ''; feedback('status').textContent = 'Tautan Chat page disalin.'; }
        } catch (error) {
          if (stamp === revision) feedback('error').textContent = `Tautan belum tersalin: ${error.message}. Salin dari kolom tautan.`;
        }
      });
      const preview = ChatUI.element('a', 'secondary', 'Open chat page');
      preview.href = url.href; preview.target = '_blank'; preview.rel = 'noopener';
      actions.append(copy, preview); row.append(link, actions); root.append(row);
    }
  }
  function renderQuestions() {
    const root = field('widget-form-fields'); root.replaceChildren();
    questions.forEach((question, index) => {
      const box = ChatUI.element('fieldset', 'form-question');
      box.append(ChatUI.element('legend', '', `Pertanyaan ${index + 1}`));
      for (const [key, title, max] of [['id', 'ID field', 40], ['label', 'Label', 120]]) {
        const label = ChatUI.element('label', '', title), input = document.createElement('input');
        input.value = question[key]; input.required = true; input.maxLength = max;
        if (key === 'id') input.pattern = '[a-z][a-z0-9_]*';
        input.addEventListener('input', () => { question[key] = input.value; });
        label.append(input); box.append(label);
      }
      const kindLabel = ChatUI.element('label', '', 'Jenis pertanyaan'), kind = document.createElement('select');
      kind.append(...[['text', 'Teks singkat'], ['textarea', 'Teks panjang'], ['email', 'Email'],
        ['number', 'Angka'], ['select', 'Dropdown'], ['checkbox', 'Checkbox']].map(([value, name]) => new Option(name, value)));
      kind.value = question.type; kindLabel.append(kind); box.append(kindLabel);
      const requiredLabel = ChatUI.element('label', 'checkbox-label', 'Wajib diisi'), required = document.createElement('input');
      required.type = 'checkbox'; required.checked = question.required;
      required.addEventListener('change', () => { question.required = required.checked; });
      requiredLabel.prepend(required); box.append(requiredLabel);
      const optionsLabel = ChatUI.element('label', '', 'Pilihan (satu per baris)'), choices = document.createElement('textarea');
      choices.value = question.options.join('\n'); optionsLabel.hidden = question.type !== 'select';
      choices.addEventListener('input', () => { question.options = choices.value.split('\n').map(value => value.trim()).filter(Boolean); });
      optionsLabel.append(choices); box.append(optionsLabel);
      kind.addEventListener('change', () => {
        question.type = kind.value; optionsLabel.hidden = kind.value !== 'select';
        if (kind.value !== 'select') { question.options = []; choices.value = ''; }
      });
      const remove = ChatUI.element('button', 'text-button', 'Hapus pertanyaan'); remove.type = 'button';
      remove.addEventListener('click', () => { questions.splice(index, 1); renderQuestions(); });
      box.append(remove); root.append(box);
    });
  }
  function editCanned(item) {
    editorTicket++;
    field('canned-shortcut').value = item?.shortcut || '';
    field('canned-shortcut').readOnly = !!item;
    field('canned-text').value = item?.text || '';
    field('canned-editor-group').value = item?.group_id || field('canned-group').value;
    field('canned-editor-group').disabled = !!item;
    field('canned-page-title').textContent = item ? 'Edit Canned Response' : 'Create Canned Response';
    field('canned-browser').hidden = true; field('canned-editor').hidden = false; field('canned-back').hidden = false;
    feedback('error').textContent = ''; feedback('status').textContent = '';
    field('canned-text').focus();
  }
  function leaveCanned() {
    editorTicket++; cancelDeleteCanned();
    field('canned-editor').hidden = true; field('canned-browser').hidden = false; field('canned-back').hidden = true;
    field('canned-page-title').textContent = 'Automate';
  }
  function renderCanned() {
    const list = field('canned-settings-list'); list.replaceChildren();
    const query = field('canned-search').value.trim().toLowerCase().replace(/^#/, '');
    const items = state.canned_responses.filter(item => item.group_id === field('canned-group').value &&
      (item.shortcut.includes(query) || item.text.toLowerCase().includes(query)));
    field('canned-total').textContent = `${items.length} canned response${items.length === 1 ? '' : 's'}`;
    if (!items.length) list.append(ChatUI.element('p', 'canned-empty', query ? 'No canned responses found.' :
      'No canned responses yet. Select New canned response to add one for this group.'));
    for (const item of items) {
      const row = ChatUI.element('article', 'canned-response'), edit = ChatUI.element('button', 'canned-response-edit');
      edit.type = 'button'; edit.setAttribute('aria-label', `Edit #${item.shortcut}`);
      edit.append(ChatUI.element('span', 'canned-shortcut-chip', `#${item.shortcut}`), ChatUI.element('span', 'canned-response-text', item.text));
      edit.addEventListener('click', () => editCanned(item));
      const remove = ChatUI.element('button', 'canned-response-delete', 'Delete');
      remove.type = 'button'; remove.setAttribute('aria-label', `Delete #${item.shortcut}`);
      remove.addEventListener('click', () => openDeleteCanned(item));
      row.append(edit, remove); list.append(row);
    }
  }
  function openDeleteCanned(item) {
    deleteCanned = {group: item.group_id, shortcut: item.shortcut, stamp: revision};
    const group = item.group_id === '__general__' ? {name: 'General (semua grup)'} :
      state.groups.find(group => group.id === item.group_id);
    field('delete-canned-description').textContent = `Hapus #${item.shortcut} dari ${group.name}? Tindakan ini tidak dapat dibatalkan.`;
    field('delete-canned-error').textContent = ''; field('delete-canned-dialog').showModal(); field('cancel-delete-canned').focus();
  }
  function cancelDeleteCanned() {
    deleteCanned = null;
    if (field('delete-canned-dialog').open) field('delete-canned-dialog').close();
  }
  function renderTagGroups(groups) {
    const resourceGroups = [{id: '__general__', name: 'General'}, ...groups.map(group => ({
      ...group, name: group.name === 'General' ? 'General (grup chat)' : group.name}))];
    const previous = field('tags-group').value;
    field('tags-group').replaceChildren(...resourceGroups.map(group => new Option(group.name, group.id)));
    if (resourceGroups.some(group => group.id === previous)) field('tags-group').value = previous;
    return resourceGroups;
  }
  async function load(isCurrent) {
    if (account.role !== 'admin') {
      state = {groups: account.group_catalog};
      renderTagGroups(state.groups);
      await loadTags();
      return;
    }
    const data = await (await call('/api/admin/config')).json();
    if (!isCurrent()) return;
    data.agents = ChatUI.operationalAgents(data.agents);
    const previousAgent = field('policy-agent').value, previousWidget = field('widget-editor').value;
    const previousCannedGroup = field('canned-group').value;
    const previousEditorGroup = field('canned-editor-group').value;
    state = data;
    if (knowledgeAvailable) field('settings-nav-knowledge').hidden = !data.knowledge_enabled;
    if (aiAvailable) field('settings-nav-ai').hidden = !data.ai_settings_enabled;
    if (harnessAvailable) for (const key of harnessPages) field(`settings-nav-${key}`).hidden = !data.harness_enabled;
    if (aiAvailable) syncQwenOption();
    if (aiAvailable) {
      field('ai-form').hidden = inlineAI();
      if (field('ai-agent-picker')) field('ai-agent-picker').hidden = inlineAI();
    }
    account.group_catalog = data.groups;
    const resourceGroups = renderTagGroups(data.groups);
    if (settingsPage === 'tags') loadTags();
    if (settingsPage === 'knowledge' && data.knowledge_enabled) loadKnowledge();
    if (aiRosterAvailable) field('ai-roster-section').hidden = !data.multi_ai_enabled;
    if (aiVaultAvailable) field('ai-vault-section').hidden = !data.ai_vault_enabled;
    if (settingsPage === 'ai' && data.ai_settings_enabled) {
      if (data.multi_ai_enabled && aiRosterAvailable) { renderAIAgents(); loadAIRoster(); }
      loadAI();
    }
    if (officeAvailable) field('settings-nav-office').hidden = !data.office_enrollment;
    const previousChatGroup = field('chatpage-group').value;
    field('chatpage-group').replaceChildren(...data.groups.map(group => new Option(group.name, group.id)));
    if (data.groups.some(group => group.id === previousChatGroup)) field('chatpage-group').value = previousChatGroup;
    renderChatPages();
    renderAccess(data.access_restrictions);
    renderTimeouts(data.timeouts);
    field('canned-group').replaceChildren(...resourceGroups.map(group => new Option(group.name, group.id)));
    if (resourceGroups.some(group => group.id === previousCannedGroup)) field('canned-group').value = previousCannedGroup;
    field('canned-editor-group').replaceChildren(...resourceGroups.map(group => new Option(group.name, group.id)));
    if (resourceGroups.some(group => group.id === previousEditorGroup)) field('canned-editor-group').value = previousEditorGroup;
    renderCanned();
    field('group-list').replaceChildren();
    for (const group of data.groups) {
      const row = ChatUI.element('button', 'settings-group');
      row.type = 'button';
      if (group.logo_url) {
        const logo = ChatUI.element('img', 'settings-group-logo');
        logo.src = group.logo_url; logo.alt = ''; logo.setAttribute('aria-hidden', 'true');
        row.append(logo);
      }
      row.append(ChatUI.element('strong', '', group.name), ChatUI.element('span', 'muted', group.id));
      row.addEventListener('click', () => editGroup(group)); field('group-list').append(row);
    }
    const editedGroup = data.groups.find(group => group.id === editingGroupId);
    if (editedGroup) editGroup(editedGroup);
    field('policy-agent').replaceChildren(...data.agents.map(agent => new Option(`${agent.name} · ${agent.role}`, agent.id)));
    if (data.agents.some(agent => agent.id === previousAgent)) field('policy-agent').value = previousAgent;
    editPolicy();
    field('widget-editor').replaceChildren(new Option('+ Widget baru', ''), ...data.widgets.map(widget => new Option(widget.title, widget.id)));
    if (data.widgets.some(widget => widget.id === previousWidget)) field('widget-editor').value = previousWidget;
    else if (!previousWidget && data.widgets.length) field('widget-editor').value = data.widgets[0].id;
    field('widget-group').replaceChildren(...data.groups.map(group => new Option(group.name, group.id)));
    editWidget();
  }
  async function open(request, me, onAccountChanged, page = 'settings', agentId = '', links = null, initialPage = '') {
    tagLinks = links;
    const extension = page === 'extension';
    if (extension && (!extensionAvailable || me.role !== 'admin')) throw new Error('Extension hanya tersedia untuk admin.');
    section = extension ? 'settings' : page; leaveCanned();
    const stamp = ++revision; call = request; account = me; accountChanged = onAccountChanged;
    const readOnly = account.role !== 'admin';
    if (extensionAvailable) {
      field('settings-menu-normal').hidden = extension;
      field('settings-menu-extension').hidden = !extension;
      field('settings-sidebar-title').textContent = extension ? 'Extension' : 'Settings';
      field('settings-sidebar')?.setAttribute('aria-label', extension ? 'Extension navigation' : 'Settings navigation');
    }
    for (const id of Object.keys(pages)) {
      if (!['office', 'knowledge', 'ai', ...harnessPages].includes(id) || readOnly) field(`settings-nav-${id}`).hidden = readOnly && id !== 'tags';
    }
    for (const id of ['channels', 'widget', 'forms', 'chat', 'security']) field(`settings-menu-${id}`).hidden = readOnly;
    field('tags-toolbar').hidden = readOnly;
    field('tags-heading').textContent = readOnly ? 'Tags' : 'Manage tags';
    feedback('error').textContent = ''; feedback('status').textContent = 'Memuat pengaturan...';
    if (page === 'settings' || extension) {
      const target = extension ? initialPage || 'knowledge' : readOnly ? 'tags' : agentId ? 'assignment' : initialPage || 'install';
      const available = Object.hasOwn(pages, target) &&
        (extension ? ['knowledge', 'api', 'ai', ...harnessPages].includes(target) :
          !['knowledge', 'api', 'ai', ...harnessPages].includes(target) || !extensionAvailable && target === 'knowledge');
      showSettingsPage(available && !['office', 'knowledge', 'ai', ...harnessPages].includes(target) ? target : extension ? 'api' : 'install');
      if (!available) feedback('error').textContent = 'Menu pengaturan pada alamat tidak tersedia.';
      field('settings-content').inert = true; field('settings-content').setAttribute('aria-busy', 'true');
    }
    try {
      await load(() => stamp === revision);
      if (stamp !== revision) return;
      feedback('status').textContent = '';
      if (officeAvailable && !readOnly && page === 'settings' && initialPage === 'office') {
        if (state.office_enrollment) showSettingsPage('office');
        else feedback('error').textContent = 'Pendaftaran Chrome Workspace A belum diaktifkan.';
      }
      if (knowledgeAvailable && !readOnly &&
          (extension && (!initialPage || initialPage === 'knowledge') ||
           !extensionAvailable && page === 'settings' && initialPage === 'knowledge')) {
        if (state.knowledge_enabled) showSettingsPage('knowledge');
        else feedback('error').textContent = 'Knowledge Base belum diaktifkan.';
      }
      if (harnessAvailable && !readOnly && extension && harnessPages.includes(initialPage)) {
        if (state.harness_enabled) showSettingsPage(initialPage);
        else feedback('error').textContent = 'Harness AI belum diaktifkan.';
      }
      if (aiAvailable && !readOnly && extension && initialPage === 'ai') {
        if (state.ai_settings_enabled) showSettingsPage('ai');
        else feedback('error').textContent = 'Setup AI belum diaktifkan.';
      }
      if (agentId && page === 'settings' && !readOnly) {
        if (!state.agents.some(person => person.id === agentId)) throw new Error('Agen tidak lagi tersedia. Buka kembali Team.');
        field('policy-agent').value = agentId; editPolicy(); field('policy-agent').focus();
      }
    } finally {
      if (stamp === revision && (page === 'settings' || extension)) {
        field('settings-content').inert = false; field('settings-content').removeAttribute('aria-busy');
      }
    }
  }
  async function save(form, path, body, after, method = 'PUT') {
    const stamp = revision, request = call;
    const settingsContent = section === 'settings' ? field('settings-content') : null;
    const button = form.querySelector('button[type="submit"],button:not([type])'); button.disabled = true;
    if (settingsContent) { settingsContent.inert = true; settingsContent.setAttribute('aria-busy', 'true'); }
    try {
      if (!request) throw new Error('Silakan buka kembali halaman Pengaturan.');
      await request(path, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      if (stamp !== revision) return;
      feedback('error').textContent = ''; feedback('status').textContent = 'Pengaturan berhasil disimpan.';
      CannedResponses.invalidate?.();
      if (after && await after()) return;
      await load(() => stamp === revision);
      if (path.startsWith('/api/admin/groups/')) accountChanged?.(false);
    } catch (error) {
      if (stamp === revision) {
        feedback('error').textContent = error.message;
        if (field('delete-canned-dialog').open) field('delete-canned-error').textContent = error.message;
      }
    } finally {
      button.disabled = false;
      if (settingsContent && stamp === revision) { settingsContent.inert = false; settingsContent.removeAttribute('aria-busy'); }
    }
  }
  for (const id of Object.keys(pages)) field(`settings-nav-${id}`).addEventListener('click', () => showSettingsPage(id));
  function showKnowledgeEditor(editing) {
    if (!knowledgeEditAvailable) return;
    const documentMode = state?.knowledge_document_enabled === true;
    knowledgeEditing = documentMode && editing;
    field('knowledge-active').hidden = knowledgeEditing;
    field('knowledge-active-label').hidden = knowledgeEditing;
    field('knowledge-form').hidden = documentMode && !knowledgeEditing;
    field('knowledge-edit').hidden = !documentMode || knowledgeEditing;
    field('knowledge-cancel').hidden = !documentMode;
  }
  if (knowledgeAvailable && knowledgeEditAvailable) {
    field('knowledge-edit').addEventListener('click', () => {
      if (knowledgeRevision === null) return;
      knowledgeDraftRevision = knowledgeRevision;
      knowledgeDraftBase = field('knowledge-active').value;
      field('knowledge-content').value = knowledgeDraftBase;
      clearKnowledgePreview();
      showKnowledgeEditor(true);
      field('knowledge-content').focus();
    });
    field('knowledge-cancel').addEventListener('click', () => {
      knowledgeDraftRevision = null;
      clearKnowledgePreview();
      field('knowledge-content').value = field('knowledge-active').value;
      showKnowledgeEditor(false);
      field('knowledge-edit').focus();
    });
  }
  function clearKnowledgePreview() {
    if (!field('knowledge-preview-result')) return;
    field('knowledge-preview-result').replaceChildren();
    field('knowledge-preview-result').hidden = true;
  }
  if (knowledgeAvailable && field('knowledge-preview') && field('knowledge-preview-result')) {
    field('knowledge-content').addEventListener('input', clearKnowledgePreview);
    field('knowledge-preview').addEventListener('click', () => {
      const target = field('knowledge-preview-result');
      target.replaceChildren(KnowledgeDiff.render(knowledgeDraftBase, field('knowledge-content').value,
        `Dokumen disetujui · versi ${knowledgeDraftRevision}`, 'Usulan'));
      target.hidden = false;
    });
  }
  async function loadKnowledgeSource() {
    const stamp = revision, ticket = ++knowledgeSourceTicket;
    const current = () => stamp === revision && ticket === knowledgeSourceTicket && settingsPage === 'knowledge';
    field('knowledge-source-content').value = '';
    field('knowledge-source-status').textContent = 'Memuat sumber KB utama...';
    try {
      const data = await (await call('/api/admin/knowledge/source')).json();
      if (!current()) return;
      if (!['workspace_b', 'workspace_a'].includes(data.family) || !/^[a-f0-9]{64}$/.test(data.sha256) ||
          typeof data.content !== 'string' || !data.content)
        throw new Error('Format sumber KB utama tidak valid.');
      field('knowledge-source-content').value = data.content;
      field('knowledge-source-status').textContent = `Sumber native ${data.family} · SHA-256 ${data.sha256}. `
        + 'Belum diverifikasi sebagai versi yang sedang dipakai kedua kanal.';
    } catch (error) {
      if (current()) field('knowledge-source-status').textContent = `Sumber KB utama gagal dimuat: ${error.message}`;
    }
  }
  async function loadKnowledge({preserveDraft = false} = {}) {
    const stamp = revision, ticket = ++knowledgeTicket;
    const current = () => stamp === revision && ticket === knowledgeTicket && settingsPage === 'knowledge';
    const documentMode = state?.knowledge_document_enabled === true;
    const path = documentMode ? '/api/admin/knowledge/document' : '/api/admin/knowledge';
    if (!preserveDraft) { knowledgeDraftRevision = null; showKnowledgeEditor(false); }
    if (knowledgeEditAvailable) field('knowledge-edit').disabled = true;
    if (field('knowledge-source-view')) field('knowledge-source-view').hidden = documentMode;
    if (field('knowledge-editor-title')) field('knowledge-editor-title').textContent =
      documentMode ? 'KB utama AI Karyawan' : 'Panduan tambahan AI Karyawan';
    if (field('knowledge-editor-description')) field('knowledge-editor-description').textContent = documentMode
      ? 'Dokumen awal berasal dari LiveChat. Perubahan hanya berlaku di OnaxChat setelah disetujui owner.'
      : 'Bagian ini hanya memuat panduan tambahan OnaxChat, bukan KB utama yang digunakan AI. Usulan baru aktif setelah disetujui owner.';
    if (field('knowledge-editor-label')) field('knowledge-editor-label').textContent =
      documentMode ? 'Usulan dokumen lengkap' : 'Usulan panduan lengkap';
    if (field('knowledge-active-label')) field('knowledge-active-label').textContent =
      documentMode ? 'Dokumen disetujui' : 'Panduan aktif';
    if (field('knowledge-history-title')) field('knowledge-history-title').textContent =
      documentMode ? 'Usulan dan riwayat (10 terbaru)' : 'Usulan dan riwayat (100 terbaru)';
    if (field('knowledge-preview')) field('knowledge-preview').hidden = !documentMode || !knowledgeDiffAvailable;
    if (!preserveDraft) clearKnowledgePreview();
    field('knowledge-content').maxLength = documentMode ? 1048576 : 20000;
    field('knowledge-submit').disabled = true;
    field('knowledge-active-info').textContent = documentMode ? 'Memuat dokumen KB...' :
      'Memuat panduan tambahan; kesamaan KB dengan LiveChat belum dapat diverifikasi.';
    try {
      const data = await (await call(path)).json();
      if (!current()) return false;
      knowledgeRevision = data.revision;
      field('knowledge-active').value = data.content;
      if (!preserveDraft) field('knowledge-content').value = data.content;
      field('knowledge-active-info').textContent = documentMode
        ? `Keluarga ${data.family} · versi disetujui ${data.revision}. `
          + (data.worker_revision === data.revision
            ? 'Worker terakhir memuat versi ini; status saat ini tetap perlu dipantau.'
            : 'Peringatan: worker belum terkonfirmasi memuat versi ini atau status sinkronisasi tidak tersedia. Muat ulang untuk memeriksa.')
        : `Keluarga ${data.family} · versi panduan tambahan ${data.revision}. `
          + 'Kesamaan KB utama OnaxChat dan LiveChat belum dapat diverifikasi.'
          + (data.content ? ' Panduan tambahan ini hanya digunakan OnaxChat, bukan LiveChat.' : '');
      const list = field('knowledge-proposals');
      list.replaceChildren();
      for (const proposal of data.proposals) {
        const row = ChatUI.element('article', 'settings-card');
        row.append(ChatUI.element('strong', '', `${proposal.status} · ${proposal.author_name}`));
        row.append(ChatUI.element('p', 'muted', `Berdasarkan versi ${proposal.base_revision}`));
        if (documentMode && knowledgeDiffAvailable) {
          const base = typeof proposal.base_content === 'string' ? proposal.base_content :
            proposal.base_revision === data.revision ? data.content : null;
          if (base === null) {
            row.append(ChatUI.element('p', 'muted',
              `Versi asal ${proposal.base_revision} tidak tersedia. Perubahan tidak dapat dibandingkan; isi usulan ditampilkan lengkap.`));
            row.append(ChatUI.element('pre', '', proposal.content));
          } else {
            row.append(KnowledgeDiff.render(base, proposal.content,
              `Dokumen asal · versi ${proposal.base_revision}`, 'Usulan'));
          }
        } else {
          if (documentMode) row.append(ChatUI.element('p', 'muted',
            'Perbandingan perubahan tidak tersedia. Muat ulang halaman untuk mencoba kembali.'));
          row.append(ChatUI.element('pre', '', proposal.content));
        }
        const restore = ChatUI.element('button', '', 'Gunakan isi sebagai usulan');
        restore.type = 'button';
        restore.addEventListener('click', () => {
          if (documentMode && knowledgeEditAvailable) {
            knowledgeDraftRevision = knowledgeRevision;
            knowledgeDraftBase = field('knowledge-active').value;
            showKnowledgeEditor(true);
          }
          clearKnowledgePreview();
          field('knowledge-content').value = proposal.content;
          field('knowledge-content').focus();
        });
        row.append(restore);
        if (data.is_owner && proposal.status === 'pending') {
          for (const [decision, label] of [['approve', 'Setujui'], ['reject', 'Tolak']]) {
            const button = ChatUI.element('button', '', label);
            button.type = 'button';
            button.addEventListener('click', () => reviewKnowledge(proposal.id, decision, button));
            row.append(button);
          }
        }
        list.append(row);
      }
      feedback('error').textContent = '';
      return true;
    } catch (error) {
      if (current()) {
        knowledgeRevision = null;
        field('knowledge-active-info').textContent = documentMode
          ? 'Status dokumen KB tidak dapat diperiksa; informasi sebelumnya mungkin sudah usang.'
          : 'Status panduan tambahan tidak dapat diperiksa; informasi sebelumnya mungkin sudah usang.';
        feedback('error').textContent = error.message;
      }
      return false;
    } finally {
      if (current()) {
        field('knowledge-submit').disabled = knowledgeRevision === null;
        if (knowledgeEditAvailable) field('knowledge-edit').disabled = knowledgeRevision === null;
      }
    }
  }
  async function reviewKnowledge(id, decision, button) {
    const stamp = revision;
    button.disabled = true;
    try {
      const path = state?.knowledge_document_enabled ? '/api/admin/knowledge/document' : '/api/admin/knowledge';
      await call(`${path}/proposals/${encodeURIComponent(id)}/review`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({decision})
      });
      if (stamp !== revision || settingsPage !== 'knowledge') return;
      const loaded = await loadKnowledge({preserveDraft: true});
      if (stamp === revision && settingsPage === 'knowledge')
        feedback('status').textContent = (decision === 'approve' ? 'Usulan disetujui.' : 'Usulan ditolak.')
          + (loaded ? '' : ' Gagal memuat ulang; perbarui halaman sebelum melanjutkan.');
    } catch (error) {
      if (stamp === revision && settingsPage === 'knowledge') feedback('error').textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }
  function clearAIModels() {
    for (const n of [1, 2, 3]) {
      aiModelTickets[n]++;
      if (field(`ai-model-list-${n}`)) field(`ai-model-list-${n}`).replaceChildren();
      const picker = field(`ai-model-picker-${n}`);
      if (picker) {
        picker.replaceChildren(new Option('Muat daftar model terlebih dahulu', ''));
        picker.disabled = true;
      }
      if (field(`ai-model-load-${n}`)) field(`ai-model-load-${n}`).disabled = false;
      if (field(`ai-model-status-${n}`)) field(`ai-model-status-${n}`).textContent = '';
    }
  }
  function syncAISlot(n) {
    const provider = field(`ai-provider-${n}`);
    provider?.closest?.('fieldset')?.classList.toggle('ai-slot-unused', !provider.value);
  }
  function clearAI() {
    aiTicket++; aiRevision = null; aiDraftRevision = null;
    aiRosterTicket++; aiRosterRevision = null; aiRosterActive = [];
    aiOverviewTicket++; aiCandidateTicket++; aiOverviewRows = []; aiDraftSnapshot = ''; aiOverviewEditing = false;
    aiVaultTicket++; aiVault = null;
    if (!aiAvailable) return;
    clearAIModels();
    for (const n of [1, 2, 3]) {
      field(`ai-key-${n}`).value = '';
      field(`ai-key-${n}`).disabled = false;
      if (aiVaultAvailable) {
        field(`ai-token-${n}`).replaceChildren(new Option('Token slot aktif / isi baru', ''));
        const select = field(`ai-provider-${n}`);
        select.replaceChildren(...Array.from(select.options).filter(option => !option.value.startsWith('vault:')));
      }
    }
    field('ai-active-info').textContent = '';
    field('ai-proposals').replaceChildren();
    field('ai-submit').disabled = true;
    if (aiOverviewAvailable) {
      field('ai-overview-rows').replaceChildren();
      field('ai-overview-status').textContent = '';
      for (const id of ['ai-filter-agent', 'ai-filter-slot', 'ai-filter-provider']) field(id).disabled = false;
    }
    if (aiVaultAvailable) {
      for (const id of ['ai-vault-token-key', 'ai-vault-token-name', 'ai-vault-token-endpoint', 'ai-vault-provider-name'])
        field(id).value = '';
      field('ai-vault-token-provider').replaceChildren();
    }
    if (aiRosterAvailable) {
      field('ai-roster-info').textContent = '';
      field('ai-roster-choices').replaceChildren();
      if (field('ai-roster-group-details')) field('ai-roster-group-details').hidden = true;
      if (field('ai-roster-group-list')) field('ai-roster-group-list').replaceChildren();
      field('ai-roster-proposals').replaceChildren();
      field('ai-roster-submit').disabled = true;
      field('ai-agent').replaceChildren();
    }
  }
  function renderAIAgents() {
    const select = field('ai-agent'), selected = select.value || rememberedAIAgent();
    const owners = state.agents.filter(person => person.is_owner);
    if (owners.length !== 1) {
      select.replaceChildren();
      feedback('error').textContent = 'Owner Setup AI tidak ditemukan; muat ulang konfigurasi.';
      return;
    }
    const owner = owners[0];
    const candidates = state.agents.filter(person => !person.suspended && person.groups?.length && !person.is_owner);
    const aiMark = person => (person.is_ai || person.ai_roster ? ' · AI' : '')
      + (aiPendingModels[person.id] ? ` · ${aiPendingModels[person.id]} usulan menunggu` : '');
    select.replaceChildren(new Option(`${owner.name} (Owner)${aiMark(owner)}`, ''),
      ...candidates.map(person => new Option(`${person.name}${aiMark(person)}`, person.id)));
    if (candidates.some(person => person.id === selected)) select.value = selected;
    else select.value = '';
  }
  function syncQwenOption() {
    // Qwen hanya untuk agen AI tambahan; worker owner tidak memiliki jalur ke gateway Qwen.
    const enabled = Boolean(state?.ai_qwen_enabled) && !aiPath().endsWith('/ai-settings');
    for (const n of [1, 2, 3]) {
      const option = Array.from(field(`ai-provider-${n}`).options || []).find(item => item.value === 'qwen');
      if (option) {
        option.disabled = !enabled;
        option.textContent = enabled ? 'Qwen' : 'Qwen (belum tersedia)';
      }
    }
  }
  function aiPath() {
    const agent = state?.multi_ai_enabled && aiRosterAvailable ? field('ai-agent').value : '';
    return agent ? `/api/admin/ai-agents/${encodeURIComponent(agent)}` : '/api/admin/ai-settings';
  }
  function vaultProviderValue(id) {
    return id.startsWith('builtin-') ? id.slice('builtin-'.length) : `vault:${id}`;
  }
  function vaultProviderId(value) {
    return value.startsWith('vault:') ? value.slice('vault:'.length) : `builtin-${value}`;
  }
  function syncVaultToken(n, selected = '') {
    const choice = field(`ai-token-${n}`), provider = field(`ai-provider-${n}`).value;
    if (!aiVaultAvailable) return;
    const enabled = Boolean(state?.ai_vault_enabled && aiVault);
    choice.closest('.ai-vault-choice').hidden = !enabled;
    const tokens = enabled ? aiVault.tokens.filter(item => item.provider_id === vaultProviderId(provider)) : [];
    choice.replaceChildren(new Option(provider.startsWith('vault:') ? 'Pilih token tersimpan' : 'Token slot aktif / isi baru', ''),
      ...tokens.map(item => new Option(`${item.name}${item.suffix ? ` · ••••${item.suffix}` : ' · tersimpan'}`, item.id)));
    if (tokens.some(item => item.id === selected)) choice.value = selected;
    field(`ai-key-${n}`).disabled = Boolean(choice.value) || provider.startsWith('vault:');
  }
  function selectedVaultToken(n) {
    const value = aiVaultAvailable && state?.ai_vault_enabled ? field(`ai-token-${n}`).value : '';
    return value ? aiVault?.tokens.find(item => item.id === value) : null;
  }
  async function loadAIVault() {
    if (!aiVaultAvailable || !state?.ai_vault_enabled) return true;
    const stamp = revision, ticket = ++aiVaultTicket;
    const current = () => stamp === revision && ticket === aiVaultTicket && settingsPage === 'ai';
    try {
      const data = await (await call('/api/admin/ai-vault')).json();
      if (!current()) return false;
      if (!Array.isArray(data.providers) || !Array.isArray(data.tokens))
        throw new Error('Daftar provider atau token tidak valid.');
      aiVault = data;
      const providerPicker = field('ai-vault-token-provider'), previous = providerPicker.value;
      providerPicker.replaceChildren(...data.providers.map(item => new Option(item.name, item.id)));
      if (data.providers.some(item => item.id === previous)) providerPicker.value = previous;
      if (providerPicker.value.startsWith('builtin-'))
        field('ai-vault-token-protocol').value = providerPicker.value.slice('builtin-'.length);
      for (const n of [1, 2, 3]) {
        const select = field(`ai-provider-${n}`), selected = select.value;
        const existing = Array.from(select.options).filter(option => !option.value.startsWith('vault:'));
        const custom = data.providers.filter(item => !item.id.startsWith('builtin-'))
          .map(item => new Option(item.name, `vault:${item.id}`));
        select.replaceChildren(...existing, ...custom);
        select.value = selected;
        syncVaultToken(n, field(`ai-token-${n}`).value);
      }
      field('ai-vault-status').textContent = `${data.tokens.length} token tersimpan.`;
      if (inlineAI() && aiOverviewRows.length && !aiOverviewEditing) renderAIOverview();
      return true;
    } catch (error) {
      if (current()) {
        aiVault = null;
        field('ai-vault-status').textContent = `Vault AI tidak dapat dimuat: ${error.message}`;
      }
      return false;
    }
  }
  if (aiVaultAvailable) {
    field('ai-vault-token-provider').addEventListener('change', () => {
      const id = field('ai-vault-token-provider').value;
      if (id.startsWith('builtin-')) field('ai-vault-token-protocol').value = id.slice('builtin-'.length);
    });
    field('ai-vault-provider-form').addEventListener('submit', async event => {
      event.preventDefault();
      const stamp = revision, name = field('ai-vault-provider-name').value.trim();
      try {
        await call('/api/admin/ai-vault/providers', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({name})});
        if (stamp !== revision || settingsPage !== 'ai') return;
        field('ai-vault-provider-name').value = '';
        await loadAIVault();
      } catch (error) {
        if (stamp === revision && settingsPage === 'ai') field('ai-vault-status').textContent = error.message;
      }
    });
    field('ai-vault-token-form').addEventListener('submit', async event => {
      event.preventDefault();
      const stamp = revision, key = field('ai-vault-token-key').value;
      field('ai-vault-token-key').value = '';
      try {
        await call('/api/admin/ai-vault/tokens', {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({name: field('ai-vault-token-name').value.trim(),
            provider_id: field('ai-vault-token-provider').value, protocol: field('ai-vault-token-protocol').value,
            endpoint: field('ai-vault-token-endpoint').value.trim(), key})});
        if (stamp !== revision || settingsPage !== 'ai') return;
        field('ai-vault-token-name').value = '';
        await loadAIVault();
      } catch (error) {
        if (stamp === revision && settingsPage === 'ai')
          field('ai-vault-status').textContent = `${error.message} Masukkan kembali token.`;
      }
    });
    for (const n of [1, 2, 3]) field(`ai-token-${n}`).addEventListener('change', () => {
      field(`ai-key-${n}`).disabled = Boolean(field(`ai-token-${n}`).value)
        || field(`ai-provider-${n}`).value.startsWith('vault:');
    });
  }
  function aiDraftValue() {
    return JSON.stringify([1, 2, 3].map(n => [
      field(`ai-provider-${n}`).value, field(`ai-model-${n}`).value, field(`ai-key-${n}`).value,
      aiVaultAvailable ? field(`ai-token-${n}`).value : ''
    ]));
  }
  function renderAIOverview() {
    const agent = field('ai-filter-agent').value, slot = field('ai-filter-slot').value;
    const provider = field('ai-filter-provider').value;
    const rows = aiOverviewRows.filter(item => (!agent || (item.agentId || '__owner__') === agent)
      && (!slot || (slot === 'backup' ? item.index > 0 : item.index === 0))
      && (!provider || (item.slot?.provider_id || item.slot?.provider) === provider));
    const container = field('ai-overview-rows');
    container.replaceChildren();
    for (const item of rows) {
      const tr = ChatUI.element('tr');
      for (const text of [item.name, ['Utama', 'Cadangan 1', 'Cadangan 2'][item.index],
        item.slot?.provider_name || item.slot?.provider || '—', item.slot?.model || '—',
        item.slot?.token_name ? `${item.slot.token_name}${item.slot.token_suffix ? ` · ••••${item.slot.token_suffix}` : ''}`
          : item.slot ? 'Token slot tersimpan' : item.revision === 0 ? 'Belum disetujui' : 'Tidak digunakan']) {
        tr.append(ChatUI.element('td', '', text));
      }
      const action = ChatUI.element('td');
      const button = ChatUI.element('button', '', 'Edit');
      button.type = 'button';
      button.disabled = aiOverviewEditing || (inlineAI() && !aiVault) || (item.agentId !== '' && !Array.from(field('ai-agent').options || [])
        .some(option => option.value === item.agentId));
      button.addEventListener('click', () => {
        if (state?.ai_vault_enabled && aiVault) {
          editAIOverviewRow(item, tr);
          return;
        }
        const selected = state?.multi_ai_enabled && aiRosterAvailable ? field('ai-agent').value : '';
        if (selected !== item.agentId) {
          if (aiDraftSnapshot && aiDraftValue() !== aiDraftSnapshot &&
              !window.confirm('Perubahan yang belum diajukan akan hilang. Lanjutkan?')) return;
          field('ai-agent').value = item.agentId;
          selectAIAgent();
        }
        field('ai-form').scrollIntoView({behavior: 'smooth', block: 'start'});
        field(`ai-provider-${item.index + 1}`).focus();
      });
      action.append(button); tr.append(action); container.append(tr);
    }
    field('ai-overview-status').textContent = rows.length ? `${rows.length} slot ditampilkan.`
      : 'Tidak ada slot yang cocok dengan filter.';
  }
  function editAIOverviewRow(item, row) {
    const peers = aiOverviewRows.filter(entry => entry.agentId === item.agentId);
    const active = peers.filter(entry => entry.slot).map(entry => entry.slot);
    if (item.index > active.length) {
      field('ai-overview-status').textContent = 'Isi slot cadangan secara berurutan.';
      return;
    }
    aiOverviewEditing = true;
    for (const id of ['ai-filter-agent', 'ai-filter-slot', 'ai-filter-provider']) field(id).disabled = true;
    for (const button of field('ai-overview-rows').querySelectorAll('button')) button.disabled = true;
    const provider = document.createElement('select'), model = document.createElement('input');
    const token = document.createElement('select');
    const models = document.createElement('datalist'), loadModels = ChatUI.element('button', 'secondary', 'Muat model');
    let modelTicket = 0;
    models.id = 'ai-overview-model-list'; model.setAttribute('list', models.id); loadModels.type = 'button';
    provider.setAttribute('aria-label', `Provider ${item.name}`);
    model.setAttribute('aria-label', `Model ${item.name}`);
    token.setAttribute('aria-label', `Token ${item.name}`);
    model.maxLength = 160; model.value = item.slot?.model || '';
    const choices = aiVault.providers.filter(entry => entry.id !== 'builtin-qwen' || (item.agentId && state.ai_qwen_enabled));
    if (item.index > 0) provider.append(new Option('Tidak digunakan', ''));
    provider.append(...choices.map(entry => new Option(entry.name, entry.id)));
    const currentProvider = item.slot?.provider_id || (item.slot ? `builtin-${item.slot.provider}` : '');
    provider.value = currentProvider || (item.index === 0 ? choices[0]?.id || '' : '');
    const legacyProvider = () => item.revision === 0 && !item.slot
      && ['builtin-gemini', 'builtin-openai'].includes(provider.value);
    function updateTokens() {
      const keep = item.slot && provider.value === currentProvider;
      const available = aiVault.tokens.filter(entry => entry.provider_id === provider.value &&
        (entry.protocol !== 'qwen' || (item.agentId && state.ai_qwen_enabled)));
      token.replaceChildren(new Option(keep ? 'Pertahankan token aktif' :
        legacyProvider() ? 'Token provider worker (jika tersedia)' : 'Pilih token', ''),
        ...available.map(entry => new Option(entry.name, entry.id)));
      model.disabled = token.disabled = !provider.value;
    }
    const clearModels = () => { modelTicket++; models.replaceChildren(); loadModels.disabled = false; };
    provider.addEventListener('change', () => { clearModels(); updateTokens(); });
    token.addEventListener('change', clearModels);
    updateTokens();
    row.children[2].replaceChildren(provider);
    row.children[3].replaceChildren(model, models, loadModels);
    row.children[4].replaceChildren(token);
    const action = row.children[5], save = ChatUI.element('button', 'primary', 'Uji dan ajukan');
    const cancel = ChatUI.element('button', 'secondary', 'Batal');
    save.type = cancel.type = 'button';
    const finish = () => {
      modelTicket++;
      aiOverviewEditing = false;
      for (const id of ['ai-filter-agent', 'ai-filter-slot', 'ai-filter-provider']) field(id).disabled = false;
      renderAIOverview();
    };
    cancel.addEventListener('click', finish);
    loadModels.addEventListener('click', async () => {
      const selected = aiVault.tokens.find(entry => entry.id === token.value);
      const keep = item.slot && provider.value === currentProvider;
      if (!selected && !keep && !legacyProvider()) {
        field('ai-overview-status').textContent = 'Pilih token untuk memuat model.';
        return;
      }
      const tokenId = selected?.id || item.slot?.token_id || '';
      const protocol = selected?.protocol || item.slot?.provider || provider.value.slice('builtin-'.length);
      const path = item.agentId ? `/api/admin/ai-agents/${encodeURIComponent(item.agentId)}` : '/api/admin/ai-settings';
      const ticket = ++modelTicket, stamp = revision, overviewTicket = aiOverviewTicket;
      const current = () => ticket === modelTicket && stamp === revision && overviewTicket === aiOverviewTicket
        && settingsPage === 'ai' && aiOverviewEditing;
      loadModels.disabled = true; models.replaceChildren();
      field('ai-overview-status').textContent = 'Memuat daftar model...';
      try {
        const data = await (await call(`${path}/models`, {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({slot: item.index + 1, provider: protocol, key: '', ...(tokenId ? {token_id: tokenId} : {})})})).json();
        if (!current()) return;
        if (data.provider !== protocol || !Array.isArray(data.models) || data.models.some(name => typeof name !== 'string'))
          throw new Error('Daftar model tidak valid.');
        models.replaceChildren(...data.models.map(name => new Option(name, name)));
        field('ai-overview-status').textContent = data.models.length ? `${data.models.length} model tersedia; pilih atau ketik nama model.`
          : 'Provider tidak mengembalikan model; ketik nama model.';
      } catch (error) {
        if (current()) field('ai-overview-status').textContent = error.message;
      } finally {
        if (current()) loadModels.disabled = false;
      }
    });
    save.addEventListener('click', async () => {
      const selected = aiVault.tokens.find(entry => entry.id === token.value);
      if (!provider.value && item.index < active.length - 1) {
        field('ai-overview-status').textContent = 'Hapus slot cadangan terakhir terlebih dahulu.';
        return;
      }
      if (provider.value && (!model.value.trim() ||
          (!selected && (!item.slot || provider.value !== currentProvider) && !legacyProvider()))) {
        field('ai-overview-status').textContent = 'Isi model dan pilih token untuk provider ini.';
        return;
      }
      const slots = active.map(slot => ({provider: slot.provider, model: slot.model, key: '',
        ...(slot.endpoint ? {endpoint: slot.endpoint} : {})}));
      if (!provider.value) slots.pop();
      else if (selected) slots[item.index] = {provider: selected.protocol, model: model.value.trim(), token_id: selected.id};
      else if (item.slot) slots[item.index] = {...slots[item.index], model: model.value.trim()};
      else slots[item.index] = {provider: provider.value.slice('builtin-'.length), model: model.value.trim(), key: ''};
      const stamp = revision, ticket = aiOverviewTicket;
      const path = item.agentId ? `/api/admin/ai-agents/${encodeURIComponent(item.agentId)}` : '/api/admin/ai-settings';
      save.disabled = cancel.disabled = true;
      field('ai-overview-status').textContent = 'Menguji provider dan model...';
      try {
        await call(`${path}/proposals`, {method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({base_revision: item.revision, slots})});
        if (stamp !== revision || ticket !== aiOverviewTicket || settingsPage !== 'ai') return;
        finish();
        field('ai-overview-status').textContent = 'Usulan menunggu persetujuan owner.';
        feedback('status').textContent = `Usulan untuk ${item.name} menunggu persetujuan owner.`;
        if (inlineAI()) {
          if (state?.multi_ai_enabled && aiRosterAvailable) await loadAIRoster();
          else await loadAIOverview();
        } else if (aiPath() === path) await loadAI({preserveDraft: true});
      } catch (error) {
        if (stamp === revision && ticket === aiOverviewTicket && settingsPage === 'ai')
          field('ai-overview-status').textContent = error.message;
      } finally {
        save.disabled = cancel.disabled = false;
      }
    });
    action.replaceChildren(save, cancel);
    provider.focus();
  }
  async function loadAIOverview() {
    if (!aiOverviewAvailable) return;
    const stamp = revision, ticket = ++aiOverviewTicket;
    const current = () => stamp === revision && ticket === aiOverviewTicket && settingsPage === 'ai';
    aiOverviewEditing = false;
    for (const id of ['ai-filter-agent', 'ai-filter-slot', 'ai-filter-provider']) field(id).disabled = false;
    aiOverviewRows = [];
    field('ai-overview-rows').replaceChildren();
    if (inlineAI()) field('ai-proposals').replaceChildren();
    field('ai-overview-status').textContent = 'Memuat konfigurasi disetujui...';
    const owner = state?.agents?.find(person => person.is_owner);
    const people = [{id: '', name: owner?.name || 'Owner'}];
    if (state?.multi_ai_enabled && aiRosterAvailable) {
      const included = inlineAI() ? [...new Set([...aiRosterActive, ...Object.keys(aiPendingModels)])] : aiRosterActive;
      for (const id of included) {
        if (id === owner?.id) continue;
        const person = state.agents.find(item => item.id === id);
        if (person && (!inlineAI() || (!person.suspended && person.groups?.length))) people.push({id, name: person.name});
      }
    }
    try {
      const configurations = await Promise.all(people.map(person =>
        call(person.id ? `/api/admin/ai-agents/${encodeURIComponent(person.id)}/settings` : '/api/admin/ai-settings')
          .then(response => response.json())));
      if (!current()) return;
      if (configurations.some(data => !Array.isArray(data.slots) || !Number.isInteger(data.revision)))
        throw new Error('Respons konfigurasi tidak valid.');
      if (inlineAI()) {
        if (configurations.some(data => !Array.isArray(data.proposals)))
          throw new Error('Respons usulan AI tidak valid.');
        const list = field('ai-proposals');
        list.replaceChildren();
        configurations.forEach((data, i) => appendAIProposals(list, data, people[i].name,
          people[i].id ? `/api/admin/ai-agents/${encodeURIComponent(people[i].id)}` : '/api/admin/ai-settings'));
      }
      aiOverviewRows = people.flatMap((person, i) => [0, 1, 2].map(index => ({
        agentId: person.id, name: person.name, index, slot: configurations[i].slots[index],
        revision: configurations[i].revision
      })));
      const filter = field('ai-filter-agent'), previous = filter.value;
      const candidates = inlineAI() && state?.multi_ai_enabled
        ? state.agents.filter(person => !person.is_owner && !person.suspended && person.groups?.length
          && !people.some(item => item.id === person.id)).map(person => ({id: person.id, name: person.name})) : [];
      filter.replaceChildren(new Option('Semua agen', ''), ...people.map(person =>
        new Option(person.name, person.id || '__owner__')), ...candidates.map(person =>
        new Option(`${person.name} (belum dalam daftar AI)`, person.id)));
      // The owner uses an empty agent ID in the existing configuration API.
      filter.value = Array.from(filter.options).some(option => option.value === previous) ? previous : '';
      const providerFilter = field('ai-filter-provider'), previousProvider = providerFilter.value;
      const providers = new Map(aiOverviewRows.filter(item => item.slot).map(item =>
        [item.slot.provider_id || item.slot.provider, item.slot.provider_name || item.slot.provider]));
      providerFilter.replaceChildren(new Option('Semua provider', ''),
        ...Array.from(providers, ([id, name]) => new Option(name, id)));
      providerFilter.value = providers.has(previousProvider) ? previousProvider : '';
      renderAIOverview();
      return true;
    } catch (error) {
      if (current()) {
        aiOverviewRows = [];
        if (inlineAI()) field('ai-proposals').replaceChildren();
        field('ai-overview-status').textContent = `Konfigurasi tidak dapat dimuat: ${error.message}`;
      }
      return false;
    }
  }
  if (aiOverviewAvailable) {
    field('ai-filter-agent').addEventListener('change', async () => {
      const selected = field('ai-filter-agent').value, ticket = ++aiCandidateTicket, overview = aiOverviewTicket;
      if (!inlineAI() || !selected || selected === '__owner__' || aiOverviewRows.some(row => row.agentId === selected)) {
        renderAIOverview();
        return;
      }
      const person = state.agents.find(item => item.id === selected && !item.suspended && item.groups?.length);
      if (!person) return;
      const stamp = revision;
      const current = () => stamp === revision && ticket === aiCandidateTicket && overview === aiOverviewTicket
        && settingsPage === 'ai' && field('ai-filter-agent').value === selected;
      field('ai-overview-rows').replaceChildren();
      field('ai-overview-status').textContent = 'Memuat konfigurasi agen...';
      try {
        const path = `/api/admin/ai-agents/${encodeURIComponent(selected)}`;
        const data = await (await call(`${path}/settings`)).json();
        if (!current()) return;
        if (!Array.isArray(data.slots) || !Array.isArray(data.proposals) || !Number.isInteger(data.revision))
          throw new Error('Respons konfigurasi agen tidak valid.');
        aiOverviewRows.push(...[0, 1, 2].map(index => ({
          agentId: selected, name: person.name, index, slot: data.slots[index], revision: data.revision
        })));
        appendAIProposals(field('ai-proposals'), data, person.name, path);
        renderAIOverview();
      } catch (error) {
        if (current()) field('ai-overview-status').textContent = `Konfigurasi agen tidak dapat dimuat: ${error.message}`;
      }
    });
    for (const id of ['ai-filter-slot', 'ai-filter-provider']) field(id).addEventListener('change', renderAIOverview);
  }
  async function loadAIRoster() {
    const stamp = revision, ticket = ++aiRosterTicket;
    const current = () => stamp === revision && ticket === aiRosterTicket && settingsPage === 'ai';
    if (aiOverviewAvailable) {
      aiOverviewTicket++; aiOverviewRows = [];
      aiOverviewEditing = false;
      for (const id of ['ai-filter-agent', 'ai-filter-slot', 'ai-filter-provider']) field(id).disabled = false;
      field('ai-overview-rows').replaceChildren();
      field('ai-overview-status').textContent = 'Memuat daftar agen AI...';
    }
    aiRosterRevision = null;
    field('ai-roster-submit').disabled = true;
    field('ai-roster-choices').replaceChildren();
    const groupDetails = field('ai-roster-group-details'), groupList = field('ai-roster-group-list');
    if (groupDetails) groupDetails.hidden = true;
    if (groupList) groupList.replaceChildren();
    field('ai-roster-proposals').replaceChildren();
    field('ai-roster-info').textContent = 'Memuat daftar agen AI...';
    try {
      const data = await (await call('/api/admin/ai-roster')).json();
      if (!current()) return false;
      if (data.agent_ids.some(id => !state.agents.some(person => person.id === id)))
        throw new Error('Akun dalam daftar tidak tersedia di katalog agen; muat ulang Settings.');
      aiRosterRevision = data.revision;
      aiRosterActive = data.agent_ids.slice();
      aiPendingModels = data.pending_models && typeof data.pending_models === 'object' ? data.pending_models : {};
      renderAIAgents();
      await loadAIOverview();
      if (!current()) return false;
      const candidates = state.agents.filter(item => data.agent_ids.includes(item.id) || !item.suspended && item.groups?.length);
      // Groups every approved AI agent serves; extra non-brand groups such as cs/general are not relevant here.
      const activeGroups = data.agent_ids.map(id => state.agents.find(person => person.id === id)?.groups || []);
      const shared = activeGroups.length
        ? activeGroups.reduce((common, groups) => common.filter(group => groups.includes(group))).join(', ') : '';
      const sharedGroups = shared ? shared.split(', ') : [];
      const active = data.agent_ids.map(id => state.agents.find(person => person.id === id)?.name).filter(Boolean);
      const waiting = Object.keys(aiPendingModels).map(id => state.agents.find(person => person.id === id)?.name).filter(Boolean);
      field('ai-roster-info').textContent = `Keluarga ${data.family} · versi ${data.revision} · aktif: ${active.join(', ') || '-'}`
        + (shared ? ` · grup: ${shared}` : '')
        + (waiting.length ? ` · usulan model menunggu: ${waiting.join(', ')}` : '');
      const choices = field('ai-roster-choices');
      choices.replaceChildren();
      for (const person of candidates) {
        const label = ChatUI.element('label', 'checkbox-label');
        const input = ChatUI.element('input');
        input.type = 'checkbox'; input.value = person.id; input.checked = data.agent_ids.includes(person.id);
        const missing = sharedGroups.filter(group => !person.groups?.includes(group));
        const detail = person.suspended || !person.groups?.length ? ' · tidak tersedia; hapus dari usulan'
          : !sharedGroups.length ? ` · ${person.groups.join(', ')}`
            : missing.length ? ` · tanpa grup ${missing.join(', ')}` : '';
        const compactDetail = groupDetails && groupList && !person.suspended && person.groups?.length && detail;
        if (compactDetail) {
          groupList.append(ChatUI.element('p', '', `${person.name}${detail}`));
          groupDetails.hidden = false;
        }
        const ai = person.is_ai || data.agent_ids.includes(person.id) ? ' · AI' : '';
        label.append(input, document.createTextNode(` ${person.name}${person.is_owner ? ' (Owner)' : ''}${ai}`
          + (compactDetail ? (missing.length ? ' · grup kurang' : ' · lihat grup') : detail)));
        choices.append(label);
      }
      const list = field('ai-roster-proposals');
      list.replaceChildren();
      for (const proposal of data.proposals) {
        const row = ChatUI.element('article', 'settings-card');
        row.append(ChatUI.element('strong', '', `${proposal.status} · diajukan oleh ${proposal.author_name}`));
        for (const person of proposal.agents)
          row.append(ChatUI.element('p', '', `${person.name} · ${person.groups.join(', ')}`));
        if (data.is_owner && proposal.status === 'pending') {
          for (const [decision, label] of [['approve', 'Setujui daftar'], ['reject', 'Tolak']]) {
            const button = ChatUI.element('button', '', label);
            button.type = 'button';
            button.addEventListener('click', () => reviewAIRoster(proposal.id, decision, button));
            row.append(button);
          }
        }
        list.append(row);
      }
      return true;
    } catch (error) {
      if (current()) {
        field('ai-roster-info').textContent = `Daftar agen AI tidak dapat diperiksa: ${error.message}`;
        if (aiOverviewAvailable)
          field('ai-overview-status').textContent = `Daftar agen AI tidak dapat dimuat: ${error.message}`;
        feedback('error').textContent = error.message;
      }
      return false;
    } finally {
      if (current()) field('ai-roster-submit').disabled = aiRosterRevision === null;
    }
  }
  async function reviewAIRoster(id, decision, button) {
    const stamp = revision, ticket = aiRosterTicket;
    button.disabled = true;
    try {
      await call(`/api/admin/ai-roster/proposals/${encodeURIComponent(id)}/review`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({decision})
      });
      if (stamp !== revision || ticket !== aiRosterTicket || settingsPage !== 'ai') return;
      const loaded = await loadAIRoster();
      if (stamp === revision && settingsPage === 'ai')
        feedback('status').textContent = (decision === 'approve' ? 'Daftar disetujui.' : 'Daftar ditolak.')
          + (loaded ? '' : ' Gagal memuat ulang daftar.');
    } catch (error) {
      if (stamp === revision && ticket === aiRosterTicket && settingsPage === 'ai') feedback('error').textContent = error.message;
    } finally { button.disabled = false; }
  }
  function selectAIAgent() {
      try { sessionStorage.setItem(aiAgentKey, field('ai-agent').value); } catch { /* selection memory is optional */ }
      for (const n of [1, 2, 3]) {
        field(`ai-key-${n}`).value = '';
        field(`ai-model-${n}`).value = '';
      }
      if (!inlineAI()) field('ai-proposals').replaceChildren();
      loadAI();
  }
  if (aiRosterAvailable) {
    field('ai-agent').addEventListener('change', selectAIAgent);
    field('ai-roster-form').addEventListener('submit', async event => {
      event.preventDefault();
      if (aiRosterRevision === null) return;
      const stamp = revision, ticket = aiRosterTicket;
      const selected = Array.from(field('ai-roster-choices').querySelectorAll('input:checked'), input => input.value);
      const agentIds = [...aiRosterActive.filter(id => selected.includes(id)),
        ...selected.filter(id => !aiRosterActive.includes(id))];
      field('ai-roster-submit').disabled = true;
      try {
        await call('/api/admin/ai-roster/proposals', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({base_revision: aiRosterRevision, agent_ids: agentIds})
        });
        if (stamp !== revision || ticket !== aiRosterTicket || settingsPage !== 'ai') return;
        const loaded = await loadAIRoster();
        if (stamp === revision && settingsPage === 'ai')
          feedback('status').textContent = 'Usulan daftar menunggu persetujuan owner.'
            + (loaded ? '' : ' Gagal memuat ulang daftar.');
      } catch (error) {
        if (stamp === revision && ticket === aiRosterTicket && settingsPage === 'ai') feedback('error').textContent = error.message;
      } finally {
        if (stamp === revision && ticket === aiRosterTicket && settingsPage === 'ai')
          field('ai-roster-submit').disabled = aiRosterRevision === null;
      }
    });
  }
  async function loadAI({preserveDraft = false} = {}) {
    const stamp = revision, ticket = ++aiTicket, path = aiPath();
    syncQwenOption();
    clearAIModels();
    const current = () => stamp === revision && ticket === aiTicket && settingsPage === 'ai';
    aiRevision = null;
    field('ai-submit').disabled = true;
    field('ai-active-info').textContent = 'Memuat konfigurasi AI...';
    if (!inlineAI()) field('ai-proposals').replaceChildren();
    try {
      if (state?.ai_vault_enabled && aiVaultAvailable && !await loadAIVault()) {
        if (!current()) return false;
        throw new Error('Vault AI tidak dapat dimuat; konfigurasi tidak dapat diedit.');
      }
      if (!current()) return false;
      if (state?.multi_ai_enabled && aiRosterAvailable && state.agents.filter(person => person.is_owner).length !== 1)
        throw new Error('Owner Setup AI tidak ditemukan; muat ulang konfigurasi.');
      const data = await (await call(path + (path.endsWith('/ai-settings') ? '' : '/settings'))).json();
      if (!current()) return false;
      aiRevision = data.revision;
      if (!preserveDraft) {
        aiDraftRevision = data.revision;
        for (const n of [1, 2, 3]) {
          const item = data.slots[n - 1];
          field(`ai-provider-${n}`).value = item?.provider_id && aiVault
            ? vaultProviderValue(item.provider_id) : item?.provider || (n === 1 ? 'gemini' : '');
          field(`ai-model-${n}`).value = item?.model || '';
          field(`ai-key-${n}`).value = '';
          if (aiVaultAvailable) syncVaultToken(n, item?.token_id || '');
          syncAISlot(n);
        }
        aiDraftSnapshot = aiDraftValue();
      }
      field('ai-active-info').textContent = `Keluarga ${data.family} · versi disetujui ${data.revision}. `
        + (data.slots.length ? 'Worker kompatibel memuat konfigurasi saat mulai menangani giliran berikutnya; '
          + 'status pemuatan worker belum terkonfirmasi di halaman ini.' :
          path.endsWith('/ai-settings') ? 'Belum ada konfigurasi yang disetujui; worker tetap memakai konfigurasi sebelumnya.' :
            'Belum ada konfigurasi disetujui untuk agen ini; worker belum siap menerima chat.')
        + (aiDraftRevision !== data.revision ? ' Konfigurasi berubah sejak formulir dibuka; muat ulang sebelum mengajukan.' : '');
      const agentId = state?.multi_ai_enabled && aiRosterAvailable ? field('ai-agent').value : '';
      const target = state?.agents?.find(person => agentId ? person.id === agentId : person.is_owner)?.name || 'Owner';
      if (!inlineAI()) {
        const list = field('ai-proposals');
        list.replaceChildren();
        appendAIProposals(list, data, target, path);
      }
      feedback('error').textContent = '';
      if (!state?.multi_ai_enabled || !aiRosterAvailable) loadAIOverview();
      return true;
    } catch (error) {
      if (current()) {
        aiRevision = null;
        field('ai-active-info').textContent = 'Status Setup AI tidak dapat diperiksa.';
        feedback('error').textContent = error.message;
      }
      return false;
    } finally {
      if (current()) field('ai-submit').disabled = aiRevision === null || aiDraftRevision !== aiRevision;
    }
  }
  function appendAIProposals(list, data, target, path) {
      for (const proposal of data.proposals) {
        const row = ChatUI.element('article', 'settings-card');
        row.append(ChatUI.element('strong', '', `${proposal.status} · untuk ${target} · diajukan oleh ${proposal.author_name}`));
        row.append(ChatUI.element('p', 'muted', `Berdasarkan versi ${proposal.base_revision}`));
        for (const [index, slot] of proposal.slots.entries()) {
          row.append(ChatUI.element('p', '', `${['Utama', 'Cadangan 1', 'Cadangan 2'][index]}: `
            + `${slot.provider_name || slot.provider} · ${slot.model} · `
            + (slot.token_name ? `${slot.token_name}${slot.token_suffix ? ` (••••${slot.token_suffix})` : ''}` :
              slot.token_changed ? 'token diganti' : 'token dipertahankan')
            + (slot.endpoint ? ` · ${slot.endpoint}` : '')));
        }
        if (data.is_owner && proposal.status === 'pending') {
          for (const [decision, label] of [['approve', 'Uji dan setujui'], ['reject', 'Tolak']]) {
            const button = ChatUI.element('button', '', label);
            button.type = 'button';
            button.addEventListener('click', () => reviewAI(proposal.id, decision, button, path));
            row.append(button);
          }
        }
        list.append(row);
      }
  }
  async function reviewAI(id, decision, button, path = aiPath()) {
    const inline = inlineAI(), stamp = revision, ticket = inline ? aiOverviewTicket : aiTicket;
    const current = () => stamp === revision && ticket === (inline ? aiOverviewTicket : aiTicket) && settingsPage === 'ai';
    button.disabled = true;
    try {
      const reviewPath = path.endsWith('/ai-settings') ? path : '/api/admin/ai-agents';
      await call(`${reviewPath}/proposals/${encodeURIComponent(id)}/review`, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({decision})
      });
      if (!current()) return;
      const loaded = inline
        ? (state?.multi_ai_enabled && aiRosterAvailable ? await loadAIRoster() : await loadAIOverview())
        : await loadAI({preserveDraft: true});
      if (!inline && state?.multi_ai_enabled && aiRosterAvailable) loadAIRoster();
      if (stamp === revision && settingsPage === 'ai')
        feedback('status').textContent = (decision === 'approve' ? 'Usulan disetujui.' : 'Usulan ditolak.')
          + (loaded ? '' : ' Gagal memuat ulang; perbarui halaman sebelum melanjutkan.');
    } catch (error) {
      if (current()) feedback('error').textContent = error.message;
    } finally { button.disabled = false; }
  }
  if (aiAvailable) field('ai-reload').addEventListener('click', () => {
    if (state?.multi_ai_enabled && aiRosterAvailable) loadAIRoster();
    loadAI();
  });
  for (const n of [1, 2, 3]) {
    const list = field(`ai-model-list-${n}`), button = field(`ai-model-load-${n}`),
      status = field(`ai-model-status-${n}`), provider = field(`ai-provider-${n}`),
      picker = field(`ai-model-picker-${n}`), input = field(`ai-model-${n}`);
    if (!aiAvailable || !list || !button || !status) continue;
    const clearPicker = () => {
      if (!picker) return;
      picker.replaceChildren(new Option('Muat daftar model terlebih dahulu', ''));
      picker.disabled = true;
    };
    if (picker) {
      picker.addEventListener('change', () => { if (picker.value) input.value = picker.value; });
      input.addEventListener('input', () => { picker.value = ''; });
    }
    provider.addEventListener('change', () => {
      syncAISlot(n);
      if (aiVaultAvailable && state?.ai_vault_enabled) syncVaultToken(n);
      aiModelTickets[n]++; list.replaceChildren(); clearPicker(); status.textContent = ''; button.disabled = false;
    });
    if (aiVaultAvailable) field(`ai-token-${n}`).addEventListener('change', () => {
      aiModelTickets[n]++; list.replaceChildren(); clearPicker(); status.textContent = ''; button.disabled = false;
    });
    button.addEventListener('click', async () => {
      const selected = provider.value, token = selectedVaultToken(n);
      const protocol = token?.protocol || selected;
      const ticket = ++aiModelTickets[n], stamp = revision, pageTicket = aiTicket;
      list.replaceChildren(); clearPicker();
      if (!selected) { status.textContent = 'Pilih provider terlebih dahulu.'; return; }
      if (selected.startsWith('vault:') && !token) { status.textContent = 'Pilih token untuk provider ini.'; return; }
      button.disabled = true; status.textContent = 'Memuat model...';
      const current = () => ticket === aiModelTickets[n] && stamp === revision &&
        pageTicket === aiTicket && settingsPage === 'ai' && provider.value === selected;
      try {
        const data = await (await call(`${aiPath()}/models`, {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({slot: n, provider: protocol,
            key: token ? '' : field(`ai-key-${n}`).value.trim(), ...(token ? {token_id: token.id} : {})})
        })).json();
        if (!current()) return;
        if (data.provider !== protocol || !Array.isArray(data.models) ||
            data.models.some(model => typeof model !== 'string')) throw new Error('Daftar model tidak valid.');
        const inUse = new Map();
        for (const item of Array.isArray(data.in_use) ? data.in_use : []) {
          if (typeof item?.model !== 'string' || typeof item?.label !== 'string') continue;
          inUse.set(item.model, [...(inUse.get(item.model) || []), item.label]);
        }
        const models = [...inUse.keys()].filter(model => !data.models.includes(model)).concat(data.models)
          .sort((a, b) => Number(inUse.has(b)) - Number(inUse.has(a)));
        const option = model => new Option(inUse.has(model) ? `★ ${model} — dipakai: ${inUse.get(model).join(', ')}` : model, model);
        list.replaceChildren(...models.map(option));
        if (picker) {
          picker.replaceChildren(new Option('Pilih model', ''), ...models.map(option));
          picker.disabled = !models.length;
        }
        status.textContent = models.length ? `${data.models.length} model tersedia`
          + (inUse.size ? '; ★ = sedang dipakai AI' : '') + '; pilih atau ketik nama model.' : 'Provider tidak mengembalikan model.';
      } catch (error) {
        if (current()) status.textContent = error.message;
      } finally {
        if (current()) button.disabled = false;
      }
    });
  }
  if (aiAvailable) field('ai-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (aiDraftRevision === null || aiDraftRevision !== aiRevision) {
      feedback('error').textContent = 'Konfigurasi sudah berubah; muat ulang halaman.';
      return;
    }
    const slots = [];
    for (const n of [1, 2, 3]) {
      const provider = field(`ai-provider-${n}`).value;
      if (!provider) continue;
      if (slots.length !== n - 1) {
        feedback('error').textContent = 'Isi slot cadangan secara berurutan.';
        return;
      }
      const token = selectedVaultToken(n);
      if (provider.startsWith('vault:') && !token) {
        feedback('error').textContent = `Pilih token untuk provider pada slot ${n}.`;
        return;
      }
      slots.push(token ? {provider: token.protocol, model: field(`ai-model-${n}`).value.trim(), token_id: token.id}
        : {provider, model: field(`ai-model-${n}`).value.trim(), key: field(`ai-key-${n}`).value});
    }
    const stamp = revision, ticket = aiTicket, baseRevision = aiDraftRevision, path = aiPath();
    for (const n of [1, 2, 3]) field(`ai-key-${n}`).value = '';
    field('ai-submit').disabled = true;
    feedback('status').textContent = 'Menguji provider dan model...';
    try {
      await call(`${path}/proposals`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({base_revision: baseRevision, slots})
      });
      if (stamp !== revision || ticket !== aiTicket || settingsPage !== 'ai') return;
      const loaded = await loadAI();
      if (state?.multi_ai_enabled && aiRosterAvailable) loadAIRoster();
      if (stamp === revision && settingsPage === 'ai')
        feedback('status').textContent = 'Usulan menunggu persetujuan owner.'
          + (loaded ? '' : ' Gagal memuat ulang; perbarui halaman sebelum melanjutkan.');
    } catch (error) {
      if (stamp === revision && ticket === aiTicket && settingsPage === 'ai')
        feedback('error').textContent = `${error.message} Masukkan kembali token yang ingin diganti.`;
    } finally {
      if (stamp === revision && settingsPage === 'ai')
        field('ai-submit').disabled = aiRevision === null || aiDraftRevision !== aiRevision;
    }
  });
  if (knowledgeAvailable) field('knowledge-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (knowledgeRevision === null) {
      feedback('error').textContent = 'Muat panduan aktif sebelum mengajukan.';
      return;
    }
    const stamp = revision, button = field('knowledge-submit');
    button.disabled = true;
    if (knowledgeEditAvailable) field('knowledge-cancel').disabled = true;
    try {
      const path = state?.knowledge_document_enabled ? '/api/admin/knowledge/document' : '/api/admin/knowledge';
      await call(`${path}/proposals`, {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({content: field('knowledge-content').value,
          base_revision: knowledgeEditing ? knowledgeDraftRevision : knowledgeRevision})
      });
      if (stamp !== revision || settingsPage !== 'knowledge') return;
      const loaded = await loadKnowledge({preserveDraft: true});
      if (stamp === revision && settingsPage === 'knowledge') {
        if (loaded && knowledgeEditing) {
          knowledgeDraftRevision = null;
          showKnowledgeEditor(false);
        }
        feedback('status').textContent = 'Usulan menunggu persetujuan owner.'
          + (loaded ? '' : ' Gagal memuat ulang; perbarui halaman sebelum melanjutkan.');
      }
    } catch (error) {
      if (stamp === revision && settingsPage === 'knowledge') feedback('error').textContent = error.message;
    } finally {
      if (stamp === revision) {
        button.disabled = knowledgeRevision === null;
        if (knowledgeEditAvailable) field('knowledge-cancel').disabled = false;
      }
    }
  });
  field('tags-group').addEventListener('change', () => { cancelDeleteTag(); loadTags(); });
  field('tags-create-form').addEventListener('submit', event => {
    event.preventDefault();
    const name = field('tags-name').value;
    return mutateTags('', 'POST', {name}, () => { if (field('tags-name').value === name) field('tags-name').value = ''; });
  });
  field('tags-remind').addEventListener('change', () => mutateTags('/policy', 'PUT', {remind: field('tags-remind').checked}));
  for (const column of ['name', 'author', 'created_at']) field(`tags-sort-${column}`).addEventListener('click', () => {
    tagDirection = tagSort === column ? -tagDirection : 1; tagSort = column; renderTags();
  });
  field('cancel-delete-tag').addEventListener('click', cancelDeleteTag);
  field('delete-tag-dialog').addEventListener('cancel', event => { event.preventDefault(); cancelDeleteTag(); });
  field('confirm-delete-tag').addEventListener('click', () => {
    if (deleteTag?.group === field('tags-group').value) {
      return mutateTags(`/${encodeURIComponent(deleteTag.tag)}`, 'DELETE', null, cancelDeleteTag);
    }
  });
  if (officeAvailable) {
    field('office-create').addEventListener('click', async () => {
      if (!state?.office_enrollment || field('office-create').disabled) return;
      clearOffice();
      const ticket = officeTicket, started = Date.now();
      field('office-create').disabled = true;
      field('office-feedback').textContent = 'Membuat kode...';
      try {
        const {code} = await (await call('/api/admin/office-panel/pairing', {method: 'POST'})).json();
        if (ticket !== officeTicket) return;
        if (typeof code !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(code)) throw new Error('Respons kode tidak valid.');
        field('office-code').value = code;
        field('office-result').hidden = false;
        field('office-feedback').textContent = 'Kode siap disalin.';
        officeTimer = setTimeout(() => {
          clearOffice();
          field('office-feedback').textContent = 'Kode tidak lagi ditampilkan. Buat kode baru bila diperlukan.';
        }, Math.max(0, 600_000 - (Date.now() - started)));
      } catch (error) {
        if (ticket === officeTicket) field('office-feedback').textContent = error.message;
      } finally {
        if (ticket === officeTicket) field('office-create').disabled = false;
      }
    });
    field('office-copy').addEventListener('click', async () => {
      const input = field('office-code'), ticket = officeTicket;
      if (!input.value) return;
      try {
        await navigator.clipboard.writeText(input.value);
        if (ticket === officeTicket) field('office-feedback').textContent = 'Kode disalin.';
      } catch {
        if (ticket !== officeTicket) return;
        input.select();
        field('office-feedback').textContent = 'Salin otomatis tidak tersedia. Salin kode yang disorot secara manual.';
      }
    });
  }
  field('chatpage-group').addEventListener('change', renderChatPages);
  field('settings-nav-responses').addEventListener('click', () => field('nav-automate').click());
  for (const id of ['access-restricted', 'access-unrestricted']) field(id).addEventListener('change', accessMode);
  field('access-ips').addEventListener('input', accessMode);
  field('access-add-ip').addEventListener('click', () => {
    const address = state?.access_restrictions?.current_ip;
    if (!address) { feedback('error').textContent = 'IP saat ini belum tersedia. Buka kembali Settings.'; return; }
    const ips = field('access-ips').value.split('\n').map(value => value.trim()).filter(Boolean);
    if (!ips.includes(address)) ips.push(address);
    field('access-ips').value = ips.join('\n');
    accessMode();
  });
  field('access-form').addEventListener('submit', async event => {
    event.preventDefault();
    const config = state?.access_restrictions, button = field('save-access'), stamp = revision;
    if (!config?.configured || button.disabled) {
      feedback('error').textContent = 'Sinkronisasi belum siap atau penyimpanan sedang berjalan.'; return;
    }
    const content = field('settings-content'); content.inert = true; button.disabled = true;
    content.setAttribute('aria-busy', 'true');
    try {
      const response = await call('/api/admin/access-restrictions', {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({enabled: field('access-restricted').checked,
          ips: field('access-ips').value.split('\n').map(value => value.trim()).filter(Boolean),
          revision: config.revision})
      });
      const saved = await response.json();
      if (stamp !== revision) return;
      state.access_restrictions = saved; renderAccess(saved);
      feedback('error').textContent = ''; feedback('status').textContent = 'Pembatasan akses tersimpan dan sudah tersinkron ke Cloudflare.';
    } catch (error) {
      if (stamp === revision) { feedback('status').textContent = ''; feedback('error').textContent = error.message; }
    } finally {
      if (stamp === revision) { content.inert = false; content.removeAttribute('aria-busy'); button.disabled = false; }
    }
  });
  const timeoutName = key => key.replace('-', '_');
  function syncTimeoutInputs() {
    for (const key of timeoutKeys) field(`timeouts-${key}-minutes`).disabled = !field(`timeouts-${key}-enabled`).checked;
  }
  function renderTimeouts(config) {
    if (!timeoutsAvailable) return;
    for (const key of timeoutKeys) {
      field(`timeouts-${key}-enabled`).checked = !!config?.[`${timeoutName(key)}_enabled`];
      field(`timeouts-${key}-minutes`).value = config?.[`${timeoutName(key)}_minutes`] ?? '';
    }
    syncTimeoutInputs();
    const ready = config?.available === true;
    field('save-timeouts').disabled = !ready;
    field('timeouts-status').textContent = ready ? '' :
      'Database belum dimigrasikan untuk pengaturan ini; nilai default 1/10/60 menit sedang berlaku.';
  }
  if (timeoutsAvailable) {
    for (const key of timeoutKeys) field(`timeouts-${key}-enabled`).addEventListener('change', syncTimeoutInputs);
    field('discard-timeouts').addEventListener('click', () => {
      renderTimeouts(state?.timeouts); feedback('error').textContent = ''; feedback('status').textContent = '';
    });
    field('timeouts-form').addEventListener('submit', event => {
      event.preventDefault();
      const body = {};
      for (const key of timeoutKeys) {
        const minutes = field(`timeouts-${key}-minutes`);
        if (!minutes.disabled && !minutes.reportValidity()) return;
        body[`${timeoutName(key)}_enabled`] = field(`timeouts-${key}-enabled`).checked;
        body[`${timeoutName(key)}_minutes`] = Number(minutes.value) ||
          state?.timeouts?.[`${timeoutName(key)}_minutes`] || 1;
      }
      if (body.inactive_enabled && body.close_enabled && body.close_minutes <= body.inactive_minutes) {
        feedback('error').textContent = 'Batas tutup chat harus lebih lama dari batas inactive.'; return;
      }
      return save(event.currentTarget, '/api/admin/timeouts', body);
    });
  }
  field('new-group').addEventListener('click', () => editGroup(null));
  field('group-logo-file').addEventListener('change', () => {
    const file = field('group-logo-file').files?.[0];
    if (!file) return;
    if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type) || file.size > 5 * 1024 * 1024) {
      field('group-logo-file').value = '';
      feedback('error').textContent = 'Pilih logo PNG, JPG, atau WebP maksimal 5 MB.';
      return;
    }
    feedback('error').textContent = '';
    if (groupLogoPreviewUrl) URL.revokeObjectURL(groupLogoPreviewUrl);
    groupLogoPreviewUrl = URL.createObjectURL(file);
    field('group-logo-preview').src = groupLogoPreviewUrl;
    field('group-logo-preview').hidden = false;
    field('group-logo-status').textContent = 'Preview lokal; belum tersimpan.';
  });
  async function saveGroupLogo(remove = false) {
    const id = editingGroupId, file = field('group-logo-file').files?.[0];
    if (!id || account?.role !== 'admin') {
      feedback('error').textContent = 'Pilih grup tersimpan sebagai admin terlebih dahulu.';
      return;
    }
    if (!remove && !file) {
      feedback('error').textContent = 'Pilih file logo terlebih dahulu.';
      return;
    }
    const button = field(remove ? 'remove-group-logo' : 'save-group-logo');
    const stamp = revision;
    button.disabled = true; field('group-logo-form').setAttribute('aria-busy', 'true');
    try {
      const options = remove ? {method: 'DELETE'} : {
        method: 'PUT', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({photo: await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onerror = () => reject(new Error('File logo tidak dapat dibaca.'));
          reader.onload = () => {
            const result = String(reader.result || ''), comma = result.indexOf(',');
            if (comma < 0) reject(new Error('Format file logo tidak valid.'));
            else resolve(result.slice(comma + 1));
          };
          reader.readAsDataURL(file);
        })})
      };
      await call(`/api/admin/groups/${encodeURIComponent(id)}/logo`, options);
      if (stamp !== revision) return;
      await load(() => stamp === revision);
      if (stamp === revision) {
        accountChanged?.(false);
        feedback('status').textContent = remove ?
          'Logo khusus dihapus; logo bawaan dipakai jika tersedia.' : 'Logo brand berhasil disimpan.';
      }
    } catch (error) {
      if (stamp === revision) feedback('error').textContent = error.message;
    } finally {
      if (stamp === revision) {
        button.disabled = false;
        field('group-logo-form').removeAttribute('aria-busy');
      }
    }
  }
  field('group-logo-form').addEventListener('submit', event => {
    event.preventDefault(); saveGroupLogo();
  });
  field('remove-group-logo').addEventListener('click', () => saveGroupLogo(true));
  field('canned-group').addEventListener('change', renderCanned);
  field('canned-search').addEventListener('input', () => { if (state) renderCanned(); });
  for (const selected of ['all', 'shared']) field(`canned-${selected}`).addEventListener('click', () => {
    for (const name of ['all', 'shared']) {
      field(`canned-${name}`).classList.toggle('selected', name === selected);
      field(`canned-${name}`).setAttribute('aria-pressed', String(name === selected));
    }
    if (state) renderCanned();
  });
  field('new-canned').addEventListener('click', () => editCanned(null));
  for (const id of ['cancel-canned', 'canned-back', 'canned-responses-menu']) field(id).addEventListener('click', leaveCanned);
  field('canned-form').addEventListener('submit', event => {
    event.preventDefault();
    if (!state || field('save-canned').disabled) {
      feedback('error').textContent = 'Tunggu pemuatan atau penyimpanan template selesai.'; return;
    }
    const group = field('canned-editor-group').value, shortcut = field('canned-shortcut').value;
    const text = field('canned-text').value;
    const ticket = editorTicket;
    if (!field('canned-shortcut').readOnly && state.canned_responses.some(item => item.group_id === group && item.shortcut === shortcut)) {
      feedback('error').textContent = 'Shortcut sudah tersimpan di grup ini. Pilih template tersebut untuk mengeditnya.'; return;
    }
    return save(event.currentTarget, `/api/admin/canned-responses/${encodeURIComponent(group)}/${encodeURIComponent(shortcut)}`,
      {text}, () => {
        if (ticket === editorTicket && field('canned-editor-group').value === group &&
            field('canned-shortcut').value === shortcut && field('canned-text').value === text) {
          field('canned-group').value = group; field('canned-search').value = ''; leaveCanned();
        }
      });
  });
  field('cancel-delete-canned').addEventListener('click', cancelDeleteCanned);
  field('delete-canned-dialog').addEventListener('cancel', () => { deleteCanned = null; });
  field('delete-canned-form').addEventListener('submit', event => {
    event.preventDefault();
    if (!deleteCanned || deleteCanned.stamp !== revision || field('confirm-delete-canned').disabled) {
      field('delete-canned-error').textContent = 'Konfirmasi sudah tidak berlaku. Buka kembali template.'; return;
    }
    const context = deleteCanned;
    return save(event.currentTarget, `/api/admin/canned-responses/${encodeURIComponent(context.group)}/${encodeURIComponent(context.shortcut)}`,
      undefined, () => {
        if (deleteCanned === context) cancelDeleteCanned();
        feedback('status').textContent = 'Template berhasil dihapus.';
      }, 'DELETE');
  });
  field('group-form').addEventListener('submit', event => {
    event.preventDefault(); const id = field('group-id').value;
    const name = field('group-name').value;
    save(event.currentTarget, `/api/admin/groups/${encodeURIComponent(id)}`, {name},
      () => editGroup({id, name, logo_url: null, has_custom_logo: false}));
  });
  field('policy-agent').addEventListener('change', editPolicy);
  field('policy-form').addEventListener('submit', event => {
    event.preventDefault(); const id = field('policy-agent').value, callback = accountChanged, own = id === account?.id;
    save(event.currentTarget, `/api/admin/agents/${encodeURIComponent(id)}`,
      {groups: checked('policy-groups'), chat_limit: Number(field('policy-limit').value)}, async () => {
        if (callback) callback(own);
        if (!own) field('settings-status').textContent = 'Kebijakan disimpan. Sesi akun tujuan dicabut; login ulang diperlukan.';
        return own;
      });
  });
  field('widget-editor').addEventListener('change', () => {
    editWidget();
    if (!field('widget-editor').value) showSettingsPage('customization');
  });
  field('add-widget-field').addEventListener('click', () => {
    if (questions.length >= 20) { feedback('error').textContent = 'Maksimal 20 pertanyaan tambahan.'; return; }
    let number = 1; while (questions.some(item => item.id === `question_${number}`)) number++;
    questions.push({id: `question_${number}`, label: 'Pertanyaan baru', type: 'text', required: false, options: []});
    renderQuestions();
  });
  field('copy-widget-embed').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(field('widget-embed').value); feedback('status').textContent = 'Snippet disalin. Website belum diubah.'; }
    catch (error) { feedback('error').textContent = `Snippet belum tersalin: ${error.message}. Salin teks secara manual.`; }
  });
  field('widget-select-group').addEventListener('change', () => { field('widget-groups').hidden = !field('widget-select-group').checked; });
  field('widget-form').addEventListener('submit', event => {
    event.preventDefault();
    if (!state) { feedback('error').textContent = 'Tunggu pemuatan pengaturan selesai.'; return; }
    const invalid = event.currentTarget.querySelector(':invalid');
    if (invalid) {
      showSettingsPage(invalid.closest('[data-settings-page]').dataset.settingsPage);
      feedback('error').textContent = 'Periksa kolom yang ditandai sebelum menyimpan widget.';
      invalid.reportValidity(); invalid.focus(); return;
    }
    const id = field('widget-id').value;
    return save(event.currentTarget, `/api/admin/widgets/${encodeURIComponent(id)}`, {
      title: field('widget-name').value, greeting: field('widget-greeting').value, group_id: field('widget-group').value,
      welcome_message: field('widget-welcome-message').value,
      select_group: field('widget-select-group').checked,
      allowed_groups: field('widget-select-group').checked ? checked('widget-groups') : [],
      categories: field('widget-categories').value.split('\n').map(value => value.trim()).filter(Boolean),
      category_required: field('widget-category-required').checked, form_fields: questions,
      embed_origins: field('widget-origins').value.split('\n').map(value => value.trim()).filter(Boolean)
    }, () => { field('widget-editor').append(new Option(field('widget-name').value, id)); field('widget-editor').value = id; });
  });
  return {open, clear, leaveCanned, clearOffice, clearAI};
})();
