const Team = (() => {
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => ChatUI.element(tag, cls, text);
  const roles = {admin: 'Admin', agent: 'Agent', bot: 'Chatbot'};
  const collator = new Intl.Collator('id', {numeric: true, sensitivity: 'base'});
  const cache = new Map();
  let people = [], user = null, navigate = null, active = false, tab = 'agents', selected = null;
  let passwordTarget = null, passwordEpoch = 0, passwordSending = false;
  let roleTarget = null, roleEpoch = 0, roleSending = false;
  let profileTarget = null, suspensionTarget = null, loginResetTarget = null, accountEpoch = 0, accountSending = false;
  let groupTarget = null, groupEpoch = 0, groupSending = false, groupChecked = new Set();
  let createAgentEpoch = 0, createAgentSending = false, createAgentGroups = new Set();
  let sort = 'status', direction = 1, allGroups = false, signature = '', groupSignature = '';
  const visibleGroups = person => person.groups.filter(id => user.visible_groups.includes(id));
  const groupName = id => user.group_catalog.find(group => group.id === id)?.name || id;
  const status = person => person.suspended ? 'Suspended' : !person.online ? 'Offline' : person.accepting ? 'Accepting chats' : 'Not accepting chats';
  const statusOrder = person => !person.online ? 2 : person.accepting ? 0 : 1;
  const roleLabel = person => [roles[person.role], person.is_owner ? 'Owner' : '', person.is_ai || person.ai_roster ? 'AI' : '']
    .filter(Boolean).join(' \u00b7 ');
  const aiMember = person => person.role === 'bot' || person.is_ai || person.ai_roster;
  const selectedPerson = () => tab === 'groups' ? null : people.find(person => person.id === selected);
  const canResetPassword = person => user.role === 'admin' && person &&
    ['agent', 'admin'].includes(person.role) && person.id !== user.id;
  const canResetLogin = person => user.role === 'admin' && person && ['agent', 'admin'].includes(person.role);
  const statusValue = person => !person.online ? 'logged_out' : person.accepting ? 'accepting' : 'not_accepting';
  const statusLabels = {accepting: 'Accepting chats', not_accepting: 'Not accepting chats', logged_out: 'Offline'};
  const canSetStatus = person => user.role === 'admin' && !person.suspended &&
    (person.ai_roster ? people.some(owner => owner.id === user.id && owner.is_owner) :
      ['agent', 'admin'].includes(person.role) && !person.is_ai);
  const statusSending = new Set();
  function positionStatusMenu(summary, menu) {
    const anchor = summary.getBoundingClientRect();
    const top = anchor.bottom + menu.offsetHeight + 6 <= window.innerHeight ? anchor.bottom + 6 :
      Math.max(4, anchor.top - menu.offsetHeight - 6);
    menu.style.top = `${top}px`;
    menu.style.left = `${Math.max(4, Math.min(anchor.left, window.innerWidth - menu.offsetWidth - 4))}px`;
  }
  function info(title, message) {
    $('team-info-title').textContent = title;
    $('team-info-message').textContent = `Belum tersedia. ${message}`;
    $('team-actions').open = false; $('team-info-dialog').showModal();
  }
  function button(text, callback, cls = 'team-name-button') {
    const node = el('button', cls, text); node.type = 'button'; node.addEventListener('click', callback); return node;
  }
  function select(id) {
    selected = id; allGroups = false; $('team-actions').open = false; $('team-group-disclosure').open = true;
    $('team-detail-body').scrollTop = 0; renderList(); renderDetails();
  }
  function items() {
    const query = $('team-search').value.trim().toLocaleLowerCase('id');
    let rows = tab === 'groups' ? user.group_catalog.filter(group => user.visible_groups.includes(group.id)).map(group => ({...group, role: '', groups: [],
      members: people.filter(person => visibleGroups(person).includes(group.id))})) :
      people.filter(person => tab === 'suspended' ? person.role !== 'bot' && person.suspended :
        !person.suspended && (tab === 'bots' ? aiMember(person) : !aiMember(person)));
    rows = rows.filter(person => [person.name, person.login_name || ''].some(name => name.toLocaleLowerCase('id').includes(query)));
    rows.sort((a, b) => {
      const compared = sort === 'status' && tab !== 'groups' ? statusOrder(a) - statusOrder(b) :
        sort === 'role' ? tab === 'groups' ? a.members.length - b.members.length : collator.compare(roles[a.role], roles[b.role]) :
          collator.compare(a.name, b.name);
      return compared * direction || collator.compare(a.name, b.name) || collator.compare(a.id, b.id);
    });
    return rows;
  }
  function renderList() {
    if (!active) return;
    const suspended = tab === 'suspended', groups = tab === 'groups';
    $('team-toolbar').hidden = false;
    $('team-table').hidden = false;
    $('team-status-heading').hidden = groups;
    $('team-acc-heading').hidden = groups;
    $('team-sort-role').textContent = groups ? 'Members' : 'Role';
    for (const key of ['status', 'name', 'role']) {
      const label = key === 'role' && groups ? 'Members' : {status: 'Status', name: 'Name', role: 'Role'}[key];
      $(`team-sort-${key}`).textContent = label + (key === sort ? direction === 1 ? ' \u2191' : ' \u2193' : '');
      $(`team-sort-${key}`).parentElement.setAttribute('aria-sort', key === sort ? direction === 1 ? 'ascending' : 'descending' : 'none');
    }
    $('team-invite').hidden = tab !== 'agents' || user.role !== 'admin';
    $('team-invite-row').hidden = tab !== 'agents' || user.role !== 'admin';
    $('team-add-bot').hidden = true;
    $('team-new-group').hidden = !groups || user.role !== 'admin';
    $('team-invite-settings').hidden = true;
    $('team-search').placeholder = groups ? 'Search group' : tab === 'bots' ? 'Search AI' : 'Search agent';
    $('team-search').setAttribute('aria-label', $('team-search').placeholder);
    const rows = items();
    $('team-total').textContent = `${suspended ? 'Suspended agents' : groups ? 'Groups' : 'Active'} (${rows.length})`;
    $('team-scope-note').textContent = suspended ? 'Akun disuspend tidak dapat login atau menerima chat. Unsuspend tidak otomatis mengaktifkan penerimaan chat.' : groups ? 'Grup yang boleh diakses oleh akun Anda. Jumlah anggota hanya mencakup agen yang terlihat pada akun ini.' :
      'Active berarti akun terdaftar, bukan semuanya sedang online. Online mengikuti heartbeat dashboard atau worker AI. Owner dapat mengatur ACC roster AI; Off hanya menghentikan chat baru, bukan worker atau chat berjalan.';
    $('team-empty').hidden = rows.length !== 0;
    $('team-empty').textContent = suspended && !rows.length ? 'Tidak ada agen disuspend dalam akses Anda.' :
      $('team-search').value.trim() ? 'No matching results.' : groups ? 'No groups available.' : tab === 'bots' ? 'No AI agents available.' : 'No agents available.';
    const nodes = [];
    for (const person of rows) {
      const key = `${groups ? 'group' : 'agent'}:${person.id}`;
      let record = cache.get(key);
      if (!record) {
        const row = el('tr', ''), avatarCell = el('td', 'team-status-cell');
        const avatar = el('span', 'avatar team-avatar'), dot = el('span', 'team-status-dot');
        dot.setAttribute('role', 'img');
        avatarCell.append(avatar, dot);
        const nameCell = el('td', ''), name = button('', () => select(person.id)), sub = el('span', 'team-row-sub');
        row.addEventListener('click', event => { if (event.target !== name) select(person.id); });
        if (groups) row.addEventListener('dblclick', () => openGroup(person.id));
        nameCell.append(name, sub);
        const roleCell = el('td', ''), role = el('span', 'team-role'); roleCell.append(role);
        const accCell = el('td', ''), accText = el('span', 'team-acc-text');
        const acc = el('details', 'team-acc-menu'), summary = el('summary', 'team-acc-summary');
        const summaryDot = el('span', 'team-acc-dot'), summaryText = el('span', '');
        summary.append(summaryDot, summaryText);
        const menu = el('div', 'team-acc-options');
        const options = {};
        for (const value of ['accepting', 'not_accepting', 'logged_out']) {
          const option = el('button', 'team-acc-option');
          option.type = 'button';
          option.append(el('span', `team-acc-dot ${value}`),
            el('span', '', value === 'logged_out' ? 'Log out' : statusLabels[value]));
          option.addEventListener('click', () => changeStatus(person.id, value, acc));
          menu.append(option); options[value] = option;
        }
        acc.append(summary, menu);
        acc.setAttribute('aria-label', `Status chat ${person.name}`);
        acc.addEventListener('click', event => event.stopPropagation());
        acc.addEventListener('toggle', () => {
          if (acc.open) {
            for (const other of cache.values()) if (other.acc !== acc) other.acc.open = false;
            positionStatusMenu(summary, menu);
          }
        });
        acc.addEventListener('focusout', event => {
          if (!acc.contains(event.relatedTarget)) acc.open = false;
        });
        acc.addEventListener('keydown', event => {
          if (event.key === 'Escape') { acc.open = false; summary.focus(); }
        });
        accCell.append(accText, acc);
        row.append(avatarCell, nameCell, roleCell, accCell);
        record = {row, avatarCell, avatar, dot, name, sub, role, accCell, accText, acc, summary, menu, summaryDot, summaryText, options};
        cache.set(key, record);
      }
      record.avatarCell.hidden = groups;
      ChatUI.avatar(record.avatar, person.name, !groups && person.has_photo ?
        `/api/agent/agents/${encodeURIComponent(person.id)}/photo${person.photo_version ? '?v=' + person.photo_version : ''}` : null);
      record.name.textContent = person.name + (person.id === user.id && !groups ? ' (You)' : '');
      record.name.setAttribute('aria-pressed', String(person.id === selected));
      record.row.classList.toggle('selected', person.id === selected);
      record.sub.textContent = groups ? person.id : '';
      record.sub.hidden = !groups;
      record.role.textContent = groups ? String(person.members.length) : roleLabel(person);
      record.role.className = `team-role ${person.role === 'admin' ? 'team-role-admin' : ''}`;
      record.dot.className = `team-status-dot ${!person.online ? 'offline' : person.accepting ? 'accepting' : 'not-accepting'}`;
      record.accCell.hidden = groups;
      const current = groups ? '' : statusValue(person);
      const editable = !groups && canSetStatus(person) && (person.online || person.ai_roster);
      record.acc.hidden = !editable; record.accText.hidden = editable;
      record.accText.replaceChildren(el('span', `team-acc-dot ${current}`), el('span', '', groups ? '' : status(person)));
      record.summaryDot.className = `team-acc-dot ${current}`;
      record.summaryText.textContent = statusLabels[current] || '';
      for (const option of Object.values(record.options)) option.disabled = statusSending.has(person.id);
      record.options.logged_out.hidden = Boolean(person.ai_roster);
      if (person.ai_roster && !person.online) record.options.accepting.disabled = true;
      if (!editable) record.acc.open = false;
      if (!groups) record.avatarCell.title = status(person);
      record.dot.setAttribute('aria-label', groups ? '' : status(person));
      nodes.push(record.row);
    }
    const keep = new Set(nodes), root = $('team-list');
    for (const node of [...root.children]) if (!keep.has(node)) node.remove();
    nodes.forEach((node, index) => { if (root.children[index] !== node) root.insertBefore(node, root.children[index] || null); });
    for (const [key, record] of cache) if (!record.row.isConnected) cache.delete(key);
  }
  function renderDetails() {
    const groups = tab === 'groups';
    const person = groups ? user.group_catalog.find(group => group.id === selected) : selectedPerson();
    $('team-details').hidden = !person; $('team-panel').classList.toggle('has-details', !!person);
    if (!person) return;
    $('team-detail-name').textContent = person.name + (person.id === user.id && !groups ? ' (You)' : '');
    ChatUI.avatar($('team-detail-avatar'), person.name, !groups && person.has_photo ?
      `/api/agent/agents/${encodeURIComponent(person.id)}/photo${person.photo_version ? '?v=' + person.photo_version : ''}` : null);
    $('team-detail-role').textContent = groups ? 'Group' : roleLabel(person);
    $('team-detail-role').className = `team-role ${person.role === 'admin' ? 'team-role-admin' : ''}`;
    $('team-detail-login').textContent = groups ? `Group ID: ${person.id}` : '';
    $('team-detail-login').hidden = !groups;
    $('team-actions').hidden = groups || user.role !== 'admin';
    $('team-reset-password').hidden = groups || !canResetPassword(person);
    if ($('team-reset-login')) $('team-reset-login').hidden = groups || !canResetLogin(person);
    $('team-change-role').hidden = groups || user.role !== 'admin' || person.role === 'bot';
    $('team-edit-profile').hidden = groups || user.role !== 'admin' || person.role === 'bot';
    $('team-suspend').hidden = groups || !canResetPassword(person);
    $('team-suspend').textContent = person.suspended ? 'Unsuspend agent' : 'Suspend agent';
    $('team-performance-section').hidden = groups;
    const members = groups ? people.filter(item => visibleGroups(item).includes(person.id)) : [];
    $('team-fact-limit-label').textContent = groups ? 'Members:' : 'Chat limit:';
    $('team-detail-limit').textContent = groups ? String(members.length) : `${person.chat_limit} concurrent chats`;
    for (const id of ['team-fact-status-label', 'team-detail-status', 'team-fact-online-label', 'team-detail-online', 'team-fact-chats-label', 'team-detail-chats']) $(id).hidden = groups;
    $('team-detail-status').textContent = groups ? '' : status(person);
    $('team-detail-online').textContent = groups ? '' : person.online ? 'Heartbeat dalam 60 detik terakhir' : 'Offline; waktu historis belum tersedia';
    $('team-detail-chats').textContent = groups ? '' : `${person.active_chats} / ${person.chat_limit}`;
    const groupIds = groups ? [] : visibleGroups(person);
    $('team-detail-groups-title').textContent = groups ? `Members (${members.length})` : `Groups (${groupIds.length})`;
    const nextGroups = JSON.stringify([groups, person.id, user.role,
      groupIds.map(id => [id, groupName(id), user.group_catalog.find(group => group.id === id)?.logo_url]),
      members.map(member => [member.id, member.name, member.role]), allGroups]);
    if (nextGroups !== groupSignature) {
      groupSignature = nextGroups;
      const list = $('team-detail-groups'); list.replaceChildren();
      if (groups) {
        for (const member of members) list.append(button(member.name, () => { switchTab(aiMember(member) ? 'bots' : 'agents'); select(member.id); }, 'team-group-button'));
        if (user.role === 'admin') list.append(button('Edit group', () => openGroup(person.id), 'team-button'));
      } else {
        for (const id of allGroups ? groupIds : groupIds.slice(0, 3)) {
          const entry = button(groupName(id), () => { switchTab('groups'); select(id); }, 'team-group-button');
          const icon = el('span', 'team-group-icon', groupName(id).slice(0, 1));
          const logo = user.group_catalog.find(group => group.id === id)?.logo_url;
          if (logo) {
            const image = el('img', 'team-group-logo');
            image.src = logo; image.alt = ''; image.setAttribute('aria-hidden', 'true');
            icon.replaceChildren(image);
          }
          entry.prepend(icon); list.append(entry);
        }
      }
      if (!list.children.length) list.append(el('p', 'team-note', groups ? 'No visible members.' : 'Tidak ada keanggotaan grup dalam akses Anda.'));
    }
    $('team-show-groups').hidden = groups || allGroups || groupIds.length <= 3;
    $('team-show-groups').textContent = `Show ${Math.max(0, groupIds.length - 3)} more`;
  }
  async function changeStatus(id, value, control) {
    const person = people.find(item => item.id === id);
    if (!active || !person || !canSetStatus(person) || statusSending.has(id)) return;
    control.open = false;
    if (person.ai_roster && (value === 'logged_out' || value === 'accepting' && !person.online)) return;
    if (value === statusValue(person)) return;
    if (value === 'logged_out' && !window.confirm(`Log out ${person.name}? Semua sesi browser akun ini dicabut dan penerimaan chat dimatikan.`)) {
      return;
    }
    statusSending.add(id); renderList();
    try {
      await navigate.setStatus(id, value);
    } catch (error) {
      if (!active) return;
      $('team-info-title').textContent = 'Status chat belum diubah';
      $('team-info-message').textContent = error.message;
      $('team-info-dialog').showModal();
    } finally {
      statusSending.delete(id);
      if (active) { signature = ''; renderList(); }
    }
  }
  function switchTab(next) {
    tab = next; selected = null; allGroups = false; sort = next === 'groups' ? 'name' : 'status'; direction = 1;
    $('team-search').value = ''; $('team-actions').open = false;
    for (const key of ['agents', 'bots', 'groups', 'suspended']) {
      $(`team-tab-${key}`).classList.toggle('selected', key === tab);
      $(`team-tab-${key}`).setAttribute('aria-pressed', String(key === tab));
    }
    renderList(); renderDetails();
  }
  function render(values, account) {
    people = values; user = account;
    const next = JSON.stringify([people, user.id, user.role, user.visible_groups, user.group_catalog]);
    if (!active || next === signature) return;
    signature = next; renderList(); renderDetails();
  }
  function open(account, values, callbacks) {
    user = account; people = values; navigate = callbacks; active = true; signature = ''; groupSignature = '';
    switchTab('agents'); render(values, account);
  }
  function leave() {
    active = false; navigate = null; $('team-actions').open = false;
    closeCreateAgent();
    closeGroup();
    closePassword();
    closeRole();
    closeAccount();
    if ($('team-info-dialog').open) $('team-info-dialog').close();
  }
  function closeCreateAgent() {
    if (!$('team-create-agent-dialog')) return;
    createAgentEpoch++; createAgentSending = false; createAgentGroups = new Set();
    $('team-create-agent-name').value = ''; $('team-create-agent-password').value = '';
    $('team-create-agent-confirm').value = ''; $('team-create-agent-error').textContent = '';
    $('team-create-agent-groups').replaceChildren(); $('team-create-agent-submit').disabled = false;
    $('team-create-agent-cancel').disabled = false;
    if ($('team-create-agent-dialog').open) $('team-create-agent-dialog').close();
  }
  function openCreateAgent() {
    if (!active || user.role !== 'admin' || !$('team-create-agent-dialog')) return;
    closeCreateAgent();
    const list = $('team-create-agent-groups');
    for (const group of user.group_catalog.filter(item => user.visible_groups.includes(item.id))) {
      const label = el('label', ''), box = el('input', '');
      box.type = 'checkbox'; box.value = group.id;
      box.addEventListener('change', () => {
        if (box.checked) createAgentGroups.add(group.id); else createAgentGroups.delete(group.id);
      });
      label.append(box, el('span', '', group.name)); list.append(label);
    }
    if (!list.children.length) list.append(el('p', 'team-note', 'Tidak ada grup tersedia. Buat grup terlebih dahulu.'));
    $('team-create-agent-dialog').showModal();
  }
  const groupCandidates = () => people.filter(person => ['agent', 'admin'].includes(person.role) && !aiMember(person) &&
    (!person.suspended || groupChecked.has(person.id)));
  function updateGroupSubmit() {
    $('team-group-submit').disabled = groupSending || !$('team-group-name').value.trim() || (!groupTarget && !groupChecked.size);
  }
  function renderGroupMembers() {
    const query = $('team-group-search').value.trim().toLocaleLowerCase('id');
    const rows = groupCandidates().filter(person => !query || person.name.toLocaleLowerCase('id').includes(query))
      .sort((a, b) => collator.compare(a.name, b.name));
    const list = $('team-group-members'); list.replaceChildren();
    for (const person of rows) {
      const label = el('label', ''), box = el('input', '');
      box.type = 'checkbox'; box.value = person.id; box.checked = groupChecked.has(person.id);
      box.addEventListener('change', () => {
        if (box.checked) groupChecked.add(person.id); else groupChecked.delete(person.id);
        updateGroupSubmit();
      });
      label.append(box, el('span', '', person.name), el('small', '', roles[person.role] + (person.suspended ? ' \u00b7 Suspended' : '')));
      list.append(label);
    }
    if (!rows.length) list.append(el('p', 'team-note', 'No matching agents.'));
  }
  function openGroup(id) {
    if (!active || user.role !== 'admin') return;
    const group = id ? user.group_catalog.find(item => item.id === id) : null;
    if (id && !group) return;
    closeGroup(); groupTarget = id;
    groupChecked = new Set(id ? people.filter(person => person.groups.includes(id)).map(person => person.id) : []);
    const ai = id ? people.filter(person => aiMember(person) && person.groups.includes(id)).map(person => person.name) : [];
    $('team-group-title').textContent = id ? 'Edit group' : 'Create a new group';
    $('team-group-name').value = group?.name || ''; $('team-group-search').value = '';
    $('team-group-submit').textContent = id ? 'Save changes' : 'Create';
    $('team-group-delete-section').hidden = !id;
    $('team-group-ai').hidden = !ai.length;
    $('team-group-ai').textContent = ai.length ? `Anggota AI tetap: ${ai.join(', ')}. Diatur lewat Setup AI, bukan dari menu ini.` : '';
    renderGroupMembers(); updateGroupSubmit();
    $('team-actions').open = false; $('team-group-dialog').showModal();
  }
  function closeGroup() {
    groupEpoch++; groupTarget = null; groupSending = false; groupChecked = new Set();
    $('team-group-error').textContent = ''; $('team-group-delete-error').textContent = '';
    $('team-group-submit').disabled = false; $('team-group-delete-submit').disabled = false;
    if ($('team-group-delete-dialog').open) $('team-group-delete-dialog').close();
    if ($('team-group-dialog').open) $('team-group-dialog').close();
  }
  function closePassword() {
    passwordEpoch++; passwordTarget = null; passwordSending = false;
    $('team-password-new').value = ''; $('team-password-confirm').value = '';
    $('team-password-error').textContent = ''; $('team-password-submit').disabled = false;
    if ($('team-password-dialog').open) $('team-password-dialog').close();
  }
  function closeRole() {
    roleEpoch++; roleTarget = null; roleSending = false;
    $('team-role-error').textContent = ''; $('team-role-submit').disabled = false;
    if ($('team-role-dialog').open) $('team-role-dialog').close();
  }
  function closeAccount() {
    accountEpoch++; profileTarget = null; suspensionTarget = null; loginResetTarget = null; accountSending = false;
    $('team-profile-name').value = ''; $('team-profile-photo').value = ''; $('team-profile-remove').checked = false;
    for (const kind of ['profile', 'suspension', 'login-reset']) {
      if (!$(`team-${kind}-dialog`)) continue;
      $(`team-${kind}-error`).textContent = ''; $(`team-${kind}-submit`).disabled = false;
      if ($(`team-${kind}-dialog`).open) $(`team-${kind}-dialog`).close();
    }
  }
  function clear() {
    leave(); people = []; user = null; selected = null; signature = ''; groupSignature = ''; cache.clear();
    $('team-list').replaceChildren(); $('team-detail-groups').replaceChildren();
    $('team-details').hidden = true; $('team-search').value = '';
    $('team-panel').classList.remove('has-details');
    for (const id of ['avatar', 'name', 'role', 'login', 'limit', 'status', 'online', 'chats']) $(`team-detail-${id}`).textContent = '';
    delete $('team-detail-avatar').dataset.avatarKey;
  }
  for (const key of ['agents', 'bots', 'groups', 'suspended']) $(`team-tab-${key}`).addEventListener('click', () => switchTab(key));
  const repositionStatusMenus = () => {
    for (const record of cache.values()) if (record.acc.open) positionStatusMenu(record.summary, record.menu);
  };
  document.querySelector('.team-table-scroll').addEventListener('scroll', repositionStatusMenus);
  window.addEventListener('resize', repositionStatusMenus);
  for (const key of ['status', 'name', 'role']) $(`team-sort-${key}`).addEventListener('click', () => {
    direction = sort === key ? -direction : 1; sort = key; renderList();
  });
  $('team-search').addEventListener('input', renderList);
  $('team-details-close').addEventListener('click', () => select(null));
  $('team-show-groups').addEventListener('click', () => { allGroups = true; renderDetails(); });
  $('team-info-close').addEventListener('click', () => $('team-info-dialog').close());
  $('team-invite').addEventListener('click', openCreateAgent);
  $('team-add-agent').addEventListener('click', openCreateAgent);
  $('team-add-bot').addEventListener('click', () => info('Add new chatbot', 'Builder chatbot belum tersedia. Tab Chatbots menampilkan akun lokal dengan role bot yang sudah terdaftar.'));
  $('team-create-agent-cancel')?.addEventListener('click', () => { if (!createAgentSending) closeCreateAgent(); });
  $('team-create-agent-dialog')?.addEventListener('cancel', event => {
    if (createAgentSending) event.preventDefault(); else closeCreateAgent();
  });
  $('team-create-agent-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || createAgentSending || !$('team-create-agent-dialog').open) return;
    const name = $('team-create-agent-name').value.trim(), password = $('team-create-agent-password').value;
    if (!name || name.length > 80 || password.length < 12 || password.length > 256 ||
        password !== $('team-create-agent-confirm').value || !createAgentGroups.size) {
      $('team-create-agent-error').textContent = 'Isi nama, password 12-256 karakter yang sama, dan pilih minimal satu grup.';
      return;
    }
    const stamp = createAgentEpoch, groups = [...createAgentGroups], callbacks = navigate;
    createAgentSending = true; $('team-create-agent-submit').disabled = true;
    $('team-create-agent-cancel').disabled = true; $('team-create-agent-error').textContent = '';
    try {
      await callbacks.createAgent({name, password, groups});
      if (stamp !== createAgentEpoch) return;
      closeCreateAgent();
      $('team-info-title').textContent = 'Agen berhasil dibuat';
      $('team-info-message').textContent = 'Akun dapat login dengan nama dan password yang ditetapkan. Penerimaan chat tetap Off.';
      $('team-info-dialog').showModal();
      await callbacks.refreshAgents();
    } catch (error) {
      if (stamp === createAgentEpoch) {
        const uncertain = !error.status || error.status >= 500;
        $('team-create-agent-error').textContent = uncertain ?
          `${error.message}. Hasil belum dapat dipastikan; periksa daftar agen sebelum mencoba lagi.` : error.message;
      } else if (active && $('team-info-dialog').open) {
        $('team-info-message').textContent += ' Daftar belum dapat dimuat ulang; muat ulang halaman.';
      }
    } finally {
      if (stamp === createAgentEpoch) {
        createAgentSending = false; $('team-create-agent-submit').disabled = false;
        $('team-create-agent-cancel').disabled = false;
      }
    }
  });
  $('team-edit-profile').addEventListener('click', () => {
    const person = selectedPerson();
    if (!active || user.role !== 'admin' || !person || person.role === 'bot') return;
    closeAccount(); profileTarget = person.id;
    $('team-profile-name').value = person.name;
    $('team-profile-login').textContent = `Nama login tetap: ${person.login_name || person.name}`;
    $('team-actions').open = false; $('team-profile-dialog').showModal();
  });
  for (const kind of ['profile', 'suspension']) {
    $(`team-${kind}-cancel`).addEventListener('click', closeAccount);
    $(`team-${kind}-dialog`).addEventListener('cancel', closeAccount);
  }
  $('team-profile-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || !profileTarget || accountSending) return;
    const display_name = $('team-profile-name').value.trim(), file = $('team-profile-photo').files?.[0];
    const remove_photo = $('team-profile-remove').checked;
    if (!display_name || display_name.length > 80 || (file && remove_photo) || (file && file.size > 5 * 1024 * 1024)) {
      $('team-profile-error').textContent = 'Nama wajib 1-80 karakter. Foto maksimal 5 MB; pilih unggah atau hapus foto.'; return;
    }
    const stamp = accountEpoch, id = profileTarget;
    accountSending = true; $('team-profile-submit').disabled = true;
    try {
      let photo;
      if (file) photo = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result.split(',')[1]);
        reader.onerror = () => reject(new Error('Foto tidak dapat dibaca.'));
        reader.readAsDataURL(file);
      });
      if (stamp !== accountEpoch) return;
      await navigate.updateProfile(id, {display_name, remove_photo, ...(photo !== undefined ? {photo} : {})});
      if (stamp !== accountEpoch) return;
      closeAccount(); $('team-info-title').textContent = 'Profil disimpan';
      $('team-info-message').textContent = 'Nama login, password, grup, dan koneksi AI tidak berubah.';
      $('team-info-dialog').showModal();
    } catch (error) {
      if (stamp === accountEpoch) $('team-profile-error').textContent = error.message;
    } finally {
      if (stamp === accountEpoch) { accountSending = false; $('team-profile-submit').disabled = false; }
    }
  });
  $('team-change-role').addEventListener('click', () => {
    const person = selectedPerson();
    if (!active || user.role !== 'admin' || !person || person.role === 'bot') return;
    closeRole(); roleTarget = {id: person.id, role: person.role === 'admin' ? 'agent' : 'admin'};
    $('team-role-description').textContent = `Ubah ${person.name} dari ${roles[person.role]} menjadi ${roles[roleTarget.role]}?`;
    $('team-actions').open = false; $('team-role-dialog').showModal();
  });
  $('team-role-cancel').addEventListener('click', closeRole);
  $('team-role-dialog').addEventListener('cancel', closeRole);
  $('team-role-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || !roleTarget || roleSending) return;
    const stamp = roleEpoch, {id, role} = roleTarget;
    roleSending = true; $('team-role-submit').disabled = true;
    try {
      await navigate.changeRole(id, role);
      if (stamp !== roleEpoch) return;
      closeRole();
      $('team-info-title').textContent = 'Role berhasil diubah';
      $('team-info-message').textContent = 'Sesi akun dicabut dan penerimaan chat dimatikan.';
      $('team-info-dialog').showModal();
    } catch (error) {
      if (stamp === roleEpoch) $('team-role-error').textContent = error.message;
    } finally {
      if (stamp === roleEpoch) { roleSending = false; $('team-role-submit').disabled = false; }
    }
  });
  $('team-reset-password').addEventListener('click', () => {
    const person = selectedPerson();
    if (!active || !canResetPassword(person)) return;
    closePassword(); passwordTarget = person.id;
    $('team-password-target').textContent = `Akun: ${person.name} (${roles[person.role]})`;
    $('team-actions').open = false; $('team-password-dialog').showModal();
  });
  $('team-password-cancel').addEventListener('click', closePassword);
  $('team-password-dialog').addEventListener('cancel', closePassword);
  $('team-password-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || !passwordTarget || passwordSending) return;
    const password = $('team-password-new').value;
    if (password.length < 12 || password.length > 256 || password !== $('team-password-confirm').value) {
      $('team-password-error').textContent = 'Password harus 12-256 karakter dan kedua isian harus sama.';
      return;
    }
    const stamp = passwordEpoch, id = passwordTarget;
    passwordSending = true; $('team-password-submit').disabled = true;
    try {
      const result = await navigate.resetPassword(id, password);
      if (stamp !== passwordEpoch) return;
      closePassword();
      $('team-info-title').textContent = 'Password akun direset';
      $('team-info-message').textContent = result?.ai_session_preserved ?
        'Sesi browser akun dicabut. AI tetap aktif dengan token mesin terpisah.' :
        'Sesi akun dicabut dan penerimaan chat dimatikan.';
      $('team-info-dialog').showModal();
    } catch (error) {
      if (stamp === passwordEpoch) $('team-password-error').textContent = error.message;
    } finally {
      if (stamp === passwordEpoch) { passwordSending = false; $('team-password-submit').disabled = false; }
    }
  });
  $('team-reset-login')?.addEventListener('click', () => {
    const person = selectedPerson();
    if (!active || !canResetLogin(person)) return;
    closeAccount(); loginResetTarget = person.id;
    $('team-login-reset-target').textContent = `Akun: ${person.name} (Login: ${person.login_name || person.name})`;
    $('team-actions').open = false; $('team-login-reset-dialog').showModal();
  });
  $('team-login-reset-cancel')?.addEventListener('click', closeAccount);
  $('team-login-reset-dialog')?.addEventListener('cancel', closeAccount);
  $('team-login-reset-form')?.addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || !loginResetTarget || accountSending) return;
    const stamp = accountEpoch, id = loginResetTarget;
    accountSending = true; $('team-login-reset-submit').disabled = true;
    try {
      const result = await navigate.resetLoginAttempts(id);
      if (stamp !== accountEpoch) return;
      closeAccount(); $('team-info-title').textContent = 'Percobaan login direset';
      $('team-info-message').textContent = `${result.cleared_attempts} catatan percobaan login akun dihapus. Password, sesi, dan ACC tidak berubah. Batas IP dari akun lain dan status suspend tetap berlaku.`;
      $('team-info-dialog').showModal();
    } catch (error) {
      if (stamp === accountEpoch) $('team-login-reset-error').textContent = error.message;
    } finally {
      if (stamp === accountEpoch) { accountSending = false; $('team-login-reset-submit').disabled = false; }
    }
  });
  $('team-suspend').addEventListener('click', () => {
    const person = selectedPerson();
    if (!active || !canResetPassword(person)) return;
    closeAccount(); suspensionTarget = {id: person.id, suspended: !person.suspended};
    $('team-suspension-description').textContent = person.suspended ?
      `Unsuspend ${person.name}? Akun dapat login kembali, tetapi penerimaan chat tetap Off dan token AI lama tidak dihidupkan kembali.` :
      `Suspend ${person.name}? Sesi browser dan token AI dicabut. Semua chat berjalan dipindahkan ke agen tersedia dengan chat aktif paling sedikit, atau masuk antrean jika tidak ada penerima.`;
    $('team-suspension-submit').textContent = person.suspended ? 'Unsuspend' : 'Suspend';
    $('team-actions').open = false; $('team-suspension-dialog').showModal();
  });
  $('team-suspension-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || !suspensionTarget || accountSending) return;
    const stamp = accountEpoch, {id, suspended} = suspensionTarget;
    accountSending = true; $('team-suspension-submit').disabled = true;
    try {
      const result = await navigate.setSuspended(id, suspended);
      if (stamp !== accountEpoch) return;
      closeAccount(); $('team-info-title').textContent = suspended ? 'Agen disuspend' : 'Agen diaktifkan kembali';
      $('team-info-message').textContent = suspended ?
        `${result.transferred} chat dipindahkan, ${result.queued} chat masuk antrean. Sesi browser dan token AI dicabut.` :
        'Akun dapat login kembali. Penerimaan chat tetap Off; token AI perlu diterbitkan ulang secara eksplisit.';
      $('team-info-dialog').showModal();
    } catch (error) {
      if (stamp === accountEpoch) $('team-suspension-error').textContent = error.message;
    } finally {
      if (stamp === accountEpoch) { accountSending = false; $('team-suspension-submit').disabled = false; }
    }
  });
  $('team-edit-policy').addEventListener('click', () => {
    const person = selectedPerson();
    if (active && user.role === 'admin' && person) navigate.policy(person.id);
  });
  $('team-new-group').addEventListener('click', () => openGroup(null));
  $('team-group-name').addEventListener('input', updateGroupSubmit);
  $('team-group-search').addEventListener('input', renderGroupMembers);
  $('team-group-cancel').addEventListener('click', closeGroup);
  $('team-group-dialog').addEventListener('cancel', closeGroup);
  $('team-group-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || groupSending) return;
    const name = $('team-group-name').value.trim(), members = [...groupChecked], id = groupTarget;
    if (!name || name.length > 80 || (!id && !members.length)) {
      $('team-group-error').textContent = 'Isi nama grup (1-80 karakter) dan pilih minimal satu anggota.'; return;
    }
    const stamp = groupEpoch;
    groupSending = true; updateGroupSubmit();
    try {
      const result = id ? await navigate.updateGroup(id, {name, members}) : await navigate.createGroup({name, members});
      if (stamp !== groupEpoch) return;
      closeGroup();
      if (!id && result?.id) { switchTab('groups'); select(result.id); }
      $('team-info-title').textContent = id ? 'Group updated' : `${name} group created`;
      $('team-info-message').textContent = id ? 'Nama dan anggota grup disimpan.' :
        `Grup dibuat dengan ${members.length} anggota. Group ID: ${result?.id || '-'}. Hubungkan grup ke widget lewat Settings agar pelanggan dapat memulai chat.`;
      $('team-info-dialog').showModal();
    } catch (error) {
      if (stamp === groupEpoch) $('team-group-error').textContent = error.message;
    } finally {
      if (stamp === groupEpoch) { groupSending = false; updateGroupSubmit(); }
    }
  });
  $('team-group-delete').addEventListener('click', () => {
    if (!active || user.role !== 'admin' || !groupTarget || groupSending) return;
    const group = user.group_catalog.find(item => item.id === groupTarget);
    $('team-group-delete-title').textContent = `Delete ${group?.name || groupTarget}?`;
    $('team-group-delete-error').textContent = ''; $('team-group-delete-dialog').showModal();
  });
  $('team-group-delete-cancel').addEventListener('click', () => $('team-group-delete-dialog').close());
  $('team-group-delete-form').addEventListener('submit', async event => {
    event.preventDefault();
    if (!active || user.role !== 'admin' || !groupTarget || groupSending) return;
    const stamp = groupEpoch, id = groupTarget;
    groupSending = true; $('team-group-delete-submit').disabled = true;
    try {
      await navigate.deleteGroup(id);
      if (stamp !== groupEpoch) return;
      closeGroup();
      if (selected === id) select(null);
      $('team-info-title').textContent = 'Group has been removed.';
      $('team-info-message').textContent = 'Anggota dan riwayat chat grup tetap ada di Archives. Tag dan template grup dihapus.';
      $('team-info-dialog').showModal();
    } catch (error) {
      if (stamp === groupEpoch) $('team-group-delete-error').textContent = error.message;
    } finally {
      if (stamp === groupEpoch) { groupSending = false; $('team-group-delete-submit').disabled = false; updateGroupSubmit(); }
    }
  });
  $('team-performance').addEventListener('click', () => {
    const person = selectedPerson(); if (active && person) navigate.performance(person.id);
  });
  return {open, render, leave, clear, roleLabel};
})();
