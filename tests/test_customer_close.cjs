const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../static/customer.js'), 'utf8');
const start = source.indexOf("$('close-chat').addEventListener");
const end = source.indexOf("$('latest-unread').addEventListener", start);
assert.ok(start >= 0 && end > start);

function fixture() {
  const nodes = new Map(), handlers = new Map(), calls = [];
  function node(id) {
    if (!nodes.has(id)) nodes.set(id, {
      textContent: '', disabled: false, open: false,
      addEventListener(event, handler) { handlers.set(`${id}:${event}`, handler); },
      showModal() { this.open = true; }, close() { this.open = false; }
    });
    return nodes.get(id);
  }
  const context = vm.createContext({
    $: node, identity: {chat_id: 'chat-1', thread_id: 'thread-1'}, composeAllowed: true,
    messageSending: false, imageSending: false, imageValidating: false,
    closeContext: null, closingChat: false,
    showError(error) { calls.push(error.message); },
    async request(path, options) { calls.push({path, options}); },
    async refresh() { calls.push('refresh'); }
  });
  vm.runInContext(source.slice(start, end), context);
  return {node, handlers, context, calls};
}

test('close requires confirmation and uses the thread captured when dialog opened', async () => {
  const f = fixture();
  f.handlers.get('close-chat:click')();
  assert.equal(f.node('customer-close-dialog').open, true);
  assert.equal(f.calls.length, 0);
  f.context.identity.thread_id = 'thread-2';
  await f.handlers.get('customer-close-confirm:click')();
  assert.equal(f.calls[0].path, '/api/customer/chats/chat-1/close');
  assert.equal(f.calls[0].options.headers['X-Chat-Thread'], 'thread-1');
  assert.equal(f.node('customer-close-dialog').open, false);
  assert.equal(f.calls[1], 'refresh');
});

test('close is blocked while sending and failed confirmation stays visible for retry', async () => {
  const f = fixture();
  f.context.messageSending = true;
  f.handlers.get('close-chat:click')();
  assert.equal(f.node('customer-close-dialog').open, false);
  f.context.messageSending = false;
  f.handlers.get('close-chat:click')();
  f.context.request = async () => { throw new Error('offline'); };
  await f.handlers.get('customer-close-confirm:click')();
  assert.equal(f.node('customer-close-dialog').open, true);
  assert.match(f.node('customer-close-error').textContent, /offline/);
  assert.equal(f.node('customer-close-confirm').disabled, false);
});

test('waiting for a human is explicit rather than claiming the AI is helping or finished', () => {
  const from = source.indexOf("$('status').textContent = {");
  const to = source.indexOf('const history = !latestView();', from);
  assert.ok(from >= 0 && to > from);
  const status = {textContent: ''};
  const context = vm.createContext({$: () => status,
    data: {status: 'active', agent_name: 'AI Owner A', handoff_pending: true}});
  vm.runInContext(source.slice(from, to), context);
  assert.match(status.textContent, /Menunggu CS manusia/);
  assert.match(status.textContent, /belum dikonfirmasi selesai/);
  context.data.handoff_pending = false;
  vm.runInContext(source.slice(from, to), context);
  assert.equal(status.textContent, '');
  for (const state of ['inactive', 'queued', 'closed']) {
    context.data.status = state;
    vm.runInContext(source.slice(from, to), context);
    if (state === 'inactive') assert.equal(status.textContent, '');
    else assert.ok(status.textContent);
  }
});

function headerFixture() {
  const classes = new Set(), calls = [], nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent: '',
      classList: {toggle(name, on) { on ? classes.add(name) : classes.delete(name); }}});
    return nodes.get(id);
  };
  const context = vm.createContext({
    $: node, config: {title: 'Group A', logo_url: '/api/widgets/group-a/logo'},
    ChatUI: {avatar(...args) { calls.push(args.slice(1)); }},
    agentPhotoUrl: null, agentPhotoKey: '', identity: {chat_id: 'chat-1'}, revision: 1,
    latestView: () => true,
    request: async () => ({blob: async () => new Blob(['photo'])}),
    URL: {createObjectURL: () => 'blob:agent-photo', revokeObjectURL() {}}, Blob
  });
  vm.runInContext(source.slice(source.indexOf('function renderHeader('),
    source.indexOf('function renderPopup(')), context);
  return {context, classes, calls, node};
}

test('prechat and queued headers use the configured brand logo, not initials', async () => {
  const f = headerFixture();
  f.context.renderHeader(f.context.config.title, f.context.config.logo_url, true);
  assert.equal(f.calls.at(-1)[1], '/api/widgets/group-a/logo');
  assert.equal(f.classes.has('brand-logo'), true);
  assert.equal(f.calls.at(-1)[2], 'Logo brand gagal dimuat');
  await f.context.renderAgentPhoto({group_name: 'Group A'}, false, 'chat-1', 1);
  assert.equal(f.calls.at(-1)[1], '/api/widgets/group-a/logo');
  f.context.config.logo_url = null;
  await f.context.renderAgentPhoto({}, false, 'chat-1', 1);
  assert.equal(f.calls.at(-1)[1], null);
  assert.equal(f.classes.has('brand-logo'), false);
});

test('assigned agents keep their initials or photo instead of inheriting the brand logo', async () => {
  const f = headerFixture();
  f.context.renderHeader('Group A', f.context.config.logo_url, true);
  await f.context.renderAgentPhoto({agent_id: 'agent-1', agent_name: 'Agent'}, false, 'chat-1', 1);
  assert.equal(f.node('widget-title').textContent, 'Agent');
  assert.equal(f.calls.at(-1)[1], null);
  assert.equal(f.classes.has('brand-logo'), false);
  await f.context.renderAgentPhoto({agent_id: 'agent-1', agent_name: 'Agent',
    agent_has_photo: true}, false, 'chat-1', 1);
  assert.equal(f.calls.at(-1)[1], 'blob:agent-photo');
  assert.equal(f.classes.has('brand-logo'), false);
});

test('IPv4 probe calls the configured gateway once per visit and never blocks chat on failure', async () => {
  const probeStart = source.indexOf('const ipv4Probed = new Set();');
  const probeEnd = source.indexOf('function saveIdentity()', probeStart);
  assert.ok(probeStart >= 0 && probeEnd > probeStart);
  const requests = [], warnings = [];
  const context = vm.createContext({
    config: {ipv4_probe_origin: 'https://ipv4.example.test'}, identity: {token: 'synthetic-token'},
    console: {warn(message) { warnings.push(message); }},
    fetch(url, options) { requests.push({url, options}); return Promise.reject(new TypeError('blocked')); }
  });
  vm.runInContext(source.slice(probeStart, probeEnd), context);
  context.probeIpv4('chat 1', 'thread-1');
  context.probeIpv4('chat 1', 'thread-1');
  context.probeIpv4('chat 1', 'thread-2');
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests.map(item => item.url), [
    'https://ipv4.example.test/api/customer/chats/chat%201/ipv4',
    'https://ipv4.example.test/api/customer/chats/chat%201/ipv4']);
  assert.equal(requests[0].options.method, 'POST');
  assert.equal(requests[0].options.credentials, 'omit');
  assert.equal(requests[0].options.headers.Authorization, 'Bearer synthetic-token');
  assert.deepEqual(warnings, ['Probe IPv4 gagal: TypeError', 'Probe IPv4 gagal: TypeError']);
  context.config = {};
  context.probeIpv4('chat 1', 'thread-3');
  assert.equal(requests.length, 2);
});
