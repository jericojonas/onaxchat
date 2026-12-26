const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

class Element {
  constructor(tag, cls = '', text = '') {
    this.tag = tag; this.className = cls; this.text = text; this.value = ''; this.children = [];
    this.attributes = {}; this.dataset = {}; this.events = {}; this.open = false;
    this.classList = {
      toggle: (name, enabled) => {
        const values = new Set(this.className.split(' ')); enabled ? values.add(name) : values.delete(name);
        this.className = [...values].join(' ');
      },
      remove: name => this.classList.toggle(name, false)
    };
  }
  get textContent() { return this.text + this.children.map(node => node.textContent).join(''); }
  set textContent(value) { this.text = value; this.replaceChildren(); }
  get parentElement() { return this.parent; }
  get isConnected() { return this.root || !!this.parent?.isConnected; }
  append(...nodes) { for (const node of nodes) this.insertBefore(node, null); }
  prepend(node) { this.insertBefore(node, this.children[0] || null); }
  insertBefore(node, before) {
    node.remove(); const index = before ? this.children.indexOf(before) : this.children.length;
    assert.ok(index >= 0); this.children.splice(index, 0, node); node.parent = this;
  }
  remove() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; }
  replaceChildren(...nodes) { for (const child of [...this.children]) child.remove(); this.append(...nodes); }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, callback) { this.events[name] = callback; }
  click() { return this.events.click?.({target: this}); }
  blur() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
}
function fixture(role = 'admin', resetPassword = null, resetLoginAttempts = null, oldMarkup = false) {
  const nodes = new Map(), calls = [];
  const html = fs.readFileSync(path.join(__dirname, '../static/agent.html'), 'utf8');
  const node = id => {
    if (oldMarkup && id.startsWith('team-create-agent-')) return null;
    assert.ok(html.includes(`id="${id}"`), `Missing Team control in agent.html: ${id}`);
    if (!nodes.has(id)) { const item = new Element('div'); item.root = true; nodes.set(id, item); }
    return nodes.get(id);
  };
  for (const key of ['status', 'name', 'role']) new Element('th').append(node(`team-sort-${key}`));
  const user = {id: 'me', role, visible_groups: ['a', 'b', 'c', 'd'],
    group_catalog: ['a', 'b', 'c', 'd'].map(id => ({id, name: `Group ${id}`}))};
  const people = [
    {id: 'off', name: 'Zeta', role: 'agent', online: false, accepting: true, groups: ['a', 'secret'], chat_limit: 3, active_chats: 0},
    {id: 'me', name: 'Demo', role: 'admin', online: true, accepting: false, groups: ['a', 'b', 'c', 'd'], chat_limit: 5, active_chats: 1},
    {id: 'on', name: 'Alpha', role: 'agent', online: true, accepting: true, groups: ['a'], chat_limit: 9, active_chats: 2},
    {id: 'bot', name: 'AI Demo', role: 'bot', online: false, accepting: false, groups: ['b'], chat_limit: 20, active_chats: 0}
  ];
  const confirmations = [];
  const context = vm.createContext({window: {confirm: text => { confirmations.push(text); return confirmations.allow !== false; },
    addEventListener() {}},
    document: {getElementById: node, querySelector: () => new Element('div'), activeElement: null}, ChatUI: {
    element: (tag, cls, text) => new Element(tag, cls, text), initials: name => name.slice(0, 2),
    avatar: (node, name, url) => { node.textContent = name.slice(0, 2); node.dataset.photoUrl = url || ''; }
  }});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/team.js'), 'utf8') + '\nglobalThis.team = Team;', context);
  context.team.open(user, people, {
    policy: id => calls.push(['policy', id]), performance: id => calls.push(['performance', id]), groups: () => calls.push(['groups']),
    createAgent: async agent => calls.push(['createAgent', agent]),
    refreshAgents: async () => calls.push(['refreshAgents']),
    resetPassword: resetPassword || (async (id, password) => calls.push(['resetPassword', id, password])),
    resetLoginAttempts: resetLoginAttempts || (async id => {
      calls.push(['resetLoginAttempts', id]); return {ok: true, cleared_attempts: 5};
    }),
    changeRole: async (id, role) => calls.push(['changeRole', id, role]),
    updateProfile: async (id, profile) => calls.push(['updateProfile', id, profile]),
    setSuspended: async (id, suspended) => {
      calls.push(['setSuspended', id, suspended]); return {transferred: 2, queued: 1};
    },
    setStatus: async (id, status) => calls.push(['setStatus', id, status]),
    createGroup: async group => { calls.push(['createGroup', group]); return {ok: true, id: 'tim-baru'}; },
    updateGroup: async (id, group) => calls.push(['updateGroup', id, group]),
    deleteGroup: async id => {
      calls.push(['deleteGroup', id]);
      if (confirmations.failDelete) throw new Error('Grup belum dapat dihapus: grup masih dipakai widget.');
    }
  });
  const rows = () => node('team-list').children;
  const names = () => rows().map(row => row.children[1].children[0].textContent);
  const select = name => rows().find(row => row.children[1].children[0].textContent === name).children[1].children[0].click();
  return {node, user, people, calls, confirmations, team: context.team, rows, names, select};
}

test('Team remains usable with old markup during a rolling release', () => {
  const f = fixture('admin', null, null, true);
  f.node('team-add-agent').click();
  f.team.clear();
  assert.equal(f.node('team-details').hidden, true);
});

test('only admins create local agents with a password and selected groups', async () => {
  const f = fixture();
  const html = fs.readFileSync(path.join(__dirname, '../static/agent.html'), 'utf8');
  assert.match(html, /id="team-invite"[^>]*>\+ Add new agent<\/button>/);
  assert.match(html, /id="team-invite-settings"[^>]* hidden>/);
  assert.equal(f.node('team-invite-settings').hidden, true);
  assert.equal(f.node('team-invite').hidden, false);
  f.node('team-invite').click();
  assert.equal(f.node('team-create-agent-dialog').open, true);
  f.node('team-create-agent-name').value = ' Agen Baru ';
  f.node('team-create-agent-password').value = 'synthetic-password';
  f.node('team-create-agent-confirm').value = 'synthetic-password';
  await f.node('team-create-agent-form').events.submit({preventDefault() {}});
  assert.match(f.node('team-create-agent-error').textContent, /minimal satu grup/);
  assert.equal(f.calls.length, 0);
  const group = f.node('team-create-agent-groups').children[0].children[0];
  group.checked = true; group.events.change();
  f.node('team-create-agent-confirm').value = 'not-the-same';
  await f.node('team-create-agent-form').events.submit({preventDefault() {}});
  assert.match(f.node('team-create-agent-error').textContent, /password/);
  assert.equal(f.calls.length, 0);
  f.node('team-create-agent-confirm').value = 'synthetic-password';
  await f.node('team-create-agent-form').events.submit({preventDefault() {}});
  assert.equal(JSON.stringify(f.calls), JSON.stringify([
    ['createAgent', {name: 'Agen Baru', password: 'synthetic-password', groups: ['a']}], ['refreshAgents']
  ]));
  assert.equal(f.node('team-create-agent-dialog').open, false);
  assert.equal(f.node('team-create-agent-password').value, '');
  assert.equal(f.node('team-create-agent-confirm').value, '');
  assert.match(f.node('team-info-message').textContent, /Off/);
  const agent = fixture('agent');
  assert.equal(agent.node('team-invite').hidden, true);
  agent.node('team-invite').click();
  assert.equal(agent.node('team-create-agent-dialog').open, false);
  assert.equal(agent.node('team-invite-row').hidden, true);
  agent.node('team-add-agent').click();
  assert.equal(agent.node('team-create-agent-dialog').open, false);
});

test('closing the new-agent dialog clears credentials and ambiguous failures warn against retry', async () => {
  const f = fixture();
  f.team.open(f.user, f.people, {
    createAgent: async () => { throw new Error('Koneksi terputus'); },
    refreshAgents: async () => {}
  });
  f.node('team-add-agent').click();
  f.node('team-create-agent-name').value = 'Agen Baru';
  f.node('team-create-agent-password').value = 'synthetic-password';
  f.node('team-create-agent-confirm').value = 'synthetic-password';
  const group = f.node('team-create-agent-groups').children[0].children[0];
  group.checked = true; group.events.change();
  await f.node('team-create-agent-form').events.submit({preventDefault() {}});
  assert.match(f.node('team-create-agent-error').textContent, /periksa daftar agen sebelum mencoba lagi/);
  f.team.clear();
  assert.equal(f.node('team-create-agent-dialog').open, false);
  assert.equal(f.node('team-create-agent-password').value, '');
  assert.equal(f.node('team-create-agent-confirm').value, '');
});

test('new-agent submission cannot be duplicated and late completion does not reopen dialogs', async () => {
  const f = fixture();
  let finish, submitted = 0;
  f.team.open(f.user, f.people, {
    createAgent: () => { submitted++; return new Promise(resolve => { finish = resolve; }); },
    refreshAgents: async () => {}
  });
  f.node('team-add-agent').click();
  f.node('team-create-agent-name').value = 'Agen Baru';
  f.node('team-create-agent-password').value = 'synthetic-password';
  f.node('team-create-agent-confirm').value = 'synthetic-password';
  const group = f.node('team-create-agent-groups').children[0].children[0];
  group.checked = true; group.events.change();
  const pending = f.node('team-create-agent-form').events.submit({preventDefault() {}});
  await f.node('team-create-agent-form').events.submit({preventDefault() {}});
  assert.equal(submitted, 1);
  f.node('team-create-agent-cancel').click();
  assert.equal(f.node('team-create-agent-dialog').open, true);
  f.team.clear(); finish(); await pending;
  assert.equal(f.node('team-info-dialog').open, false);
  assert.equal(f.node('team-create-agent-password').value, '');
});

test('only admins can confirm human role changes and logout closes the dialog', async () => {
  const f = fixture(); f.select('Alpha');
  f.node('team-change-role').click();
  assert.equal(f.node('team-role-dialog').open, true);
  assert.match(f.node('team-role-description').textContent, /Alpha.*Agent.*Admin/);
  await f.node('team-role-form').events.submit({preventDefault() {}});
  assert.deepEqual(f.calls, [['changeRole', 'on', 'admin']]);
  assert.equal(f.node('team-role-dialog').open, false);
  f.node('team-info-close').click();
  f.select('Demo (You)'); f.node('team-change-role').click();
  assert.match(f.node('team-role-description').textContent, /Admin.*Agent/);
  f.team.clear(); assert.equal(f.node('team-role-dialog').open, false);
  const agent = fixture('agent'); agent.select('Alpha');
  assert.equal(agent.node('team-change-role').hidden, true);
  agent.node('team-change-role').click();
  assert.equal(agent.node('team-role-dialog').open, false);
  f.team.open(f.user, f.people, {}); f.node('team-tab-bots').click(); f.select('AI Demo');
  assert.equal(f.node('team-change-role').hidden, true);
  f.node('team-change-role').click(); assert.equal(f.node('team-role-dialog').open, false);
});

test('Team shows scoped photos and falls back to initials when no photo exists', () => {
  const f = fixture();
  const updated = structuredClone(f.people);
  updated.find(person => person.id === 'on').has_photo = true;
  f.team.render(updated, f.user);
  const alpha = f.rows().find(row => row.children[1].children[0].textContent === 'Alpha');
  assert.equal(alpha.children[0].children[0].dataset.photoUrl, '/api/agent/agents/on/photo');
  f.select('Alpha');
  assert.equal(f.node('team-detail-avatar').dataset.photoUrl, '/api/agent/agents/on/photo');
  f.select('Zeta');
  assert.equal(f.node('team-detail-avatar').dataset.photoUrl, '');
});

test('Team hides local login labels but retains group IDs', () => {
  const f = fixture();
  const alpha = f.rows().find(row => row.children[1].children[0].textContent === 'Alpha');
  assert.equal(alpha.children[1].children[1].hidden, true);
  f.select('Alpha');
  assert.equal(f.node('team-detail-login').hidden, true);
  f.node('team-tab-groups').click();
  f.select('Group a');
  assert.equal(f.node('team-detail-login').hidden, false);
  assert.equal(f.node('team-detail-login').textContent, 'Group ID: a');
});

test('admins create, edit and delete groups like LiveChat without touching AI members', async () => {
  const f = fixture(); f.node('team-tab-groups').click();
  assert.equal(f.node('team-new-group').hidden, false);
  f.node('team-new-group').click();
  assert.equal(f.node('team-group-dialog').open, true);
  assert.equal(f.node('team-group-delete-section').hidden, true);
  const boxes = () => f.node('team-group-members').children.map(label => label.children[0]);
  assert.deepEqual(f.node('team-group-members').children.map(label => label.children[1].textContent), ['Alpha', 'Demo', 'Zeta']);
  assert.equal(f.node('team-group-submit').disabled, true);
  f.node('team-group-name').value = ' Tim Baru '; f.node('team-group-name').events.input();
  assert.equal(f.node('team-group-submit').disabled, true);
  const alpha = boxes()[0]; alpha.checked = true; alpha.events.change();
  assert.equal(f.node('team-group-submit').disabled, false);
  await f.node('team-group-form').events.submit({preventDefault() {}});
  assert.equal(JSON.stringify(f.calls.at(-1)), JSON.stringify(['createGroup', {name: 'Tim Baru', members: ['on']}]));
  assert.equal(f.node('team-group-dialog').open, false);
  assert.match(f.node('team-info-title').textContent, /Tim Baru group created/);

  const updated = structuredClone(f.people); updated.find(person => person.id === 'bot').groups.push('a');
  f.team.render(updated, f.user); f.node('team-tab-groups').click(); f.select('Group a');
  f.node('team-detail-groups').children.find(node => node.textContent === 'Edit group').click();
  assert.equal(f.node('team-group-title').textContent, 'Edit group');
  assert.equal(f.node('team-group-name').value, 'Group a');
  assert.equal(f.node('team-group-delete-section').hidden, false);
  assert.match(f.node('team-group-ai').textContent, /AI Demo/);
  assert.equal(boxes().map(box => box.checked).join(), 'true,true,true');
  const zeta = boxes()[2]; zeta.checked = false; zeta.events.change();
  await f.node('team-group-form').events.submit({preventDefault() {}});
  const [kind, id, group] = f.calls.at(-1);
  assert.equal(JSON.stringify([kind, id, group.name, [...group.members].sort()]), JSON.stringify(['updateGroup', 'a', 'Group a', ['bot', 'me', 'on']]));

  f.select('Group a'); f.node('team-detail-groups').children.find(node => node.textContent === 'Edit group').click();
  f.confirmations.failDelete = true;
  f.node('team-group-delete').click();
  assert.equal(f.node('team-group-delete-title').textContent, 'Delete Group a?');
  await f.node('team-group-delete-form').events.submit({preventDefault() {}});
  assert.match(f.node('team-group-delete-error').textContent, /widget/);
  assert.equal(f.node('team-group-dialog').open, true);
  f.confirmations.failDelete = false;
  await f.node('team-group-delete-form').events.submit({preventDefault() {}});
  assert.equal(f.calls.at(-1).join(), 'deleteGroup,a');
  assert.equal(f.node('team-group-dialog').open, false);
  assert.equal(f.node('team-info-title').textContent, 'Group has been removed.');

  const agent = fixture('agent'); agent.node('team-tab-groups').click();
  assert.equal(agent.node('team-new-group').hidden, true);
  agent.node('team-new-group').click();
  assert.equal(agent.node('team-group-dialog').open, false);
});

test('Team distinguishes the approval owner from AI identity', () => {
  const f = fixture();
  const updated = structuredClone(f.people);
  Object.assign(updated.find(person => person.id === 'me'), {is_owner: true, is_ai: true});
  Object.assign(updated.find(person => person.id === 'on'), {is_owner: false, is_ai: true});
  Object.assign(updated.find(person => person.id === 'off'), {is_ai: false, ai_roster: true});
  f.team.render(updated, f.user);
  f.node('team-tab-bots').click();
  const owner = f.rows().find(row => row.children[1].children[0].textContent === 'Demo (You)');
  const ai = f.rows().find(row => row.children[1].children[0].textContent === 'Alpha');
  assert.equal(owner.children[2].textContent, 'Admin · Owner · AI');
  assert.equal(ai.children[2].textContent, 'Agent · AI');
  const roster = f.rows().find(row => row.children[1].children[0].textContent === 'Zeta');
  assert.equal(roster.children[2].textContent, 'Agent · AI');
  f.select('Demo (You)');
  assert.equal(f.node('team-detail-role').textContent, 'Admin · Owner · AI');
});

test('avatar keeps initials on image failure and updates when identity changes', () => {
  const context = vm.createContext({document: {createElement: tag => new Element(tag)}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/chat-ui.js'), 'utf8') +
    '\nglobalThis.ui = ChatUI;', context);
  const node = new Element('span');
  context.ui.avatar(node, 'Alpha', '/api/agent/agents/1/photo');
  assert.equal(node.children[0].src, '/api/agent/agents/1/photo');
  node.children[0].events.error();
  assert.equal(node.textContent, 'A');
  assert.match(node.title, /gagal/);
  context.ui.avatar(node, 'Beta', null);
  assert.equal(node.textContent, 'B');
});

test('admin resets a non-admin password with confirmation; logout clears a pending form', async () => {
  const f = fixture(); f.select('Alpha');
  f.node('team-reset-password').click();
  assert.equal(f.node('team-password-dialog').open, true);
  f.node('team-password-new').value = 'password-ujian-baru';
  f.node('team-password-confirm').value = 'beda-password';
  const event = {preventDefault() {}};
  await f.node('team-password-form').events.submit(event);
  assert.match(f.node('team-password-error').textContent, /sama/);
  assert.deepEqual(f.calls, []);
  f.node('team-password-confirm').value = 'password-ujian-baru';
  await f.node('team-password-form').events.submit(event);
  assert.deepEqual(f.calls, [['resetPassword', 'on', 'password-ujian-baru']]);
  assert.equal(f.node('team-password-dialog').open, false);
  assert.equal(f.node('team-password-new').value, '');
  f.node('team-info-close').click();
  f.node('team-reset-password').click();
  f.node('team-password-new').value = 'password-ujian-lain';
  f.team.clear();
  assert.equal(f.node('team-password-new').value, '');
  assert.equal(f.node('team-password-dialog').open, false);
  const agent = fixture('agent'); agent.select('Alpha');
  agent.node('team-reset-password').click();
  assert.equal(agent.node('team-password-dialog').open, false);
  assert.deepEqual(agent.calls, []);
});

test('only admins reset login attempts after confirmation, including their own account but not bots', async () => {
  const f = fixture(); f.select('Alpha'); f.node('team-reset-login').click();
  assert.equal(f.node('team-login-reset-dialog').open, true);
  assert.deepEqual(f.calls, []);
  await f.node('team-login-reset-form').events.submit({preventDefault() {}});
  assert.deepEqual(f.calls, [['resetLoginAttempts', 'on']]);
  assert.equal(f.node('team-login-reset-dialog').open, false);
  assert.match(f.node('team-info-message').textContent, /5 catatan/);
  assert.match(f.node('team-info-message').textContent, /ACC tidak berubah/);
  f.node('team-info-close').click();
  f.select('Demo (You)'); f.node('team-reset-login').click();
  assert.equal(f.node('team-login-reset-dialog').open, true);
  f.node('team-login-reset-cancel').click();
  assert.equal(f.node('team-login-reset-dialog').open, false);
  f.node('team-tab-bots').click(); f.select('AI Demo');
  assert.equal(f.node('team-reset-login').hidden, true);
  f.node('team-reset-login').click();
  assert.equal(f.node('team-login-reset-dialog').open, false);
  const agent = fixture('agent'); agent.select('Alpha');
  assert.equal(agent.node('team-reset-login').hidden, true);
  agent.node('team-reset-login').click();
  assert.equal(agent.node('team-login-reset-dialog').open, false);
});

test('login reset shows failures and ignores late completion after logout or navigation', async () => {
  const failed = fixture('admin', null, async () => { throw new Error('Reset gagal'); });
  failed.select('Alpha'); failed.node('team-reset-login').click();
  await failed.node('team-login-reset-form').events.submit({preventDefault() {}});
  assert.equal(failed.node('team-login-reset-dialog').open, true);
  assert.equal(failed.node('team-login-reset-error').textContent, 'Reset gagal');
  assert.equal(failed.node('team-login-reset-submit').disabled, false);
  let finish;
  const f = fixture('admin', null, () => new Promise(resolve => { finish = resolve; }));
  for (const leave of [() => f.team.leave(), () => f.team.clear()]) {
    f.team.open(f.user, f.people, {resetLoginAttempts: () => new Promise(resolve => { finish = resolve; })});
    f.select('Alpha'); f.node('team-reset-login').click();
    const pending = f.node('team-login-reset-form').events.submit({preventDefault() {}});
    await f.node('team-login-reset-form').events.submit({preventDefault() {}});
    assert.equal(f.node('team-login-reset-submit').disabled, true);
    leave(); finish({ok: true, cleared_attempts: 5}); await pending;
    assert.equal(f.node('team-login-reset-dialog').open, false);
    assert.equal(f.node('team-info-dialog').open, false);
  }
});

test('a late reset result cannot reopen a dialog after logout', async () => {
  let finish;
  const f = fixture('admin', () => new Promise(resolve => { finish = resolve; }));
  f.select('Alpha'); f.node('team-reset-password').click();
  f.node('team-password-new').value = 'password-ujian-baru';
  f.node('team-password-confirm').value = 'password-ujian-baru';
  const pending = f.node('team-password-form').events.submit({preventDefault() {}});
  f.team.clear(); finish(); await pending;
  assert.equal(f.node('team-password-new').value, '');
  assert.equal(f.node('team-password-confirm').value, '');
  assert.equal(f.node('team-password-dialog').open, false);
  assert.equal(f.node('team-info-dialog').open, false);
});

test('admin can reset a peer admin but not self or bot and sees that AI stays active', async () => {
  const f = fixture('admin', async (id, password) => {
    f.calls.push(['resetPassword', id, password]);
    return {ok: true, ai_session_preserved: true};
  });
  const people = [...f.people, {id: 'peer', name: 'Peer Admin', role: 'admin',
    online: true, accepting: true, groups: ['a'], chat_limit: 20, active_chats: 0}];
  f.team.render(people, f.user); f.select('Peer Admin');
  assert.equal(f.node('team-reset-password').hidden, false);
  f.node('team-reset-password').click();
  assert.equal(f.node('team-password-dialog').open, true);
  f.node('team-password-new').value = 'password-admin-ujian';
  f.node('team-password-confirm').value = 'password-admin-ujian';
  await f.node('team-password-form').events.submit({preventDefault() {}});
  assert.deepEqual(f.calls, [['resetPassword', 'peer', 'password-admin-ujian']]);
  assert.match(f.node('team-info-message').textContent, /AI.*tetap aktif/);
  f.node('team-info-close').click();
  f.select('Demo (You)');
  assert.equal(f.node('team-reset-password').hidden, true);
  f.node('team-reset-password').click();
  assert.equal(f.node('team-password-dialog').open, false);
  f.node('team-tab-bots').click(); f.select('AI Demo');
  assert.equal(f.node('team-reset-password').hidden, true);
  f.node('team-reset-password').click();
  assert.equal(f.node('team-password-dialog').open, false);
});

test('Team separates humans and bots, searches and sorts without changing source records, and explains unsupported actions', () => {
  const f = fixture();
  assert.deepEqual(f.names(), ['Alpha', 'Demo (You)', 'Zeta']);
  assert.equal(f.node('team-total').textContent, 'Active (3)');
  f.node('team-sort-name').click(); assert.deepEqual(f.names(), ['Alpha', 'Demo (You)', 'Zeta']);
  f.node('team-sort-name').click(); assert.deepEqual(f.names(), ['Zeta', 'Demo (You)', 'Alpha']);
  f.node('team-search').value = 'aLp'; f.node('team-search').events.input();
  assert.deepEqual(f.names(), ['Alpha']);
  f.node('team-tab-bots').click(); assert.deepEqual(f.names(), ['AI Demo']);
  f.node('team-tab-suspended').click();
  assert.equal(f.node('team-total').textContent, 'Suspended agents (0)');
  assert.match(f.node('team-empty').textContent, /Tidak ada agen disuspend/);
  assert.equal(f.node('team-invite-settings').hidden, true);
  assert.equal(f.node('team-invite').hidden, true);
  for (const id of ['team-add-bot']) {
    f.node(id).click(); assert.equal(f.node('team-info-dialog').open, true);
    assert.match(f.node('team-info-message').textContent, /Belum tersedia/);
    f.node('team-info-close').click();
  }
  assert.deepEqual(f.calls, []);
  assert.deepEqual(f.people.map(person => person.id), ['off', 'me', 'on', 'bot']);
});

test('AI tab groups bot roles, AI identities and roster members while preserving their details', () => {
  const f = fixture();
  const people = structuredClone(f.people);
  Object.assign(people.find(person => person.id === 'me'), {is_owner: true, is_ai: true, ai_roster: true});
  Object.assign(people.find(person => person.id === 'on'), {is_ai: true, ai_roster: true});
  Object.assign(people.find(person => person.id === 'off'), {ai_roster: true});
  people.push({id: 'human', name: 'Human', role: 'agent', online: true, accepting: false,
    groups: ['a'], chat_limit: 2, active_chats: 0});
  f.team.render(people, f.user);
  assert.deepEqual(f.names(), ['Human']);
  f.node('team-tab-bots').click();
  assert.deepEqual(f.names(), ['Alpha', 'Demo (You)', 'AI Demo', 'Zeta']);
  assert.equal(f.node('team-search').placeholder, 'Search AI');
  assert.equal(f.node('team-add-bot').hidden, true);
  f.select('Alpha');
  assert.equal(f.node('team-detail-role').textContent, 'Agent · AI');
  f.node('team-edit-policy').click();
  assert.deepEqual(f.calls, [['policy', 'on']]);
  f.node('team-tab-groups').click();
  f.select('Group a');
  f.node('team-detail-groups').children.find(member => member.textContent === 'Alpha').click();
  assert.equal(f.node('team-tab-bots').attributes['aria-pressed'], 'true');
  assert.equal(f.node('team-detail-name').textContent, 'Alpha');
});

test('admin edits display profile and suspends peers with confirmation, live suspended list, and logout cleanup', async () => {
  const f = fixture(); f.select('Alpha');
  f.node('team-edit-profile').click();
  assert.equal(f.node('team-profile-dialog').open, true);
  assert.equal(f.node('team-profile-name').value, 'Alpha');
  assert.match(f.node('team-profile-login').textContent, /Alpha/);
  f.node('team-profile-name').value = 'Display Alpha';
  await f.node('team-profile-form').events.submit({preventDefault() {}});
  assert.equal(f.calls[0][0], 'updateProfile');
  assert.equal(f.calls[0][1], 'on');
  assert.equal(f.calls[0][2].display_name, 'Display Alpha');
  assert.equal(f.node('team-profile-dialog').open, false);
  f.node('team-info-close').click(); f.node('team-suspend').click();
  assert.match(f.node('team-suspension-description').textContent, /chat aktif paling sedikit/);
  await f.node('team-suspension-form').events.submit({preventDefault() {}});
  assert.deepEqual(f.calls[1], ['setSuspended', 'on', true]);
  assert.match(f.node('team-info-message').textContent, /2 chat dipindahkan, 1 chat masuk antrean/);
  const updated = structuredClone(f.people); updated[2].suspended = true;
  f.team.render(updated, f.user);
  assert.ok(!f.names().includes('Alpha'));
  f.node('team-tab-suspended').click(); assert.deepEqual(f.names(), ['Alpha']);
  f.select('Alpha'); assert.equal(f.node('team-suspend').textContent, 'Unsuspend agent');
  f.node('team-suspend').click(); await f.node('team-suspension-form').events.submit({preventDefault() {}});
  assert.deepEqual(f.calls[2], ['setSuspended', 'on', false]);
  f.node('team-tab-agents').click(); f.select('Demo (You)');
  assert.equal(f.node('team-suspend').hidden, true);
  f.node('team-suspend').click(); assert.equal(f.node('team-suspension-dialog').open, false);
  f.node('team-edit-profile').click(); f.team.clear();
  assert.equal(f.node('team-profile-dialog').open, false);
  const agent = fixture('agent'); agent.select('Alpha');
  agent.node('team-edit-profile').click(); agent.node('team-suspend').click();
  assert.equal(agent.node('team-profile-dialog').open, false);
  assert.equal(agent.node('team-suspension-dialog').open, false);
});

test('Details preserves identity, focusable group nodes and expanded state across polling; offline accepting flags stay offline', () => {
  const f = fixture(); f.select('Demo (You)');
  const row = f.rows()[1], groupButton = f.node('team-detail-groups').children[0];
  f.node('team-show-groups').click();
  assert.equal(f.node('team-detail-groups').children.length, 4);
  const expandedButton = f.node('team-detail-groups').children[0];
  f.node('team-group-disclosure').open = false; f.node('team-detail-body').scrollTop = 42;
  const updates = structuredClone(f.people); updates[1].active_chats = 4;
  f.team.render(updates, f.user);
  assert.equal(f.rows()[1], row);
  assert.equal(f.node('team-detail-groups').children[0], expandedButton);
  assert.equal(f.node('team-group-disclosure').open, false);
  assert.equal(f.node('team-detail-body').scrollTop, 42);
  assert.equal(f.node('team-detail-chats').textContent, '4 / 5');
  assert.notEqual(groupButton, expandedButton);
  f.select('Zeta');
  assert.equal(f.node('team-detail-status').textContent, 'Offline');
  assert.match(f.node('team-detail-online').textContent, /belum tersedia/);
  assert.equal(f.node('team-detail-groups-title').textContent, 'Groups (1)');
  assert.doesNotMatch(f.node('team-detail-groups').textContent, /secret/);
  f.team.render(updates.filter(person => person.id !== 'off'), f.user);
  assert.equal(f.node('team-details').hidden, true);
  f.team.clear(); assert.equal(f.rows().length, 0);
  assert.equal(f.node('team-detail-name').textContent, '');
});

test('Details routes the selected ID to existing policy/reports, shows scoped group members, and gates admin controls', () => {
  const f = fixture(); f.select('Alpha');
  f.node('team-edit-policy').click(); f.node('team-performance').click();
  assert.deepEqual(f.calls, [['policy', 'on'], ['performance', 'on']]);
  f.node('team-detail-groups').children[0].click();
  assert.equal(f.node('team-tab-groups').attributes['aria-pressed'], 'true');
  assert.equal(f.node('team-detail-name').textContent, 'Group a');
  assert.equal(f.node('team-detail-groups-title').textContent, 'Members (3)');
  assert.equal(f.node('team-detail-groups').children.length, 4);
  f.node('team-detail-groups').children[0].click();
  assert.equal(f.node('team-detail-name').textContent, 'Zeta');
  const agent = fixture('agent'); agent.select('Alpha');
  assert.equal(agent.node('team-actions').hidden, true);
  assert.equal(agent.node('team-invite').hidden, true);
  agent.node('team-edit-policy').click(); assert.deepEqual(agent.calls, []);
  agent.node('team-performance').click(); assert.deepEqual(agent.calls, [['performance', 'on']]);
  agent.team.leave();
  assert.equal(agent.node('team-info-dialog').open, false);
});

test('admin sets human chat status from the list; AI rows and non-admins stay read-only', async () => {
  const f = fixture();
  const row = name => f.rows().find(item => item.children[1].children[0].textContent.startsWith(name));
  const control = name => row(name).children[3].children[1];
  assert.equal(control('Alpha').hidden, false);
  assert.equal(control('Alpha').children[0].children[1].textContent, 'Accepting chats');
  assert.match(control('Alpha').children[0].children[0].className, /accepting/);
  assert.equal(control('Zeta').hidden, true);
  assert.equal(row('Zeta').children[3].children[0].textContent, 'Offline');
  const options = control('Alpha').children[1].children;
  assert.match(options[1].children[0].className, /not_accepting/);
  await options[1].click();
  assert.deepEqual(f.calls, [['setStatus', 'on', 'not_accepting']]);
  f.confirmations.allow = false;
  await options[2].click();
  assert.equal(f.calls.length, 1);
  assert.match(f.confirmations[0], /Log out Alpha/);
  assert.equal(control('Alpha').children[0].children[1].textContent, 'Accepting chats');
  f.confirmations.allow = true;
  await options[2].click();
  assert.deepEqual(f.calls[1], ['setStatus', 'on', 'logged_out']);
  f.node('team-tab-bots').click();
  assert.equal(row('AI Demo').children[3].children[1].hidden, true);
  assert.equal(row('AI Demo').children[3].children[0].hidden, false);
  const agent = fixture('agent');
  const readOnly = agent.rows().find(item => item.children[1].children[0].textContent === 'Alpha');
  assert.equal(readOnly.children[3].children[1].hidden, true);
  assert.equal(readOnly.children[3].children[0].textContent, 'Accepting chats');
});

test('only the owner controls approved AI ACC without logging it out', async () => {
  const f = fixture();
  const owner = f.people.find(person => person.id === 'me');
  const ai = f.people.find(person => person.id === 'on');
  owner.is_owner = true; owner.ai_roster = true; ai.ai_roster = true; ai.is_ai = true;
  f.team.render(f.people, f.user);
  f.node('team-tab-bots').click();
  const control = () => f.rows().find(row => row.children[1].children[0].textContent === 'Alpha').children[3].children[1];
  assert.equal(control().hidden, false);
  assert.equal(control().children[1].children[2].hidden, true);
  await control().children[1].children[1].click();
  assert.deepEqual(f.calls, [['setStatus', 'on', 'not_accepting']]);
  await control().children[1].children[2].click();
  assert.equal(f.calls.length, 1);
  ai.online = false; f.team.render(f.people, f.user);
  assert.equal(control().hidden, false);
  assert.equal(control().children[1].children[0].disabled, true);
  await control().children[1].children[0].click();
  assert.equal(f.calls.length, 1);
  owner.is_owner = false; f.team.render(f.people, f.user);
  assert.equal(control().hidden, true);
});
