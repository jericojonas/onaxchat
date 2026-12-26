const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

class Element {
  constructor(tag) {
    this.tag = tag; this.children = []; this.dataset = {}; this.attributes = {}; this.classes = new Set();
    this.parentNode = null; this.listeners = new Map(); this.clientHeight = 120; this.position = 0;
    this.height = tag === 'article' ? 80 : 24;
    this.classList = {toggle: (name, value) => value ? this.classes.add(name) : this.classes.delete(name)};
  }
  get scrollHeight() { return this.children.reduce((sum, node) => sum + node.height, 0); }
  get scrollTop() { return this.position; }
  set scrollTop(value) { this.position = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight)); }
  append(...children) { for (const child of children) this.insertBefore(child, null); }
  replaceChildren(...children) { for (const child of [...this.children]) child.remove(); this.append(...children); }
  insertBefore(child, next) {
    child.remove(); child.parentNode = this;
    this.children.splice(next ? this.children.indexOf(next) : this.children.length, 0, child);
  }
  remove() {
    if (this.parentNode) this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
    this.parentNode = null;
  }
  replaceWith(node) {
    const parent = this.parentNode;
    parent.insertBefore(node, this); this.remove();
  }
  addEventListener(name, callback) { this.listeners.set(name, callback); }
  getBoundingClientRect() {
    const top = this.parentNode ? this.parentNode.children.slice(0, this.parentNode.children.indexOf(this))
      .reduce((sum, node) => sum + node.height, 0) - this.parentNode.scrollTop : 0;
    return {top, bottom: top + this.height};
  }
  setAttribute(name, value) { this.attributes[name] = value; }
  removeAttribute(name) { delete this.attributes[name]; }
  pause() { this.paused = true; }
  load() { this.loads = (this.loads || 0) + 1; }
}

const source = fs.readFileSync(path.join(__dirname, '../static/chat-ui.js'), 'utf8');
const context = vm.createContext({URL, TypeError, setTimeout, document: {createElement: tag => new Element(tag)}});
vm.runInContext(`${source}\nglobalThis.chat = ChatUI;`, context);
test('workspace hides generated QA login identities, not renamed or suspended operational agents', () => {
  const people = [
    {id: 'qa-1', login_name: 'QA TEST workspace_b qa-20261124-1209 A1', name: 'Renamed QA'},
    {id: 'qa-2', name: 'QA TEST workspace_a qa-20261124-1209 R3 A2'},
    {id: 'human-1', login_name: 'real-agent', name: 'QA TEST workspace_b qa-20261124-1209 A1'},
    {id: 'human-2', name: 'QA Analyst', suspended: true},
    {id: 'human-3', name: 'QA TEST workspace_a manual'}
  ];
  assert.deepEqual(Array.from(context.chat.operationalAgents(people), person => person.id), ['human-1', 'human-2', 'human-3']);
  assert.equal(people.length, 5);
});
const makeEvent = (id, created_at, extra = {}) => ({
  id, created_at, author: 'Pelanggan Uji', author_id: 'customer-1',
  sender_role: 'customer', kind: 'message', content: 'Pesan uji', private: false, ...extra
});
const first = '2026-11-13T12:34:12.123Z', second = '2026-11-13T12:34:56.456Z';
const format = (value, seconds) => new Intl.DateTimeFormat('id-ID', {
  hour: '2-digit', minute: '2-digit', ...(seconds ? {second: '2-digit'} : {})
}).format(new Date(value));

test('received images open a preview button, never a download link, and missing viewers show an error', async () => {
  const blob = new Blob(['synthetic'], {type: 'image/png'});
  const container = new Element('section');
  const timeline = context.chat.timeline(container, 'agent', async () => blob);
  await timeline.render([makeEvent('image', first, {kind: 'file', content_type: 'image/png'})], () => true);
  const bubble = container.children.find(node => node.dataset.eventId === 'image');
  const button = bubble.children.find(node => node.className === 'image-link');
  assert.equal(button.tag, 'button');
  assert.equal(button.type, 'button');
  assert.equal(button.href, undefined);
  assert.equal(button.download, undefined);
  let prevented = false, opened = false;
  context.chat.connection = {openImage(value, source) {
    assert.equal(value, blob); assert.equal(source, button); opened = true;
  }};
  button.listeners.get('click')({preventDefault() { prevented = true; }});
  assert.ok(prevented && opened);
  delete context.chat.connection;
  button.listeners.get('click')({preventDefault() {}});
  assert.ok(bubble.children.some(node => /Pembuka gambar belum tersedia/.test(node.textContent || '')));
  timeline.clear();
});

test('attachments retry transient 5xx/network failures automatically and offer manual retry otherwise', async () => {
  const blob = new Blob(['synthetic'], {type: 'image/jpeg'}), gateway = Object.assign(new Error('Kesalahan HTTP 502'), {status: 502});
  let calls = 0;
  const container = new Element('section');
  const timeline = context.chat.timeline(container, 'agent', async () => {
    if (++calls <= 2) throw gateway;
    return blob;
  });
  await timeline.render([makeEvent('photo', first, {kind: 'file', content_type: 'image/jpeg'})], () => true);
  const bubble = () => container.children.find(node => node.dataset.eventId === 'photo');
  assert.equal(calls, 3);
  assert.ok(bubble().children.some(node => node.className === 'image-link'));
  timeline.clear();

  let denied = true;
  const forbidden = Object.assign(new Error('Akses ditolak'), {status: 403});
  const holder = new Element('section');
  const retryTimeline = context.chat.timeline(holder, 'agent', async () => { if (denied) throw forbidden; return blob; });
  await retryTimeline.render([makeEvent('photo', first, {kind: 'file', content_type: 'image/jpeg'})], () => true);
  const article = holder.children.find(node => node.dataset.eventId === 'photo');
  const status = article.children.find(node => /gagal dimuat/.test(node.textContent || ''));
  assert.match(status.textContent, /Akses ditolak/);
  const retry = status.children.find(node => node.textContent === 'Coba lagi');
  denied = false;
  retry.listeners.get('click')();
  await new Promise(resolve => setImmediate(resolve));
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(article.children.some(node => node.className === 'image-link'));
  retryTimeline.clear();
});

test('PDF attachments retain their explicit download link', async () => {
  const container = new Element('section');
  const timeline = context.chat.timeline(container, 'agent',
    async () => new Blob(['synthetic'], {type: 'application/pdf'}));
  await timeline.render([makeEvent('pdf', first, {kind: 'file', content_type: 'application/pdf'})], () => true);
  const bubble = container.children.find(node => node.dataset.eventId === 'pdf');
  const link = bubble.children.find(node => node.className === 'document-link');
  assert.equal(link.tag, 'a');
  assert.equal(link.download, 'document.pdf');
  timeline.clear();
});

test('videos load only on click, use native controls and offer a download fallback without duplicate loads', async () => {
  const container = new Element('section');
  let downloads = 0, release;
  const timeline = context.chat.timeline(container, 'agent', () => {
    downloads++;
    return new Promise(resolve => { release = resolve; });
  });
  const events = [makeEvent('video', first, {kind: 'file', content: 'Video', content_type: 'video/mp4'})];
  await timeline.render(events, () => true);
  assert.equal(downloads, 0);
  const bubble = container.children.find(node => node.dataset.eventId === 'video');
  const loading = bubble.children.find(node => /Video pelanggan/.test(node.textContent || ''));
  const open = loading.children[0];
  const pending = open.listeners.get('click')();
  await open.listeners.get('click')();
  assert.equal(downloads, 1);
  release(new Blob(['synthetic'], {type: 'video/mp4'}));
  await pending;
  const holder = bubble.children.find(node => node.className === 'video-attachment');
  const [player, link, warning] = holder.children;
  assert.equal(player.tag, 'video');
  assert.equal(player.controls, true);
  assert.equal(player.preload, 'none');
  assert.equal(player.autoplay, undefined);
  assert.equal(link.download, 'video.mp4');
  player.listeners.get('error')();
  assert.match(warning.textContent, /tidak dapat diputar/);
  await timeline.render(events, () => true);
  assert.equal(downloads, 1);
  timeline.clear();
});

test('agent videos use the authenticated media URL immediately and stop loading when removed or switching chats', async () => {
  const container = new Element('section');
  let downloads = 0, sourceCalls = 0;
  const timeline = context.chat.timeline(container, 'agent', async () => { downloads++; }, id => {
    sourceCalls++;
    return `/api/agent/chats/current/files/${id}`;
  });
  const events = [makeEvent('video', first, {kind: 'file', content: 'Video', content_type: 'video/mp4'})];
  await timeline.render(events, () => true);
  const bubble = container.children.find(node => node.dataset.eventId === 'video');
  assert.equal(bubble.children.some(node => node.className === 'video-attachment'), false);
  const open = bubble.children.find(node => /Video pelanggan/.test(node.textContent || '')).children[0];
  await open.listeners.get('click')();
  const holder = bubble.children.find(node => node.className === 'video-attachment');
  const [player, link, warning] = holder.children;
  assert.equal(downloads, 0);
  assert.equal(player.src, '/api/agent/chats/current/files/video');
  assert.equal(link.href, player.src);
  assert.equal(player.controls, true);
  assert.equal(player.preload, 'metadata');
  assert.equal(player.autoplay, undefined);
  player.listeners.get('error')();
  assert.match(warning.textContent, /gagal dimuat|tidak dapat diputar/);
  await timeline.render(events, () => true);
  assert.equal(sourceCalls, 1);
  assert.equal(downloads, 0);
  await timeline.render([], () => true);
  assert.equal(player.paused, true);
  assert.equal(player.loads, 1);
  await timeline.render(events, () => true);
  const secondBubble = container.children.find(node => node.dataset.eventId === 'video');
  await secondBubble.children.find(node => /Video pelanggan/.test(node.textContent || '')).children[0].listeners.get('click')();
  const secondPlayer = secondBubble.children.find(node => node.className === 'video-attachment').children[0];
  timeline.clear();
  assert.equal(secondPlayer.paused, true);
  assert.equal(secondPlayer.loads, 1);
});

test('automatic welcome is a public message bubble for customers and outgoing for agents, without agent receipts', async () => {
  const welcome = makeEvent('welcome-1', first, {kind: 'welcome', sender_role: 'system',
    author: 'Website', author_id: null, content: 'Automatic welcome'});
  for (const role of ['customer', 'agent']) {
    const container = new Element('section');
    const timeline = context.chat.timeline(container, role, () => assert.fail('Unexpected download'));
    await timeline.render([welcome], () => true);
    const bubble = container.children.find(node => node.dataset.eventId === welcome.id);
    assert.ok(bubble.className.includes(role === 'agent' ? 'outgoing' : 'incoming'));
    assert.equal(bubble.children[0].children.some(node => node.className === 'message-receipt'), false);
  }
});

function interactionFixture(role = 'customer', {visible = true, focused = true, canRead = true} = {}) {
  const nodes = Object.fromEntries(['message', 'messages', 'realtime-status', 'typing-status',
    'message-form', 'emoji-toggle'].map(id => [id, new Element('div')]));
  const requests = [], timers = new Map();
  let now = 10000, nextTimer = 0;
  const snapshot = {events: [], typing: []};
  const current = {chatId: 'chat', threadId: 'thread', streamPath: '', canCompose: true,
    canRead, privateMode: false, snapshot};
  const connection = {role, current: () => current, changed() {}, error: error => assert.fail(error.message),
    request: async (url, options) => { requests.push({url, body: JSON.parse(options.body)}); return {}; }};
  const document = {getElementById: id => nodes[id], createElement: tag => new Element(tag),
    body: new Element('body'), querySelector: () => null, addEventListener() {},
    visibilityState: visible ? 'visible' : 'hidden', hasFocus: () => focused};
  nodes.messages.querySelector = () => new Element('article');
  nodes.messages.getBoundingClientRect = () => ({top: 0, bottom: 120});
  const sandbox = vm.createContext({ChatUI: {connection, element: tag => new Element(tag)}, document,
    window: {addEventListener() {}}, Date: {now: () => now}, URL, TextDecoder, AbortController,
    setTimeout: (callback, delay) => { const id = ++nextTimer; timers.set(id, {at: now + delay, callback}); return id; },
    clearTimeout: id => timers.delete(id), setInterval() {}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/chat-interactions.js'), 'utf8'), sandbox);
  const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
  return {nodes, requests, current, connection, flush,
    async advance(milliseconds) {
      const end = now + milliseconds;
      while (true) {
        const next = [...timers.entries()].sort((a, b) => a[1].at - b[1].at)[0];
        if (!next || next[1].at > end) break;
        now = next[1].at; timers.delete(next[0]); next[1].callback(); await flush();
      }
      now = end; await flush();
    }};
}

test('a pushed stream snapshot refreshes immediately without a fetch; empty change signals still coalesce', async () => {
  const fixture = interactionFixture();
  const changes = [], chunks = [];
  let deliver;
  fixture.connection.changed = payload => changes.push(payload);
  fixture.connection.request = async url => {
    assert.equal(url, '/stream');
    return {headers: {get: () => 'text/event-stream'}, body: {getReader: () => ({
      read: () => chunks.length ? Promise.resolve(chunks.shift()) : new Promise(resolve => { deliver = resolve; }),
      cancel: async () => {}, releaseLock() {}})}};
  };
  const send = text => {
    const value = new TextEncoder().encode(text);
    if (deliver) { const resolve = deliver; deliver = null; resolve({value, done: false}); }
    else chunks.push({value, done: false});
  };
  fixture.current.streamPath = '/stream';
  fixture.connection.update(); await fixture.flush();
  send('event: ready\ndata: {}\n\n'); await fixture.flush();
  send('event: changed\ndata: {"chat":{"id":"chat","events":[]}}\n\n'); await fixture.flush();
  assert.deepEqual(changes.map(change => JSON.parse(JSON.stringify(change ?? null))),
    [{chat: {id: 'chat', events: []}}], 'snapshot is applied at once and supersedes the pending ready refresh');
  send('event: changed\ndata: {}\n\n'); await fixture.flush();
  assert.equal(changes.length, 1);
  await fixture.advance(40);
  assert.deepEqual(changes.slice(1), [undefined], 'old servers keep the debounced fetch path');
  fixture.current.streamPath = ''; fixture.connection.update();
});

test('typing publishes the final customer edit and clears pending previews on blur', async () => {
  const fixture = interactionFixture();
  const input = fixture.nodes.message;
  input.value = 'Awal'; input.listeners.get('input')();
  await fixture.advance(0);
  input.value = 'Draf terbaru'; input.listeners.get('input')();
  await fixture.advance(349);
  assert.equal(fixture.requests.length, 1);
  await fixture.advance(1);
  assert.deepEqual(fixture.requests[1].body, {active: true, text: 'Draf terbaru'});
  await fixture.advance(4500);
  assert.deepEqual(fixture.requests.at(-1).body, {active: false});
  input.value = 'Jangan dipublikasikan'; input.listeners.get('input')();
  input.listeners.get('blur')();
  await fixture.advance(350);
  assert.ok(fixture.requests.every(request => request.body.text !== 'Jangan dipublikasikan'));
  assert.deepEqual(fixture.requests.at(-1).body, {active: false});
});

test('only customer drafts are previewed; agent drafts and private notes are never sent', async () => {
  const fixture = interactionFixture('agent');
  fixture.current.privateMode = true;
  fixture.nodes.message.value = 'Catatan rahasia';
  fixture.nodes.message.listeners.get('input')();
  await fixture.advance(1000);
  assert.equal(fixture.requests.length, 0);
  fixture.current.privateMode = false;
  fixture.nodes.message.listeners.get('input')();
  await fixture.advance(0);
  assert.deepEqual(fixture.requests[0].body, {active: true});
  fixture.current.snapshot.typing = [{role: 'customer', name: 'Customer', text: '<script>teks biasa</script>'}];
  fixture.connection.update();
  assert.equal(fixture.nodes['typing-status'].textContent,
    'Customer sedang mengetik…\n<script>teks biasa</script>');
  const customer = interactionFixture();
  customer.current.snapshot.typing = [{role: 'agent', name: 'Agen', text: 'Tidak boleh tampil'}];
  customer.connection.update();
  assert.equal(customer.nodes['typing-status'].textContent, 'Agen sedang mengetik…');
});

test('slow typing requests cannot republish queued drafts after the customer stops', async () => {
  const fixture = interactionFixture();
  const original = fixture.connection.request;
  let release;
  fixture.connection.request = (url, options) => {
    const response = original(url, options);
    if (!release) return new Promise(resolve => { release = () => resolve(response); });
    return response;
  };
  fixture.nodes.message.value = 'Awal'; fixture.nodes.message.listeners.get('input')();
  await fixture.advance(0);
  for (const text of ['Versi antara', 'Versi akhir']) {
    fixture.nodes.message.value = text; fixture.nodes.message.listeners.get('input')();
    await fixture.advance(350);
  }
  fixture.nodes.message.listeners.get('blur')();
  release(); await fixture.flush();
  assert.deepEqual(fixture.requests.map(request => request.body),
    [{active: true, text: 'Awal'}, {active: false}]);
});

test('visible incoming messages are read without input focus, but hidden and read-only views are not', async () => {
  for (const options of [{focused: false}, {visible: false}, {canRead: false}]) {
    const fixture = interactionFixture('customer', options);
    fixture.current.snapshot.events = [makeEvent('incoming', first, {sender_role: 'agent'})];
    fixture.connection.update();
    await fixture.flush();
    assert.equal(fixture.requests.length, options.visible === false || options.canRead === false ? 0 : 1);
    if (fixture.requests.length) {
      assert.equal(fixture.requests[0].url, '/api/customer/chats/chat/read');
      assert.deepEqual(fixture.requests[0].body, {event_id: 'incoming'});
    }
  }
});

test('message links are HTTP-only text nodes and malformed or credential URLs remain plain text', () => {
  const node = new Element('div');
  context.chat.messageText(node, 'Buka https://example.com/p?q=1&x=2. <script>alert(1)</script> javascript:alert(1)');
  const links = node.children.filter(child => child.tag === 'a');
  assert.equal(links.length, 1);
  assert.equal(links[0].href, 'https://example.com/p?q=1&x=2');
  assert.equal(links[0].rel, 'noopener noreferrer');
  assert.ok(node.children.some(child => child.textContent.includes('<script>')));
  const invalid = new Element('div');
  context.chat.messageText(invalid, 'http://[ https://user:password@example.com https://example.org/');
  assert.equal(invalid.children.filter(child => child.tag === 'a').length, 1);
  assert.equal(invalid.children.find(child => child.tag === 'a').href, 'https://example.org/');
});

test('customer messages link bare domains to HTTPS while preserving text and rejecting partial addresses', async () => {
  const content = 'Buka group-f.example, (www.example.com/p?q=1). Email user@example.org; ' +
    'ftp://example.net javascript:example.net example.com@evil.com dan https://safe.example/a.';
  const container = new Element('section');
  const timeline = context.chat.timeline(container, 'customer', () => assert.fail('Unexpected download'));
  await timeline.render([makeEvent('domain', first, {sender_role: 'agent', content})], () => true);
  const message = container.children.find(node => node.dataset.eventId === 'domain');
  const text = message.children.find(node => node.className === 'message-text');
  const links = text.children.filter(node => node.tag === 'a');
  assert.deepEqual(links.map(node => node.href), [
    'https://group-f.example/', 'https://www.example.com/p?q=1', 'https://safe.example/a'
  ]);
  assert.deepEqual(links.map(node => node.textContent), ['group-f.example', 'www.example.com/p?q=1', 'https://safe.example/a']);
  assert.ok(links.every(node => node.target === '_blank' && node.rel === 'noopener noreferrer'));
  assert.equal(text.children.map(node => node.textContent).join(''), content);
});

test('bare domains remain plain text in the agent workspace', async () => {
  const container = new Element('section');
  const timeline = context.chat.timeline(container, 'agent', () => assert.fail('Unexpected download'));
  await timeline.render([makeEvent('domain', first, {content: 'Kunjungi group-f.example'})], () => true);
  const message = container.children.find(node => node.dataset.eventId === 'domain');
  const text = message.children.find(node => node.className === 'message-text');
  assert.equal(text.textContent, 'Kunjungi group-f.example');
  assert.equal(text.children.length, 0);
});

test('receipt updates preserve message DOM and customer notes stay outside the timeline', async () => {
  const container = new Element('div');
  const timeline = context.chat.timeline(container, 'customer', () => assert.fail('Unexpected download'));
  const outgoing = makeEvent('out', first, {read_by_other: false, reactions: []});
  await timeline.render([outgoing], () => true);
  const node = container.children.find(child => child.tag === 'article');
  const receipt = node.children.find(child => child.className === 'message-receipt');
  assert.equal(receipt.textContent, 'Terkirim');
  await timeline.render([{...outgoing, read_by_other: true, reactions: [{emoji: '👍', count: 2, mine: 1}]}], () => true);
  assert.equal(container.children.find(child => child.tag === 'article'), node);
  assert.equal(receipt.textContent, 'Dibaca');
  const pill = node.children.find(child => child.className === 'message-reactions').children[0];
  assert.equal(pill.textContent, '👍 2');
  assert.equal(pill.attributes['aria-pressed'], 'true');
  assert.equal(pill.disabled, true);
});

test('agent and customer cannot add or change reactions but existing counts remain visible', async () => {
  let requests = 0;
  context.chat.connection = {current: () => ({canCompose: true, threadId: 'thread-1'}),
    react() { requests++; }};
  for (const role of ['agent', 'customer']) {
    const container = new Element('section');
    const timeline = context.chat.timeline(container, role, () => assert.fail('Unexpected download'));
    const item = makeEvent('message', first, {thread_id: 'thread-1', reactions: [{emoji: '👍', count: 1, mine: false}]});
    await timeline.render([item], () => true);
    const node = container.children.find(child => child.dataset.eventId === 'message');
    assert.equal(node.children.some(child => child.className === 'reaction-picker'), false);
    const pill = node.children.find(child => child.className === 'message-reactions').children[0];
    assert.equal(pill.textContent, '👍 1');
    assert.equal(pill.disabled, true);
    assert.equal(pill.listeners.has('click'), false);
    await timeline.render([{...item, reactions: [{emoji: '👍', count: 2, mine: true}]}], () => true);
    assert.equal(node.children.find(child => child.className === 'message-reactions').children[0].textContent, '👍 2');
    timeline.clear();
  }
  assert.equal(requests, 0);
  delete context.chat.connection;
});

test('pre-chat answers are safely rendered once for agents and omitted from customer bubbles', async () => {
  const form = makeEvent('form', first, {kind: 'filled_form',
    fields: [{label: '<b>Question</b>', answer: '<img src=x onerror=alert(1)>'}]});
  for (const role of ['agent', 'customer']) {
    const container = new Element('div');
    const timeline = context.chat.timeline(container, role, () => assert.fail('Unexpected download'));
    await timeline.render([form], () => true);
    if (role === 'customer') { assert.equal(container.children.length, 0); continue; }
    const card = container.children.find(node => node.className === 'prechat-card');
    assert.equal(card.children[1].children[0].textContent, '<b>Question</b>');
    assert.equal(card.children[1].children[1].textContent, '<img src=x onerror=alert(1)>');
    await timeline.render([form], () => true);
    assert.equal(container.children.find(node => node.className === 'prechat-card'), card);
  }
});

test('agent timeline shows seconds on each message, including grouped messages and internal events', async () => {
  const container = new Element('div');
  const timeline = context.chat.timeline(container, 'agent', () => assert.fail('Unexpected download'));
  const events = [
    makeEvent('one', first), makeEvent('two', second),
    makeEvent('note', second, {author: 'Agen Uji', author_id: 'agent-1', sender_role: 'agent', private: true}),
    makeEvent('system', second, {author: 'Sistem', author_id: null, sender_role: 'system', kind: 'system'})
  ];
  await timeline.render(events, () => true);
  const [one, two, note, system] = container.children.filter(node => node.tag === 'article');
  for (const [node, time] of [[one, first], [two, second], [note, second], [system, second]]) {
    assert.equal(node.children[0].children[1].textContent, format(time, true));
    assert.match(node.title, new RegExp(format(time, true).replaceAll('.', '\\.')));
  }
  assert.equal(two.classes.has('continuation'), true);
  assert.equal(two.children[0].classes.has('sr-only'), false);
  assert.equal(two.children[0].children[0].classes.has('sr-only'), true);
  await timeline.render([events[1], events[2], events[3]], () => true);
  const remaining = container.children.find(node => node.dataset.eventId === 'two');
  assert.equal(remaining.classes.has('continuation'), false);
  assert.equal(remaining.children[0].children[0].classes.has('sr-only'), false);
});

test('customer timeline keeps minute precision and the existing grouped metadata behavior', async () => {
  const container = new Element('div');
  const timeline = context.chat.timeline(container, 'customer', () => assert.fail('Unexpected download'));
  await timeline.render([makeEvent('one', first), makeEvent('two', second)], () => true);
  const [one, two] = container.children.filter(node => node.tag === 'article');
  assert.equal(one.children[0].children[1].textContent, format(first, false));
  assert.equal(two.children[0].children[1].textContent, format(second, false));
  assert.equal(two.children[0].classes.has('sr-only'), true);
  assert.equal(two.children[0].children[0].classes.has('sr-only'), false);
});

function historyFixture(role = 'customer', loader) {
  const container = new Element('div'), calls = [], errors = [];
  const threads = [3, 2, 1].map(sequence => ({
    id: `thread-${sequence}`, sequence, created_at: first,
    closed_at: sequence < 3 ? second : null
  }));
  function snapshot(sequence, chatId = 'chat-1') {
    return {id: chatId, thread: threads.find(thread => thread.sequence === sequence),
      threads, current_thread_id: 'thread-3', status: sequence === 3 ? 'active' : 'closed',
      events: [makeEvent(`message-${chatId}-${sequence}`, first, {thread_id: `thread-${sequence}`})]};
  }
  const timeline = context.chat.threadTimeline(container, role, () => assert.fail('Unexpected download'),
    async (chatId, threadId) => {
      calls.push([chatId, threadId]);
      return loader ? loader(chatId, threadId) : snapshot(Number(threadId.at(-1)), chatId);
    }, error => errors.push(error.message));
  const button = () => container.children.find(node => node.tag === 'button');
  return {container, timeline, calls, errors, snapshot, button};
}

test('pending delivery paints immediately, survives snapshots and reconciles by request ID before ACK', async () => {
  const f = historyFixture(), snapshot = f.snapshot(3);
  await f.timeline.render(snapshot, () => true);
  const pending = {chatId: 'chat-1', threadId: 'thread-3', requestId: 'request-1', content: 'Pesan sintetis'};
  f.timeline.delivery({...pending, status: 'sending'});
  const bubble = () => f.container.children.find(node => node.children.some(child => child.textContent === pending.content));
  assert.ok(bubble());
  assert.equal(bubble().children[1].textContent, 'Mengirim...');
  assert.equal(bubble().children.some(node => node.tag === 'time'), false);
  await f.timeline.render(snapshot, () => true);
  assert.ok(bubble());
  snapshot.events.push(makeEvent('confirmed-1', first, {content: pending.content, client_request_id: 'request-1'}));
  await f.timeline.render(snapshot, () => true);
  assert.equal(f.container.children.filter(node => node.tag === 'article').length, 2);
  f.timeline.delivery({...pending, status: 'confirmed', eventId: 'confirmed-1'});
  assert.equal(f.container.children.filter(node => node.tag === 'article').length, 2);
  f.timeline.delivery({...pending, requestId: 'request-2', status: 'sending'});
  assert.equal(f.container.children.filter(node => node.tag === 'article').length, 3,
    'Distinct requests with identical text must not be deduplicated');
  await f.timeline.render(f.snapshot(2), () => true);
  f.timeline.delivery({...pending, status: 'failed'});
  assert.equal(f.container.children.filter(node => node.tag === 'article').length, 1);
});

test('agent private pending is labeled internal and reconciles against the server request ID', async () => {
  const f = historyFixture('agent'), snapshot = f.snapshot(3);
  await f.timeline.render(snapshot, () => true);
  const pending = {chatId: 'chat-1', threadId: 'thread-3', requestId: 'agent-request',
    content: 'Catatan sintetis', private: true, status: 'sending'};
  f.timeline.delivery(pending);
  const bubble = f.container.children.find(node => node.attributes['aria-label'] === 'Catatan internal agen');
  assert.ok(bubble.className.includes('private'));
  assert.equal(bubble.children[0].textContent, 'Catatan internal');
  assert.equal(bubble.children[2].textContent, 'Mengirim...');
  snapshot.events.push(makeEvent('agent-event', first, {content: pending.content, private: true,
    sender_role: 'agent', client_request_id: pending.requestId}));
  await f.timeline.render(snapshot, () => true);
  assert.equal(f.container.children.filter(node =>
    node.children.some(child => child.textContent === pending.content)).length, 1);
  f.timeline.delivery({...pending, status: 'confirmed', eventId: 'agent-event'});
  assert.equal(f.container.children.filter(node =>
    node.children.some(child => child.textContent === pending.content)).length, 1);
});

test('failed delivery can be retried without a success receipt and ACK remains visible until its snapshot', async () => {
  const f = historyFixture();
  await f.timeline.render(f.snapshot(3), () => true);
  let retries = 0;
  const pending = {chatId: 'chat-1', threadId: 'thread-3', requestId: 'retry-1',
    content: 'Belum diterima', retry() { retries++; }};
  f.timeline.delivery({...pending, status: 'failed'});
  const bubble = f.container.children.at(-1);
  assert.match(bubble.children[1].textContent, /Belum terkonfirmasi/);
  assert.equal(bubble.children[2].hidden, false);
  bubble.children[2].listeners.get('click')();
  assert.equal(retries, 1);
  f.timeline.delivery({...pending, status: 'confirmed', eventId: 'server-ack'});
  assert.equal(bubble.children[1].textContent, 'Terkirim');
  assert.equal(bubble.children[2].hidden, true);
});

test('slow attachment downloads do not hold chat refresh or text rendering', async () => {
  const container = new Element('div');
  let finish;
  const timeline = context.chat.threadTimeline(container, 'customer',
    () => new Promise(resolve => { finish = resolve; }), () => assert.fail('Unexpected history'),
    error => assert.fail(error.message));
  const snapshot = {id: 'chat-1', current_thread_id: 'thread-1', status: 'active', threads: [],
    thread: {id: 'thread-1', sequence: 1, created_at: first},
    events: [makeEvent('slow-file', first, {kind: 'file'}), makeEvent('text-after-file', second)]};
  let completed = false;
  const rendering = timeline.render(snapshot, () => true).then(() => { completed = true; });
  try {
    await new Promise(setImmediate);
    assert.equal(completed, true, 'A stalled download must not stall the next chat refresh');
    assert.ok(container.children.some(node => node.dataset.eventId === 'text-after-file'));
  } finally {
    timeline.clear(); finish({type: 'image/png'}); await rendering;
  }
});

test('both timelines lazily prepend only earlier threads and preserve the visible message and DOM nodes', async () => {
  for (const role of ['agent', 'customer']) {
    const f = historyFixture(role);
    await f.timeline.render(f.snapshot(3), () => true);
    assert.equal(f.calls.length, 0);
    f.container.scrollTop = 0;
    const message = f.container.children.find(node => node.tag === 'article');
    const top = message.getBoundingClientRect().top;
    await f.button().listeners.get('click')();
    assert.deepEqual(f.calls, [['chat-1', 'thread-2']]);
    assert.equal(message.getBoundingClientRect().top, top);
    assert.deepEqual(f.container.children.filter(node => node.tag === 'article').map(node => node.dataset.eventId),
      ['message-chat-1-2', 'message-chat-1-3']);
    const boundaries = f.container.children.filter(node => node.attributes.role === 'separator');
    assert.match(boundaries[0].textContent, /Kunjungan #2/);
    assert.match(boundaries[0].title, /Hanya baca/);
    assert.match(boundaries[1].textContent, /Kunjungan #3/);
    assert.match(boundaries[1].title, /Berlangsung/);
    assert.equal(message.classes.has('continuation'), false);
    await f.timeline.render(f.snapshot(3), () => true);
    assert.equal(f.container.children.filter(node => node.tag === 'article').length, 2);
    assert.equal(message.getBoundingClientRect().top, top);
    await f.button().listeners.get('click')();
    assert.deepEqual(f.calls[1], ['chat-1', 'thread-1']);
    assert.equal(f.button(), undefined);
  }
});

test('scrolling to the top loads one previous thread without parallel duplicate requests', async () => {
  let resolve;
  const f = historyFixture('customer', () => new Promise(done => { resolve = done; }));
  await f.timeline.render(f.snapshot(3), () => true);
  f.container.scrollTop = 0;
  f.container.listeners.get('scroll')();
  f.container.listeners.get('scroll')();
  await new Promise(setImmediate);
  assert.deepEqual(f.calls, [['chat-1', 'thread-2']]);
  assert.equal(f.button().disabled, true);
  resolve(f.snapshot(2));
  await new Promise(setImmediate);
  assert.equal(f.button().disabled, false);
  assert.equal(f.container.children.filter(node => node.tag === 'article').length, 2);
});

test('appending messages while reading older history does not jump to the bottom', async () => {
  const f = historyFixture();
  await f.timeline.render(f.snapshot(3), () => true);
  await f.button().listeners.get('click')();
  const snapshot = f.snapshot(3);
  f.container.scrollTop = 0;
  snapshot.events.push(makeEvent('new-reply', second));
  await f.timeline.render(snapshot, () => true);
  assert.equal(f.container.scrollTop, 0);
});

test('late history from another chat is discarded and history failures are visible and retryable', async () => {
  let resolve;
  const f = historyFixture('agent', () => new Promise(done => { resolve = done; }));
  await f.timeline.render(f.snapshot(3), () => true);
  const pending = f.button().listeners.get('click')();
  await new Promise(setImmediate);
  await f.timeline.render(f.snapshot(3, 'chat-2'), () => true);
  resolve(f.snapshot(2)); await pending;
  assert.deepEqual(f.container.children.filter(node => node.tag === 'article').map(node => node.dataset.eventId),
    ['message-chat-2-3']);

  let attempts = 0;
  const retry = historyFixture('customer', () => {
    if (++attempts === 1) throw new Error('HTTP 403');
    return retry.snapshot(2);
  });
  await retry.timeline.render(retry.snapshot(3), () => true);
  await retry.button().listeners.get('click')();
  assert.deepEqual(retry.errors, ['HTTP 403']);
  assert.match(retry.button().textContent, /Gagal.*mencoba lagi/);
  await retry.button().listeners.get('click')();
  assert.equal(retry.container.children.filter(node => node.tag === 'article').length, 2);
});

test('technical events stay out of chat bubbles and agent audit disclosure survives polling', async () => {
  for (const role of ['agent', 'customer']) {
    const f = historyFixture(role), snapshot = f.snapshot(3);
    snapshot.events.unshift(makeEvent('assigned', first, {
      kind: 'system', sender_role: 'system', content: 'Chat ditugaskan otomatis ke AI Owner A.'
    }));
    if (role === 'agent') snapshot.events.push(
      makeEvent('audit', second, {kind: 'system', sender_role: 'system', private: true, content: 'AI menunggu.'}),
      makeEvent('note', second, {sender_role: 'agent', private: true, content: 'Catatan manual tetap terlihat.'}));
    await f.timeline.render(snapshot, () => true);
    const messages = f.container.children.filter(node => node.tag === 'article');
    assert.equal(messages.some(node => node.dataset.eventId === 'assigned' || node.dataset.eventId === 'audit'), false);
    assert.equal(f.container.children.some(node => node.className === 'day-divider'), false);
    const activity = f.container.children.find(node => node.tag === 'details');
    if (role === 'customer') {
      assert.equal(activity, undefined);
      assert.equal(messages.length, 1);
    } else {
      assert.notEqual(activity.open, true);
      assert.equal(messages.length, 2);
      assert.equal(messages[1].attributes['aria-label'], 'Catatan internal agen');
      assert.equal(activity.children[1].children.length, 2);
      assert.equal(activity.children[1].children[1].attributes['aria-label'], 'Audit internal');
      activity.open = true;
      snapshot.events.push(makeEvent('next-audit', second, {kind: 'system', sender_role: 'system', private: true}));
      await f.timeline.render(snapshot, () => true);
      assert.equal(f.container.children.find(node => node.tag === 'details'), activity);
      assert.equal(activity.open, true);
      assert.match(activity.children[0].textContent, /\(3\)/);
    }
  }
});
