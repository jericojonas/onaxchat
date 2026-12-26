const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../static/agent.js'), 'utf8');
const teamSource = fs.readFileSync(path.join(__dirname, '../static/team.js'), 'utf8');
const roleLabel = vm.runInNewContext(teamSource.slice(teamSource.indexOf('  const roles ='),
  teamSource.indexOf('  const collator =')) + teamSource.slice(teamSource.indexOf('  const roleLabel ='),
  teamSource.indexOf('  const selectedPerson =')) + '\nroleLabel;');
const operationalAgents = vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/chat-ui.js'), 'utf8') + '\nChatUI.operationalAgents;');
function section(start, end) {
  const from = source.indexOf(start), to = source.indexOf(end, from);
  assert.ok(from >= 0 && to > from, `Missing source section: ${start}`);
  return source.slice(from, to);
}
class Element {
  constructor(tag, className = '', text = '') {
    this.tag = tag; this.className = className; this.textContent = text;
    this.value = '';
    this.children = []; this.dataset = {}; this.attributes = {};
    this.classList = {toggle: (name, active) => {
      const names = new Set(this.className.split(' '));
      if (active) names.add(name); else names.delete(name);
      this.className = [...names].join(' ');
    }};
    this.classList.remove = name => this.classList.toggle(name, false);
    this.classList.add = name => this.classList.toggle(name, true);
  }
  get firstElementChild() { return this.children[0]; }
  get options() { return this._options || this.children; }
  set options(value) { this._options = value; }
  get selectedOptions() { return this.children.filter(option => option.value === this.value); }
  append(...nodes) { for (const node of nodes) this.insertBefore(node, null); }
  insertBefore(node, before) {
    node.remove();
    const index = before ? this.children.indexOf(before) : this.children.length;
    assert.ok(index >= 0);
    this.children.splice(index, 0, node); node.parent = this;
  }
  remove() {
    if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
    this.parent = null;
  }
  replaceChildren(...nodes) {
    for (const node of [...this.children]) node.remove();
    this.append(...nodes);
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, listener) { this[name] = listener; }
  closest(selector) {
    assert.equal(selector, 'details:not([open])');
    for (let node = this.parent; node; node = node.parent) if (node.tag === 'details' && !node.open) return node;
    return null;
  }
  focus() { this.focused = true; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  querySelectorAll(selector) {
    const result = [];
    for (const node of this.children) {
      if (selector === '[data-section]' ? node.dataset.section :
        node.className.split(' ').includes(selector.slice(1))) result.push(node);
      result.push(...node.querySelectorAll(selector));
    }
    return result;
  }
}
function fixture({withoutExtension = false} = {}) {
  const nodes = new Map();
  const node = id => {
    if (withoutExtension && id === 'nav-extension') return null;
    if (!nodes.has(id)) nodes.set(id, new Element('div'));
    return nodes.get(id);
  };
  let filterCalls = 0;
  const context = vm.createContext({
    location: {hash: ''},
    history: {state: null, replaceState(_state, _title, hash) { context.location.hash = hash; }},
    $: node, me: {id: 'agent-1', group_catalog: []}, selected: 'mine', activeChat: null, viewedThread: null, reportArchive: null, unread: new Set(['mine']),
    view: 'open', inboxLimit: 30, inboxCount: 0, inboxTotal: 0, inboxQuery: '', inboxSnapshot: null,
    reportInboxSnapshot: null, loading: false,
    epoch: 0, desktopNotification: null, selectChat() {},
    messageSending: false, imageSending: false, imageValidating: false, actionSending: false, transferSending: false,
    closeContext: null, closeTicket: 0, renderComposer() {},
    document: {createElementNS: (_namespace, tag) => new Element(tag)},
    URLSearchParams, clearTimeout, searchTimer: null, archiveSearchTimer: null, archiveDates: {}, archiveTagTicket: 0,
    serverClock: null, performance: {now: () => 0},
    updateQuickFilters() {},
    archiveDisclosures: ['archive-add-filter', 'archive-date-filter', 'archive-agent-filter', 'archive-group-filter', 'archive-tag-filter'],
    Settings: {clear() {}, leaveCanned() {}, clearOffice() {}}, clearChat() {},
    Reports: {leave() {}, async open() {}},
    Team: {clear() {}, leave() {}, open() {}, render() {}, roleLabel},
    Option: function(text, value) { const option = new Element('option', '', text); option.value = value; return option; },
    refresh() { filterCalls++; },
    setView(next) { context.view = next; },
    ChatUI: {operationalAgents, connection: {disconnect() { this.closed = true; }},
      element: (tag, cls, text) => new Element(tag, cls, text),
      initials: () => 'U', time: value => value, date: value => value,
      statuses: {active: 'Aktif', queued: 'Menunggu agen', closed: 'Ditutup'}}
  });
  vm.runInContext(section('async function request(', 'function showError('), context);
  vm.runInContext(section('function rememberView(', 'function setView('), context);
  vm.runInContext(section('function groupName(', 'function clearChat()'), context);
  vm.runInContext(section('function markCards()', 'function options('), context);
  vm.runInContext(section('function params()', 'function renderInbox('), context);
  vm.runInContext(section('function renderInbox(', 'function renderTeam('), context);
  vm.runInContext(section('function resetSession()', 'function draftKey('), context);
  vm.runInContext(section('function filterChanged()', 'async function post('), context);
  vm.runInContext(section("for (const name of ['open', 'closed', 'team', 'reports', 'settings', 'automate', 'extension']) $(", "$('search-form').addEventListener"), context);
  vm.runInContext(section("$('close').addEventListener", "$('open-transfer').addEventListener"), context);
  vm.runInContext(section("$('archive-search').addEventListener", "$('target').addEventListener"), context);
  context.resetArchiveFilters();
  return {context, node, list: node('chat-list'), filterCalls: () => filterCalls};
}
function chat(id, status, agentId) {
  return {id, status, agent_id: agentId, customer_name: `Uji ${id}`,
    agent_name: 'Agen uji', group_name: 'Grup uji', updated_at: '10:00', preview: 'Pesan uji'};
}
function render(f, items) {
  f.context.renderInbox({items, total: items.length, offset: 0,
    unread_count: 0, counts: {open: items.length, closed: 0, queued: 1, mine: 1}});
}

test('supervised cards show their current agent and update when switching views', () => {
  const f = fixture(), item = chat('other', 'active', 'agent-2');
  render(f, [item]);
  let owner = f.list.querySelectorAll('.chat-owner')[0];
  assert.equal(owner.textContent, 'Ditangani Agen uji');
  assert.match(owner.className, /\bsr-only\b/);
  f.context.view = 'supervise';
  render(f, [item]);
  owner = f.list.querySelectorAll('.chat-owner')[0];
  assert.equal(owner.textContent, 'Agen uji');
  assert.doesNotMatch(owner.className, /\bsr-only\b/);
  render(f, [{...item, agent_name: 'Agen lain'}]);
  assert.equal(f.list.querySelectorAll('.chat-owner')[0].textContent, 'Agen lain');
  render(f, [{...item, agent_name: ''}]);
  assert.equal(f.list.querySelectorAll('.chat-owner')[0].textContent, 'agen lain');
  f.context.view = 'open';
  render(f, [item]);
  assert.match(f.list.querySelectorAll('.chat-owner')[0].className, /\bsr-only\b/);
});

test('Chats badge shows unread messages rather than open chats and hides when read', () => {
  const f = fixture();
  const data = {items: [], total: 0, offset: 0, counts: {open: 5, queued: 0, mine: 3}, unread_count: 2};
  f.context.renderInbox(data);
  assert.equal(f.node('count-open').textContent, '2');
  assert.equal(f.node('count-open').hidden, false);
  assert.match(f.node('nav-open').attributes['aria-label'], /2 pesan belum dibaca/);
  f.context.renderInbox({...data, unread_count: 0});
  assert.equal(f.node('count-open').hidden, true);
  assert.match(f.node('nav-open').attributes['aria-label'], /0 pesan belum dibaca/);
});

test('report archives keep separate cards and selections for repeated visits', () => {
  const f = fixture(), selected = [];
  Object.assign(f.context, {view: 'closed', selected: 'same', viewedThread: 'visit-1',
    reportArchive: {report_metric: 'total'}, selectChat: (id, thread) => selected.push([id, thread])});
  render(f, [{...chat('same', 'closed', 'agent-1'), thread_id: 'visit-1'},
    {...chat('same', 'active', 'agent-1'), thread_id: 'visit-2'}]);
  const cards = f.list.querySelectorAll('.chat-card');
  assert.equal(cards.length, 2);
  assert.equal(cards[0].firstElementChild.attributes['aria-pressed'], 'true');
  assert.equal(cards[1].firstElementChild.attributes['aria-pressed'], 'false');
  cards[1].firstElementChild.click();
  assert.deepEqual(selected, [['same', 'visit-2']]);
});

test('ordinary archive pagination retains distinct visits of the same chat', async () => {
  const f = fixture(), selected = [];
  Object.assign(f.context, {view: 'closed', inboxLimit: 60,
    selectChat: (id, thread) => selected.push([id, thread])});
  const rows = Array.from({length: 35}, (_, i) =>
    ({...chat('same', 'closed', 'agent-1'), thread_id: `visit-${i}`, customer_name: `Visitor ${i}`}));
  f.context.request = async url => {
    const offset = Number(new URLSearchParams(url.split('?')[1]).get('page_id') || 0);
    return {headers: {get: () => '"version"'}, json: async () => ({
      pagination: 'cursor', archive_visits: true, revision: 1, next_page_id: offset ? null : '30',
      items: rows.slice(offset, offset + 30), total: rows.length,
      counts: {open: 0, closed: 1, queued: 0, mine: 0}})};
  };
  const data = await f.context.loadInbox(f.context.params(), 0);
  assert.equal(data.items.length, 35);
  f.context.renderInbox(data);
  const cards = f.list.querySelectorAll('.chat-card');
  assert.equal(cards.length, 35);
  cards[34].firstElementChild.click();
  assert.deepEqual(selected, [['same', 'visit-34']]);
  f.context.inboxSnapshot = null;
  f.context.request = async () => ({headers: {get: () => '"old"'}, json: async () => ({
    pagination: 'cursor', revision: 1, items: [], total: 0})});
  await assert.rejects(f.context.loadInbox(f.context.params(), 0), /belum mendukung arsip per kunjungan/);
});

test('report archives paginate a single revision and cache the loaded prefix briefly', async () => {
  const f = fixture(), calls = [];
  Object.assign(f.context, {view: 'closed', inboxLimit: 120,
    reportArchive: {report_metric: 'total', report_tag: '', tz: 'UTC'},
    archiveDates: {date_from: '2026-11-13T00:00:00Z', date_to: '2026-11-14T00:00:00Z'}});
  const rows = Array.from({length: 140}, (_, i) => ({...chat('same', 'closed', 'agent-1'), thread_id: `visit-${i}`}));
  f.context.request = async url => {
    calls.push(url);
    if (url.startsWith('/api/agent/inbox?')) return {json: async () => ({
      counts: {open: 0, queued: 0, mine: 0}, unread_count: calls.length === 1 ? 2 : 1})};
    const query = new URLSearchParams(url.split('?')[1]), offset = Number(query.get('offset'));
    if (offset) assert.equal(query.get('expected_revision'), '42');
    return {json: async () => ({items: rows.slice(offset, offset + 100), total: rows.length, revision: 42})};
  };
  const result = await f.context.loadInbox(f.context.params(), 0);
  assert.equal(result.items.length, 120);
  assert.equal(new Set(result.items.map(row => row.thread_id)).size, 120);
  assert.equal(calls.length, 3);
  const cached = await f.context.loadInbox(f.context.params(), 0);
  assert.equal(calls.length, 4);
  assert.equal(cached.unread_count, 1);
  assert.equal(cached.items.length, 120);
});

test('supervise takeover sends the observed owner and opens the claimed chat', async () => {
  const f = fixture(), calls = [];
  Object.assign(f.context, {
    view: 'supervise', selected: 'chat-1', activeChat: {agent_id: 'owner', status: 'active',
      current_thread_id: 'thread-1', thread: {id: 'thread-1'}},
    canSuperviseNote: () => true, ownsChat: () => false,
    post: async (...args) => { calls.push(args); },
    selectChat: async id => { calls.push(['selected', id]); },
    renderDetails() {}, showError(error) { assert.fail(error.message); }
  });
  vm.runInContext(section('async function action(', 'async function enter('), f.context);
  await f.context.action(f.node('supervise-takeover'), 'supervise-takeover');
  assert.equal(calls[0][0], '/api/agent/chats/chat-1/supervise-takeover');
  assert.equal(calls[0][1].owner_id, 'owner');
  assert.equal(calls[0][2], 'thread-1');
  assert.equal(f.context.view, 'open');
  assert.deepEqual(calls[1], ['selected', 'chat-1']);
});

function transferFixture(view = 'supervise') {
  const f = fixture(), calls = [], errors = [];
  Object.assign(f.context, {
    view, selected: 'chat-1', transferContext: null, privateMode: true,
    activeChat: {id: 'chat-1', agent_id: view === 'open' ? 'agent-1' : 'owner', status: 'active',
      brand: 'group-a', current_thread_id: 'thread-1', thread: {id: 'thread-1'}, threads: []},
    team: ['receiver', 'owner', 'agent-1'].map(id => ({
      id, name: id, role: 'agent', online: true, accepting: true, groups: ['group-a'], active_chats: 0, chat_limit: 5
    })),
    groupIdentity: () => new Element('span'), renderCustomerLocation() {},
    options(id, values, placeholder) {
      const select = f.node(id);
      select.options = [['', placeholder], ...values].map(([value, text]) => ({value, text}));
      if (!select.options.some(option => option.value === select.value)) select.value = '';
    },
    showError(error) { errors.push(error.message); },
    post: async (...args) => { calls.push(args); },
    closeTransfer() { f.context.transferContext = null; f.node('transfer-dialog').open = false; }
  });
  vm.runInContext(section('function ownsChat()', 'function renderProfile()'), f.context);
  vm.runInContext(section('function renderDetails(', 'async function loadChat()'), f.context);
  vm.runInContext(section("$('open-transfer').addEventListener", "for (const [id, note]"), f.context);
  return {...f, calls, errors};
}

test('Supervise transfer reuses the dialog and sends the observed owner without takeover or public reply', async () => {
  const f = transferFixture();
  f.node('supervise-actions').open = true;
  f.node('supervise-transfer').click();
  assert.equal(f.node('supervise-actions').open, false);
  assert.equal(f.node('transfer-dialog').open, true);
  assert.equal(f.context.activeChat.agent_id, 'owner');
  assert.equal(f.context.privateMode, true);
  assert.equal(f.context.ownsChat(), false);
  assert.equal(f.node('target').disabled, false);
  assert.deepEqual(Array.from(f.node('target').options, option => option.value), ['', 'receiver']);
  f.context.renderDetails(f.context.activeChat, false);
  assert.equal(f.node('transfer-dialog').open, true);
  f.node('target').value = 'receiver';
  f.node('transfer-note').value = 'Catatan sintetis';
  await f.node('transfer').click();
  assert.equal(f.calls.length, 1);
  assert.equal(f.calls[0][0], '/api/agent/chats/chat-1/transfer');
  assert.deepEqual({...f.calls[0][1]}, {owner_id: 'owner', agent_id: 'receiver', note: 'Catatan sintetis'});
  assert.equal(f.calls[0][2], 'thread-1');
  assert.equal(f.node('transfer-dialog').open, false);
  assert.equal(f.context.view, 'supervise');
  assert.equal(f.context.privateMode, true);
  assert.deepEqual(f.errors, []);
});

test('transfer rejects changed owners, historical visits and closed chats before sending', async () => {
  const f = transferFixture();
  f.node('supervise-transfer').click();
  f.node('target').value = 'receiver';
  f.context.activeChat.agent_id = 'new-owner';
  await f.node('transfer').click();
  assert.equal(f.calls.length, 0);
  assert.match(f.node('transfer-error').textContent, /Chat berubah/);
  for (const change of [
    {status: 'closed'}, {status: 'queued'}, {agent_id: 'agent-1'},
    {current_thread_id: 'new-thread'}
  ]) {
    Object.assign(f.context.activeChat, {status: 'active', agent_id: 'owner', current_thread_id: 'thread-1'}, change);
    f.node('transfer-dialog').open = false;
    f.node('supervise-transfer').click();
    assert.equal(f.node('transfer-dialog').open, false);
  }
  assert.equal(f.calls.length, 0);
  assert.equal(f.errors.length, 4);
});

test('polling closes a supervised transfer dialog when its observed owner changes', () => {
  const f = transferFixture();
  f.node('supervise-transfer').click();
  f.context.activeChat.agent_id = 'new-owner';
  f.context.renderDetails(f.context.activeChat, false);
  assert.equal(f.node('transfer-dialog').open, false);
  assert.equal(f.context.transferContext, null);
});

test('transfer list excludes ACC off and suspended agents and updates an open dialog', () => {
  const f = transferFixture();
  f.context.team.push(
    {id: 'paused', name: 'paused', online: true, accepting: false, groups: ['group-a'], active_chats: 0, chat_limit: 5},
    {id: 'suspended', name: 'suspended', online: true, accepting: true, suspended: true, groups: ['group-a'], active_chats: 0, chat_limit: 5});
  f.node('supervise-transfer').click();
  assert.deepEqual(Array.from(f.node('target').options, option => option.value), ['', 'receiver']);
  f.node('target').value = 'receiver';
  f.context.team[0].accepting = false;
  f.context.renderDetails(f.context.activeChat, false);
  assert.deepEqual(Array.from(f.node('target').options, option => option.value), ['']);
  assert.equal(f.node('target').value, '');
  assert.equal(f.node('transfer').disabled, true);
});

test('transfer destinations show the actual role and owner or AI identity', () => {
  const f = transferFixture();
  f.context.team.push(
    {id: 'human-admin', name: 'Admin', role: 'admin', is_owner: true, online: true, accepting: true,
      groups: ['group-a'], active_chats: 1, chat_limit: 5},
    {id: 'ai-admin', name: 'AI', role: 'admin', is_ai: true, online: true, accepting: true,
      groups: ['group-a'], active_chats: 0, chat_limit: 5},
    {id: 'legacy-bot', name: 'Bot', role: 'bot', online: true, accepting: true,
      groups: ['group-a'], active_chats: 0, chat_limit: 5});
  f.node('supervise-transfer').click();
  assert.deepEqual(Array.from(f.node('target').options.slice(1), option => option.text), [
    'receiver · Agent · 0/5 chat aktif', 'Admin · Admin · Owner · 1/5 chat aktif',
    'AI · Admin · AI · 0/5 chat aktif', 'Bot · Chatbot · 0/5 chat aktif'
  ]);
});

test('Escape prioritizes dialogs and menus before returning from Chats or Supervise', () => {
  const f = fixture();
  let handler, clears = 0, cancelled = 0, transfers = 0, modal = false;
  f.context.document.addEventListener = (name, callback) => { if (name === 'keydown') handler = callback; };
  f.context.document.querySelector = () => modal ? {} : null;
  Object.assign(f.context, {
    shortcutsDialog: null, clearChat() { clears++; f.context.selected = null; },
    cancelCloseChat() { cancelled++; f.node('close-dialog').open = false; },
    closeTransfer() { transfers++; f.node('transfer-dialog').open = false; }
  });
  vm.runInContext(section("document.addEventListener('keydown', event => {\n  if (event.key !== 'Escape'",
    '// Shortcut mengikuti menu'), f.context);
  const key = (extra = {}) => {
    const event = {key: 'Escape', target: {tagName: 'TEXTAREA'}, preventDefault() { this.defaultPrevented = true; }, ...extra};
    handler(event); return event;
  };
  f.node('transfer-dialog').open = true; key();
  assert.equal(transfers, 1); assert.equal(clears, 0);
  f.node('close-dialog').open = true; key();
  assert.equal(cancelled, 1); assert.equal(clears, 0);
  modal = true; key(); modal = false; assert.equal(clears, 0);
  const menu = f.node('supervise-actions'), summary = new Element('summary');
  menu.open = true; menu.querySelector = () => summary;
  key(); assert.equal(menu.open, false); assert.equal(summary.focused, true); assert.equal(clears, 0);
  key({defaultPrevented: true}); key({isComposing: true}); key({repeat: true});
  key({target: {tagName: 'SELECT'}}); assert.equal(clears, 0);
  assert.equal(key().defaultPrevented, true); assert.equal(clears, 1);
  f.context.view = 'supervise'; f.context.selected = 'other';
  key(); assert.equal(clears, 2);
  f.context.view = 'closed'; f.context.selected = 'archive';
  key(); assert.equal(clears, 2);
});

test('Chats transfer retains its owner-only payload and supports a destination group', async () => {
  const f = transferFixture('open');
  f.node('open-transfer').click();
  f.node('transfer-group').value = 'group-c';
  await f.node('transfer').click();
  assert.equal(f.calls.length, 1);
  assert.deepEqual({...f.calls[0][1]}, {group_id: 'group-c'});
  assert.equal(f.calls[0][2], 'thread-1');
  assert.deepEqual(f.errors, []);
});

function detailFixture() {
  const f = fixture(), waiting = [], shown = [], errors = [];
  Object.assign(f.context, {
    selected: 'chat-a', activeChat: null, viewedThread: null, detailTicket: 0, detailLoad: null, team: [],
    closeContext: null, privateMode: false,
    clearImage() {}, saveDraft() {}, readDraft: () => '', setMode() {}, renderDetails() {}, renderChattingTime() {},
    ownsChat: () => false, canSuperviseNote: () => false,
    timeline: {clear() {}, async render(data) { shown.push(data.id); }},
    showError(error) { errors.push(error.message); },
    clearChat() { f.context.detailTicket++; f.context.selected = null; f.context.activeChat = null; },
    request(url) { return new Promise((resolve, reject) => {
      waiting.push({url, resolve(data) { resolve({json: async () => data}); }, reject});
    }); }
  });
  vm.runInContext(section('async function loadChat()', 'function notify('), f.context);
  const snapshot = id => ({id, name: id, status: 'queued', thread: {id: 'thread-1', sequence: 1}});
  return {...f, waiting, shown, errors, snapshot};
}

test('legacy selection follows the canonical ID while retaining the requested historical thread', async () => {
  const f = detailFixture();
  vm.runInContext(section('async function selectChat(', 'function markCards('), f.context);
  f.context.selected = '11111111-1111-4111-8111-111111111111';
  f.context.viewedThread = '22222222-2222-4222-8222-222222222222';
  const pending = f.context.loadChat();
  const data = {...f.snapshot('C123456789'), thread: {id: 'T123456789', sequence: 1}};
  f.waiting[0].resolve(data);
  await new Promise(setImmediate);
  assert.equal(f.waiting[1].url, '/api/agent/chats/C123456789?thread_id=T123456789');
  f.waiting[1].resolve(data);
  await pending;
  assert.equal(f.context.selected, 'C123456789');
  assert.equal(f.context.viewedThread, 'T123456789');
  assert.deepEqual(f.shown, ['C123456789']);
  assert.equal(f.errors.length, 0);
});

test('background detail refresh coalesces with a pending click instead of invalidating it', async () => {
  const f = detailFixture();
  const clicked = f.context.loadChat(), polled = f.context.loadChat();
  assert.equal(f.waiting.length, 1);
  f.waiting[0].resolve(f.snapshot('chat-a'));
  await Promise.all([clicked, polled]);
  assert.equal(f.context.activeChat.id, 'chat-a');
  assert.deepEqual(f.shown, ['chat-a']);
  assert.equal(f.node('chat').attributes['aria-busy'], 'false');
});

test('refresh requests identity, inbox, team and updates in one parallel round trip', async () => {
  const f = detailFixture(), requested = [];
  let releaseIdentity;
  const identityReady = new Promise(resolve => { releaseIdentity = resolve; });
  const identity = {id: 'agent-1', group_catalog: [], visible_groups: [], groups: []};
  f.context.ChatUI.workspace = {profile() { requested.push('whispers'); }, update() {}};
  Object.assign(f.context, {
    routingRevision: 0, cursor: -1, again: false, selected: null,
    request: async url => {
      requested.push(url.split('?')[0]);
      if (url === '/api/agent/me') { await identityReady; return {json: async () => identity}; }
      if (url === '/api/agent/agents') return {json: async () => []};
      return {json: async () => ({cursor: 0, events: [], items: []})};
    },
    loadInbox: async () => { requested.push('inbox'); return {items: []}; },
    notify() {}, renderProfile() {}, renderArchiveFilterLabels() {}, renderTeam() {},
    renderInbox() {}, options() {}, loadMoreInbox() {}
  });
  vm.runInContext(section('async function refresh()', 'function setView('), f.context);
  const running = f.context.refresh();
  await new Promise(setImmediate);
  assert.deepEqual(requested.sort(), ['/api/agent/agents', '/api/agent/me', '/api/agent/updates', 'inbox', 'whispers'].sort(),
    'nothing may wait for /api/agent/me before being requested');
  releaseIdentity();
  await running;
  assert.equal(f.context.me, identity);
  assert.deepEqual(f.errors, []);
});

test('selected transcript renders without waiting for slow inbox and team metadata', async () => {
  const f = detailFixture(), detailRequest = f.context.request;
  const agents = [{id: 'agent-2'}, {id: 'qa', name: 'QA TEST workspace_b qa-20261124-1209 A1'}], workspaceTeams = [];
  f.context.ChatUI.workspace = {
    profile() {}, update(data, account, team) { workspaceTeams.push(team); }
  };
  let release;
  const metadata = new Promise(resolve => { release = resolve; });
  const identity = {id: 'agent-1', group_catalog: [], visible_groups: [], groups: []};
  Object.assign(f.context, {
    routingRevision: 0, cursor: -1, again: false,
    request: async url => {
      if (url === '/api/agent/me') return {json: async () => identity};
      if (url === '/api/agent/agents') { await metadata; return {json: async () => agents}; }
      if (url.startsWith('/api/agent/updates')) { await metadata; return {json: async () => ({cursor: 0, events: []})}; }
      return detailRequest(url);
    },
    loadInbox: async () => { await metadata; return {items: []}; },
    notify() {}, renderProfile() {}, renderArchiveFilterLabels() {}, renderTeam() {},
    renderInbox() {}, options() {}, loadMoreInbox() {}
  });
  vm.runInContext(section('async function refresh()', 'function setView('), f.context);
  const running = f.context.refresh();
  await new Promise(setImmediate);
  const startedEarly = f.waiting.length === 1;
  if (startedEarly) {
    f.waiting[0].resolve(f.snapshot('chat-a'));
    await new Promise(setImmediate);
  }
  const renderedEarly = f.shown.includes('chat-a');
  release();
  await new Promise(setImmediate);
  if (!startedEarly) f.waiting[0].resolve(f.snapshot('chat-a'));
  await running;
  assert.equal(startedEarly, true);
  assert.equal(renderedEarly, true);
  assert.deepEqual(workspaceTeams.at(-1), [agents[0]]);
  assert.deepEqual(f.errors, []);
});

test('late detail success or failure cannot replace a different selection or clear a newer same-chat result', async () => {
  for (const fail of [false, true]) {
    const f = detailFixture(), old = f.context.loadChat();
    f.context.clearChat(); f.context.selected = fail ? 'chat-a' : 'chat-b';
    const selected = f.context.selected, fresh = f.context.loadChat();
    f.waiting[1].resolve(f.snapshot(selected)); await fresh;
    if (fail) f.waiting[0].reject(new Error('Permintaan lama gagal'));
    else f.waiting[0].resolve(f.snapshot('chat-a'));
    await old;
    assert.equal(f.context.activeChat.id, selected);
    assert.deepEqual(f.shown, [selected]);
    assert.deepEqual(f.errors, []);
  }
});

test('late detail from a previous signed-in account does not render under the new account', async () => {
  const f = detailFixture(), pending = f.context.loadChat();
  f.context.me = {id: 'different-agent'};
  f.waiting[0].resolve(f.snapshot('chat-a'));
  await pending;
  assert.equal(f.context.activeChat, null);
  assert.deepEqual(f.shown, []);
});

test('scrolling grows the loaded list without duplicate loads, losing selection, or moving the viewport', () => {
  const f = fixture();
  const rows = [chat('mine', 'active', 'agent-1'),
    ...Array.from({length: 64}, (_, i) => chat(`chat-${i}`, 'active', 'agent-1'))];
  const data = items => ({items, total: rows.length, offset: 0,
    counts: {open: rows.length, closed: 0, queued: 0, mine: rows.length}});
  f.context.renderInbox(data(rows.slice(0, 30)));
  const card = f.list.querySelectorAll('.chat-card')[0], section = f.list.children[1];
  f.list.clientHeight = 300; f.list.scrollHeight = 2500; f.list.scrollTop = 100;
  f.list.scroll();
  assert.equal(f.filterCalls(), 0);
  f.list.scrollTop = 2200; section.open = false;
  f.list.scroll();
  assert.equal(f.filterCalls(), 0);
  section.open = true; f.list.toggle();
  assert.equal(f.context.inboxLimit, 60);
  assert.equal(f.filterCalls(), 1);
  f.list.scroll();
  assert.equal(f.filterCalls(), 1);
  f.context.renderInbox(data(rows.slice(0, 60)));
  assert.equal(f.list.scrollTop, 2200);
  assert.equal(f.list.querySelectorAll('.chat-card').length, 60);
  assert.equal(f.list.querySelectorAll('.chat-card')[0], card);
  assert.equal(card.firstElementChild.attributes['aria-pressed'], 'true');
  f.context.loading = true; f.list.scroll();
  assert.equal(f.filterCalls(), 1);
  f.context.loading = false;
  f.context.renderInbox(data(rows));
  f.list.scroll();
  assert.equal(f.filterCalls(), 1);
  f.context.filterChanged();
  assert.equal(f.context.inboxLimit, 30);
  assert.equal(f.context.inboxCount, 0);
  assert.equal(f.list.scrollTop, 0);
});

test('polling refreshes the entire loaded prefix beyond the API page limit and removes stale chats', async () => {
  const f = fixture();
  f.context.inboxLimit = 120;
  let rows = Array.from({length: 140}, (_, i) => chat(`chat-${i}`, 'active', 'agent-1'));
  const calls = [];
  f.context.request = async url => {
    const query = new URLSearchParams(url.split('?')[1]);
    const offset = Number(query.get('page_id') || 0), limit = Number(query.get('limit'));
    calls.push([offset, limit]);
    assert.equal(query.has('offset'), false);
    assert.ok(limit <= 100);
    return {headers: {get: () => '"version"'}, json: async () => ({
      pagination: 'cursor', revision: 1, next_page_id: offset + limit < rows.length ? String(offset + limit) : null,
      items: rows.slice(offset, offset + limit), total: rows.length,
      offset, counts: {open: rows.length, closed: 0, queued: 0, mine: rows.length}})};
  };
  const data = await f.context.loadInbox(f.context.params(), 0);
  assert.deepEqual(calls, [[0, 30], [30, 30], [60, 30], [90, 30]]);
  assert.equal(data.items.length, 120);
  f.context.renderInbox(data);
  rows = [chat('new-chat', 'active', 'agent-1'), ...rows.filter(row => row.id !== 'chat-80')];
  f.context.renderInbox(await f.context.loadInbox(f.context.params(), 0));
  const ids = f.list.querySelectorAll('.chat-card').map(card => card.dataset.chatId);
  assert.equal(ids.length, 120);
  assert.equal(new Set(ids).size, 120);
  assert.equal(ids[0], 'new-chat');
  assert.equal(ids.includes('chat-80'), false);
  assert.equal(f.node('page-info').textContent, '120 dari 140 percakapan');
});

test('multi-page loads deduplicate moving chats, discard changed filters, and propagate failures', async () => {
  const f = fixture();
  f.context.inboxLimit = 120;
  const rows = Array.from({length: 140}, (_, i) => chat(`chat-${i}`, 'active', 'agent-1'));
  let calls = 0;
  f.context.request = async url => {
    calls++;
    const offset = Number(new URLSearchParams(url.split('?')[1]).get('page_id') || 0);
    const start = offset === 30 ? 29 : offset;
    return {headers: {get: () => '"version"'}, json: async () => ({
      pagination: 'cursor', revision: 1, next_page_id: offset < 90 ? String(offset + 30) : null,
      items: rows.slice(start, start + 30), total: 140})};
  };
  const data = await f.context.loadInbox(f.context.params(), 0);
  assert.equal(data.items.length, 119);
  assert.equal(new Set(data.items.map(row => row.id)).size, 119);
  calls = 0;
  f.context.request = async () => {
    calls++;
    f.node('search').value = 'another filter';
    return {json: async () => ({items: rows.slice(0, 100), total: 140})};
  };
  assert.equal(await f.context.loadInbox(f.context.params(), 0), null);
  assert.equal(calls, 1);
  f.context.request = async () => { throw new Error('Inbox unavailable'); };
  await assert.rejects(f.context.loadInbox(f.context.params(), 0), /Inbox unavailable/);
});

test('unchanged inbox reuses loaded pages and scrolling fetches only the new cursor tail', async () => {
  const f = fixture();
  f.context.fetch = async () => ({ok: false, status: 304, headers: {get: () => null}});
  assert.equal((await f.context.request('/api/agent/inbox')).status, 304);
  const rows = Array.from({length: 90}, (_, i) => chat(`chat-${i}`, 'active', 'agent-1'));
  const calls = [];
  f.context.request = async (url, options) => {
    const offset = Number(new URLSearchParams(url.split('?')[1]).get('page_id') || 0);
    const conditional = options.headers?.['If-None-Match'];
    calls.push({offset, conditional});
    if (conditional) return {status: 304, json() { throw new Error('304 has no body'); }};
    return {headers: {get: () => '"stable"'}, json: async () => ({
      pagination: 'cursor', revision: 1, total: rows.length, items: rows.slice(offset, offset + 30),
      next_page_id: offset + 30 < rows.length ? String(offset + 30) : null})};
  };
  assert.equal((await f.context.loadInbox(f.context.params(), 0)).items.length, 30);
  assert.equal((await f.context.loadInbox(f.context.params(), 0)).items.length, 30);
  assert.deepEqual(calls, [{offset: 0, conditional: undefined}, {offset: 0, conditional: '"stable"'}]);
  calls.length = 0;
  f.context.inboxLimit = 60;
  const expanded = await f.context.loadInbox(f.context.params(), 0);
  assert.equal(expanded.items.length, 60);
  assert.deepEqual(calls, [{offset: 0, conditional: '"stable"'}, {offset: 30, conditional: undefined}]);
  f.context.resetInbox();
  assert.equal(f.context.inboxSnapshot, null);
});

test('collapsible sections group loaded chats without losing chat selection or metadata', () => {
  const f = fixture();
  render(f, [chat('queue', 'queued', null), chat('other', 'active', 'agent-2'), chat('mine', 'active', 'agent-1')]);
  assert.deepEqual(f.list.children.map(node => node.dataset.section), ['page', 'mine', 'other']);
  const mine = f.list.children[1];
  assert.equal(mine.tag, 'details');
  assert.equal(mine.firstElementChild.textContent, 'My chats (1)');
  const card = mine.children[1];
  assert.equal(card.firstElementChild.attributes['aria-pressed'], 'true');
  assert.equal(card.children[1].hidden, false);
  assert.ok(card.className.includes('unread'));
  assert.match(card.title, /Grup uji.*Aktif.*Anda/);
  assert.equal(f.list.querySelectorAll('.chat-card').length, 3);
  const others = f.list.children[2];
  assert.equal(others.firstElementChild.textContent, 'Chats lainnya (2)');
  assert.deepEqual(others.children.slice(1).map(node => node.dataset.chatId), ['queue', 'other']);
  const waiting = others.children[1].querySelectorAll('.chat-owner')[0];
  assert.equal(waiting.textContent, 'Menunggu agen');
  assert.equal(waiting.className.includes('sr-only'), false);
  assert.equal(others.children[1].children[1].hidden, true);
  assert.equal(others.children[2].querySelectorAll('.chat-owner')[0].className.includes('sr-only'), true);
});

test('polling preserves collapse and node identity, and reassignment moves the existing selected card', () => {
  const f = fixture(), mine = chat('mine', 'active', 'agent-1'), other = chat('other', 'active', 'agent-2');
  render(f, [mine, other]);
  const group = f.list.children[1], card = group.children[1];
  group.open = false;
  render(f, [{...mine, preview: 'Pesan baru'}, other]);
  assert.equal(f.list.children[1], group);
  assert.equal(group.open, false);
  assert.equal(group.children[1], card);
  render(f, [chat('mine', 'queued', null), other]);
  const others = f.list.children.find(node => node.dataset.section === 'other');
  assert.equal(others.children[1], card);
  assert.equal(card.firstElementChild.attributes['aria-pressed'], 'true');
  assert.equal(card.children[1].hidden, true);
  assert.match(card.title, /Menunggu agen/);
  render(f, [mine, other]);
  assert.equal(f.list.children.find(node => node.dataset.section === 'mine').children[1], card);
  assert.equal(card.querySelectorAll('.chat-owner')[0].className.includes('sr-only'), true);
  assert.equal(f.list.querySelectorAll('.chat-card').length, 2);
});

test('archive remains a flat ordered list and filtered-out cards are removed', () => {
  const f = fixture();
  render(f, [chat('mine', 'active', 'agent-1'), chat('other', 'active', 'agent-2')]);
  const card = f.list.querySelectorAll('.chat-card')[0];
  f.context.view = 'closed';
  render(f, [chat('other', 'closed', 'agent-2'), chat('mine', 'closed', 'agent-1')]);
  assert.deepEqual(f.list.children.map(node => node.dataset.chatId), ['other', 'mine']);
  assert.equal(f.list.children[1], card);
  assert.equal(f.node('inbox-tabs').hidden, true);
  render(f, []);
  assert.equal(f.list.children.length, 0);
  assert.equal(f.node('list-empty').hidden, false);
});

test('navigation clears the inbox and hides Chats quick filters only in Supervise', () => {
  for (const [previous, next] of [['closed', 'open'], ['open', 'closed'], ['closed', 'supervise'], ['supervise', 'open']]) {
    const f = fixture();
    vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
    f.context.view = previous;
    render(f, [chat('old-a', previous === 'closed' ? 'closed' : 'active', 'agent-1'),
      chat('old-b', previous === 'closed' ? 'closed' : 'active', 'agent-2')]);
    assert.equal(f.list.querySelectorAll('.chat-card').length, 2);
    f.context.setView(next);
    assert.equal(f.node('quick-filters').hidden, ['closed', 'supervise'].includes(next));
    assert.equal(!!f.node('inbox-filters').hidden, false);
    assert.equal(f.list.querySelectorAll('.chat-card').length, 0);
    assert.equal(f.node('list-empty').hidden, true);
    assert.match(f.node('page-info').textContent, /Memuat/);
    assert.equal(f.node('archive-total').textContent, '');
    render(f, []);
    assert.equal(f.node('list-empty').hidden, false);
    assert.equal(f.node('page-info').textContent, '0 percakapan');
  }
});

test('Archives shows filtered totals without a navigation badge or inherited My chats filters', () => {
  const f = fixture();
  f.context.$ = id => id === 'count-closed' ? null : f.node(id);
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.node('owner').value = 'mine'; f.node('status-filter').value = 'queued';
  f.node('brand').value = 'old-group'; f.node('search').value = 'old-query';
  f.node('archive-owner').value = 'agent-2'; f.node('archive-search').value = 'old-archive-query';
  f.context.archiveDates = {date_from: '2026-11-01T00:00:00Z'};
  f.context.inboxLimit = 60;
  f.node('nav-closed').click();
  const query = new URLSearchParams(f.context.params());
  for (const name of ['owner', 'brand', 'status', 'q']) assert.equal(query.get(name), '');
  assert.equal(query.get('offset'), '0');
  assert.equal(query.get('sort'), 'newest');
  assert.equal(query.has('date_from'), false);
  assert.equal(f.node('owner').value, 'mine');
  assert.equal(f.node('search').value, 'old-query');
  f.context.renderInbox({items: [chat('mine', 'closed', 'agent-1')], total: 48, offset: 0,
    counts: {open: 0, closed: 48, queued: 0, mine: 0}});
  assert.equal(f.node('archive-total').textContent, '48 chats');
  assert.equal(f.node('page-info').textContent, '1 dari 48 percakapan');
  f.node('archive-owner').value = 'mine'; f.node('archive-search').value = 'uji';
  f.context.renderInbox({items: [chat('mine', 'closed', 'agent-1')], total: 3, offset: 0,
    counts: {open: 0, closed: 48, queued: 0, mine: 0}});
  assert.equal(f.node('archive-total').textContent, '3 chats');
  assert.equal(f.node('page-info').textContent, '1 dari 3 percakapan');
  assert.equal(new URLSearchParams(f.context.params()).get('owner'), 'mine');
  f.node('archive-reset').click();
  assert.equal(new URLSearchParams(f.context.params()).get('owner'), '');
  assert.equal(new URLSearchParams(f.context.params()).get('q'), '');
});

test('archive filter chips open explicitly, apply group and agent, and remove their actual query values', () => {
  const f = fixture();
  f.context.view = 'closed';
  f.node('archive-add-group').click();
  assert.equal(f.node('archive-group-filter').hidden, false);
  assert.equal(f.node('archive-group-filter').open, true);
  assert.equal(f.node('archive-add-filter').open, false);
  f.node('archive-group').value = 'test-group';
  const option = new Element('option', '', 'Grup uji'); option.value = 'test-group';
  f.node('archive-group').append(option);
  f.node('archive-group').change();
  f.node('archive-owner').value = 'agent-2';
  const agentOption = new Element('option', '', 'Agen uji'); agentOption.value = 'agent-2';
  f.node('archive-owner').append(agentOption);
  f.node('archive-sort').value = 'oldest'; f.node('archive-sort').change();
  const query = new URLSearchParams(f.context.params());
  assert.equal(query.get('brand'), 'test-group');
  assert.equal(query.get('owner'), 'agent-2');
  assert.equal(query.get('sort'), 'oldest');
  assert.equal(f.node('archive-group-label').textContent, 'Group: Grup uji');
  f.node('archive-remove-group').click();
  assert.equal(new URLSearchParams(f.context.params()).get('brand'), '');
  assert.equal(f.node('archive-group-filter').hidden, true);
  assert.equal(f.node('archive-add-group').disabled, false);
  f.context.view = 'open';
  assert.equal(new URLSearchParams(f.context.params()).has('sort'), false);
  assert.equal(new URLSearchParams(f.context.params()).has('date_from'), false);
});

test('archive tag filter stays separate from Chats and Supervise', () => {
  const f = fixture();
  f.context.view = 'closed';
  f.node('archive-add-tag').click();
  assert.equal(f.node('archive-tag-filter').hidden, false);
  f.context.selectArchiveTag('support');
  f.node('archive-tag').change();
  assert.equal(new URLSearchParams(f.context.params()).get('tag'), 'support');
  assert.equal(f.node('archive-tag-label').textContent, 'Tag: support');
  f.node('archive-tag').value = 'untagged';
  f.node('archive-tag').change();
  let query = new URLSearchParams(f.context.params());
  assert.equal(query.get('tag'), '');
  assert.equal(query.get('untagged'), 'true');
  assert.equal(f.node('archive-tag-label').textContent, 'Tag: Not tagged');
  f.context.selectArchiveTag('untagged');
  f.node('archive-tag').change();
  query = new URLSearchParams(f.context.params());
  assert.equal(query.get('tag'), 'untagged');
  assert.equal(query.has('untagged'), false);
  f.node('archive-remove-tag').click();
  query = new URLSearchParams(f.context.params());
  assert.equal(query.has('untagged'), false);
  assert.equal(query.get('tag'), '');
  assert.equal(f.node('archive-add-tag').disabled, false);
  f.context.selectArchiveTag('support');
  f.context.view = 'open';
  assert.equal(new URLSearchParams(f.context.params()).get('tag'), '');
  f.context.view = 'supervise';
  assert.equal(new URLSearchParams(f.context.params()).get('tag'), '');
  f.context.view = 'closed';
  assert.equal(new URLSearchParams(f.context.params()).get('tag'), 'support');
});

test('archive tag dropdown loads catalog and keeps a report selection while requests race', async () => {
  const f = fixture();
  f.context.view = 'closed';
  f.context.selectArchiveTag('old-tag');
  let resolveFirst;
  f.context.request = () => new Promise(resolve => { resolveFirst = resolve; });
  f.node('archive-tag-filter').open = true;
  const first = f.context.loadArchiveTags();
  f.context.request = async () => ({json: async () => ({items: [{tag: 'support', name: 'Support'}]})});
  await f.context.loadArchiveTags();
  resolveFirst({json: async () => ({items: [{tag: 'stale', name: 'Stale'}]})});
  await first;
  assert.deepEqual(f.node('archive-tag').options.map(item => [item.value, item.textContent]), [
    ['', 'All tags'], ['untagged', 'Not tagged'], ['tag:support', 'Support'], ['tag:old-tag', 'old-tag']
  ]);
  assert.equal(f.node('archive-tag').value, 'tag:old-tag');
  f.context.request = async () => { throw new Error('offline'); };
  await f.context.loadArchiveTags();
  assert.match(f.node('archive-tag-status').textContent, /offline/);
  assert.equal(f.node('archive-tag').value, 'tag:old-tag');
});

test('archive custom dates include the whole local end day and reject invalid ranges without changing the applied filter', () => {
  const f = fixture();
  f.context.view = 'closed'; f.context.inboxLimit = 60;
  f.node('archive-date-preset').value = 'custom';
  f.node('archive-date-from').value = '2026-10-31';
  f.node('archive-date-to').value = '2026-11-01';
  f.node('archive-apply-dates').click();
  let query = new URLSearchParams(f.context.params());
  assert.equal(query.get('date_from'), new Date('2026-10-31T00:00:00').toISOString());
  assert.equal(query.get('date_to'), new Date('2026-11-02T00:00:00').toISOString());
  assert.equal(query.get('offset'), '0');
  const applied = f.context.params(), calls = f.filterCalls();
  f.node('archive-date-from').value = '2026-11-03';
  f.node('archive-apply-dates').click();
  assert.match(f.node('archive-date-error').textContent, /tanggal akhir tidak boleh/);
  assert.equal(f.context.params(), applied);
  assert.equal(f.filterCalls(), calls);
  f.node('archive-remove-date').click();
  query = new URLSearchParams(f.context.params());
  assert.equal(query.has('date_from'), false);
  assert.equal(query.has('date_to'), false);
  assert.equal(f.node('archive-date-error').textContent, '');
});

test('archive date presets use local calendar days and month boundaries', () => {
  const f = fixture();
  const clock = '2026-03-08T12:00:00Z';
  f.context.Date = class extends Date { constructor(...args) { super(...(args.length ? args : [clock])); } };
  f.context.serverClock = {now: Date.parse(clock), receivedAt: 0};
  f.context.view = 'closed';
  const today = new Date(clock); today.setHours(0, 0, 0, 0);
  const tomorrow = new Date(today); tomorrow.setDate(tomorrow.getDate() + 1);
  for (const [preset, days] of [['today', 0], ['yesterday', 1], ['last7', 6], ['last30', 29], ['month', null], ['lastmonth', null]]) {
    f.node('archive-date-preset').value = preset;
    const option = new Element('option', '', preset); option.value = preset;
    f.node('archive-date-preset').replaceChildren(option);
    f.node('archive-date-preset').change();
    const start = new Date(today);
    let end = new Date(tomorrow);
    if (days !== null) start.setDate(start.getDate() - days);
    if (preset === 'yesterday') end = new Date(today);
    if (preset === 'month') start.setDate(1);
    if (preset === 'lastmonth') {
      start.setDate(1); start.setMonth(start.getMonth() - 1);
      end = new Date(today.getFullYear(), today.getMonth(), 1);
    }
    const query = new URLSearchParams(f.context.params());
    assert.equal(query.get('date_from'), start.toISOString(), preset);
    assert.equal(query.get('date_to'), end.toISOString(), preset);
  }
});

test('Today uses the server clock even when the browser clock is 1970 and advances across local midnight', async () => {
  const f = fixture();
  const serverTime = new Date(2026, 10, 13, 23, 59, 59);
  let elapsed = 500;
  f.context.Date = class extends Date { constructor(...args) { super(...(args.length ? args : [0])); } };
  f.context.performance = {now: () => elapsed};
  f.context.fetch = async () => ({ok: true, headers: {get: () => serverTime.toUTCString()}});
  await f.context.request('/api/agent/me');
  f.context.view = 'closed';
  f.node('archive-date-preset').value = 'today';
  const option = new Element('option', '', 'Today'); option.value = 'today';
  f.node('archive-date-preset').replaceChildren(option);
  for (const [advance, day] of [[0, 13], [2000, 14]]) {
    elapsed += advance;
    f.node('archive-date-preset').change();
    const query = new URLSearchParams(f.context.params());
    assert.equal(query.get('date_from'), new Date(2026, 10, day).toISOString());
    assert.equal(query.get('date_to'), new Date(2026, 10, day + 1).toISOString());
    assert.equal(f.node('archive-date-label').textContent, 'Date: Today');
    assert.equal(f.node('archive-date-error').textContent, '');
  }
});

test('date presets report unavailable server time instead of using an incorrect browser clock', async () => {
  const f = fixture();
  f.context.view = 'closed';
  f.node('archive-date-preset').value = 'today';
  const option = new Element('option', '', 'Today'); option.value = 'today';
  f.node('archive-date-preset').replaceChildren(option);
  for (const header of [null, 'invalid']) {
    f.context.fetch = async () => ({ok: true, headers: {get: () => header}});
    await f.context.request('/api/agent/me');
    f.node('archive-date-preset').change();
    assert.match(f.node('archive-date-error').textContent, /Waktu server belum tersedia/);
    assert.equal(new URLSearchParams(f.context.params()).has('date_from'), false);
    assert.equal(f.filterCalls(), 0);
  }
});

test('session reset works with the actual login page DOM without fabricating removed counters', () => {
  const f = fixture();
  const html = fs.readFileSync(path.join(__dirname, '../static/agent.html'), 'utf8');
  const ids = new Set([...html.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]));
  f.context.$ = id => ids.has(id) ? f.node(id) : null;
  f.node('count-open').textContent = '3';
  f.node('archive-total').textContent = '7 chats';
  assert.doesNotThrow(() => f.context.resetSession());
  assert.equal(f.node('count-open').textContent, '0');
  assert.equal(f.node('archive-total').textContent, '');
});

test('adjacent inbox tabs retain both counts and select their own scope even when empty', () => {
  const f = fixture();
  f.node('owner').value = '';
  f.node('status-filter').value = 'queued';
  f.context.resetSession();
  assert.equal(new URLSearchParams(f.context.params()).get('owner'), 'mine');
  assert.equal(f.node('inbox-tabs').hidden, true);
  f.context.renderInbox({items: [chat('mine', 'active', 'agent-1')], total: 1, offset: 0,
    counts: {open: 3, closed: 0, queued: 2, mine: 1}});
  assert.deepEqual(f.list.children.map(node => node.dataset.section), ['page', 'mine']);
  assert.equal(f.node('inbox-tabs').hidden, false);
  assert.equal(String(f.node('waiting-count').textContent), '2');
  assert.equal(String(f.node('my-chats-count').textContent), '1');
  assert.equal(f.node('my-chats').attributes['aria-pressed'], 'true');
  assert.equal(f.node('waiting-chats').attributes['aria-pressed'], 'false');
  f.node('search').value = 'Unrelated search';
  f.node('brand').value = 'Other group';
  f.context.inboxLimit = 60;
  f.node('waiting-chats').click();
  const params = new URLSearchParams(f.context.params());
  assert.equal(params.get('owner'), '');
  assert.equal(params.get('status'), 'queued');
  assert.equal(params.get('q'), '');
  assert.equal(params.get('brand'), '');
  assert.equal(f.filterCalls(), 1);
  assert.equal(params.get('offset'), '0');
  f.context.renderInbox({items: [chat('queue', 'queued', null)], total: 1, offset: 0,
    counts: {open: 6, closed: 0, queued: 2, mine: 4}});
  assert.equal(f.list.children[1].firstElementChild.textContent, 'Menunggu agen (1)');
  assert.equal(String(f.node('waiting-count').textContent), '2');
  assert.equal(String(f.node('my-chats-count').textContent), '4');
  assert.equal(f.node('my-chats').attributes['aria-pressed'], 'false');
  assert.equal(f.node('waiting-chats').attributes['aria-pressed'], 'true');
  assert.match(f.node('my-chats').attributes['aria-label'], /4 chat milik Anda/);
  f.node('waiting-chats').click();
  assert.equal(new URLSearchParams(f.context.params()).get('status'), 'queued');
  f.node('brand').value = 'Other group';
  f.node('search').value = 'Old search';
  f.context.inboxLimit = 60;
  f.node('my-chats').click();
  assert.equal(new URLSearchParams(f.context.params()).get('owner'), 'mine');
  assert.equal(new URLSearchParams(f.context.params()).get('status'), '');
  assert.equal(new URLSearchParams(f.context.params()).get('brand'), '');
  assert.equal(new URLSearchParams(f.context.params()).get('q'), '');
  assert.equal(new URLSearchParams(f.context.params()).get('offset'), '0');
  assert.equal(f.node('my-chats').focused, true);
  f.context.renderInbox({items: [], total: 0, offset: 0,
    counts: {open: 0, closed: 0, queued: 0, mine: 0}});
  assert.equal(f.node('inbox-tabs').hidden, true);
  assert.equal(String(f.node('waiting-count').textContent), '0');
  assert.equal(f.node('waiting-chats').hidden, true);
  assert.equal(String(f.node('my-chats-count').textContent), '0');
  assert.equal(f.node('my-chats').attributes['aria-pressed'], 'true');
  f.node('waiting-chats').click();
  f.context.renderInbox({items: [], total: 0, offset: 0,
    counts: {open: 0, closed: 0, queued: 0, mine: 0}});
  assert.equal(f.node('waiting-chats').attributes['aria-pressed'], 'true');
  assert.equal(f.node('inbox-tabs').hidden, false);
  assert.equal(String(f.node('waiting-count').textContent), '0');
  assert.equal(String(f.node('my-chats-count').textContent), '0');
  f.node('my-chats').click();
  assert.equal(new URLSearchParams(f.context.params()).get('owner'), 'mine');
  f.node('filter-all').click();
  assert.equal(f.node('my-chats').attributes['aria-pressed'], 'false');
  assert.equal(f.node('waiting-chats').attributes['aria-pressed'], 'false');
});

test('Supervise uses a server scope, preserves agent filtering, and cannot operate an owned chat', () => {
  const f = fixture();
  f.node('nav-supervise').click();
  assert.equal(new URLSearchParams(f.context.params()).get('scope'), 'supervise');
  f.node('owner').value = 'agent-2';
  assert.equal(new URLSearchParams(f.context.params()).get('owner'), 'agent-2');
  render(f, [chat('other', 'active', 'agent-2')]);
  assert.equal(f.list.children[1].firstElementChild.textContent, 'Supervised chats (1)');
  assert.equal(f.node('inbox-tabs').hidden, true);
  assert.equal(f.list.querySelectorAll('.chat-card')[0].children[1].hidden, true);
  vm.runInContext(section('function ownsChat()', 'function renderProfile('), f.context);
  f.context.activeChat = {status: 'active', agent_id: 'agent-1', current_thread_id: 'thread-1', thread: {id: 'thread-1'}};
  assert.equal(f.context.ownsChat(), false);
  f.node('my-chats').click();
  assert.equal(f.context.view, 'open');
  assert.equal(new URLSearchParams(f.context.params()).get('scope'), '');
  assert.equal(new URLSearchParams(f.context.params()).get('owner'), 'mine');
});

test('resetting an account session preserves the selected appearance without changing the theme switch', () => {
  const f = fixture();
  f.context.document.body = new Element('body');
  vm.runInContext(section('function renderTheme(', 'function initializeTheme('), f.context);
  f.context.renderTheme(false);
  f.context.resetSession();
  assert.ok(f.context.document.body.className.split(' ').includes('theme-light'));
  assert.equal(f.node('theme-toggle').attributes['aria-checked'], 'false');
});

test('Team routes the selected profile to policy/reports and clears its state on logout', () => {
  const f = fixture(), settings = [], reports = [];
  let navigation, cleared = 0;
  f.context.me = {id: 'admin', role: 'admin'}; f.context.team = [{id: 'chosen'}];
  f.context.showError = error => { throw error; };
  f.context.Team = {leave() {}, clear() { cleared++; }, open(user, people, callbacks) { navigation = callbacks; }};
  f.context.Settings.open = async (...args) => settings.push(args);
  f.context.Reports.open = async (...args) => reports.push(args);
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.context.setView('team');
  assert.equal(f.node('team-panel').hidden, false);
  assert.equal(f.node('conversation-workspace').hidden, true);
  assert.equal(f.node('workspace-title').textContent, 'Team');
  navigation.policy('chosen');
  assert.equal(settings[0][3], 'settings'); assert.equal(settings[0][4], 'chosen');
  f.context.setView('team'); navigation.performance('chosen');
  assert.equal(reports[0][4], 'chosen');
  f.context.setView('team'); navigation.groups();
  assert.equal(settings[1][4], '');
  settings[1][2](true);
  assert.equal(cleared, 1);
  assert.equal(f.context.me, null);
  assert.equal(f.node('dashboard').hidden, true);
});

test('Team login reset sends the protected request and decodes the cleared-attempt count', async () => {
  const f = fixture();
  let navigation;
  f.context.me = {id: 'admin', role: 'admin'}; f.context.team = [];
  f.context.Team.open = (_user, _people, callbacks) => { navigation = callbacks; };
  f.context.fetch = async (path, options) => {
    assert.equal(path, '/api/admin/agents/chosen/login-attempts');
    assert.equal(options.method, 'DELETE');
    assert.equal(options.headers['X-Requested-With'], 'chat-platform');
    return {ok: true, headers: new Map(), json: async () => ({ok: true, cleared_attempts: 5})};
  };
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.context.setView('team');
  assert.deepEqual(await navigation.resetLoginAttempts('chosen'), {ok: true, cleared_attempts: 5});
});

test('Reports is separate from chats and clears its state on navigation and session reset', () => {
  const f = fixture();
  let opened = 0, left = 0;
  f.context.team = [];
  f.context.showError = error => { throw error; };
  f.context.Reports = {open() { opened++; return Promise.resolve(); }, leave() { left++; }};
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.context.setView('reports');
  assert.equal(opened, 1);
  assert.equal(f.node('reports-panel').hidden, false);
  assert.equal(f.node('conversation-workspace').hidden, true);
  assert.equal(f.node('search-form').hidden, true);
  assert.equal(f.node('nav-reports').attributes['aria-current'], 'page');
  vm.runInContext(section('function ownsChat()', 'function renderProfile('), f.context);
  f.context.activeChat = {status: 'active', agent_id: 'agent-1', current_thread_id: 'thread-1', thread: {id: 'thread-1'}};
  assert.equal(f.context.ownsChat(), false);
  f.context.setView('open');
  assert.equal(f.node('reports-panel').hidden, true);
  assert.equal(f.node('conversation-workspace').hidden, false);
  f.context.resetSession();
  assert.equal(left, 3);
  assert.equal(f.node('reports-panel').hidden, true);
});

test('Archives stays read-only even when the selected chat starts a new active visit', async () => {
  const f = fixture();
  f.context.view = 'closed';
  vm.runInContext(section('function ownsChat()', 'function renderProfile('), f.context);
  f.context.activeChat = {status: 'active', agent_id: 'agent-1', current_thread_id: 'thread-2', thread: {id: 'thread-2'}};
  assert.equal(f.context.ownsChat(), false);
  render(f, [chat('mine', 'active', 'agent-1')]);
  assert.equal(f.list.querySelectorAll('.chat-card')[0].children[1].hidden, true);
  f.context.showError = error => { f.node('error').textContent = error.message; };
  f.context.request = () => { throw new Error('Must not fetch a close candidate from Archives'); };
  await f.context.openCloseChat('mine');
  assert.match(f.node('error').textContent, /Tutup chat hanya/);
});

test('card close opens confirmation without selecting or closing, then submits the bound thread once', async () => {
  const f = fixture(), posts = [];
  f.context.request = async () => ({json: async () => ({
    name: 'Pelanggan uji', agent_id: 'agent-1', status: 'active',
    current_thread_id: 'thread-1', thread: {id: 'thread-1'}, tag_reminder: true, tags: []
  })});
  f.context.post = async (url, body, thread) => { posts.push({url, thread}); };
  render(f, [chat('mine', 'active', 'agent-1')]);
  const card = f.list.querySelectorAll('.chat-card')[0];
  await card.children[1].click();
  assert.equal(f.node('close-dialog').open, true);
  assert.equal(f.node('close-tag-reminder').hidden, false);
  assert.equal(f.context.selected, 'mine');
  assert.equal(posts.length, 0);
  await f.context.confirmCloseChat();
  assert.deepEqual(posts, [{url: '/api/agent/chats/mine/close', thread: 'thread-1'}]);
  assert.equal(f.node('close-dialog').open, false);
  assert.equal(f.context.actionSending, false);
});

test('close tag reminder is absent when the visit already has tags or policy is disabled', async () => {
  for (const [remind, tags] of [[true, ['support']], [false, []]]) {
    const f = fixture();
    f.context.request = async () => ({json: async () => ({
      name: 'Synthetic', agent_id: 'agent-1', status: 'active',
      current_thread_id: 'thread-1', thread: {id: 'thread-1'}, tag_reminder: remind, tags
    })});
    await f.context.openCloseChat('mine');
    assert.equal(f.node('close-dialog').open, true);
    assert.equal(f.node('close-tag-reminder').hidden, true);
  }
});

test('close confirmation rejects other owners and stale sessions without sending a close', async () => {
  const f = fixture();
  let posts = 0;
  f.context.showError = error => { f.node('error').textContent = error.message; };
  f.context.post = async () => { posts++; };
  f.context.request = async () => ({json: async () => ({
    name: 'Pelanggan uji', agent_id: 'agent-2', status: 'active',
    current_thread_id: 'thread-1', thread: {id: 'thread-1'}
  })});
  await f.context.openCloseChat('other');
  assert.match(f.node('error').textContent, /bukan lagi/);
  assert.notEqual(f.node('close-dialog').open, true);
  f.context.closeContext = {chatId: 'mine', threadId: 'old-thread', stamp: 0};
  f.node('close-dialog').open = true;
  f.context.epoch = 1;
  await f.context.confirmCloseChat();
  assert.equal(posts, 0);
  assert.match(f.node('close-error').textContent, /sudah tidak berlaku/);
});

test('closing the open own chat shows confirmation instantly from local state with Close and archive focused', async () => {
  const f = fixture();
  vm.runInContext(section('function ownsChat()', 'function canSuperviseNote('), f.context);
  Object.assign(f.context, {selected: 'mine', activeChat: {id: 'mine', name: 'Pelanggan uji', agent_id: 'agent-1',
    status: 'active', current_thread_id: 'thread-1', thread: {id: 'thread-1'}, tag_reminder: false, tags: []},
  request() { throw new Error('Must not fetch the chat that is already open'); }});
  await f.context.openCloseChat('mine', f.node('close'));
  assert.equal(f.node('close-dialog').open, true);
  assert.equal(f.node('confirm-close').focused, true);
  assert.deepEqual({...f.context.closeContext, trigger: undefined}, {chatId: 'mine', threadId: 'thread-1', stamp: 0, trigger: undefined});
});

test('LiveChat keyboard shortcuts navigate chats, open close confirmation and ignore plain typing', () => {
  const f = fixture(), selected = [], closed = [];
  vm.runInContext(section('const SHORTCUTS', "\ndocument.addEventListener('keydown', event => {\n  if (!me"), f.context);
  Object.assign(f.context, {HTMLElement: Element, privateMode: false,
    selectChat: (id, thread) => { selected.push([id, thread]); f.context.selected = id; },
    openCloseChat: (id, trigger) => closed.push([id, trigger])});
  render(f, [chat('one', 'active', 'agent-1'), chat('two', 'active', 'agent-1'), chat('three', 'active', 'agent-1')]);
  f.context.selected = 'one';
  const key = (code, extra = {}) => f.context.handleShortcut({code, key: '', target: {}, ...extra});
  assert.equal(key('ArrowDown', {altKey: true}), true);
  assert.deepEqual(selected.at(-1), ['two', null]);
  assert.equal(key('ArrowUp', {altKey: true}), true);
  assert.deepEqual(selected.at(-1), ['one', null]);
  assert.equal(key('Backspace', {ctrlKey: true, altKey: true}), true);
  assert.deepEqual(closed, [['one', f.node('close')]]);
  assert.equal(key('KeyM'), false);
  assert.equal(key('ArrowDown'), false);
  assert.equal(selected.length, 2);
});

test('direct header close still requires confirmation and cancel restores focus to its icon', async () => {
  const f = fixture();
  let posts = 0;
  f.node('close').isConnected = true;
  f.context.request = async () => ({json: async () => ({
    name: 'Pelanggan uji', agent_id: 'agent-1', status: 'active',
    current_thread_id: 'thread-1', thread: {id: 'thread-1'}
  })});
  f.context.post = async () => { posts++; };
  await f.node('close').click();
  assert.equal(f.node('close-dialog').open, true);
  assert.equal(posts, 0);
  f.node('cancel-close').click();
  assert.equal(f.node('close-dialog').open, false);
  assert.equal(f.node('close').focused, true);
  assert.equal(posts, 0);
});

test('Automate is a dedicated admin view, not general settings, and chat navigation still restores the inbox', () => {
  const f = fixture(), opened = [], errors = [];
  f.context.me.role = 'admin';
  f.context.request = () => {};
  f.context.showError = error => errors.push(error.message);
  f.context.Settings.open = async (...args) => { opened.push(args); };
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.context.setView('automate');
  assert.equal(f.node('automate-panel').hidden, false);
  assert.equal(f.node('settings-panel').hidden, true);
  assert.equal(f.node('conversation-workspace').hidden, true);
  assert.equal(f.node('search-form').hidden, true);
  assert.equal(f.node('nav-automate').attributes['aria-current'], 'page');
  assert.equal(opened[0][3], 'canned-page');
  f.context.setView('open');
  assert.equal(f.node('automate-panel').hidden, true);
  assert.equal(f.node('conversation-workspace').hidden, false);
  f.context.me.role = 'agent';
  f.context.setView('automate');
  assert.equal(f.context.view, 'open');
  assert.equal(opened.length, 1);
  assert.match(errors[0], /Hanya admin/);
 f.context.setView('settings');
 assert.equal(f.node('settings-panel').hidden, false);
 assert.equal(opened[1][1].role, 'agent');
 assert.equal(opened[1][3], 'settings');
});

test('reload restores the menu and Settings subpage from the URL without allowing an admin-only view', () => {
  const f = fixture(), opened = [], errors = [];
  f.context.me.role = 'agent';
  f.context.request = () => {};
  f.context.showError = error => errors.push(error.message);
  f.context.Settings.open = async (...args) => { opened.push(args); };
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.context.setView('closed');
  assert.equal(f.context.location.hash, '#closed');
  f.context.view = 'open'; f.context.restoreView();
  assert.equal(f.context.view, 'closed');
  f.context.location.hash = '#settings/tags'; f.context.restoreView();
  assert.equal(f.context.view, 'settings');
  assert.equal(opened.at(-1)[6], 'tags');
  opened.at(-1)[5].settings('tags');
  assert.equal(f.context.location.hash, '#settings/tags');
  for (const hash of ['#automate', '#missing', '#closed/tags', '#settings/tags/invalid']) {
    f.context.location.hash = hash; f.context.restoreView();
    assert.equal(f.context.view, 'open');
    assert.equal(f.context.location.hash, '#open');
  }
  assert.equal(errors.length, 4);
});

test('Extension restores its submenus, redirects the old knowledge URL and rejects non-admins', () => {
  const f = fixture(), opened = [], errors = [];
  f.context.me.role = 'admin';
  f.context.request = () => {};
  f.context.showError = error => errors.push(error.message);
  f.context.Settings.open = async (...args) => { opened.push(args); };
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.context.location.hash = '#extension/api'; f.context.restoreView();
  assert.equal(f.context.view, 'extension');
  assert.equal(f.node('settings-panel').hidden, false);
  assert.equal(f.node('nav-extension').attributes['aria-current'], 'page');
  assert.equal(opened.at(-1)[3], 'extension');
  assert.equal(opened.at(-1)[6], 'api');
  opened.at(-1)[5].settings('api');
  assert.equal(f.context.location.hash, '#extension/api');
  f.context.location.hash = '#extension/ai'; f.context.restoreView();
  assert.equal(opened.at(-1)[6], 'ai');
  f.context.location.hash = '#extension/harness'; f.context.restoreView();
  assert.equal(opened.at(-1)[6], 'panels');
  opened.at(-1)[5].settings('panels');
  assert.equal(f.context.location.hash, '#extension/panels');
  f.context.location.hash = '#settings/knowledge'; f.context.restoreView();
  assert.equal(f.context.view, 'extension');
  assert.equal(opened.at(-1)[6], 'knowledge');
  f.context.me.role = 'agent';
  f.context.location.hash = '#extension/knowledge'; f.context.restoreView();
  assert.equal(f.context.view, 'open');
  assert.match(errors.at(-1), /tidak tersedia/);
});

test('new navigation remains usable with old markup during deployment', () => {
  const f = fixture({withoutExtension: true}), opened = [];
  f.context.me.role = 'admin';
  f.context.request = () => {};
  f.context.showError = error => { throw error; };
  f.context.Settings.open = async (...args) => { opened.push(args); };
  vm.runInContext(section('function setView(', 'function filterChanged('), f.context);
  f.context.location.hash = '#settings/knowledge'; f.context.restoreView();
  assert.equal(f.context.view, 'settings');
  assert.equal(opened.at(-1)[6], 'knowledge');
  f.context.setView('open');
  assert.equal(f.node('conversation-workspace').hidden, false);
});

test('chatting time follows the server clock like LiveChat and stops when the visit closes', () => {
  const node = {textContent: ''};
  const context = vm.createContext({$: () => node, activeChat: null, Date, performance: {now: () => 5000},
    serverClock: {now: Date.parse('2026-12-04T00:06:53Z'), receivedAt: 5000}});
  vm.runInContext(section('function chattingTime(', 'function renderCustomerLocalTime('), context);
  context.activeChat = {thread: {created_at: '2026-12-04T00:00:00+00:00', closed_at: null}};
  context.renderChattingTime();
  assert.equal(node.textContent, '6 min 53 s');
  context.performance.now = () => 3605000;
  context.renderChattingTime();
  assert.equal(node.textContent, '1 h 6 min');
  context.activeChat = {thread: {created_at: '2026-12-04T00:00:00+00:00', closed_at: '2026-12-04T00:00:42+00:00'}};
  context.renderChattingTime();
  assert.equal(node.textContent, '42 s');
  context.activeChat = null;
  context.renderChattingTime();
  assert.equal(node.textContent, '');
});

test('agent requests retry only server-marked safe 503 responses, with a bounded number of attempts', async () => {
  const response = (status, safe) => ({status, ok: status < 400,
    headers: {get: name => name === 'X-Chat-Retry' && safe ? 'safe' : name === 'Date' ? null : null},
    json: async () => ({detail: `status ${status}`})});
  const run = async replies => {
    const calls = [], delays = [];
    const context = vm.createContext({
      epoch: 1, serverClock: null, performance: {now: () => 0},
      fetch: async (url, options) => { calls.push(options.body); return replies.shift(); },
      setTimeout: (resolve, delay) => { delays.push(delay); resolve(); }, Promise, Date, Number, Error
    });
    vm.runInContext(source.slice(source.indexOf('async function request('),
      source.indexOf('function showError(')), context);
    let error = null;
    try { await context.request('/api/agent/chats/C/close', {method: 'POST', body: '{}'}); }
    catch (caught) { error = caught; }
    return {calls, delays, error};
  };
  let result = await run([response(503, true), response(503, true), response(200)]);
  assert.equal(result.error, null);
  assert.deepEqual(result.calls, ['{}', '{}', '{}']);
  assert.deepEqual(result.delays, [1000, 2000]);
  result = await run([response(503, false)]);
  assert.equal(result.calls.length, 1);
  assert.equal(result.error.status, 503);
  result = await run([1, 2, 3, 4, 5].map(() => response(503, true)));
  assert.equal(result.calls.length, 4);
  assert.equal(result.error.status, 503);
});
