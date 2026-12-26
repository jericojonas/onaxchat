const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const operationalAgents = vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/chat-ui.js'), 'utf8') + '\nChatUI.operationalAgents;');

class Element {
  constructor(tag, text = '') {
    this.tag = tag; this.text = text; this.children = []; this.dataset = {}; this.attributes = {};
    this.value = ''; this.listeners = {}; this.className = ''; this.open = false;
    this.style = {setProperty(key, value) { this[key] = value; }};
    this.classList = {
      add: name => this.classList.toggle(name, true),
      toggle: (name, enabled) => {
        const values = new Set(this.className.split(' ')); if (enabled) values.add(name); else values.delete(name);
        this.className = [...values].join(' ');
      }
    };
  }
  get textContent() { return this.text + this.children.map(node => node.textContent).join(''); }
  set textContent(value) { this.text = value; this.replaceChildren(); }
  get firstElementChild() { return this.children[0]; }
  get selectedOptions() { return this.children.filter(option => option.value === this.value); }
  append(...nodes) { for (const node of nodes) { this.children.push(node); node.parent = this; } }
  replaceChildren(...nodes) {
    this.children = []; this.append(...nodes);
    if (this.tag === 'select') this.value = nodes[0]?.value || '';
  }
  setAttribute(key, value) { this.attributes[key] = value; }
  getBoundingClientRect() { return {width: this.width ?? 640}; }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  click() { return this.listeners.click?.({preventDefault() {}}); }
  change() { return this.listeners.change?.({}); }
  submit() { return this.listeners.submit?.({preventDefault() {}}); }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
  remove() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1); }
  querySelectorAll(selector) {
    return this.children.flatMap(node => [
      ...(selector === '[data-report]' && node.dataset.report !== undefined ? [node] : []),
      ...node.querySelectorAll(selector)
    ]);
  }
}
const settle = () => new Promise(resolve => setImmediate(resolve));
function fixture() {
  let observer;
  const nodes = new Map(), storage = new Map(), calls = [], downloads = [];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, new Element(['reports-period', 'reports-group', 'reports-owner'].includes(id) ? 'select' : 'div'));
    return nodes.get(id);
  };
  node('reports-period').replaceChildren(...[
    ['today', 'Today'], ['last7', 'Last 7 days'], ['custom', 'Custom period']
  ].map(([value, name]) => { const item = new Element('option', name); item.value = value; return item; }));
  const result = {
    generated_at: '2026-11-13T07:00:00Z',
    summary: {total_chats: 3, closed_chats: 2, customers: 2, first_response_seconds: null, duration_seconds: 60, agent_messages: 4},
    daily: [{date: '2026-11-13', total_chats: 3, closed_chats: 2, first_response_seconds: null, duration_seconds: 60}],
    hourly: Array.from({length: 24}, (_, hour) => ({hour, total_chats: hour === 12 ? 3 : 0})),
    groups: [{id: 'group-a', name: 'Kaisar', total_chats: 3, customers: 2}],
    agents: [{id: 'agent-1', name: 'Agen', assigned_chats: 3, public_replies: 4, first_response_seconds: null, duration_seconds: 60}],
    rows: [{thread_id: 'visit-1', chat_id: 'chat-1', customer_id: 'customer-1', group_name: 'Kaisar',
      agent_name: '=FORMULA("test")', created_at: '2026-11-13T07:00:00Z', duration_seconds: 60, tags: ['support']}],
    tag_usage: {tagged: 1, untagged: 2, rows: [{tag: 'support', visits: 1, percentage: 100}],
      daily: [{date: '2026-11-13', tagged: 1, untagged: 2, tags: {support: 1}}]},
    missed: {total: 1, unknown_legacy: 0,
      daily: [{date: '2026-11-13', missed_chats: 1, hours: Array.from({length: 24}, (_, hour) => hour === 12 ? 1 : 0)}],
      hourly: Array.from({length: 24}, (_, hour) => ({hour, missed_chats: hour === 12 ? 1 : 0}))},
    availability: {seconds: 3600, known_seconds: 7200, unknown_seconds: 3600, chats: {online: 1, offline: 1, unknown: 1},
      daily: [{date: '2026-11-13', available_seconds: 3600}],
      chat_daily: [{date: '2026-11-13', online: 1, offline: 1, unknown: 1}],
      chat_hourly: Array.from({length: 24}, (_, hour) => ({hour, online: 0, offline: 0, unknown: 0}))},
    forms: [{id: 'form-1', group_id: 'group-a', group_name: 'Kaisar', widget_id: 'group-a', first_recorded: '2026-11-13T07:00:00Z',
      filled: 1, questions: [{id: 'category', label: 'Keperluan', type: 'select', required: true, answers: 1,
        choices: [{answer: 'Support', count: 1, percentage: 100}]}]}],
    status_activity: {days: [{date: '2026-11-13', start: '2026-11-13T00:00:00Z', end: '2026-11-14T00:00:00Z',
      measured_to: '2026-11-13T07:00:00Z', agents: [{id: 'agent-1', name: 'Agen', accepting_seconds: 3600,
        not_accepting_seconds: 0, logged_out_seconds: 0, unknown_seconds: 21600,
        segments: [{start: '2026-11-13T06:00:00Z', end: '2026-11-13T07:00:00Z', state: 'accepting'}]}]}]},
    timezone: 'UTC'
  };
  let handler = async () => ({json: async () => structuredClone(result)});
  const user = {id: 'agent-1', role: 'admin', visible_groups: ['group-a'], group_catalog: [
    {id: 'group-a', name: 'Kaisar', logo_url: '/api/groups/group-a/logo?v=1'}]};
  const context = vm.createContext({
    document: {getElementById: node, body: new Element('body'),
      createElementNS(namespaceURI, tag) { const item = new Element(tag); item.namespaceURI = namespaceURI; return item; },
      createTextNode(text) { return new Element('#text', text); }},
    ChatUI: {operationalAgents, element: (tag, cls, text = '') => { const item = new Element(tag, text); item.className = cls; return item; },
      date: value => value.slice(0, 10), time: value => value.slice(11, 16),
      avatar: (node, name) => { node.textContent = name[0]; }},
    Option: function(text, value) { const item = new Element('option', text); item.value = value; return item; },
    URLSearchParams, Blob, setTimeout: fn => fn(),
    URL: {createObjectURL(blob) { downloads.push(blob); return 'blob:report'; }, revokeObjectURL() {}},
    localStorage: {getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value)},
    serverClock: {now: Date.parse('2026-11-13T07:00:00Z'), receivedAt: 0}, performance: {now: () => 0},
    ResizeObserver: class {
      constructor(callback) { this.callback = callback; this.targets = new Set(); observer = this; }
      observe(target) { this.targets.add(target); }
      disconnect() { this.targets.clear(); }
    }
  });
  const agent = fs.readFileSync(path.join(__dirname, '../static/agent.js'), 'utf8');
  vm.runInContext(agent.slice(agent.indexOf('function dateRange('), agent.indexOf('function applyArchiveDates(')), context);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/reports.js'), 'utf8') + '\nglobalThis.reports = Reports;', context);
  const request = async url => { calls.push(url); return handler(url); };
  return {context, node, storage, downloads, calls, result, user,
    resize(width) {
      for (const target of observer.targets) target.width = width;
      observer.callback([...observer.targets].map(target => ({target})));
    },
    observedCharts: () => observer.targets.size,
    setHandler: fn => { handler = fn; },
    async open(account = user, agentId = '', archiveCallback = null) {
      await context.reports.open(request, account, [{id: 'agent-1', name: 'Agen'}], context.dateRange, agentId, archiveCallback); await settle();
    },
    nav(id) { return node('reports-menu').querySelectorAll('[data-report]').find(item => item.dataset.report === id); }
  };
}

test('chart geometry follows container width without growing taller and observers stop when leaving Reports', async () => {
  const f = fixture(); await f.open();
  const svg = f.node('reports-content').children[0].children.find(node => node.tag === 'svg');
  for (const width of [1000, 320, 152]) {
    f.resize(width);
    assert.equal(svg.attributes.viewBox, `0 0 ${width} 200`);
    assert.equal(svg.children.find(node => node.tag === 'line').attributes.x2, String(width - 20));
  }
  assert.ok(f.observedCharts() > 0);
  f.context.reports.leave();
  assert.equal(f.observedCharts(), 0);
});

test('Team opens the selected agent performance report with one filtered request', async () => {
  const f = fixture(); await f.open(f.user, 'agent-1');
  assert.equal(f.calls.length, 1);
  assert.equal(new URLSearchParams(f.calls[0].split('?')[1]).get('owner'), 'agent-1');
  assert.equal(f.node('reports-title').textContent, 'Agent performance');
  const text = f.node('reports-content').textContent;
  assert.match(text, /Total chats% of all chatsFirst resp\.Chatting timePublic replies/);
  assert.match(text, /Agen3100%/);
  assert.doesNotMatch(text, /Response samples/);
  assert.equal(f.node('reports-agent-filter').hidden, false);
  assert.equal(f.node('reports-add-agent').disabled, true);
  await assert.rejects(f.open(f.user, 'removed-agent'), /tidak lagi tersedia/);
  assert.equal(f.calls.length, 1);
});

test('Settings Tags opens tag usage for the exact group and retains the selected tag after loading', async () => {
  const f = fixture(); await f.open();
  f.result.tag_usage.rows.unshift({tag: 'other', visits: 2, percentage: 100});
  f.context.reports.tagUsage('group-a', 'support'); await settle();
  assert.equal(new URLSearchParams(f.calls.at(-1).split('?')[1]).get('brand'), 'group-a');
  assert.equal(f.node('reports-title').textContent, 'Tags usage');
  assert.equal(f.node('reports-group-filter').hidden, false);
  assert.match(f.node('reports-content').textContent, /support/);
  const descendants = node => node.children.flatMap(child => [child, ...descendants(child)]);
  assert.deepEqual(descendants(f.node('reports-content')).filter(node => node.tag === 'input')
    .map(node => node.checked), [false, true]);
});

test('Reports applies actual date/group/agent filters, charts hourly data, and explains unsupported reports without zero placeholders', async () => {
  const f = fixture(); await f.open();
  assert.match(f.node('reports-content').textContent, /Total chats3/);
  assert.match(f.node('reports-content').textContent, /First response time—/);
  assert.ok(new URLSearchParams(f.calls[0].split('?')[1]).get('tz'));
  f.nav('total').click(); await settle();
  f.node('reports-hourly').checked = true; f.node('reports-hourly').change();
  assert.match(f.node('reports-content').textContent, /24-hour distribution/);
  f.node('reports-add-group').click(); f.node('reports-group').value = 'group-a'; f.node('reports-group').change();
  f.node('reports-add-agent').click(); f.node('reports-owner').value = 'mine'; f.node('reports-owner').change();
  f.node('reports-period').value = 'today'; f.node('reports-period').change(); await settle();
  let query = new URLSearchParams(f.calls.at(-1).split('?')[1]);
  assert.equal(query.get('brand'), 'group-a'); assert.equal(query.get('owner'), 'mine');
  assert.equal(query.get('date_from'), new Date(2026, 10, 13).toISOString());
  f.nav('last7').click(); await settle();
  f.node('reports-period').value = 'today'; f.node('reports-period').change(); await settle();
  assert.equal(f.node('reports-title').textContent, 'Dashboard');
  const before = f.calls.length;
  f.node('reports-period').value = 'custom'; f.node('reports-period').change();
  f.node('reports-from').value = '2026-11-15'; f.node('reports-to').value = '2026-11-13'; f.node('reports-apply-dates').click();
  assert.equal(f.calls.length, before);
  assert.match(f.node('reports-error').textContent, /tanggal akhir/);
  f.node('reports-from').value = '2026-11-12'; f.node('reports-apply-dates').click(); await settle();
  query = new URLSearchParams(f.calls.at(-1).split('?')[1]);
  assert.equal(query.get('date_to'), new Date(2026, 10, 14).toISOString());
  f.node('reports-remove-group').click(); await settle();
  assert.equal(new URLSearchParams(f.calls.at(-1).split('?')[1]).get('brand'), '');
  f.nav('satisfaction').click();
  assert.equal(f.node('reports-title').textContent, 'Chat satisfaction');
  assert.match(f.node('reports-content').textContent, /Belum tersedia.*Widget belum mengumpulkan/);
  assert.equal(f.node('reports-save-view').disabled, true);
  assert.equal(f.node('reports-generated').textContent, '');
});

test('late report responses cannot overwrite another report or a logged-out session, and failures stay visible', async () => {
  const f = fixture(); await f.open();
  let finish;
  f.setHandler(() => new Promise(resolve => { finish = resolve; }));
  f.nav('performance').click();
  f.nav('satisfaction').click();
  finish({json: async () => f.result}); await settle();
  assert.match(f.node('reports-content').textContent, /Belum tersedia/);
  f.nav('total').click();
  f.context.reports.leave();
  finish({json: async () => f.result}); await settle();
  assert.equal(f.node('reports-content').textContent, '');
  f.setHandler(async () => { throw new Error('HTTP 503'); });
  await f.open();
  assert.equal(f.node('reports-error').textContent, 'HTTP 503');
  assert.equal(f.node('reports-content').textContent, '');
});

test('saved views persist per account, restore applied filters, and surface storage errors', async () => {
  const f = fixture(); await f.open();
  f.nav('total').click(); await settle();
  f.node('reports-period').value = 'today'; f.node('reports-period').change(); await settle();
  f.node('reports-add-agent').click(); f.node('reports-owner').value = 'mine'; f.node('reports-owner').change(); await settle();
  f.node('reports-save-view').click(); f.node('reports-view-name').value = 'Hari ini'; f.node('reports-save-form').submit();
  assert.equal(f.node('reports-save-dialog').open, false);
  f.context.reports.leave(); await f.open();
  f.node('reports-menu').firstElementChild.click();
  f.node('reports-content').firstElementChild.click(); await settle();
  assert.equal(f.node('reports-title').textContent, 'Total chats');
  const query = new URLSearchParams(f.calls.at(-1).split('?')[1]);
  assert.equal(query.get('owner'), 'mine');
  assert.equal(query.get('date_from'), new Date(2026, 10, 13).toISOString());
  f.context.reports.leave(); await f.open({...f.user, id: 'other'});
  f.node('reports-menu').firstElementChild.click();
  assert.match(f.node('reports-content').textContent, /Belum ada saved view/);
  f.storage.set('chat-platform-report-views:other', 'invalid');
  await f.open({...f.user, id: 'other'});
  assert.match(f.node('reports-error').textContent, /Saved views gagal dibaca/);
  f.context.localStorage.setItem = () => { throw new Error('Quota exceeded'); };
  f.node('reports-save-view').click(); f.node('reports-view-name').value = 'Gagal'; f.node('reports-save-form').submit();
  assert.match(f.node('reports-save-error').textContent, /Quota exceeded/);
  assert.equal(f.node('reports-save-dialog').open, true);
});

const descendants = node => [node, ...node.children.flatMap(descendants)];

test('report links retain scope and select the actual tag, day, hour and group', async () => {
  const f = fixture(), selections = [];
  await f.open(f.user, '', value => selections.push(value));
  f.nav('tags').click(); await settle();
  const content = () => descendants(f.node('reports-content'));
  const tagRow = content().find(node => node.tag === 'tr' && node.textContent.includes('support'));
  tagRow.children[1].firstElementChild.click();
  assert.equal(selections.at(-1).metric, 'tag');
  assert.equal(selections.at(-1).report_tag, 'support');
  f.nav('total').click(); await settle();
  const dayBar = content().find(node => node.tag === 'rect' && node.attributes.role === 'button');
  dayBar.click();
  assert.equal(selections.at(-1).metric, 'total');
  assert.equal(selections.at(-1).date_from, new Date(2026, 10, 13).toISOString());
  f.node('reports-hourly').checked = true; f.node('reports-hourly').change();
  content().find(node => node.tag === 'rect' && node.attributes.role === 'button').click();
  assert.equal(selections.at(-1).hour, 12);
  f.nav('dashboard').click(); await settle();
  const groupRow = content().find(node => node.tag === 'tr' && node.textContent.includes('Kaisar'));
  groupRow.children[1].firstElementChild.click();
  assert.equal(selections.at(-1).brand, 'group-a');
});

test('QA agents stay out of performance and activity while their source history is retained', async () => {
  const f = fixture();
  const name = 'QA TEST workspace_a qa-20261124-1209 R3 A1';
  f.result.agents.push({...f.result.agents[0], id: 'qa-agent', name});
  f.result.status_activity.days[0].agents.push({...f.result.status_activity.days[0].agents[0], id: 'qa-agent', name});
  await f.open();
  for (const id of ['performance', 'activity']) {
    f.nav(id).click(); await settle();
    assert.doesNotMatch(f.node('reports-content').textContent, /QA TEST/);
    assert.match(f.node('reports-content').textContent, /Agen/);
    assert.equal(f.node('reports-error').textContent, '');
  }
  assert.equal(f.result.agents.length, 2);
  assert.equal(f.result.status_activity.days[0].agents.length, 2);
});

test('raw export downloads the selected scoped source/format and table CSV escapes formulas and multiline fields', async () => {
  const f = fixture(); await f.open();
  f.nav('export').click(); await settle();
  f.node('reports-group').value = 'group-a';
  f.node('reports-owner').value = 'mine';
  const controls = descendants(f.node('reports-content'));
  controls.find(node => node.attributes['aria-label'] === 'Data source').value = 'chats';
  controls.find(node => node.attributes['aria-label'] === 'File format').value = 'csv';
  f.setHandler(async () => ({blob: async () => new Blob(['actual scoped CSV'])}));
  await controls.find(node => node.textContent === 'Download report' && node.tag === 'button').click();
  const query = new URLSearchParams(f.calls.at(-1).split('?')[1]);
  assert.equal(query.get('brand'), 'group-a'); assert.equal(query.get('owner'), 'mine');
  assert.equal(query.get('source'), 'chats'); assert.equal(query.get('format'), 'csv');
  const csv = await f.downloads[0].text();
  assert.equal(csv, 'actual scoped CSV');
  const escaped = f.context.reports.csv([['value', 'Value']], [{value: ' \t=1+1'}, {value: 'line 1\nline "2"'}, {value: null}]);
  assert.equal(escaped, '"Value"\r\n"\' \t=1+1"\r\n"line 1\nline ""2"""\r\n""');
});

test('raw export and form download are hidden from agents, including previously saved export views', async () => {
  const f = fixture(); await f.open();
  f.nav('export').click(); await settle();
  f.node('reports-save-view').click(); f.node('reports-view-name').value = 'Ekspor lama';
  f.node('reports-save-form').submit();
  f.context.reports.leave(); await f.open({...f.user, role: 'agent'});
  assert.equal(f.nav('export'), undefined);
  f.node('reports-menu').firstElementChild.click();
  assert.doesNotMatch(f.node('reports-content').textContent, /Ekspor lama/);
  f.nav('forms').click(); await settle();
  assert.match(f.node('reports-content').textContent, /Filled out: 1 times/);
  assert.equal(descendants(f.node('reports-content')).some(node => node.tag === 'button' && node.textContent === 'Export CSV'), false);
  f.context.reports.leave(); await f.open();
  f.nav('forms').click(); await settle();
  assert.equal(descendants(f.node('reports-content')).some(node => node.tag === 'button' && node.textContent === 'Export CSV'), true);
  f.node('reports-menu').firstElementChild.click();
  assert.match(f.node('reports-content').textContent, /Ekspor lama/);
});

test('new reports render LiveChat-style breakdowns, form distributions and status timeline; disabled sections are absent', async () => {
  const f = fixture(); await f.open();
  for (const id of ['insights', 'ecommerce', 'helpdesk', 'reviews', 'engagement', 'campaigns', 'staffing']) assert.equal(f.nav(id), undefined);
  for (const [id, patterns] of [
    ['missed', [/Missed chats breakdown/, /Missed chats heatmap/]],
    ['tags', [/Tagged chats/, /Not tagged chats/, /% of tagged chats/]],
    ['availability', [/Chat availability breakdown/, /Number of chats by status breakdown/, /belum diketahui: 1h/]],
    ['forms', [/Filled out: 1 times/, /Keperluan \(1 answers\)/, /Support100%/]],
    ['activity', [/HIDE INACTIVE AGENTS/, /Accepting chats/, /Logged out/]]
  ]) {
    f.nav(id).click(); await settle();
    assert.equal(f.node('reports-error').textContent, '');
    for (const pattern of patterns) assert.match(f.node('reports-content').textContent, pattern);
    if (id === 'forms') {
      const logo = descendants(f.node('reports-content')).find(node => node.className === 'group-identity-logo');
      assert.equal(logo.src, '/api/groups/group-a/logo?v=1');
    }
  }
  assert.equal(f.node('reports-date-filter').hidden, true);
  const timeline = descendants(f.node('reports-content')).find(node => node.className === 'report-status-accepting');
  assert.equal(timeline.style.left, '25%');
  assert.ok(Math.abs(parseFloat(timeline.style.width) - 100 / 24) < 0.001);
  const activity = descendants(f.node('reports-content')).find(node => node.className === 'report-activity-timeline');
  assert.equal(activity.children[0].className, 'report-activity-track');
  const summary = activity.children[1];
  assert.equal(summary.className, 'report-activity-summary');
  assert.match(summary.textContent, /Accepting chats: 1h 0m/);
  assert.match(summary.textContent, /Not accepting chats: \u2014/);
  assert.match(summary.textContent, /Logged out: \u2014/);
  const date = descendants(f.node('reports-content')).find(node => node.type === 'date');
  date.value = '2026-11-12'; date.change(); await settle();
  const query = new URLSearchParams(f.calls.at(-1).split('?')[1]);
  assert.equal(query.get('date_from'), new Date(2026, 10, 12).toISOString());
  assert.equal(query.get('date_to'), new Date(2026, 10, 13).toISOString());
});

test('export responses cannot download after navigation/logout and export errors remain visible', async () => {
  const f = fixture(); await f.open(); f.nav('export').click(); await settle();
  let finish;
  f.setHandler(() => new Promise(resolve => { finish = resolve; }));
  const control = () => descendants(f.node('reports-content')).find(node => node.tag === 'button' && node.textContent === 'Download report');
  const pending = control().click();
  f.nav('satisfaction').click();
  finish({blob: async () => new Blob(['late'])}); await pending;
  assert.equal(f.downloads.length, 0);
  f.setHandler(async () => ({json: async () => f.result})); f.nav('export').click(); await settle();
  f.setHandler(async () => { throw new Error('Ekspor terlalu besar'); });
  await control().click();
  assert.equal(f.node('reports-error').textContent, 'Ekspor terlalu besar');
  assert.equal(control().disabled, false);
  f.setHandler(() => new Promise(resolve => { finish = resolve; }));
  const logout = control().click(); f.context.reports.leave();
  finish({blob: async () => new Blob(['late logout'])}); await logout;
  assert.equal(f.downloads.length, 0);
});
