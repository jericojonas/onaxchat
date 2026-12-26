const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const customer = fs.readFileSync(path.join(__dirname, '../static/customer.js'), 'utf8');
const agent = fs.readFileSync(path.join(__dirname, '../static/agent.js'), 'utf8');
const settings = fs.readFileSync(path.join(__dirname, '../static/settings.js'), 'utf8');
const widget = fs.readFileSync(path.join(__dirname, '../static/widget-tools.js'), 'utf8');
function section(source, from, to) {
  const start = source.indexOf(from), end = source.indexOf(to, start);
  assert.ok(start >= 0 && end > start);
  return source.slice(start, end);
}

test('prechat required errors are shown per field and cleared when corrected', () => {
  const handlers = {}, messages = new Map(), fields = [];
  const form = {
    addEventListener(name, handler) { handlers[name] = handler; },
    querySelector(selector) { return selector === ':invalid' ? fields.find(field => field.validity.valueMissing) : null; }
  };
  const document = {
    createElement() { return {remove() { messages.delete(this.id); }}; },
    getElementById(id) { return messages.get(id); }
  };
  const context = vm.createContext({document, $: () => form});
  vm.runInContext(section(customer, 'function clearRequiredError(', "$('start-form').addEventListener('submit'"), context);
  function field(id, checkbox = false) {
    const attributes = {'aria-describedby': 'existing-help'};
    const node = {id, dataset: {}, validity: {valueMissing: true},
      getAttribute(name) { return attributes[name] || null; },
      setAttribute(name, value) { attributes[name] = value; },
      removeAttribute(name) { delete attributes[name]; },
      focus() { this.focused = true; },
      insertAdjacentElement(_where, message) { messages.set(message.id, message); },
      closest() { return checkbox ? this.label : null; }};
    node.label = {insertAdjacentElement(_where, message) { messages.set(message.id, message); }};
    fields.push(node);
    return {node, attributes};
  }
  const login = field('login-id'), category = field('category'), custom = field('question-consent', true);
  for (const {node} of [login, category, custom]) {
    let prevented = false;
    handlers.invalid({target: node, preventDefault() { prevented = true; }});
    assert.equal(prevented, true);
    assert.equal(messages.get(`${node.id}-required-error`).textContent, 'Silakan mengisi kolom yang diwajibkan.');
    assert.equal(node.getAttribute('aria-invalid'), 'true');
  }
  assert.equal(login.node.focused, true);
  assert.equal(category.node.focused, undefined);
  assert.equal(messages.size, 3);
  login.node.validity.valueMissing = false;
  handlers.input({target: login.node});
  assert.equal(messages.size, 2);
  assert.equal(login.attributes['aria-describedby'], 'existing-help');
  assert.equal(login.attributes['aria-invalid'], undefined);
  custom.node.validity.valueMissing = false;
  handlers.change({target: custom.node});
  assert.equal(messages.has('question-consent-required-error'), false);
  let prevented = false;
  handlers.invalid({target: login.node, preventDefault() { prevented = true; }});
  assert.equal(prevented, false);
});

function sendFixture() {
  const nodes = new Map(), deliveries = [], errors = [], handlers = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, {value: '', textContent: '',
      addEventListener(event, handler) { handlers.set(`${id}:${event}`, handler); },
      requestSubmit() { handlers.get(`${id}:submit`)({preventDefault() {}}); }});
    return nodes.get(id);
  };
  let resolve, reject;
  const network = new Promise((ok, no) => { resolve = ok; reject = no; });
  const context = vm.createContext({
    $, identity: {chat_id: 'chat-1', thread_id: 'thread-1'}, revision: 1, composeAllowed: true,
    messageSending: false, imageSending: false, imageValidating: false, selectedImage: null,
    renderComposer() {}, showError(error) { errors.push(error.message); },
    timeline: {delivery(item) { deliveries.push(item); }},
    request() {}, chatPath: () => '/api/customer/chats/chat-1',
    ChatUI: {connection: {connected: false}}, refreshes: 0,
    refresh() { context.refreshes++; return new Promise(() => {}); },
    async deliver(_request, _path, _body, _headers, _scope, _field, prepared) {
      prepared('same-request-id'); return network;
    }
  });
  vm.runInContext(section(customer, "$('message-form').addEventListener", "$('image-form').addEventListener"), context);
  $('message').value = 'Pesan sintetis';
  return {$, context, deliveries, errors, resolve, reject,
    submit: () => handlers.get('message-form:submit')({preventDefault() {}})};
}

test('Enter immediately paints pending and clears only the submitted draft; ACK releases Send before refresh', async () => {
  const f = sendFixture(), sending = f.submit();
  assert.equal(f.$('message').value, '');
  assert.equal(f.deliveries[0].status, 'sending');
  f.$('message').value = 'Pesan sintetis';
  f.resolve({event_id: 'server-1'});
  await sending;
  assert.equal(f.context.messageSending, false);
  assert.equal(f.$('message').value, 'Pesan sintetis', 'An identical new draft must survive the old ACK');
  assert.equal(f.deliveries.at(-1).status, 'confirmed');
  assert.equal(f.context.refreshes, 1, 'without realtime the confirmed message is fetched');
});

test('with realtime connected a confirmed send relies on the pushed snapshot instead of refetching', async () => {
  const f = sendFixture();
  f.context.ChatUI.connection.connected = true;
  const sending = f.submit();
  f.resolve({event_id: 'server-1'});
  await sending;
  assert.equal(f.deliveries.at(-1).status, 'confirmed');
  assert.equal(f.context.refreshes, 0);
});

test('failed or late send preserves drafts and cannot render into another visit', async () => {
  for (const changed of [false, true]) {
    const f = sendFixture(), sending = f.submit();
    f.$('message').value = 'Draf baru';
    if (changed) f.context.revision++;
    f.reject(new Error('Jaringan uji terputus'));
    await sending;
    assert.equal(f.$('message').value, 'Draf baru');
    assert.equal(f.context.messageSending, false);
    assert.equal(f.deliveries.length, changed ? 1 : 2);
    if (!changed) {
      assert.equal(f.deliveries.at(-1).status, 'failed');
      f.deliveries.at(-1).retry();
      assert.match(f.errors.at(-1), /draf baru/);
    }
  }
  const f = sendFixture(), sending = f.submit();
  f.reject(new Error('Gagal uji'));
  await sending;
  assert.equal(f.$('message').value, 'Pesan sintetis');
});

test('delivery retries a lost ACK with the same key and prepares feedback before POST', async () => {
  const memory = new Map(), order = [];
  const context = vm.createContext({
    TextEncoder, crypto: require('node:crypto').webcrypto,
    sessionStorage: {getItem: key => memory.get(key), setItem: (key, value) => memory.set(key, value),
      removeItem: key => memory.delete(key)}
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/delivery.js'), 'utf8'), context);
  const keys = [];
  let release, prepared;
  const ready = new Promise(resolve => { prepared = resolve; });
  const first = context.deliver((_path, options) => {
    keys.push(options.headers['Idempotency-Key']); order.push('post');
    return new Promise((_resolve, reject) => { release = reject; });
  }, '/messages', '{"text":"uji"}', {}, 'chat:thread', 'event_id', key => {
    order.push('prepared'); prepared(key);
  });
  const key = await ready;
  await assert.rejects(context.deliver(() => assert.fail('Duplicate POST'), '/messages', '{}', {}, 'chat:thread'),
    /sebelumnya masih berjalan/);
  release(new Error('ACK hilang'));
  await assert.rejects(first, /ACK hilang/);
  assert.deepEqual(order, ['prepared', 'post']);
  const result = await context.deliver(async (_path, options) => {
    keys.push(options.headers['Idempotency-Key']);
    return {json: async () => ({event_id: 'accepted-1'})};
  }, '/messages', '{"text":"uji"}', {}, 'chat:thread');
  assert.deepEqual(keys, [key, key]);
  assert.equal(result.event_id, 'accepted-1');
  assert.equal(memory.size, 0);
});

function agentSendFixture(note = false) {
  const nodes = new Map(), handlers = new Map(), memory = new Map(), deliveries = [], calls = [], errors = [];
  let lastSubmit, refreshes = 0;
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, {value: '', textContent: '',
      addEventListener(event, handler) { handlers.set(`${id}:${event}`, handler); },
      requestSubmit() { lastSubmit = handlers.get(`${id}:submit`)({preventDefault() {}}); }});
    return nodes.get(id);
  };
  const context = vm.createContext({
    $, me: {id: 'agent-1'}, selected: 'chat-1', activeChat: {thread: {id: 'thread-1'}},
    epoch: 1, privateMode: note, messageSending: false, imageSending: false, imageValidating: false, queuedSend: null,
    selectedImage: null, ownsChat: () => true, canSuperviseNote: () => false,
    draftKey: (id, agentId, privateNote, threadId) => `draft:${agentId}:${id}:${threadId}:${privateNote}`,
    sessionStorage: {getItem: key => memory.get(key) ?? null, setItem: (key, value) => memory.set(key, value),
      removeItem: key => memory.delete(key)},
    TextEncoder, crypto: require('node:crypto').webcrypto, AbortController, setTimeout, clearTimeout,
    renderComposer() {}, showError(error) { errors.push(error.message); },
    timeline: {delivery(item) { deliveries.push(item); }},
    refresh() { refreshes++; return new Promise(() => {}); },
    request(path, options) {
      return new Promise((resolve, reject) => calls.push({path, options, resolve, reject}));
    }
  });
  context.saveDraft = () => context.sessionStorage.setItem(
    context.draftKey(context.selected, context.me.id, context.privateMode, context.activeChat.thread.id), $('message').value);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/delivery.js'), 'utf8'), context);
  vm.runInContext(section(agent, "$('message-form').addEventListener", 'async function sendImage()'), context);
  $('message').value = 'Balasan sintetis'; context.saveDraft();
  return {$, context, memory, deliveries, calls, errors, submit: () => {
    lastSubmit = handlers.get('message-form:submit')({preventDefault() {}}); return lastSubmit;
  }, lastSubmit: () => lastSubmit, refreshes: () => refreshes,
  async waitForPost(count) {
    for (let attempt = 0; attempt < 100 && calls.length < count; attempt++) {
      await new Promise(resolve => setTimeout(resolve, 1));
    }
    assert.equal(calls.length, count);
  }};
}

test('agent sending clears the draft immediately and ACK does not wait for refresh or erase a new draft', async () => {
  const f = agentSendFixture(), first = f.submit();
  assert.equal(f.$('message').value, '');
  await f.waitForPost(1);
  assert.equal(f.deliveries[0].status, 'sending');
  await f.submit();
  assert.equal(f.calls.length, 1);
  f.$('message').value = 'Balasan sintetis'; f.context.saveDraft();
  f.calls[0].resolve({json: async () => ({event_id: 'accepted-1'})});
  await first;
  assert.equal(f.context.messageSending, false);
  assert.equal(f.$('message').value, 'Balasan sintetis');
  assert.equal(f.deliveries.at(-1).status, 'confirmed');
  assert.equal(f.refreshes(), 1);
});

test('a message submitted while the previous send is pending is queued and sent after its ACK, in order', async () => {
  const f = agentSendFixture(), first = f.submit();
  await f.waitForPost(1);
  f.$('message').value = 'Pesan kedua'; f.$('send').textContent = 'Send';
  await f.submit();
  assert.equal(f.calls.length, 1, 'second message must not overtake the first');
  assert.equal(f.$('send').textContent, 'Antre…');
  f.calls[0].resolve({json: async () => ({event_id: 'accepted-1'})});
  await first;
  await f.waitForPost(2);
  assert.equal(JSON.parse(f.calls[1].options.body).text, 'Pesan kedua');
  f.calls[1].resolve({json: async () => ({event_id: 'accepted-2'})});
  await f.lastSubmit();
  assert.deepEqual(f.deliveries.filter(item => item.status === 'confirmed').map(item => item.content),
    ['Balasan sintetis', 'Pesan kedua']);
});

test('a queued message is not auto-sent when the previous send fails', async () => {
  const f = agentSendFixture(), first = f.submit();
  await f.waitForPost(1);
  f.$('message').value = 'Pesan kedua';
  await f.submit();
  f.calls[0].reject(new Error('Kesalahan HTTP 502'));
  await first;
  await new Promise(resolve => setTimeout(resolve, 5));
  assert.equal(f.calls.length, 1);
  assert.equal(f.$('message').value, 'Pesan kedua');
  assert.match(f.errors.at(-1), /502/);
});

test('agent retries an unconfirmed private note using the same request ID', async () => {
  const f = agentSendFixture(true), first = f.submit();
  await f.waitForPost(1);
  const key = f.calls[0].options.headers['Idempotency-Key'];
  assert.match(f.calls[0].path, /private=true/);
  f.calls[0].reject(new Error('ACK hilang'));
  await first;
  assert.equal(f.$('message').value, 'Balasan sintetis');
  assert.equal(f.deliveries.at(-1).status, 'failed');
  assert.equal(f.deliveries.at(-1).private, true);
  f.deliveries.at(-1).retry();
  await f.waitForPost(2);
  assert.equal(f.calls[1].options.headers['Idempotency-Key'], key);
  f.calls[1].resolve({json: async () => ({event_id: 'accepted-1'})});
  await f.lastSubmit();
  assert.equal(f.deliveries.at(-1).status, 'confirmed');
});

test('an unconfirmed send preserves a newer draft and does not restore text into another chat', async () => {
  const f = agentSendFixture(), first = f.submit();
  await f.waitForPost(1);
  f.$('message').value = 'Draf baru'; f.context.saveDraft();
  f.calls[0].reject(new Error('Jaringan terputus'));
  await first;
  assert.equal(f.$('message').value, 'Draf baru');
  f.deliveries.at(-1).retry();
  assert.match(f.errors.at(-1), /draf baru/);
  assert.equal(f.calls.length, 1);

  const other = agentSendFixture(), sending = other.submit();
  await other.waitForPost(1);
  other.context.selected = 'chat-2';
  other.$('message').value = 'Draf chat lain';
  other.calls[0].reject(new Error('Jaringan terputus'));
  await sending;
  assert.equal(other.$('message').value, 'Draf chat lain');
  assert.equal(other.memory.get('draft:agent-1:chat-1:thread-1:false'), 'Balasan sintetis');
  assert.equal(other.deliveries.length, 1);
});

test('agent timeout allows retry with the same ID and storage failures do not send', async () => {
  const f = agentSendFixture();
  let expire;
  f.context.setTimeout = callback => { expire = callback; return 1; };
  f.context.clearTimeout = () => {};
  const first = f.submit();
  await f.waitForPost(1);
  f.calls[0].options.signal.addEventListener('abort', () => f.calls[0].reject(new Error('aborted')));
  expire(); await first;
  assert.match(f.errors.at(-1), /Batas waktu/);
  assert.equal(f.context.messageSending, false);
  const key = f.calls[0].options.headers['Idempotency-Key'];
  const retry = f.submit();
  await f.waitForPost(2);
  assert.equal(f.calls[1].options.headers['Idempotency-Key'], key);
  f.calls[1].resolve({json: async () => ({event_id: 'accepted-1'})});
  await retry;

  const unavailable = agentSendFixture();
  unavailable.context.sessionStorage.setItem = () => { throw new Error('Penyimpanan tidak tersedia'); };
  await unavailable.submit();
  assert.equal(unavailable.calls.length, 0);
  assert.equal(unavailable.$('message').value, 'Balasan sintetis');
  assert.match(unavailable.errors.at(-1), /Penyimpanan tidak tersedia/);
});

test('a late send failure after logout does not restore or display the previous session draft', async () => {
  const f = agentSendFixture(), first = f.submit();
  await f.waitForPost(1);
  f.context.epoch++; f.context.me = null; f.$('message').value = '';
  f.calls[0].reject(new Error('Sesi berakhir'));
  await first;
  assert.equal(f.$('message').value, '');
  assert.equal(f.memory.get('draft:agent-1:chat-1:thread-1:false'), '');
  assert.equal(f.errors.length, 0);
});

test('agent delivery status stays current across composer mode changes without overwriting the other draft', async () => {
  const f = agentSendFixture(), first = f.submit();
  await f.waitForPost(1);
  f.context.privateMode = true;
  f.$('message').value = 'Draf internal'; f.context.saveDraft();
  f.calls[0].reject(new Error('ACK hilang'));
  await first;
  assert.equal(f.deliveries.at(-1).status, 'failed');
  assert.equal(f.$('message').value, 'Draf internal');
  f.deliveries.at(-1).retry();
  assert.match(f.errors.at(-1), /Pilih mode Message/);
  assert.equal(f.calls.length, 1);
});

test('embedded launcher is desktop-only without mounting an iframe or timers on mobile', () => {
  const embed = fs.readFileSync(path.join(__dirname, '../static/embed.js'), 'utf8');
  for (const mobile of [true, false]) {
    const assets = [], timers = [];
    const context = vm.createContext({
      URL, location: {origin: 'https://website.example', href: 'https://website.example/'},
      window: {matchMedia: () => ({matches: mobile}), addEventListener() {}},
      document: {
        currentScript: {dataset: {widget: 'group-f'}, src: 'https://chat.example/static/embed.js'},
        querySelector: () => null,
        createElement: tag => ({tag, dataset: {}, setAttribute() {}}),
        head: {append: node => assets.push(node)}, body: {append: node => assets.push(node)}
      },
      setTimeout: () => timers.push('timeout'), setInterval: () => timers.push('interval')
    });
    vm.runInContext(embed, context);
    if (mobile) {
      assert.equal(assets.length, 0);
      assert.equal(timers.length, 0);
    } else {
      const frame = assets.find(node => node.tag === 'iframe');
      assert.equal(frame.src, 'https://chat.example/widget/group-f?embed=1&parent_origin=https%3A%2F%2Fwebsite.example');
      assert.equal(frame.dataset.backupWidget, 'group-f');
      assert.equal(timers.length, 2);
    }
  }
});

test('direct page opens even with collapsed widget preference and cannot overwrite that preference', () => {
  const memory = new Map([['popup', '{"open":false}']]);
  const context = vm.createContext({
    directChat: true, popupKey: 'popup', readKey: 'read', popupOpen: false, readMarker: null,
    minimizedScroll: null, unreadCount: 0, latestSnapshot: null, revealNewest: false,
    localStorage: {getItem: key => memory.get(key), setItem: (key, value) => memory.set(key, value)},
    $: () => ({scrollTop: 0, focus() {}}), showError(error) { throw error; },
    renderPopup() {}, refresh() {}, latestView: () => true
  });
  vm.runInContext(section(customer, 'function loadPopup()', 'function updateUnread('), context);
  vm.runInContext(section(customer, 'function showWidget(', 'async function refresh('), context);
  context.loadPopup();
  assert.equal(context.popupOpen, true);
  context.showWidget(false);
  assert.equal(context.popupOpen, true);
  assert.equal(memory.get('popup'), '{"open":false}');
  context.directChat = false;
  context.loadPopup();
  assert.equal(context.popupOpen, false);
  context.showWidget(true);
  assert.equal(memory.get('popup'), '{"open":true}');
});

test('short canonical chat IDs restore read state without relaxing customer or event UUID requirements', () => {
  const marker = {customer_id: '11111111-1111-4111-8111-111111111111',
    chat_id: 'C123456789', thread_id: 'T123456789', seen_event_id: null};
  const errors = [];
  const context = vm.createContext({
    popupKey: 'popup', readKey: 'read', directChat: false, readMarker: null, renderPopup() {},
    localStorage: {getItem: key => key === 'read' ? JSON.stringify(marker) : null},
    showError(error) { errors.push(error.message); }
  });
  vm.runInContext(section(customer, 'function loadPopup()', 'function updateUnread('), context);
  context.loadPopup();
  assert.equal(context.readMarker.chat_id, marker.chat_id);
  assert.equal(errors.length, 0);
  marker.seen_event_id = 'T987654321';
  context.loadPopup();
  assert.match(errors[0], /Penanda pesan/);
});

test('customer refresh saves the canonical chat identity before rendering under the new context', async () => {
  const saved = [], timers = [], cleared = [];
  const context = vm.createContext({
    identity: {chat_id: '11111111-1111-4111-8111-111111111111', thread_id: 'legacy-thread'},
    revision: 1, startingVisit: false, loading: false, again: false, viewedChat: null, viewedThread: null,
    $: () => ({textContent: ''}), timeline: {clear: () => cleared.push(true)},
    saveIdentity() { saved.push({...context.identity}); },
    chatPath: () => '/api/customer/chats/legacy',
    request: async () => ({json: async () => ({id: 'C123456789'})}),
    setTimeout: callback => timers.push(callback)
  });
  vm.runInContext(section(customer, 'async function refresh(pushed)', 'function resetChat('), context);
  await context.refresh();
  assert.equal(saved[0].chat_id, 'C123456789');
  assert.equal(saved[0].thread_id, 'legacy-thread');
  assert.equal(cleared.length, 1);
  assert.equal(timers.length, 1);
  assert.equal(context.loading, false);
});

test('customer refresh renders a pushed snapshot of the current chat without fetching; others still fetch', async () => {
  const saved = [], fetched = [];
  const context = vm.createContext({
    identity: {chat_id: 'chat-1', thread_id: 'thread-1', customer_id: 'customer-1'},
    revision: 1, startingVisit: false, loading: false, again: false, viewedChat: null, viewedThread: null,
    $: () => ({textContent: ''}), timeline: {clear() {}}, launcherNotice() {},
    selectedImage: null, imageValidating: false, clearAttachment() {},
    saveIdentity() { saved.push({...context.identity}); },
    chatPath: () => '/api/customer/chats/chat-1',
    request: async url => { fetched.push(url); return {json: async () => ({id: 'chat-1', current_thread_id: 'thread-1', customer_id: 'customer-1'})}; },
    setTimeout() {}
  });
  vm.runInContext(section(customer, 'async function refresh(pushed)', 'function resetChat('), context);
  await context.refresh({chat: {id: 'chat-1', current_thread_id: 'thread-2', customer_id: 'customer-1'}});
  assert.deepEqual(fetched, []);
  assert.equal(saved[0].thread_id, 'thread-2', 'the pushed snapshot is the data being rendered');
  await context.refresh({chat: {id: 'another-chat'}});
  context.viewedThread = 'thread-0';
  await context.refresh({chat: {id: 'chat-1'}});
  assert.equal(fetched.length, 3, 'a snapshot for another chat or while viewing history is ignored');
  context.viewedThread = null;
  const timers = []; let release;
  context.setTimeout = callback => timers.push(callback);
  context.request = url => { fetched.push(url); return new Promise(resolve => { release = resolve; }); };
  const inFlight = context.refresh();
  context.refresh({chat: {id: 'chat-1', current_thread_id: 'thread-9', customer_id: 'customer-1'}});
  release({json: async () => ({id: 'chat-1', current_thread_id: 'thread-2', customer_id: 'customer-1'})});
  await inFlight;
  assert.equal(fetched.length, 4);
  await timers.shift()();
  assert.equal(fetched.length, 4, 'a snapshot that arrives during a refresh is rendered afterwards without a GET');
  assert.equal(saved.at(-1).thread_id, 'thread-9');
});

class Element {
  constructor(text = '') { this.textContent = text; this.children = []; this.handlers = {}; this.value = ''; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute() {}
  addEventListener(event, handler) { this.handlers[event] = handler; }
}

test('group-specific direct page preselects its group and rejects a removed destination', () => {
  const nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  const context = vm.createContext({
    $, fixedGroup: 'b', config: {select_group: true, allowed_groups: ['a', 'b'],
      groups: [{id: 'a', name: 'A'}, {id: 'b', name: 'B'}]},
    Option: function(text, value) { return {text, value}; }
  });
  const code = section(customer, 'if (fixedGroup && !(', "$('category-field').hidden");
  vm.runInContext(code, context);
  assert.equal($('group').value, 'b');
  assert.equal($('group-field').hidden, true);
  context.config.allowed_groups = ['a'];
  assert.throws(() => vm.runInContext(code, context), /tidak lagi tersedia/);
});

test('Chat page links target only the selected group and clipboard failures remain visible', async () => {
  const nodes = new Map(), copied = [];
  const field = id => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  field('chatpage-group').value = 'a';
  const context = vm.createContext({
    field, state: {widgets: [
      {id: 'a-widget', title: 'A', group_id: 'a', select_group: false},
      {id: 'b-widget', title: 'B', group_id: 'b', select_group: false},
      {id: 'shared', title: 'Shared', select_group: true, allowed_groups: ['a', 'b']}
    ]},
    URL, location: {origin: 'https://chat.example'}, revision: 1,
    feedback: kind => field(kind),
    navigator: {clipboard: {async writeText(value) { copied.push(value); }}},
    document: {createElement: () => new Element()},
    ChatUI: {element: (_tag, _class, text) => new Element(text)}
  });

  vm.runInContext(section(settings, 'function renderChatPages()', 'function renderQuestions('), context);
  context.renderChatPages();
  const rows = field('chatpage-links').children;
  assert.deepEqual(rows.map(row => row.children[1].value),
    ['https://chat.example/chat/a-widget', 'https://chat.example/chat/shared?group=a']);
  await rows[0].children[2].children[0].handlers.click();
  assert.equal(copied[0], 'https://chat.example/chat/a-widget');
  context.navigator.clipboard.writeText = async () => { throw new Error('denied'); };
  await rows[0].children[2].children[0].handlers.click();
  assert.match(field('error').textContent, /denied/);
  field('chatpage-group').value = 'missing';
  context.renderChatPages();
  assert.match(field('chatpage-links').children[0].textContent, /Belum ada widget/);
});

test('optional traffic failures stay diagnostic-only and the next heartbeat retries registration', async () => {
    const statuses = [], warnings = [], stored = new Map();
    let clock = 3000, fail = true;
    const context = vm.createContext({
      configuration: {id: 'synthetic'}, visitor: null, generation: 1, running: false,
      lastHeartbeat: 0, pageUrl: null, dismissInvitation: false,
      Date: {now: () => clock}, encodeURIComponent, JSON,
      window: {}, document: {visibilityState: 'visible'}, location: {href: 'https://chat.example/widget/synthetic'},
      pageContext: value => value, key: () => 'visitor', status: value => statuses.push(value),
      console: {warn: (...args) => warnings.push(args)},
      localStorage: {setItem: (key, value) => stored.set(key, value), removeItem: key => stored.delete(key)},
      async request() {
        if (fail) throw Object.assign(new Error('Kesalahan HTTP 500: sensitive payload'), {status: 500});
        return {async json() { return {id: 'visitor-1', token: 'synthetic-token'}; }};
      },
    });
    context.window.parent = context.window;
    vm.runInContext(section(widget, 'async function heartbeat()', 'function configure('), context);
    await context.heartbeat();
    assert.equal(statuses.length, 0);
    assert.equal(warnings.length, 1);
    assert.equal(warnings[0][1].status, 500);
    assert.ok(!JSON.stringify(warnings).includes('sensitive payload'));
    assert.equal(context.running, false);
    fail = false; clock = 6000;
    await context.heartbeat();
    assert.equal(JSON.parse(stored.get('visitor')).id, 'visitor-1');
    assert.equal(statuses.at(-1), '');
});

test('invalid optional visitor storage does not display a customer error or block traffic retry', () => {
    const statuses = [], warnings = [];
    let retries = 0;
    const context = vm.createContext({
      generation: 0, configuration: null, timer: null, parentOrigin: null, visitor: null,
      JSON, URLSearchParams, location: {search: ''}, renderFields() {},
      clearInterval() {}, setInterval: () => 1, heartbeat: () => retries++,
      window: {}, document: {body: {classList: {toggle() {}}, dataset: {widgetOpen: 'false'}}},
      localStorage: {getItem: () => '{invalid'}, key: () => 'visitor',
      console: {warn: (...args) => warnings.push(args)}, status: value => statuses.push(value),
      post() {}, popup() {},
    });
    context.window.parent = context.window;
    vm.runInContext(section(widget, 'function configure(', "window.addEventListener('message'"), context);
    context.configure({id: 'synthetic', embed_origins: []});
    assert.equal(statuses.length, 0);
    assert.equal(warnings.length, 1);
    assert.equal(retries, 1);
});

test('agent network failures ask CS to refresh while other errors stay specific', () => {
  const node = {dataset: {}, textContent: ''};
  const context = vm.createContext({$: () => node});
  vm.runInContext(section(agent, 'function showError(', 'function ownsChat('), context);
  context.showError(new TypeError('NetworkError when attempting to fetch resource.'));
  assert.equal(node.textContent, 'Halaman perlu di refresh');
  context.showError(new Error('Notifikasi whisper belum tersinkron: Failed to fetch'));
  assert.equal(node.textContent, 'Halaman perlu di refresh');
  context.showError(new Error('Shortcut sudah dipakai template lain.'));
  assert.equal(node.textContent, 'Shortcut sudah dipakai template lain.');
});
