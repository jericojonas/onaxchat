const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');
const operationalAgents = vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../static/chat-ui.js'), 'utf8') + '\nChatUI.operationalAgents;');
const source = fs.readFileSync(path.join(__dirname, '../static/canned.js'), 'utf8');
const shared = fs.readFileSync(path.join(__dirname, '../static/chat-ui.js'), 'utf8');
const agent = fs.readFileSync(path.join(__dirname, '../static/agent.js'), 'utf8');
const customer = fs.readFileSync(path.join(__dirname, '../static/customer.js'), 'utf8');
const settingsSource = fs.readFileSync(path.join(__dirname, '../static/settings.js'), 'utf8');
const knowledgeDiffSource = settingsSource.slice(0, settingsSource.indexOf('const Settings ='));
const sendOnEnter = vm.runInNewContext(`${shared}\nChatUI.sendOnEnter;`);
const helpers = vm.runInNewContext(`${source}\nCannedResponses;`);

test('template imports accept BOM, quoted multiline CSV and reject malformed or oversized input', () => {
  const parsed = helpers.parseImport('\ufefftext,shortcut\r\n"Halo, ""teman""\nBaris dua",salam\r\n', 'data.csv');
  assert.equal(parsed[0].shortcut, 'salam');
  assert.equal(parsed[0].text, 'Halo, "teman"\nBaris dua');
  assert.equal(helpers.parseImport('\ufeff[{"shortcut":"s","text":"Isi"}]', 'data.json')[0].text, 'Isi');
  for (const text of ['shortcut,text\ns,"open', 'shortcut,text\ns,"closed"extra', 'wrong,text\ns,Isi']) {
    assert.throws(() => helpers.parseImport(text, 'data.csv'));
  }
  assert.throws(() => helpers.parseImport(JSON.stringify(Array(201).fill({shortcut: 's', text: 'Isi'})), 'data.json'));
});

test('variables are literal substitutions and suggestions rank matching local templates only', () => {
  assert.equal(helpers.expand('{{login_id}} {{unknown}}', {login_id: '$&<script>'}), '$&<script> {{unknown}}');
  assert.throws(() => helpers.expand('{{agent_name}}', {}));
  const items = [{shortcut: 'rekening', text: 'Periksa akun bantuan'},
    {shortcut: 'support', text: 'Cek permintaan'}, {shortcut: 'help', text: 'Periksa permintaan'}];
  assert.equal(helpers.suggest(items, 'support rekening')[0].shortcut, 'rekening');
  assert.equal(helpers.suggest(items, 'tidak cocok').length, 0);
});

class Element {
  constructor(text = '') {
    this.textContent = text; this.children = []; this.events = {}; this.attributes = {};
    this.classList = {toggle() {}};
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  removeAttribute(name) { delete this.attributes[name]; }
  addEventListener(name, listener) {
    const previous = this.events[name];
    this.events[name] = previous ? event => { previous(event); listener(event); } : listener;
  }
  scrollIntoView() {}
  contains(target) { return target === this || this.children.some(child => child.contains(target)); }
  focus() { this.focused = true; }
  setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; }
  setRangeText(text, start, end) {
    this.value = this.value.slice(0, start) + text + this.value.slice(end);
    this.setSelectionRange(start + text.length, start + text.length);
  }
}
function fixture(rows = [
  {shortcut: 'salam', text: 'Halo.\nAda yang bisa dibantu?'},
  {shortcut: 'selesai', text: 'Beres.\nTerima kasih.'}
]) {
  const nodes = new Map(), calls = [], drafts = [], errors = [];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  const f = {node, calls, drafts, errors, current: {key: 'agent:chat:thread', groupId: 'a', groupName: 'Grup A'}};
  f.request = async url => { calls.push(url); return {json: async () => rows}; };
  const context = vm.createContext({
    document: {getElementById: node, addEventListener() {}},
    ChatUI: {element: (_tag, _className, text) => new Element(text)}
  });
  vm.runInContext(`${source}\nglobalThis.templates = CannedResponses;`, context);
  node('message').value = ''; node('message').maxLength = 4000; node('message').setSelectionRange(0, 0);
  f.templates = context.templates;
  f.templates.init({current: () => f.current, request: (...args) => f.request(...args),
    changed: () => drafts.push(node('message').value),
    error: error => { errors.push(error.message); f.visibleError = error.message; },
    recovered: () => { f.visibleError = null; }});
  f.type = (value, caret = value.length) => {
    node('message').value = value; node('message').setSelectionRange(caret, caret);
    return node('message').events.input();
  };
  f.key = (key, extra = {}) => {
    const event = {key, ...extra, prevented: false, defaultPrevented: false, stopped: false,
      preventDefault() { this.prevented = true; this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; }};
    node('message').events.keydown(event); return event;
  };
  return f;
}

test('hidden suggestions neither load templates nor leave stale suggestion buttons', () => {
  const nodes = new Map(), calls = [];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  node('suggested-responses').hidden = true;
  node('suggested-responses').append(new Element('Stale suggestion'));
  const chat = {id: 'chat', brand: 'group-a', thread: {id: 'thread'}, current_thread_id: 'thread',
    agent_id: 'agent', status: 'active', tags: [], whispers: [], events: [], tag_editable: true};
  const me = {id: 'agent'};
  const sandbox = vm.createContext({document: {getElementById: node, addEventListener() {}}, localStorage: {getItem: () => null},
    Option: function(text, value) { const item = new Element(text); item.value = value; return item; },
    ChatUI: {element: () => new Element(), connection: {current: () => ({canCompose: true, privateMode: false})}}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/workspace-tools.js'), 'utf8'), sandbox);
  sandbox.ChatUI.workspace.init({current: () => ({chat, me}), request: url => { calls.push(url); },
    error: error => assert.fail(error.message)});
  sandbox.ChatUI.workspace.update(chat, me, []);
  assert.equal(calls.length, 0);
  assert.equal(node('suggested-responses').children.length, 0);
});

function workspaceTagsFixture() {
  const nodes = new Map(), calls = [], errors = [];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  node('suggested-responses').hidden = true;
  const chat = {id: 'chat', brand: 'group-a', thread: {id: 'thread'}, current_thread_id: 'thread',
    agent_id: 'agent', status: 'active', tags: [], whispers: [], events: [], tag_editable: true,
    available_tags: [{tag: 'support', name: 'Support'}]};
  const f = {node, calls, errors, state: {chat, me: {id: 'agent', role: 'admin'}}, changed: 0};
  const sandbox = vm.createContext({document: {getElementById: node, addEventListener() {}}, localStorage: {getItem: () => null},
    CannedResponses: {clear() {}},
    Option: function(text, value) { const item = new Element(text); item.value = value; return item; },
    ChatUI: {element: (_tag, _cls, text) => new Element(text),
      connection: {current: () => ({canCompose: true, privateMode: false})}}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/workspace-tools.js'), 'utf8'), sandbox);
  sandbox.ChatUI.workspace.init({current: () => f.state,
    request: async (url, options) => { calls.push({url, ...options}); return f.request?.(url, options); },
    changed: async () => { f.changed++; }, error: error => errors.push(error.message)});
  f.update = () => sandbox.ChatUI.workspace.update(f.state.chat, f.state.me, []);
  f.submit = () => node('tag-form').events.submit({preventDefault() {}});
  f.update();
  return f;
}

test('conversation tag picker focuses its input, uses the bound visit and closes after success', async () => {
  const f = workspaceTagsFixture();
  assert.equal(f.node('tag-picker').hidden, false);
  f.node('tag-picker').open = true; f.node('tag-picker').events.toggle();
  assert.equal(f.node('tag-name').focused, true);
  f.node('tag-name').value = 'support';
  await f.submit();
  assert.equal(f.calls[0].url, '/api/agent/chats/chat/tags');
  assert.equal(f.calls[0].headers['X-Chat-Thread'], 'thread');
  assert.deepEqual(JSON.parse(f.calls[0].body), {tag: 'support', active: true});
  assert.equal(f.node('tag-picker').open, false);
  assert.equal(f.node('tag-name').value, '');
  assert.equal(f.changed, 1);
});

test('a tag chip appears before the server responds and is reverted when the server rejects it', async () => {
  const f = workspaceTagsFixture();
  let release;
  f.request = () => new Promise(resolve => { release = resolve; });
  f.node('tag-name').value = 'support';
  const pending = f.submit();
  assert.deepEqual(f.node('thread-tags').children.map(chip => chip.textContent), ['Support ×']);
  assert.equal(f.node('thread-tags').children[0].disabled, true);
  release(); await pending;
  assert.equal(f.node('thread-tags').children[0].disabled, false);
  assert.equal(f.changed, 1);
  f.request = async () => { throw new Error('Kesalahan HTTP 502'); };
  await f.node('thread-tags').children[0].events.click();
  assert.deepEqual([...f.state.chat.tags], ['support']);
  assert.deepEqual(f.node('thread-tags').children.map(chip => chip.textContent), ['Support ×']);
  assert.deepEqual(f.errors, ['Kesalahan HTTP 502']);
});

test('incoming chat sound is a two-tone chime at the full slider gain and unlocks audio on the first gesture', async () => {
  const nodes = new Map(), gestures = {}, peaks = [], tones = [];
  const node = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  class FakeAudio {
    constructor() { this.state = 'suspended'; this.currentTime = 0; this.destination = {}; FakeAudio.created++; }
    async resume() { this.state = 'running'; }
    createOscillator() {
      return {frequency: {}, connect() {}, disconnect() {}, start() {}, stop() { tones.push(this.frequency.value); }};
    }
    createGain() {
      return {gain: {setValueAtTime() {}, exponentialRampToValueAtTime() {},
        linearRampToValueAtTime(value) { peaks.push(value); }}, connect() {}, disconnect() {}};
    }
  }
  FakeAudio.created = 0;
  const saved = {message: true, assignment: true, activity: true, whisper: true, desktop: true, sound: true, volume: 100};
  const sandbox = vm.createContext({
    document: {getElementById: node, addEventListener(name, handler) { gestures[name] = handler; }, removeEventListener() {}},
    window: {AudioContext: FakeAudio}, localStorage: {getItem: () => JSON.stringify(saved)},
    Option: function(text, value) { const item = new Element(text); item.value = value; return item; },
    ChatUI: {element: () => new Element(), connection: {current: () => ({canCompose: false, privateMode: false})}}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/workspace-tools.js'), 'utf8'), sandbox);
  sandbox.ChatUI.workspace.init({current: () => ({}), request: async () => ({json: async () => ({cursor: 0, events: []})}),
    error: error => assert.fail(error.message), activity() {}});
  sandbox.ChatUI.workspace.profile({id: 'agent'});
  gestures.pointerdown();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(FakeAudio.created, 1);
  sandbox.ChatUI.workspace.notify([{kind: 'message'}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(peaks, [1, 1]);
  assert.equal(tones.length, 2);
  assert.ok(tones[1] > tones[0]);
});

test('notification preferences retain old choices and repeat message sound only while unread', async () => {
  const nodes = new Map(), timers = new Map(), tones = [];
  let nextTimer = 0;
  const node = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  class FakeAudio {
    constructor() { this.state = 'suspended'; this.currentTime = 0; this.destination = {}; }
    async resume() { this.state = 'running'; }
    createOscillator() {
      return {frequency: {}, connect() {}, disconnect() {}, start() {}, stop() { tones.push(1); }};
    }
    createGain() {
      return {gain: {setValueAtTime() {}, exponentialRampToValueAtTime() {}, linearRampToValueAtTime() {}},
        connect() {}, disconnect() {}};
    }
  }
  const saved = {message: true, assignment: false, activity: true, whisper: true,
    desktop: true, sound: true, volume: 35};
  const storage = new Map([['backup-notifications:agent', JSON.stringify(saved)]]);
  const sandbox = vm.createContext({
    document: {getElementById: node, addEventListener() {}, removeEventListener() {}},
    window: {AudioContext: FakeAudio}, localStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    setTimeout: fn => { const id = ++nextTimer; timers.set(id, fn); return id; },
    clearTimeout: id => timers.delete(id),
    Option: function(text, value) { const item = new Element(text); item.value = value; return item; },
    ChatUI: {element: () => new Element(), connection: {current: () => ({canCompose: false, privateMode: false})}}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/workspace-tools.js'), 'utf8'), sandbox);
  const workspace = sandbox.ChatUI.workspace;
  workspace.init({current: () => ({me: {id: 'agent'}}),
    request: async () => ({json: async () => ({cursor: 0, events: []})}),
    error: error => assert.fail(error.message), activity() {}});
  workspace.profile({id: 'agent'});
  assert.equal(workspace.notifications().assignment, false);
  assert.equal(workspace.notifications().queue, true);
  assert.equal(workspace.notifications().repeat, false);
  node('notify-repeat').checked = true;
  await node('notify-repeat').events.change();
  workspace.notify([{category: 'assignment'}]);
  assert.equal(timers.size, 0);
  workspace.notify([{category: 'message'}]);
  workspace.syncUnread(1);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(tones.length, 4);
  const tick = () => { const [id, fn] = timers.entries().next().value; timers.delete(id); fn(); };
  tick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(tones.length, 6);
  workspace.syncUnread(0);
  tick();
  assert.equal(timers.size, 0);
  assert.equal(tones.length, 6);

  workspace.notify([{category: 'message'}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(timers.size, 1);
  node('notify-sound').checked = false;
  await node('notify-sound').events.change();
  assert.equal(timers.size, 0);
  assert.equal(JSON.parse(storage.get('backup-notifications:agent')).sound, false);
  const mutedTones = tones.length;
  workspace.notify([{category: 'message'}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(tones.length, mutedTones);
  assert.equal(timers.size, 0);

  workspace.profile(null);
  workspace.profile({id: 'agent'});
  assert.equal(node('notify-sound').checked, false);
  node('notify-sound').checked = true;
  await node('notify-sound').events.change();
  assert.equal(JSON.parse(storage.get('backup-notifications:agent')).sound, true);
  workspace.notify([{category: 'assignment'}]);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(tones.length, mutedTones + 2);
});

test('notification setup remains usable with old markup during asset rollout', () => {
  const nodes = new Map(), missing = new Set(['notify-queue', 'notify-repeat']);
  const node = id => {
    if (missing.has(id)) return null;
    if (!nodes.has(id)) nodes.set(id, new Element());
    return nodes.get(id);
  };
  const sandbox = vm.createContext({
    document: {getElementById: node, addEventListener() {}}, localStorage: {getItem: () => null},
    ChatUI: {element: () => new Element(), connection: {current: () => ({canCompose: false, privateMode: false})}}});
  vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/workspace-tools.js'), 'utf8'), sandbox);
  sandbox.ChatUI.workspace.init({current: () => ({me: {id: 'agent'}}),
    request: async () => ({json: async () => ({cursor: 0, events: []})}),
    error: error => assert.fail(error.message), activity() {}});
  sandbox.ChatUI.workspace.profile({id: 'agent'});
  assert.equal(sandbox.ChatUI.workspace.notifications().queue, true);
});

test('editing or deleting an inherited General template targets its origin, never the current chat group', async () => {
  const f = workspaceTagsFixture(), settle = () => new Promise(resolve => setImmediate(resolve));
  const shared = new Element(), privateOption = new Element();
  f.state.me.group_catalog = [{id: 'a', name: 'Group A'}];
  f.node('templates-group').value = 'a';
  f.node('templates-dialog').showModal = () => { f.node('templates-dialog').open = true; };
  f.node('personal-canned-scope').querySelector = selector => selector.includes('private') ? privateOption : shared;
  f.node('personal-canned-form').querySelector = () => new Element();
  const general = {group_id: '__general__', shortcut: 'salam', text: 'General reply'};
  f.request = async url => ({json: async () => url.includes('group_id=__general__') ? [general] : [
    {group_id: 'a', shortcut: 'salam', text: 'Group reply'}, general]});
  f.node('open-templates').events.click(); await settle();
  f.node('templates-list').children[1].children[0].events.click(); await settle();
  assert.equal(f.node('templates-group').value, '__general__');
  assert.equal(privateOption.disabled, true);
  assert.equal(f.node('personal-canned-scope').value, 'shared');
  assert.equal(f.node('personal-canned-text').value, 'General reply');
  await f.node('personal-canned-form').events.submit({preventDefault() {}, currentTarget: f.node('personal-canned-form')});
  assert.equal(f.calls.find(call => call.method === 'PUT').url, '/api/admin/canned-responses/__general__/salam');
  assert.equal(f.node('templates-error').textContent, '');
  f.node('templates-group').value = 'a'; f.node('templates-group').events.change(); await settle();
  const remove = f.node('templates-list').children[1].children[2];
  await remove.events.click(); await remove.events.click();
  assert.equal(f.calls.find(call => call.method === 'DELETE').url, '/api/admin/canned-responses/__general__/salam');
});

test('ordinary agents get catalog choices, cannot submit unknown tags and cannot create when the catalog is empty', async () => {
  const f = workspaceTagsFixture();
  f.state.me.role = 'agent'; f.update();
  assert.equal(f.node('tag-name').hidden, true);
  assert.equal(f.node('tag-name').disabled, true);
  assert.equal(f.node('tag-select').hidden, false);
  assert.deepEqual(f.node('tag-select').children.map(item => item.value), ['', 'support']);
  f.node('tag-picker').open = true; f.node('tag-picker').events.toggle();
  assert.equal(f.node('tag-select').focused, true);
  f.node('tag-select').value = 'forged';
  await f.submit();
  assert.equal(f.calls.length, 0);
  assert.match(f.errors[0], /Pilih tag yang tersedia/);
  f.node('tag-select').value = 'support';
  await f.submit();
  assert.deepEqual(JSON.parse(f.calls[0].body), {tag: 'support', active: true});
  assert.equal(f.node('tag-select').value, '');
  assert.equal(f.node('tag-picker').open, false);
  f.state.chat = {...f.state.chat, available_tags: []}; f.update();
  assert.equal(f.node('tag-select').disabled, true);
  assert.equal(f.node('tag-add').disabled, true);
});

test('conversation tag picker keeps failed/new drafts and cannot close another visit picker', async () => {
  const f = workspaceTagsFixture();
  f.node('tag-picker').open = true; f.node('tag-name').value = 'support';
  f.request = async () => { throw new Error('Unavailable'); };
  await f.submit();
  assert.deepEqual(f.errors, ['Unavailable']);
  assert.equal(f.node('tag-picker').open, true);
  assert.equal(f.node('tag-name').value, 'support');
  let release;
  f.request = () => new Promise(resolve => { release = resolve; });
  const pending = f.submit();
  f.state.chat = {...f.state.chat, thread: {id: 'next-thread'}};
  f.update(); assert.equal(f.node('tag-picker').open, false);
  f.node('tag-picker').open = true; f.node('tag-name').value = 'other draft';
  release(); await pending;
  assert.equal(f.node('tag-picker').open, true);
  assert.equal(f.node('tag-name').value, 'other draft');
});

test('typing a partial tag and pressing Enter applies the highlighted catalog tag, not the typed text', async () => {
  const f = workspaceTagsFixture();
  f.state.chat.available_tags = [{tag: 'support', name: 'Support'}, {tag: 'aprilia', name: 'Aprilia'},
    {tag: 'sapi', name: 'Sapi'}];
  f.update();
  const key = name => {
    const event = {key: name, prevented: false, preventDefault() { this.prevented = true; }};
    f.node('tag-name').events.keydown(event);
    return new Promise(resolve => setImmediate(resolve));
  };
  f.node('tag-picker').open = true; f.node('tag-picker').events.toggle();
  assert.deepEqual(f.node('tag-suggestions').children.map(item => item.textContent), ['Support', 'Aprilia', 'Sapi']);
  f.node('tag-name').value = 'ap'; f.node('tag-name').events.input();
  assert.deepEqual(f.node('tag-suggestions').children.map(item => item.textContent),
    ['Aprilia', 'Sapi', 'Buat tag baru “ap”']);
  assert.equal(f.node('tag-suggestions').children[0].attributes['aria-selected'], 'true');
  await key('Enter');
  assert.deepEqual(JSON.parse(f.calls[0].body), {tag: 'aprilia', active: true});
  assert.equal(f.node('tag-name').value, '');
  f.node('tag-name').value = 'ap'; f.node('tag-name').events.input();
  assert.deepEqual(f.node('tag-suggestions').children.map(item => item.textContent), ['Sapi', 'Buat tag baru “ap”']);
  await key('ArrowDown'); await key('ArrowDown'); await key('ArrowUp');
  assert.equal(f.node('tag-suggestions').children[1].attributes['aria-selected'], 'true');
  await key('Enter');
  assert.deepEqual(JSON.parse(f.calls[1].body), {tag: 'ap', active: true});
});

test('read-only tags stay visible but have no Add tag control; Escape returns focus to the trigger', () => {
  const f = workspaceTagsFixture();
  f.node('tag-picker').open = true;
  let prevented = false;
  f.node('tag-picker').events.keydown({key: 'Escape', preventDefault() { prevented = true; }});
  assert.equal(prevented, true);
  assert.equal(f.node('tag-picker').open, false);
  assert.equal(f.node('tag-toggle').focused, true);
  f.state.chat = {...f.state.chat, tag_editable: false, tags: ['support']}; f.update();
  assert.equal(f.node('tag-picker').hidden, true);
  assert.equal(f.node('thread-tag-bar').hidden, false);
  assert.equal(f.node('thread-tags').children[0].disabled, true);
  f.state.chat = {...f.state.chat, tags: []}; f.update();
  assert.equal(f.node('thread-tag-bar').hidden, true);
});

test('Enter sends through the existing form while Shift+Enter, IME and repeated keys do not', () => {
  for (const script of [agent, customer]) {
    assert.ok(script.includes("ChatUI.sendOnEnter($('message'), $('message-form'), $('send'))"));
    let keydown, submissions = 0;
    const input = {addEventListener(name, listener) { assert.equal(name, 'keydown'); keydown = listener; }};
    const send = {disabled: false};
    sendOnEnter(input, {requestSubmit() { submissions++; }}, send);
    const key = (extra = {}) => {
      const event = {key: 'Enter', ...extra, defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; }};
      keydown(event); return event;
    };
    assert.equal(key().defaultPrevented, true);
    assert.equal(key({ctrlKey: true}).defaultPrevented, true);
    assert.equal(key({metaKey: true}).defaultPrevented, true);
    assert.equal(submissions, 3);
    for (const extra of [{shiftKey: true}, {altKey: true}, {isComposing: true}, {keyCode: 229}, {key: 'a'}]) {
      assert.equal(key(extra).defaultPrevented, false);
    }
    assert.equal(key({repeat: true}).defaultPrevented, true);
    send.disabled = true;
    assert.equal(key().defaultPrevented, true);
    assert.equal(submissions, 3);
  }
});

test('template selection has priority over sending on Enter', async () => {
  assert.ok(agent.indexOf('CannedResponses.init({') < agent.indexOf("ChatUI.sendOnEnter($('message')"));
  const f = fixture();
  let submissions = 0;
  sendOnEnter(f.node('message'), {requestSubmit() { submissions++; }}, {disabled: false});
  await f.type('#salam');
  assert.equal(f.key('Enter').prevented, true);
  assert.equal(f.node('message').value, 'Halo.\nAda yang bisa dibantu?');
  assert.equal(submissions, 0);
  assert.equal(f.key('Enter').prevented, true);
  assert.equal(submissions, 1);
});

test('hash keyboard selection inserts a multiline draft at the cursor without sending or losing surrounding text', async () => {
  const f = fixture();
  await f.type('Awal # akhir', 6);
  assert.equal(f.node('canned-list').children.length, 2);
  assert.equal(f.drafts.length, 0);
  f.key('ArrowDown');
  const enter = f.key('Enter');
  assert.equal(enter.prevented, true);
  assert.equal(enter.stopped, true);
  assert.equal(f.node('message').value, 'Awal Beres.\nTerima kasih. akhir');
  assert.equal(f.node('message').selectionStart, 'Awal Beres.\nTerima kasih.'.length);
  assert.deepEqual(f.drafts, ['Awal Beres.\nTerima kasih. akhir']);
  assert.deepEqual(f.calls, ['/api/agent/canned-responses?group_id=a']);
  assert.equal(f.node('canned-popup').hidden, true);
});

test('a shortcut shared by group and General is one tag with a count; Enter opens its responses like LiveChat', async () => {
  const f = fixture([{group_id: 'a', shortcut: 'salam', text: 'Group reply'},
    {group_id: '__general__', shortcut: 'salam', text: 'General reply'}]);
  await f.type('#salam');
  assert.equal(f.node('canned-list').children.length, 1);
  assert.deepEqual(f.node('canned-list').children[0].children.map(child => child.textContent), ['salam', '2', '›']);
  assert.equal(f.key('Enter').prevented, true);
  assert.equal(f.node('message').value, '#salam');
  assert.equal(f.node('canned-list').children.length, 2);
  assert.equal(f.node('canned-popup-back').hidden, false);
  assert.match(f.node('canned-list').children[1].children[0].textContent, /General/);
  f.key('ArrowDown'); f.key('Enter');
  assert.equal(f.node('message').value, 'General reply');
});

test('# lists sorted prefix matches; right opens responses, left returns to the same tag, keyup does not reset', async () => {
  const f = fixture([{shortcut: 'desk', text: 'Desk'}, {shortcut: 'daftar1', text: 'Satu'},
    {shortcut: 'daftarbank', text: 'Bank A'}, {shortcut: 'daftarbank', text: 'Bank B'},
    {shortcut: 'detail', text: 'Details'}, {shortcut: 'support-agent', text: 'Bukan prefix'}]);
  await f.type('#d');
  const names = () => f.node('canned-list').children.map(child => child.children[0].textContent);
  assert.deepEqual(names(), ['daftar1', 'daftarbank', 'desk', 'detail']);
  f.key('ArrowDown');
  assert.equal(f.key('ArrowRight').prevented, true);
  f.node('message').events.keyup({key: 'ArrowRight'});
  assert.deepEqual(names(), ['Grup A', 'Grup A']);
  assert.equal(f.node('canned-title').textContent, '#daftarbank');
  assert.equal(f.key('ArrowLeft').prevented, true);
  f.node('message').events.keyup({key: 'ArrowLeft'});
  assert.deepEqual(names(), ['daftar1', 'daftarbank', 'desk', 'detail']);
  assert.equal(f.node('message').attributes['aria-activedescendant'], 'canned-option-1');
  assert.equal(f.key('ArrowLeft').prevented, false, 'left on the tag list still moves the caret');
  f.key('ArrowUp'); f.key('Enter');
  assert.equal(f.node('message').value, 'Satu', 'a single-response tag inserts directly');
});

test('search matches shortcut prefixes, while embedded hashes and composing keys do not expand templates', async () => {
  const f = fixture();
  await f.type('alamat@example#sa');
  assert.equal(f.node('canned-popup').hidden, true);
  await f.type('#SAL');
  assert.equal(f.node('canned-list').children.length, 1);
  assert.equal(f.key('Enter', {isComposing: true}).prevented, false);
  assert.equal(f.key('Enter', {ctrlKey: true}).prevented, false);
  assert.equal(f.key('Enter', {shiftKey: true}).prevented, false);
  assert.equal(f.key('Escape').prevented, true);
  assert.equal(f.drafts.length, 0);
  await f.type('#sel');
  assert.equal(f.node('canned-list').children.length, 1);
  f.node('canned-list').children[0].events.click();
  assert.equal(f.node('message').value, 'Beres.\nTerima kasih.');
  assert.equal(f.calls.length, 1, 'templates are prefetched once and reused when # is reopened');
});

test('templates stay cached across chats of the same group and reload after invalidation', async () => {
  const f = fixture();
  await f.type('#sal');
  assert.equal(f.calls.length, 1);
  f.current = {key: 'agent:chat-2:thread-2', groupId: 'a', groupName: 'Grup A'}; f.templates.sync();
  await f.type('#sel');
  assert.equal(f.node('canned-list').children.length, 1);
  assert.equal(f.calls.length, 1);
  f.templates.invalidate();
  await f.type('#sel');
  assert.equal(f.calls.length, 2);
  f.current = {key: 'agent2:chat-2:thread-2', groupId: 'a', groupName: 'Grup A'}; f.templates.sync();
  await f.type('#sel');
  assert.equal(f.calls.length, 3, 'another session never reuses cached templates');
});

test('shortcuts match by case-insensitive prefix only, not the middle or response text', async () => {
  const f = fixture([{shortcut: 'resolve', text: 'Balasan sintetis'},
    {shortcut: 'support', text: 'Pilihan lain'}]);
  await f.type('#PASS');
  assert.equal(f.node('canned-list').children.length, 0);
  await f.type('#RES');
  assert.equal(f.node('canned-list').children.length, 1);
  f.key('Enter');
  assert.equal(f.node('message').value, 'Balasan sintetis');
  assert.deepEqual(f.drafts, ['Balasan sintetis']);
});

test('late loading and stale selections cannot insert another chat or read-only context template; failures remain explicit', async () => {
  const f = fixture();
  let resolve;
  f.request = url => url.includes('group_id=a') ? new Promise(done => { resolve = done; }) :
    Promise.reject(new Error('HTTP 503'));
  f.templates.invalidate();
  const old = f.type('#');
  f.current = {key: 'another-chat', groupId: 'b', groupName: 'Grup B'}; f.templates.sync();
  resolve({json: async () => [{shortcut: 'lama', text: 'Jangan masukkan'}]});
  await old;
  assert.equal(f.node('canned-popup').hidden, true);
  assert.equal(f.node('canned-list').children.length, 0);
  await f.type('#');
  assert.match(f.node('canned-status').textContent, /gagal dimuat.*503/);
  assert.match(f.errors[0], /503/);
  f.request = async () => ({json: async () => [{shortcut: 'baru', text: 'Balasan B'}]});
  await f.type('#b');
  assert.equal(f.visibleError, null);
  f.current = null;
  f.node('canned-list').children[0].events.click();
  assert.equal(f.node('message').value, '#b');
  assert.equal(f.drafts.length, 0);
  assert.match(f.errors[1], /Chat atau draf berubah/);
  f.templates.sync();
  assert.equal(f.node('canned-toggle').disabled, true);
});

test('template insertion respects the complete 4000-character draft limit without truncation', async () => {
  const f = fixture([{shortcut: 'full', text: 'a'.repeat(4000)}]);
  await f.type('x #full');
  f.key('Tab');
  assert.equal(f.node('message').value, 'x #full');
  assert.match(f.errors[0], /melebihi 4000/);
  assert.equal(f.drafts.length, 0);
  await f.type('#full');
  f.key('Tab');
  assert.equal(f.node('message').value.length, 4000);
  assert.equal(f.drafts.length, 1);
});

function settingsFixture({withoutOffice = false, withoutKnowledgeSource = false, withoutKnowledgeEdit = false,
  withoutKnowledgeDiff = false, withoutExtension = false, withoutRosterGroupDetails = false,
  withAIOverview = false, withAIVault = false} = {}) {
  const nodes = new Map(), calls = [];
  const officeIds = new Set(['settings-nav-office', 'settings-office-card', 'office-create',
    'office-code', 'office-result', 'office-feedback', 'office-copy']);
  const knowledgeSourceIds = new Set(['knowledge-source-status', 'knowledge-source-content']);
  const data = {groups: [{id: 'a', name: 'Grup A'}, {id: 'b', name: 'Grup B'}],
    agents: [], widgets: [], canned_responses: [{group_id: 'a', shortcut: 'salam', text: 'Halo A'}]};
  const node = id => {
    if (!nodes.has(id)) {
      const item = new Element();
      item.value = ['canned-group', 'canned-editor-group', 'tags-group'].includes(id) ? 'a' : '';
      if (withAIVault && id.startsWith('ai-provider-')) {
        item.children = ['gemini', 'openai', 'qwen'].map(value => {
          const option = new Element(value); option.value = value; return option;
        });
        if (id !== 'ai-provider-1') {
          const empty = new Element('Tidak digunakan'); empty.value = ''; item.children.unshift(empty);
        }
        item.value = id === 'ai-provider-1' ? 'gemini' : '';
      }
      item.reset = () => {};
      item.showModal = () => { item.open = true; }; item.close = () => { item.open = false; };
      item.querySelector = selector => selector === ':invalid' ? item.invalid || null :
        node(id === 'delete-canned-form' ? 'confirm-delete-canned' :
          id === 'canned-form' ? 'save-canned' : id === 'widget-form' ? 'save-widget' : `${id}-submit`);
      item.replaceChildren = (...children) => {
        item.children = children;
        if ((['canned-group', 'canned-editor-group', 'widget-group', 'widget-editor', 'policy-agent', 'tags-group', 'ai-agent',
          'ai-vault-token-provider', 'ai-filter-provider'].includes(id) || /^ai-token-\d$/.test(id)) &&
            !children.some(child => child.value === item.value)) item.value = children[0]?.value || '';
      };
      item.querySelectorAll = selector => selector === 'input:checked' ?
        item.children.flatMap(child => child.children.filter(input => input.type === 'checkbox' && input.checked)) : [];
      if (id.startsWith('ai-token-')) item.closest = () => node(`${id}-wrapper`);
      Object.defineProperty(item, 'selectedOptions', {get: () => item.children.filter(child => child.value === item.value)});
      if (id.startsWith('ai-filter-') || (withAIVault && id.startsWith('ai-provider-')) || id === 'ai-agent')
        Object.defineProperty(item, 'options', {get: () => item.children});
      nodes.set(id, item);
    }
    return nodes.get(id);
  };
  const context = vm.createContext({
    location: {origin: 'https://staging.example.test'},
    window: {confirm: () => true},
    setTimeout, clearTimeout,
    document: {getElementById: id => (withoutOffice && officeIds.has(id)) ||
      (withoutExtension && ['settings-menu-normal', 'settings-menu-extension', 'settings-sidebar-title',
        'settings-nav-api', 'settings-api-card', 'settings-sidebar'].includes(id)) ||
      (withoutKnowledgeSource && knowledgeSourceIds.has(id)) ||
      (!withAIOverview && ['ai-filter-agent', 'ai-filter-slot', 'ai-filter-provider',
        'ai-overview-status', 'ai-overview-rows'].includes(id)) ||
      (!withAIVault && (id.startsWith('ai-vault-') || /^ai-token-\d$/.test(id))) ||
      (withoutRosterGroupDetails && ['ai-roster-group-details', 'ai-roster-group-list'].includes(id)) ||
      (withoutKnowledgeDiff && ['knowledge-preview', 'knowledge-preview-result'].includes(id)) ||
      (withoutKnowledgeEdit && ['knowledge-edit', 'knowledge-cancel'].includes(id)) ? null : node(id),
      createElement: () => new Element(), createTextNode: text => new Element(text), addEventListener() {}},
    ChatUI: {operationalAgents, initials: name => name[0], element: (_tag, cls, text) => {
      const item = new Element(text); item.className = cls; return item;
    }},
    CannedResponses: {clear() {}},
    Option: function(text, value) { const item = new Element(text); item.text = text; item.value = value; return item; }
  });
  vm.runInContext(`${settingsSource}\nglobalThis.settings = Settings;`, context);
  const f = {node, data, calls, settings: context.settings, window: context.window};
  f.request = async (url, options = {}) => {
    calls.push({url, ...options});
    if (options.method) {
      const [group_id, shortcut] = url.split('/').slice(-2);
      const index = data.canned_responses.findIndex(item => item.group_id === group_id && item.shortcut === shortcut);
      if (options.method === 'DELETE') data.canned_responses.splice(index, 1);
      else {
        const item = {group_id, shortcut, ...JSON.parse(options.body)};
        if (index < 0) data.canned_responses.push(item); else data.canned_responses[index] = item;
      }
    }
    return {json: async () => data};
  };
  f.open = () => f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {}, 'canned-page');
  f.openSettings = () => f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {}, 'settings');
  f.submit = id => node(id).events.submit({preventDefault() {}, currentTarget: node(id)});
  return f;
}

function tagsFixture() {
  const f = settingsFixture(), original = f.request;
  f.catalogs = {__general__: {remind: false, items: []}, a: {remind: false, items: []}, b: {remind: false, items: []}};
  f.links = [];
  f.request = async (url, options = {}) => {
    if (!/^\/api\/(admin|agent)\/tags\//.test(url)) return original(url, options);
    f.calls.push({url, ...options});
    if (f.intercept) {
      const response = await f.intercept(url, options);
      if (response) return response;
    }
    const [group, tag] = url.split('/').slice(4);
    const data = f.catalogs[group], body = options.body && JSON.parse(options.body);
    if (options.method === 'POST') data.items.push({tag: body.name.toLowerCase(), name: body.name, author: 'Admin'});
    if (options.method === 'PUT') data.remind = body.remind;
    if (options.method === 'DELETE') data.items = data.items.filter(item => item.tag !== tag);
    return {json: async () => structuredClone(data)};
  };
  f.settle = () => new Promise(resolve => setImmediate(resolve));
  f.openTags = async () => {
    await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {}, 'settings', '', {
      reports: (...args) => f.links.push(['reports', ...args]),
      archives: (...args) => f.links.push(['archives', ...args])
    });
    f.node('settings-nav-tags').events.click(); await f.settle();
  };
  f.actions = () => f.node('tags-list').children[0].children[3];
  return f;
}

test('Extension separates knowledge and API documentation from Settings', async () => {
  const f = settingsFixture(), pages = [];
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  const base = f.request;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge/document' ?
    {json: async () => ({revision: 1, content: 'KB sintetis', proposals: [], family: 'workspace_a'})} :
    base(url, options);
  const open = (role, section, initial = '') => f.settings.open(
    (...args) => f.request(...args), {id: 'admin', role}, () => {}, section, '', {settings: id => pages.push(id)}, initial);
  await open('admin', 'extension');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('settings-menu-normal').hidden, true);
  assert.equal(f.node('settings-menu-extension').hidden, false);
  assert.equal(f.node('settings-knowledge-card').hidden, false);
  assert.equal(f.node('knowledge-active').value, 'KB sintetis');
  f.node('settings-nav-api').events.click();
  assert.equal(f.node('settings-api-card').hidden, false);
  assert.equal(f.node('settings-knowledge-card').hidden, true);
  assert.equal(pages.at(-1), 'api');
  await open('admin', 'settings');
  assert.equal(f.node('settings-menu-normal').hidden, false);
  assert.equal(f.node('settings-menu-extension').hidden, true);
  assert.equal(f.node('settings-api-card').hidden, true);
  await assert.rejects(open('agent', 'extension'), /hanya tersedia untuk admin/i);
});

test('Extension remains usable when Knowledge Base is disabled', async () => {
  const f = settingsFixture();
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'api');
  assert.equal(f.node('settings-nav-knowledge').hidden, true);
  assert.equal(f.node('settings-api-card').hidden, false);
});

test('opening Setup AI does not change the stored hybrid setting', async () => {
  for (const enabled of [false, true]) {
    const f = settingsFixture();
    f.data.ai_settings_enabled = true;
    f.data.employee_hybrid = {enabled, available: true, revision: 3};
    f.node('hybrid-form').hidden = true;
    const base = f.request;
    f.request = async (url, options = {}) => url === '/api/admin/ai-settings'
      ? {json: async () => ({family: 'workspace_a', revision: 0, slots: [], proposals: [], is_owner: true})}
      : base(url, options);
    await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
      'extension', '', null, 'ai');
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(f.node('hybrid-form').hidden, true);
    assert.equal(f.node('hybrid-enabled').events.change, undefined);
    assert.equal(f.node('hybrid-form').events.submit, undefined);
    assert.equal(f.data.employee_hybrid.enabled, enabled);
    assert.equal(f.calls.some(call => call.url === '/api/admin/employee-hybrid'), false);
  }
});

test('Setup AI help can be toggled by touch or keyboard activation', () => {
  const f = settingsFixture(), help = f.node('ai-help-toggle');
  help.setAttribute('aria-expanded', 'false');
  help.events.click();
  assert.equal(help.getAttribute('aria-expanded'), 'true');
  help.events.click();
  assert.equal(help.getAttribute('aria-expanded'), 'false');
});

test('Setup AI overview shows approved slots, filters them and edits the selected agent', async () => {
  const f = settingsFixture({withAIOverview: true});
  f.data.ai_settings_enabled = true; f.data.multi_ai_enabled = true;
  f.data.agents = [{id: 'owner', name: 'Owner', is_owner: true, groups: ['a']},
    {id: 'extra', name: 'Worker A', is_owner: false, groups: ['a']}];
  const base = f.request;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-roster') return {json: async () => ({
      family: 'workspace_a', revision: 1, agent_ids: ['owner', 'extra'], is_owner: true, proposals: []})};
    if (url === '/api/admin/ai-settings' || url === '/api/admin/ai-agents/extra/settings') {
      const owner = url === '/api/admin/ai-settings';
      return {json: async () => ({family: 'workspace_a', revision: 1,
        slots: [{provider: owner ? 'gemini' : 'qwen', model: owner ? 'g-model' : 'q-model',
          token_configured: true}], is_owner: true, proposals: []})};
    }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-agent-picker').hidden, false);
  assert.equal(f.node('ai-form').hidden, false);
  assert.equal(f.node('ai-overview-rows').children.length, 6);
  f.node('ai-filter-agent').value = '__owner__'; f.node('ai-filter-agent').events.change();
  assert.equal(f.node('ai-overview-rows').children.length, 3);
  f.node('ai-filter-agent').value = 'extra'; f.node('ai-filter-slot').value = '0';
  f.node('ai-filter-provider').value = 'qwen'; f.node('ai-filter-provider').events.change();
  const row = f.node('ai-overview-rows').children[0];
  assert.equal(f.node('ai-overview-rows').children.length, 1);
  assert.deepEqual(row.children.slice(0, 5).map(cell => cell.textContent),
    ['Worker A', 'Utama', 'qwen', 'q-model', 'Token slot tersimpan']);
  f.node('ai-key-1').value = 'synthetic-unsent-token';
  f.window.confirm = () => false;
  row.children[5].children[0].events.click();
  assert.equal(f.node('ai-agent').value, '');
  assert.equal(f.node('ai-key-1').value, 'synthetic-unsent-token');
  f.window.confirm = () => true;
  row.children[5].children[0].events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-agent').value, 'extra');
  assert.equal(f.node('ai-model-1').value, 'q-model');
});

test('Setup AI overview does not display a late result after leaving the page', async () => {
  const f = settingsFixture({withAIOverview: true});
  f.data.ai_settings_enabled = true;
  const base = f.request;
  let release, requests = 0;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-settings') {
      requests++;
      if (requests > 1) return new Promise(resolve => { release = resolve; });
      return {json: async () => ({family: 'workspace_a', revision: 1, slots: [], proposals: [], is_owner: true})};
    }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(typeof release, 'function');
  f.node('settings-nav-api').events.click();
  release({json: async () => ({family: 'workspace_a', revision: 1, slots: [{provider: 'gemini', model: 'g'}]})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-overview-rows').children.length, 0);
});

test('Setup AI selects a named shared token without sending its secret to the browser', async () => {
  const f = settingsFixture({withAIVault: true});
  f.data.ai_settings_enabled = true; f.data.ai_vault_enabled = true;
  const base = f.request, sent = [];
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-vault') return {json: async () => ({
      family: 'workspace_a', providers: [{id: 'builtin-openai', name: 'OpenAI'}, {id: 'custom', name: 'Provider uji'}],
      tokens: [{id: 't1', name: 'Bersama', provider_id: 'custom', protocol: 'openai', suffix: '1234'}]})};
    if (url === '/api/admin/ai-settings') return {json: async () => ({
      family: 'workspace_a', revision: 1, slots: [{provider: 'openai', model: 'model-uji',
        provider_id: 'custom', token_id: 't1'}], proposals: [], is_owner: true})};
    if (url === '/api/admin/ai-settings/proposals') {
      sent.push(JSON.parse(options.body)); return {json: async () => ({id: 'p'})};
    }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-provider-1').value, 'vault:custom');
  assert.equal(f.node('ai-token-1').value, 't1');
  assert.equal(f.node('ai-key-1').disabled, true);
  f.node('ai-model-1').value = 'model-baru';
  await f.submit('ai-form');
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0].slots[0], {provider: 'openai', model: 'model-baru', token_id: 't1'});
});

test('Setup AI edits a table row and submits the complete configuration for owner review', async () => {
  const f = settingsFixture({withAIOverview: true, withAIVault: true});
  f.data.ai_settings_enabled = true; f.data.ai_vault_enabled = true;
  const base = f.request, sent = [], catalogs = [];
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-vault') return {json: async () => ({
      family: 'workspace_a', providers: [{id: 'builtin-gemini', name: 'Gemini'}, {id: 'builtin-openai', name: 'OpenAI'}],
      tokens: [{id: 'shared', name: 'Token bersama', provider_id: 'builtin-openai', protocol: 'openai'}]})};
    if (url === '/api/admin/ai-settings') return {json: async () => ({
      family: 'workspace_a', revision: 3, slots: [{provider: 'gemini', model: 'g'},
        {provider: 'openai', model: 'backup', endpoint: 'http://127.0.0.1:8123'}],
      proposals: [], is_owner: true})};
    if (url === '/api/admin/ai-settings/proposals') {
      sent.push(JSON.parse(options.body)); return {json: async () => ({id: 'proposal'})};
    }
    if (url === '/api/admin/ai-settings/models') {
      catalogs.push(JSON.parse(options.body)); return {json: async () => ({provider: 'openai', models: ['new-model']})};
    }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  const row = f.node('ai-overview-rows').children[0];
  row.children[5].children[0].events.click();
  const provider = row.children[2].children[0], model = row.children[3].children[0], token = row.children[4].children[0];
  provider.value = 'builtin-openai'; provider.events.change();
  model.value = 'new-model'; token.value = '';
  await row.children[5].children[0].events.click();
  assert.equal(sent.length, 0);
  assert.match(f.node('ai-overview-status').textContent, /pilih token/i);
  token.value = 'shared';
  await row.children[3].children[2].events.click();
  assert.deepEqual(catalogs[0], {slot: 1, provider: 'openai', key: '', token_id: 'shared'});
  assert.equal(row.children[3].children[1].children[0].value, 'new-model');
  await row.children[5].children[0].events.click();
  assert.deepEqual(sent[0], {base_revision: 3, slots: [
    {provider: 'openai', model: 'new-model', token_id: 'shared'},
    {provider: 'openai', model: 'backup', key: '', endpoint: 'http://127.0.0.1:8123'}]});
  assert.equal(f.node('ai-filter-agent').disabled, false);
});

test('Setup AI hides duplicate controls while retaining proposals and review for every agent', async () => {
  const f = settingsFixture({withAIOverview: true, withAIVault: true});
  f.data.ai_settings_enabled = true; f.data.ai_vault_enabled = true; f.data.multi_ai_enabled = true;
  f.data.agents = [{id: 'owner', name: 'Owner', is_owner: true, groups: ['a']},
    {id: 'extra', name: 'Worker A', groups: ['a']}, {id: 'candidate', name: 'Alea', groups: ['a']}];
  const base = f.request, reviews = [];
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-vault') return {json: async () => ({providers: [], tokens: []})};
    if (url === '/api/admin/ai-roster') return {json: async () => ({
      family: 'workspace_a', revision: 1, agent_ids: ['owner', 'extra'], is_owner: true, proposals: []})};
    if (url === '/api/admin/ai-settings' || url === '/api/admin/ai-agents/extra/settings'
        || url === '/api/admin/ai-agents/candidate/settings') {
      const owner = url === '/api/admin/ai-settings', candidate = url.includes('/candidate/');
      return {json: async () => ({family: 'workspace_a', revision: 1, slots: [{provider: 'gemini', model: 'g'}],
        is_owner: true, proposals: candidate ? [] : [{id: owner ? 'owner-p' : 'agent-p',
          status: 'pending', author_name: 'Admin', base_revision: 1, slots: [{provider: 'gemini', model: 'g'}]}]})};
    }
    if (url.endsWith('/review')) { reviews.push(url); return {json: async () => ({})}; }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-agent-picker').hidden, true);
  assert.equal(f.node('ai-form').hidden, true);
  assert.match(f.node('ai-proposals').children[0].children[0].textContent, /untuk Owner/);
  assert.match(f.node('ai-proposals').children[1].children[0].textContent, /untuk Worker A/);
  await f.node('ai-proposals').children[1].children[3].events.click();
  assert.deepEqual(reviews, ['/api/admin/ai-agents/proposals/agent-p/review']);
  f.node('ai-filter-agent').value = 'candidate';
  await f.node('ai-filter-agent').events.change();
  assert.equal(f.node('ai-overview-rows').children.length, 3);
  assert.equal(f.node('ai-overview-rows').children[0].children[0].textContent, 'Alea');
});

test('Setup AI enables Qwen only for additional AI agents when the backend allows it', async () => {
  for (const enabled of [false, true]) {
    const f = settingsFixture();
    f.data.ai_settings_enabled = true; f.data.multi_ai_enabled = true; f.data.ai_qwen_enabled = enabled;
    f.data.agents = [{id: 'owner', name: 'Owner', is_owner: true, groups: ['a']},
      {id: 'extra', name: 'Agen tambahan', is_owner: false, groups: ['a']}];
    const base = f.request;
    f.request = async (url, options = {}) => {
      if (url === '/api/admin/ai-roster') return {json: async () => ({
        family: 'workspace_a', revision: 1, agent_ids: ['owner', 'extra'], is_owner: true, proposals: []})};
      if (url === '/api/admin/ai-settings' || url === '/api/admin/ai-agents/extra/settings')
        return {json: async () => ({family: 'workspace_a', revision: 0, slots: [], is_owner: true, proposals: []})};
      return base(url, options);
    };
    const options = [1, 2, 3].map(n => {
      const option = {value: 'qwen', disabled: true, textContent: ''};
      f.node(`ai-provider-${n}`).options = [option];
      return option;
    });
    await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
      'extension', '', null, 'ai');
    await new Promise(resolve => setImmediate(resolve));
    for (const option of options) assert.equal(option.disabled, true);
    f.node('ai-agent').value = 'extra'; f.node('ai-agent').events.change();
    await new Promise(resolve => setImmediate(resolve));
    for (const option of options) {
      assert.equal(option.disabled, !enabled);
      assert.equal(option.textContent, enabled ? 'Qwen' : 'Qwen (belum tersedia)');
    }
    f.node('ai-agent').value = ''; f.node('ai-agent').events.change();
    await new Promise(resolve => setImmediate(resolve));
    for (const option of options) assert.equal(option.disabled, true);
  }
});

test('Setup AI submits ordered slots and clears token fields when leaving', async () => {
  const f = settingsFixture();
  f.data.ai_settings_enabled = true;
  const calls = [], base = f.request;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-settings') return {json: async () => ({
      family: 'workspace_a', revision: 0, slots: [], proposals: [], is_owner: true
    })};
    if (url === '/api/admin/ai-settings/proposals') {
      calls.push(JSON.parse(options.body));
      return {json: async () => ({id: 'synthetic'})};
    }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('settings-ai-card').hidden, false);
  f.node('ai-provider-1').value = 'openai';
  f.node('ai-model-1').value = 'fixture';
  f.node('ai-key-1').value = 'synthetic-key';
  f.node('ai-provider-3').value = 'gemini';
  await f.submit('ai-form');
  assert.equal(calls.length, 0);
  assert.match(f.node('settings-error').textContent, /berurutan/);
  f.node('ai-provider-3').value = '';
  await f.submit('ai-form');
  assert.equal(calls.length, 1);
  assert.equal(calls[0].slots[0].key, 'synthetic-key');
  assert.equal(f.node('ai-key-1').value, '');
  f.node('ai-key-1').value = 'unsent-synthetic-key';
  f.node('settings-nav-api').events.click();
  assert.equal(f.node('ai-key-1').value, '');
});

test('Setup AI lists active provider models and discards stale results', async () => {
  const f = settingsFixture(); f.data.ai_settings_enabled = true;
  const base = f.request;
  let release, sent;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-settings') return {json: async () => ({
      family: 'workspace_a', revision: 0, slots: [], proposals: [], is_owner: true
    })};
    if (url === '/api/admin/ai-settings/models' && JSON.parse(options.body).provider === 'gemini') {
      sent = JSON.parse(options.body);
      return new Promise(resolve => { release = resolve; });
    }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  f.node('ai-key-1').value = ' typed-key ';
  const pending = f.node('ai-model-load-1').events.click();
  assert.deepEqual(sent, {slot: 1, provider: 'gemini', key: 'typed-key'});
  release({json: async () => ({provider: 'gemini', models: ['model-one', 'model-two'],
    in_use: [{model: 'model-two', label: 'AI Owner B · Utama'}, {model: 'model-two', label: 'Worker A · Utama'}]})});
  await pending;
  assert.equal(f.node('ai-model-picker-1').children[1].textContent, '★ model-two — dipakai: AI Owner B · Utama, Worker A · Utama');
  assert.match(f.node('ai-model-status-1').textContent, /★ = sedang dipakai AI/);
  assert.deepEqual(f.node('ai-model-list-1').children.map(item => item.value), ['model-two', 'model-one']);
  assert.equal(f.node('ai-model-picker-1').disabled, false);
  assert.deepEqual(f.node('ai-model-picker-1').children.map(item => item.value), ['', 'model-two', 'model-one']);
  f.node('ai-model-picker-1').value = 'model-two';
  f.node('ai-model-picker-1').events.change();
  assert.equal(f.node('ai-model-1').value, 'model-two');
  f.node('ai-model-1').value = 'custom-model';
  f.node('ai-model-1').events.input();
  assert.equal(f.node('ai-model-picker-1').value, '');
  const stale = f.node('ai-model-load-1').events.click();
  f.node('ai-provider-1').value = 'openai';
  f.node('ai-provider-1').events.change();
  release({json: async () => ({provider: 'gemini', models: ['stale-model']})});
  await stale;
  assert.equal(f.node('ai-model-list-1').children.length, 0);
  assert.equal(f.node('ai-model-picker-1').disabled, true);
  assert.equal(f.node('ai-model-load-1').disabled, false);
});

test('Setup AI keeps manual model entry when the provider catalogue is empty or unavailable', async () => {
  const f = settingsFixture(); f.data.ai_settings_enabled = true;
  const base = f.request;
  let unavailable = false;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-settings') return {json: async () => ({
      family: 'workspace_a', revision: 0, slots: [], proposals: [], is_owner: true
    })};
    if (url === '/api/admin/ai-settings/models' && JSON.parse(options.body).provider === 'gemini') {
      if (unavailable) throw new Error('Tidak ada token aktif');
      return {json: async () => ({provider: 'gemini', models: []})};
    }
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  f.node('ai-model-1').value = 'manual-model';
  await f.node('ai-model-load-1').events.click();
  assert.equal(f.node('ai-model-picker-1').disabled, true);
  assert.match(f.node('ai-model-status-1').textContent, /tidak mengembalikan model/);
  unavailable = true;
  await f.node('ai-model-load-1').events.click();
  assert.equal(f.node('ai-model-picker-1').disabled, true);
  assert.match(f.node('ai-model-status-1').textContent, /Tidak ada token aktif/);
  assert.equal(f.node('ai-model-1').value, 'manual-model');
});

test('multiagen AI separates owner and agent configuration and requires owner review', async () => {
  const f = settingsFixture();
  f.data.ai_settings_enabled = true; f.data.multi_ai_enabled = true;
  f.data.agents = [
    {id: 'owner', name: 'Owner', is_owner: true, groups: ['a']},
    {id: 'extra', name: 'Agen tambahan', is_owner: false, groups: ['a']}
  ];
  const calls = [], base = f.request;
  let owner = false;
  f.request = async (url, options = {}) => {
    calls.push({url, ...options});
    if (url === '/api/admin/ai-roster') return {json: async () => ({
      family: 'workspace_a', revision: 0, agent_ids: ['owner'], is_owner: owner, pending_models: {extra: 1},
      proposals: [{id: 'roster-proposal', status: 'pending', author_name: 'Admin',
        agents: [{id: 'owner', name: 'Owner', groups: ['a']}, {id: 'extra', name: 'Agen tambahan', groups: ['a']}]}]
    })};
    if (url === '/api/admin/ai-settings' || url === '/api/admin/ai-agents/extra/settings')
      return {json: async () => ({family: 'workspace_a', revision: 0, slots: [], is_owner: owner,
        proposals: url.includes('/extra/') ? [{id: 'model-proposal', status: 'pending', author_name: 'Admin',
          base_revision: 0, slots: [{provider: 'openai', model: 'synthetic-model', token_changed: true}]}] : []})};
    if (url.includes('/proposals')) return {json: async () => ({id: 'proposal'})};
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-roster-section').hidden, false);
  assert.equal(f.node('ai-roster-proposals').children[0].children.length, 3);
  assert.equal(f.node('ai-roster-proposals').children[0].children[0].textContent, 'pending · diajukan oleh Admin');
  assert.match(f.node('ai-roster-info').textContent, /usulan model menunggu: Agen tambahan/);
  assert.equal(f.node('ai-agent').children[1].textContent, 'Agen tambahan · 1 usulan menunggu');
  f.node('ai-roster-choices').children[1].children[0].checked = true;
  await f.submit('ai-roster-form');
  const rosterCall = calls.find(item => item.url === '/api/admin/ai-roster/proposals');
  assert.deepEqual(JSON.parse(rosterCall.body), {base_revision: 0, agent_ids: ['owner', 'extra']});
  f.node('ai-key-1').value = 'unsent-owner-key';
  f.node('ai-agent').value = 'extra'; f.node('ai-agent').events.change();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-key-1').value, '');
  assert.equal(f.node('ai-proposals').children[0].children.length, 3);
  assert.equal(f.node('ai-proposals').children[0].children[0].textContent, 'pending · untuk Agen tambahan · diajukan oleh Admin');
  f.node('ai-provider-1').value = 'openai';
  f.node('ai-model-1').value = 'synthetic-model';
  f.node('ai-key-1').value = 'synthetic-key';
  await f.submit('ai-form');
  const proposal = calls.find(item => item.url === '/api/admin/ai-agents/extra/proposals');
  assert.equal(JSON.parse(proposal.body).slots[0].model, 'synthetic-model');
  assert.equal(f.node('ai-key-1').value, '');
  owner = true;
  f.node('ai-reload').events.click();
  await new Promise(resolve => setImmediate(resolve));
  const review = f.node('ai-roster-proposals').children[0].children[3];
  await review.events.click();
  assert.ok(calls.some(item => item.url === '/api/admin/ai-roster/proposals/roster-proposal/review'));
  await f.node('ai-proposals').children[0].children[3].events.click();
  assert.ok(calls.some(item => item.url === '/api/admin/ai-agents/proposals/model-proposal/review'));
});

test('switching AI agents discards a late configuration from the previous agent', async () => {
  const f = settingsFixture(); f.data.ai_settings_enabled = true; f.data.multi_ai_enabled = true;
  f.data.agents = [{id: 'owner', name: 'Owner', is_owner: true, groups: ['a']},
    {id: 'extra', name: 'Extra', groups: ['a']}];
  const base = f.request;
  let release;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-roster') return {json: async () => ({
      family: 'workspace_a', revision: 0, agent_ids: ['owner'], is_owner: true, proposals: []})};
    if (url === '/api/admin/ai-settings') return {json: async () => ({
      family: 'workspace_a', revision: 1, slots: [{provider: 'gemini', model: 'owner-model'}], proposals: []})};
    if (url === '/api/admin/ai-agents/extra/settings') return new Promise(resolve => { release = resolve; });
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  f.node('ai-agent').value = 'extra'; f.node('ai-agent').events.change();
  f.node('ai-agent').value = ''; f.node('ai-agent').events.change();
  await new Promise(resolve => setImmediate(resolve));
  release({json: async () => ({family: 'workspace_a', revision: 1,
    slots: [{provider: 'openai', model: 'wrong-agent-model'}], proposals: []})});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-model-1').value, 'owner-model');
  assert.equal(f.node('ai-provider-1').value, 'gemini');
});

test('multiagen roster summarises shared brand groups and only flags missing ones', async () => {
  const f = settingsFixture(); f.data.ai_settings_enabled = true; f.data.multi_ai_enabled = true;
  f.data.agents = [{id: 'owner', name: 'Owner', is_owner: true, groups: ['ai-staging', 'k', 'm']},
    {id: 'worker-b', name: 'Worker B', groups: ['cs', 'general', 'k', 'm']},
    {id: 'staff', name: 'Staff', groups: ['cs', 'general', 'k', 'm']},
    {id: 'lea', name: 'Lea', groups: ['general']}];
  const base = f.request;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-roster') return {json: async () => ({
      family: 'workspace_a', revision: 1, agent_ids: ['owner', 'worker-b'], is_owner: true, proposals: []})};
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.match(f.node('ai-roster-info').textContent, /aktif: Owner, Worker B · grup: k, m$/);
  const labels = f.node('ai-roster-choices').children.map(label => label.children[1].textContent);
  assert.deepEqual(labels, [' Owner (Owner) · AI', ' Worker B · AI', ' Staff', ' Lea · grup kurang']);
  assert.equal(f.node('ai-roster-group-details').hidden, false);
  assert.deepEqual(f.node('ai-roster-group-list').children.map(item => item.textContent), ['Lea · tanpa grup k, m']);
});

test('multiagen roster retains group information without shared groups or newer markup', async () => {
  for (const withoutRosterGroupDetails of [false, true]) {
    const f = settingsFixture({withoutRosterGroupDetails});
    f.data.ai_settings_enabled = true; f.data.multi_ai_enabled = true;
    f.data.agents = [{id: 'owner', name: 'Owner', is_owner: true, groups: ['k']},
      {id: 'worker-b', name: 'Worker B', groups: ['m']}];
    const base = f.request;
    f.request = async (url, options = {}) => url === '/api/admin/ai-roster'
      ? {json: async () => ({family: 'workspace_a', revision: 1, agent_ids: ['owner', 'worker-b'], proposals: []})}
      : base(url, options);
    await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
      'extension', '', null, 'ai');
    await new Promise(resolve => setImmediate(resolve));
    const labels = f.node('ai-roster-choices').children.map(label => label.children[1].textContent);
    assert.deepEqual(labels, withoutRosterGroupDetails
      ? [' Owner (Owner) · AI · k', ' Worker B · AI · m']
      : [' Owner (Owner) · AI · lihat grup', ' Worker B · AI · lihat grup']);
    if (!withoutRosterGroupDetails) {
      assert.equal(f.node('ai-roster-group-details').hidden, false);
      assert.deepEqual(f.node('ai-roster-group-list').children.map(item => item.textContent),
        ['Owner · k', 'Worker B · m']);
    }
  }
});

test('multiagen roster cannot silently drop an approved account absent from the catalogue', async () => {
  const f = settingsFixture(); f.data.ai_settings_enabled = true; f.data.multi_ai_enabled = true;
  f.data.agents = [{id: 'owner', name: 'Owner', is_owner: true, groups: ['a']}];
  const base = f.request;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/ai-roster') return {json: async () => ({
      family: 'workspace_a', revision: 1, agent_ids: ['owner', 'missing'], is_owner: true, proposals: []})};
    if (url === '/api/admin/ai-settings') return {json: async () => ({
      family: 'workspace_a', revision: 0, slots: [], proposals: []})};
    return base(url, options);
  };
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'extension', '', null, 'ai');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('ai-roster-submit').disabled, true);
  assert.match(f.node('ai-roster-info').textContent, /tidak tersedia/);
});

test('old markup can still restore Knowledge Base during the asset rollout', async () => {
  const f = settingsFixture({withoutExtension: true});
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  const base = f.request;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge/document' ?
    {json: async () => ({revision: 1, content: 'KB sintetis', proposals: [], family: 'workspace_a'})} :
    base(url, options);
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {},
    'settings', '', null, 'knowledge');
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('settings-knowledge-card').hidden, false);
  assert.equal(f.node('knowledge-active').value, 'KB sintetis');
});

test('knowledge proposal retains draft and reports a failed reload after successful submission', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  let reads = 0;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/knowledge') {
      if (++reads > 1) throw new Error('Gagal memuat ulang');
      return {json: async () => ({family: 'workspace_a', revision: 0, content: 'Aktif', is_owner: false, proposals: []})};
    }
    if (url === '/api/admin/knowledge/proposals') return {json: async () => ({id: 'proposal'})};
    return original(url, options);
  };
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  f.node('knowledge-content').value = 'Draf sintetis';
  await f.submit('knowledge-form');
  assert.equal(f.node('knowledge-content').value, 'Draf sintetis');
  assert.match(f.node('settings-error').textContent, /Gagal memuat ulang/);
  assert.match(f.node('settings-status').textContent, /menunggu persetujuan owner.*Gagal memuat ulang/);
  assert.match(f.node('knowledge-active-info').textContent, /tidak dapat diperiksa.*usang/);
  assert.equal(f.node('knowledge-submit').disabled, true);
});

test('knowledge shows an unverified baseline and warns when native-only guidance is active', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  let content = '';
  f.request = async (url, options = {}) => url === '/api/admin/knowledge' ?
    {json: async () => ({family: 'workspace_a', revision: 1, content, is_owner: false, proposals: []})} :
    original(url, options);
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(f.node('knowledge-active-info').textContent, /kesamaan KB utama.*belum dapat diverifikasi/i);
  assert.doesNotMatch(f.node('knowledge-active-info').textContent, /hanya digunakan OnaxChat/);
  content = 'Panduan sintetis';
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(f.node('knowledge-active-info').textContent, /hanya digunakan OnaxChat, bukan LiveChat/);
});

test('knowledge source displays full document read-only and reports source errors separately', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  let fail = false;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/knowledge/source') {
      if (fail) throw new Error('Sumber tidak tersedia');
      return {json: async () => ({family: 'workspace_a', sha256: 'a'.repeat(64),
        content: '# Satu\nIsi satu\n# Dua\nIsi dua'})};
    }
    if (url === '/api/admin/knowledge')
      return {json: async () => ({family: 'workspace_a', revision: 0, content: '', is_owner: false, proposals: []})};
    return original(url, options);
  };
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('knowledge-source-content').value, '# Satu\nIsi satu\n# Dua\nIsi dua');
  assert.match(f.node('knowledge-source-status').textContent, /Belum diverifikasi/);
  fail = true;
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('knowledge-source-content').value, '');
  assert.match(f.node('knowledge-source-status').textContent, /Sumber tidak tersedia/);
  assert.equal(f.node('knowledge-submit').disabled, false);
});

test('knowledge settings remains usable with older markup without source controls', async () => {
  const f = settingsFixture({withoutKnowledgeSource: true}), original = f.request;
  f.data.knowledge_enabled = true;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge' ?
    {json: async () => ({family: 'workspace_a', revision: 0, content: '', is_owner: false, proposals: []})} :
    original(url, options);
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('knowledge-submit').disabled, false);
  assert.equal(f.calls.some(call => call.url === '/api/admin/knowledge/source'), false);
});

test('document mode edits the full KB and submits only the document endpoint', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  const content = '# Utuh\n' + 'x'.repeat(200001);
  const calls = [];
  f.request = async (url, options = {}) => {
    calls.push({url, options});
    if (url === '/api/admin/knowledge/document')
      return {json: async () => ({family: 'workspace_a', revision: 3, content, is_owner: false, proposals: []})};
    if (url === '/api/admin/knowledge/document/proposals')
      return {json: async () => ({id: 'proposal'})};
    return original(url, options);
  };
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('knowledge-active').value, content);
  assert.equal(f.node('knowledge-active').hidden, false);
  assert.equal(f.node('knowledge-form').hidden, true);
  assert.equal(f.node('knowledge-edit').hidden, false);
  f.node('knowledge-edit').events.click();
  assert.equal(f.node('knowledge-active').hidden, true);
  assert.equal(f.node('knowledge-form').hidden, false);
  assert.equal(f.node('knowledge-content').value, content);
  assert.equal(f.node('knowledge-content').maxLength, 1048576);
  f.node('knowledge-content').value = 'Draf dibatalkan';
  f.node('knowledge-cancel').events.click();
  assert.equal(f.node('knowledge-form').hidden, true);
  assert.equal(f.node('knowledge-active').value, content);
  f.node('knowledge-edit').events.click();
  assert.equal(f.node('knowledge-content').value, content);
  f.node('knowledge-content').value += '\nbaru';
  await f.submit('knowledge-form');
  const sent = calls.find(call => call.url === '/api/admin/knowledge/document/proposals');
  assert.equal(JSON.parse(sent.options.body).content, content + '\nbaru');
  assert.equal(JSON.parse(sent.options.body).base_revision, 3);
  assert.equal(f.node('knowledge-form').hidden, true);
  assert.equal(f.node('knowledge-active').hidden, false);
  assert.match(f.node('settings-status').textContent, /menunggu persetujuan owner/);
  assert.equal(calls.some(call => call.url === '/api/admin/knowledge/source'), false);
  assert.equal(calls.some(call => call.url === '/api/admin/knowledge/proposals'), false);
});

test('editing keeps its base revision when another proposal is approved', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  let version = 3, submitted;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/knowledge/document')
      return {json: async () => ({family: 'workspace_a', revision: version,
        content: `Dokumen ${version}`, is_owner: true,
        proposals: [{id: 'p', status: 'pending', author_name: 'Admin', base_revision: 3, content: 'Usulan lain'}]})};
    if (url === '/api/admin/knowledge/document/proposals/p/review') {
      version = 4;
      return {json: async () => ({})};
    }
    if (url === '/api/admin/knowledge/document/proposals') {
      submitted = JSON.parse(options.body);
      throw new Error('Versi dokumen berubah');
    }
    return original(url, options);
  };
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  f.node('knowledge-edit').events.click();
  f.node('knowledge-content').value = 'Draf dari versi 3';
  await f.node('knowledge-proposals').children[0].children[4].events.click();
  assert.equal(f.node('knowledge-content').value, 'Draf dari versi 3');
  await f.submit('knowledge-form');
  assert.equal(submitted.base_revision, 3);
  assert.equal(submitted.content, 'Draf dari versi 3');
  assert.equal(f.node('knowledge-form').hidden, false);
  assert.match(f.node('settings-error').textContent, /Versi dokumen berubah/);
});

test('restoring a past proposal opens the editor with its contents', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge/document' ?
    {json: async () => ({family: 'workspace_b', revision: 1, content: 'Disetujui',
      is_owner: false, proposals: [{id: 'p', status: 'rejected', author_name: 'Admin',
        base_revision: 0, content: 'Usulan sebelumnya'}]})} : original(url, options);
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  f.node('knowledge-proposals').children[0].children[4].events.click();
  assert.equal(f.node('knowledge-form').hidden, false);
  assert.equal(f.node('knowledge-active').hidden, true);
  assert.equal(f.node('knowledge-content').value, 'Usulan sebelumnya');
});

test('knowledge diff preserves additions, removals, repeated lines and trailing newline', () => {
  const compare = vm.runInNewContext(knowledgeDiffSource + '\nKnowledgeDiff.compare;');
  for (const [before, after] of [
    ['sama\nlama\nsama\n', 'sama\nbaru\nsama\n'],
    ['a\nb\na', 'a\na\nb'],
    ['', 'baru'], ['baris\n', 'baris'], ['sama', 'sama']
  ]) {
    const changes = compare(before, after);
    assert.equal(changes.filter(item => item.kind !== 'add').map(item => item.text).join('\n'), before);
    assert.equal(changes.filter(item => item.kind !== 'remove').map(item => item.text).join('\n'), after);
  }
  const changes = compare('sebelum\nhapus', 'sebelum\ntambah');
  assert.ok(changes.some(item => item.kind === 'remove' && item.text === 'hapus'));
  assert.ok(changes.some(item => item.kind === 'add' && item.text === 'tambah'));
});

test('large unrelated documents fall back to complete read-only texts', () => {
  const context = vm.createContext({ChatUI: {element: (_tag, cls, text) => {
    const item = new Element(text); item.className = cls; return item;
  }}});
  const diff = vm.runInContext(knowledgeDiffSource + '\nKnowledgeDiff;', context);
  const before = Array.from({length: 800}, (_, i) => `lama ${i}`).join('\n');
  const after = Array.from({length: 800}, (_, i) => `baru ${i}`).join('\n');
  const result = diff.render(before, after, 'Sebelum', 'Sesudah');
  assert.match(result.children[1].textContent, /terlalu besar/);
  assert.equal(result.children[2].children[0].value, before);
  assert.equal(result.children[2].children[1].value, after);
  assert.equal(result.children[2].children[0].readOnly, true);
});

test('document review compares current revision and draft preview clears when edited', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge/document' ?
    {json: async () => ({family: 'workspace_b', revision: 2, content: 'Sama\nAktif',
      is_owner: true, proposals: [
        {id: 'p', status: 'pending', author_name: 'Admin', base_revision: 2, content: 'Sama\nUsulan'},
        {id: 'q', status: 'rejected', author_name: 'Admin', base_revision: 1, content: 'Lama'}
      ]})} : original(url, options);
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  const [pending, stale] = f.node('knowledge-proposals').children;
  assert.equal(pending.children[2].className, 'knowledge-diff');
  assert.equal(pending.children[2].children[0].children[0].textContent, 'Dokumen asal · versi 2');
  assert.match(stale.children[2].textContent, /Versi asal 1.*tidak tersedia/);
  assert.equal(stale.children[3].textContent, 'Lama');
  f.node('knowledge-edit').events.click();
  f.node('knowledge-content').value = 'Sama\nBaru';
  f.node('knowledge-preview').events.click();
  assert.equal(f.node('knowledge-preview-result').hidden, false);
  assert.equal(f.node('knowledge-preview-result').children[0].className, 'knowledge-diff');
  f.node('knowledge-content').events.input();
  assert.equal(f.node('knowledge-preview-result').hidden, true);
  assert.equal(f.node('knowledge-preview-result').children.length, 0);
});

test('approved proposal compares against its saved base, not the current document', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge/document' ?
    {json: async () => ({family: 'workspace_b', revision: 1, content: 'Sama\nBaru',
      is_owner: false, proposals: [{id: 'p', status: 'approved', author_name: 'Admin',
        base_revision: 0, base_content: 'Sama\nLama', content: 'Sama\nBaru'}]})} : original(url, options);
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  const row = f.node('knowledge-proposals').children[0];
  const diff = row.children[2];
  assert.equal(diff.className, 'knowledge-diff');
  assert.equal(diff.children[0].children[0].textContent, 'Dokumen asal · versi 0');
  const changed = diff.children[1].children[1];
  assert.equal(changed.children[0].className, 'knowledge-diff-cell removed');
  assert.equal(changed.children[1].className, 'knowledge-diff-cell added');
});

test('older markup leaves proposal readable and explicitly warns the reviewer', async () => {
  const f = settingsFixture({withoutKnowledgeDiff: true}), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge/document' ?
    {json: async () => ({family: 'workspace_b', revision: 0, content: 'Aktif',
      is_owner: true, proposals: [{id: 'p', status: 'pending', author_name: 'Admin',
        base_revision: 0, content: 'Usulan'}]})} : original(url, options);
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  const row = f.node('knowledge-proposals').children[0];
  assert.match(row.children[2].textContent, /tidak tersedia.*Muat ulang/);
  assert.equal(row.children[3].textContent, 'Usulan');
});

test('document reload failure keeps the proposed draft visible', async () => {
  const f = settingsFixture(), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  let reads = 0;
  f.request = async (url, options = {}) => {
    if (url === '/api/admin/knowledge/document') {
      if (++reads > 1) throw new Error('Gagal memuat ulang');
      return {json: async () => ({family: 'workspace_a', revision: 1, content: 'Aktif',
        is_owner: false, proposals: []})};
    }
    if (url === '/api/admin/knowledge/document/proposals') return {json: async () => ({})};
    return original(url, options);
  };
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  f.node('knowledge-edit').events.click();
  f.node('knowledge-content').value = 'Draf tersimpan';
  await f.submit('knowledge-form');
  assert.equal(f.node('knowledge-form').hidden, false);
  assert.equal(f.node('knowledge-content').value, 'Draf tersimpan');
  assert.equal(f.node('knowledge-submit').disabled, true);
  assert.match(f.node('settings-status').textContent, /Gagal memuat ulang/);
});

test('document mode remains usable with older markup without edit controls', async () => {
  const f = settingsFixture({withoutKnowledgeEdit: true}), original = f.request;
  f.data.knowledge_enabled = true;
  f.data.knowledge_document_enabled = true;
  f.request = async (url, options = {}) => url === '/api/admin/knowledge/document' ?
    {json: async () => ({family: 'workspace_a', revision: 0, content: 'Dokumen',
      is_owner: false, proposals: []})} : original(url, options);
  await f.openSettings();
  f.node('settings-nav-knowledge').events.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(f.node('knowledge-content').value, 'Dokumen');
  assert.equal(f.node('knowledge-submit').disabled, false);
});

test('ordinary agents open only a read-only Tags list without loading admin configuration', async () => {
  const f = tagsFixture();
  f.catalogs.a.items = [{tag: 'support', name: 'Support', author: 'Admin'}];
  await f.settings.open((...args) => f.request(...args),
    {id: 'agent', role: 'agent', group_catalog: [f.data.groups[0]]}, () => {}, 'settings', '', {
      archives: (...args) => f.links.push(['archives', ...args])
    });
  assert.equal(f.node('settings-page-title').textContent, 'Tags');
  assert.deepEqual(f.node('tags-group').children.map(item => item.value), ['__general__', 'a']);
  assert.equal(f.node('settings-menu-security').hidden, true);
  assert.equal(f.node('settings-nav-install').hidden, true);
  assert.equal(f.node('settings-nav-tags').hidden, false);
  assert.equal(f.node('tags-toolbar').hidden, true);
  assert.equal(f.node('tags-create').disabled, true);
  assert.equal(f.node('tags-remind').disabled, true);
  assert.equal(f.actions().children[1].children[1].children.length, 1);
  const reads = f.calls.length;
  f.actions().children[1].children[1].children[0].events.click();
  assert.deepEqual(f.links, [['archives', 'a', 'support']]);
  assert.equal(f.calls.length, reads);
  assert.ok(f.calls.every(item => item.url === '/api/agent/tags/a' && !item.method));
  f.node('settings-nav-install').events.click();
  assert.equal(f.node('settings-page-title').textContent, 'Tags');
  const count = f.calls.length;
  await f.submit('tags-create-form');
  await f.node('tags-remind').events.change();
  assert.equal(f.calls.length, count);
  assert.match(f.node('tags-error').textContent, /admin/);
  f.node('tags-group').value = '__general__'; f.node('tags-group').events.change(); await f.settle();
  assert.equal(f.calls.at(-1).url, '/api/agent/tags/__general__');
  await f.openTags();
  assert.equal(f.node('tags-toolbar').hidden, false);
  assert.equal(f.node('settings-menu-security').hidden, false);
  assert.equal(f.node('tags-create').disabled, false);
});

test('Settings restores a valid submenu and records navigation without opening restricted pages for agents', async () => {
  const f = tagsFixture(), routes = [], links = {settings: page => routes.push(page)};
  await f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'},
    () => {}, 'settings', '', links, 'tags');
  await f.settle();
  assert.equal(f.node('settings-page-title').textContent, 'Tags');
  assert.equal(routes.at(-1), 'tags');
  f.node('settings-nav-groups').events.click();
  assert.equal(routes.at(-1), 'groups');
  await f.settings.open((...args) => f.request(...args),
    {id: 'agent', role: 'agent', group_catalog: [f.data.groups[0]]},
    () => {}, 'settings', '', links, 'access');
  assert.equal(f.node('settings-page-title').textContent, 'Tags');
  assert.equal(routes.at(-1), 'tags');
});

test('General is a resource scope only and tag links search all actual groups', async () => {
  const f = tagsFixture();
  for (const id of ['tags-group', 'canned-group', 'canned-editor-group']) f.node(id).value = '';
  await f.openTags();
  assert.equal(f.node('tags-group').value, '__general__');
  assert.equal(f.node('canned-group').value, '__general__');
  assert.deepEqual(f.data.groups.map(group => group.id), ['a', 'b']);
  assert.equal(f.node('widget-group').children.some(item => item.value === '__general__'), false);
  f.node('tags-name').value = 'Shared';
  await f.submit('tags-create-form');
  f.actions().children[0].events.click();
  f.actions().children[1].children[1].children[0].events.click();
  assert.deepEqual(f.links, [['reports', '', 'shared'], ['archives', '', 'shared']]);
  assert.equal(f.catalogs.a.items.length, 0);
});

test('General canned editor and delete confirmation retain the General origin', async () => {
  const f = settingsFixture();
  f.data.canned_responses.push({group_id: '__general__', shortcut: 'salam', text: 'General reply'});
  f.node('canned-group').value = '__general__';
  await f.open();
  const row = f.node('canned-settings-list').children[0];
  row.children[0].events.click();
  assert.equal(f.node('canned-editor-group').value, '__general__');
  f.node('canned-text').value = 'Updated General';
  await f.submit('canned-form');
  assert.equal(f.data.canned_responses[0].text, 'Halo A');
  const updated = f.node('canned-settings-list').children[0];
  updated.children[1].events.click();
  assert.match(f.node('delete-canned-description').textContent, /General/);
  await f.submit('delete-canned-form');
  assert.deepEqual(f.data.canned_responses.map(item => item.group_id), ['a']);
});

test('Tags creates scoped choices and connects Reports/Archives; Delete requires confirmation', async () => {
  const f = tagsFixture(); await f.openTags();
  assert.equal(f.node('settings-page-title').textContent, 'Tags');
  f.node('tags-name').value = 'Support';
  await f.submit('tags-create-form');
  assert.equal(f.catalogs.a.items[0].name, 'Support');
  assert.equal(f.catalogs.b.items.length, 0);
  f.actions().children[0].events.click();
  f.actions().children[1].children[1].children[0].events.click();
  assert.deepEqual(f.links, [['reports', 'a', 'support'], ['archives', 'a', 'support']]);
  const remove = () => f.actions().children[1].children[1].children[1].events.click();
  remove(); assert.equal(f.node('delete-tag-dialog').open, true);
  f.node('cancel-delete-tag').events.click();
  assert.equal(f.catalogs.a.items.length, 1);
  remove(); await f.node('confirm-delete-tag').events.click();
  assert.equal(f.catalogs.a.items.length, 0);
  assert.equal(f.node('delete-tag-dialog').open, false);
});

test('Tags does not apply stale loads after changing groups or logging out', async () => {
  const f = tagsFixture(); await f.openTags();
  let release;
  f.intercept = url => url.endsWith('/a') ? new Promise(resolve => { release = resolve; }) : null;
  f.node('settings-nav-tags').events.click();
  f.catalogs.b.items = [{tag: 'other', name: 'Other group'}];
  f.node('tags-group').value = 'b'; f.node('tags-group').events.change();
  await f.settle();
  release({json: async () => ({remind: true, items: []})}); await f.settle();
  assert.equal(f.node('tags-list').children[0].children[0].children[0].textContent, 'Other group');
  assert.equal(f.node('tags-remind').checked, false);
  f.node('tags-group').value = 'a'; f.node('tags-group').events.change();
  f.settings.clear();
  release({json: async () => ({remind: true, items: [{name: 'Old account'}]})}); await f.settle();
  assert.equal(f.node('settings-page-title').textContent, 'Install widget');
  assert.equal(f.node('confirm-delete-tag').disabled, false);
});

test('Tags surfaces failed loads/writes and restores the reminder instead of false success', async () => {
  const f = tagsFixture(); await f.openTags();
  f.intercept = async () => { throw new Error('Unavailable'); };
  f.node('tags-remind').checked = true;
  await f.node('tags-remind').events.change();
  assert.equal(f.node('tags-remind').checked, false);
  assert.equal(f.node('tags-error').textContent, 'Unavailable');
  f.node('tags-name').value = 'Keep draft';
  await f.submit('tags-create-form');
  assert.equal(f.node('tags-name').value, 'Keep draft');
  f.node('settings-nav-tags').events.click(); await f.settle();
  assert.equal(f.node('tags-create').disabled, true);
  assert.equal(f.node('tags-list').children.length, 0);
  f.intercept = null;
  f.node('settings-nav-tags').events.click(); await f.settle();
  assert.equal(f.node('tags-create').disabled, false);
});

test('a late Tags delete cannot disable or close the next account confirmation controls', async () => {
  const f = tagsFixture();
  f.catalogs.a.items = [{tag: 'support', name: 'Support'}];
  await f.openTags();
  f.actions().children[1].children[1].children[1].events.click();
  let release;
  f.intercept = (_url, options) => options.method === 'DELETE' ?
    new Promise(resolve => { release = resolve; }) : null;
  const pending = f.node('confirm-delete-tag').events.click();
  assert.equal(f.node('confirm-delete-tag').disabled, true);
  f.settings.clear();
  assert.equal(f.node('confirm-delete-tag').disabled, false);
  await f.openTags();
  release({json: async () => ({ok: true})}); await pending;
  assert.equal(f.node('delete-tag-dialog').open, false);
  assert.equal(f.node('tags-create').disabled, false);
});

test('Workspace A registration is opt-in and clears codes when leaving the settings page', async () => {
  const f = settingsFixture();
  f.node('settings-nav-office').hidden = true;
  const opening = f.openSettings();
  assert.equal(f.node('settings-nav-office').hidden, true);
  await opening;
  assert.equal(f.node('settings-nav-office').hidden, true);
  f.data.office_enrollment = true;
  const request = f.request;
  const code = 'a'.repeat(43);
  f.request = async (url, options) => {
    if (url !== '/api/admin/office-panel/pairing') return request(url, options);
    assert.equal(options.method, 'POST');
    return {json: async () => ({code})};
  };
  await f.openSettings();
  assert.equal(f.node('settings-nav-office').hidden, false);
  f.node('settings-nav-office').events.click();
  await f.node('office-create').events.click();
  assert.equal(f.node('office-code').value, code);
  assert.equal(f.node('office-result').hidden, false);
  f.node('settings-nav-install').events.click();
  assert.equal(f.node('office-code').value, '');
  assert.equal(f.node('office-result').hidden, true);

  let resolve;
  f.request = () => new Promise(done => { resolve = done; });
  f.node('settings-nav-office').events.click();
  const pending = f.node('office-create').events.click();
  f.settings.clearOffice();
  resolve({json: async () => ({code})});
  await pending;
  assert.equal(f.node('office-code').value, '');
});

test('Settings initializes and opens without optional Office enrollment controls', async () => {
  const f = settingsFixture({withoutOffice: true});
  f.data.office_enrollment = true;
  f.settings.clear();
  await f.settings.open((...args) => f.request(...args),
    {id: 'admin', role: 'admin'}, () => {}, 'settings', '', '', 'office');
  assert.equal(f.node('settings-page-title').textContent, 'Install widget');
  assert.match(f.node('settings-error').textContent, /Menu pengaturan pada alamat tidak tersedia/);
});

test('Team policy entry selects the requested agent after loading, without saving, and ignores stale loads', async () => {
  const f = settingsFixture();
  f.data.agents = [{id: 'one', name: 'First', groups: ['a'], chat_limit: 2},
    {id: 'two', name: 'Second', groups: ['b'], chat_limit: 7},
    {id: 'qa', name: 'QA TEST workspace_a qa-20261124-1209 R3 A1', groups: ['a'], chat_limit: 2}];
  const open = id => f.settings.open((...args) => f.request(...args), {id: 'admin', role: 'admin'}, () => {}, 'settings', id);
  await open('two');
  assert.equal(f.node('policy-agent').value, 'two');
  assert.deepEqual(f.node('policy-agent').children.map(item => item.value), ['one', 'two']);
  assert.equal(f.node('policy-limit').value, 7);
  assert.equal(f.node('policy-agent').focused, true);
  assert.equal(f.node('settings-page-title').textContent, 'Chat assignment');
  assert.equal(f.node('settings-assignment-card').hidden, false);
  assert.equal(f.calls.some(call => call.method), false);
  const request = f.request;
  let resolve;
  f.request = () => new Promise(done => { resolve = done; });
  const stale = open('one');
  f.request = request; await open('two');
  resolve({json: async () => f.data}); await stale;
  assert.equal(f.node('policy-agent').value, 'two');
  await assert.rejects(open('removed'), /tidak lagi tersedia/);
});

test('Settings submenus isolate editors and preserve widget drafts without fetching or saving on navigation', async () => {
  const f = settingsFixture(); await f.openSettings();
  assert.equal(f.node('settings-page-title').textContent, 'Install widget');
  assert.equal(f.node('settings-groups-card').hidden, true);
  assert.equal(f.node('settings-assignment-card').hidden, true);
  f.node('widget-editor').value = 'existing-widget';
  f.node('settings-nav-customization').events.click();
  f.node('widget-name').value = 'Unsaved title';
  f.node('settings-nav-prechat').events.click();
  assert.equal(f.node('settings-widget-prechat').hidden, false);
  assert.equal(f.node('settings-widget-customization').hidden, true);
  assert.equal(f.node('settings-menu-forms').open, true);
  assert.equal(f.node('settings-nav-prechat').attributes['aria-current'], 'page');
  f.node('settings-nav-domains').events.click();
  assert.equal(f.node('settings-widget-domains').hidden, false);
  assert.equal(f.node('settings-widget-prechat').hidden, true);
  assert.equal(f.node('widget-name').value, 'Unsaved title');
  f.node('settings-nav-groups').events.click();
  assert.equal(f.node('settings-groups-card').hidden, false);
  assert.equal(f.node('settings-widget-card').hidden, true);
  assert.equal(f.calls.length, 1);
});

test('saving a widget reveals the submenu containing an invalid field instead of posting hidden invalid data', async () => {
  const f = settingsFixture(); await f.openSettings();
  let reported = false, focused = false;
  f.node('widget-form').invalid = {
    closest: () => ({dataset: {settingsPage: 'prechat'}}),
    reportValidity() { reported = true; }, focus() { focused = true; }
  };
  await f.submit('widget-form');
  assert.equal(f.node('settings-page-title').textContent, 'Pre-chat form');
  assert.equal(f.node('settings-widget-prechat').hidden, false);
  assert.equal(reported && focused, true);
  assert.equal(f.calls.some(call => call.method), false);
  assert.match(f.node('settings-error').textContent, /Periksa kolom/);
});

test('Language welcome drafts survive submenu navigation and are saved separately from pre-chat greeting', async () => {
  const f = settingsFixture();
  await f.openSettings();
  f.node('widget-editor').value = 'existing';
  f.node('widget-id').value = 'existing';
  f.node('widget-greeting').value = 'Pre-chat greeting';
  f.node('settings-nav-language').events.click();
  f.node('widget-welcome-message').value = 'Automatic welcome\nSecond line';
  f.node('settings-nav-prechat').events.click();
  f.node('settings-nav-language').events.click();
  assert.equal(f.node('settings-widget-language').hidden, false);
  assert.equal(f.node('settings-widget-prechat').hidden, true);
  assert.equal(f.node('widget-welcome-message').value, 'Automatic welcome\nSecond line');
  await f.submit('widget-form');
  const saved = f.calls.find(call => call.method === 'PUT');
  assert.equal(JSON.parse(saved.body).welcome_message, 'Automatic welcome\nSecond line');
  assert.equal(JSON.parse(saved.body).greeting, 'Pre-chat greeting');
});

test('access restrictions save only their policy and preserve unrelated widget drafts; errors stay explicit', async () => {
  const f = settingsFixture();
  f.data.access_restrictions = {configured: true, enabled: true, ips: ['1.1.1.1/32'],
    current_ip: '1.1.1.1', revision: 3, pending: false};
  await f.openSettings();
  f.node('widget-name').value = 'Keep unsaved widget title';
  f.node('settings-nav-access').events.click();
  assert.equal(f.node('settings-widget-card').hidden, true);
  assert.equal(f.node('settings-access-card').hidden, false);
  f.node('access-ips').value += '\n9.9.9.9';
  const request = f.request;
  f.request = async (url, options) => {
    if (url !== '/api/admin/access-restrictions') return request(url, options);
    f.calls.push({url, ...options});
    return {json: async () => ({...f.data.access_restrictions, revision: 4, ips: ['1.1.1.1/32', '9.9.9.9/32']})};
  };
  await f.submit('access-form');
  const saved = f.calls.find(call => call.url === '/api/admin/access-restrictions');
  assert.equal(JSON.parse(saved.body).revision, 3);
  assert.equal(f.node('widget-name').value, 'Keep unsaved widget title');
  assert.equal(f.node('access-ips').value, '1.1.1.1/32\n9.9.9.9/32');
  assert.match(f.node('settings-status').textContent, /tersinkron/);
  f.request = async () => { throw new Error('Cloudflare tidak dapat dihubungi'); };
  await f.submit('access-form');
  assert.match(f.node('settings-error').textContent, /Cloudflare tidak dapat/);
  assert.equal(f.node('settings-status').textContent, '');
  assert.equal(f.node('settings-content').inert, false);
  assert.equal(f.node('save-access').disabled, false);
});

test('dedicated responses page opens an editor, saves back to the list and confirms deletion of the exact group template', async () => {
  const f = settingsFixture();
  await f.open();
  assert.equal(f.node('canned-editor').hidden, true);
  f.node('canned-settings-list').children[0].children[0].events.click();
  assert.equal(f.node('canned-browser').hidden, true);
  assert.equal(f.node('canned-editor-group').value, 'a');
  assert.equal(f.node('canned-shortcut').readOnly, true);
  f.node('canned-text').value = 'Balasan baru';
  await f.submit('canned-form');
  assert.equal(f.data.canned_responses[0].text, 'Balasan baru');
  assert.equal(f.node('canned-editor').hidden, true);
  f.node('canned-settings-list').children[0].children[1].events.click();
  assert.equal(f.node('delete-canned-dialog').open, true);
  assert.equal(f.calls.some(call => call.method === 'DELETE'), false);
  f.node('cancel-delete-canned').events.click();
  assert.equal(f.calls.some(call => call.method === 'DELETE'), false);
  f.node('canned-settings-list').children[0].children[1].events.click();
  await f.submit('delete-canned-form');
  assert.equal(f.node('delete-canned-dialog').open, false);
  assert.equal(f.data.canned_responses.length, 0);
  f.node('canned-group').value = 'b'; f.node('canned-group').events.change();
  f.node('canned-search').value = 'tidak-cocok';
  f.node('new-canned').events.click();
  f.node('canned-shortcut').value = 'baru'; f.node('canned-text').value = 'Halo B';
  await f.submit('canned-form');
  assert.deepEqual(f.data.canned_responses, [{group_id: 'b', shortcut: 'baru', text: 'Halo B'}]);
  assert.equal(f.node('canned-search').value, '');
  assert.equal(f.node('canned-settings-list').children[0].children[0].children[0].textContent, '#baru');
});

test('admin settings rejects accidental duplicate creation and a late save cannot relabel an editor in another group', async () => {
  const f = settingsFixture();
  await f.open();
  f.node('new-canned').events.click();
  f.node('canned-shortcut').value = 'salam'; f.node('canned-text').value = 'Jangan timpa';
  await f.submit('canned-form');
  assert.match(f.node('canned-page-error').textContent, /Shortcut sudah tersimpan/);
  assert.equal(f.calls.some(call => call.method === 'PUT'), false);
  f.node('canned-shortcut').value = 'baru';
  let resolve;
  const request = f.request;
  f.request = async (...args) => {
    if (args[1]?.method === 'PUT') await new Promise(done => { resolve = done; });
    return request(...args);
  };
  const save = f.submit('canned-form');
  f.node('cancel-canned').events.click();
  f.node('canned-group').value = 'b'; f.node('canned-group').events.change();
  f.node('new-canned').events.click();
  f.node('canned-shortcut').value = 'draft-b'; f.node('canned-text').value = 'Tetap di B';
  resolve(); await save;
  assert.equal(f.node('canned-group').value, 'b');
  assert.equal(f.node('canned-shortcut').value, 'draft-b');
  assert.equal(f.node('canned-shortcut').readOnly, false);
  assert.equal(f.node('canned-text').value, 'Tetap di B');
  assert.equal(f.node('canned-editor').hidden, false);
});

test('responses list search combines the selected group with shortcuts or content; cancelling an editor never saves', async () => {
  const f = settingsFixture();
  f.data.canned_responses.push({group_id: 'a', shortcut: 'tunggu', text: 'Please hold'},
    {group_id: 'b', shortcut: 'salam', text: 'Halo B'});
  await f.open();
  assert.equal(f.node('canned-total').textContent, '2 canned responses');
  f.node('canned-search').value = '#SAL'; f.node('canned-search').events.input();
  assert.equal(f.node('canned-total').textContent, '1 canned response');
  f.node('canned-search').value = 'hold'; f.node('canned-search').events.input();
  assert.equal(f.node('canned-settings-list').children[0].children[0].children[0].textContent, '#tunggu');
  f.node('canned-group').value = 'b'; f.node('canned-group').events.change();
  assert.equal(f.node('canned-total').textContent, '0 canned responses');
  f.node('canned-search').value = ''; f.node('canned-search').events.input();
  f.node('canned-settings-list').children[0].children[0].events.click();
  assert.equal(f.node('canned-editor-group').value, 'b');
  assert.equal(f.node('canned-editor-group').disabled, true);
  f.node('canned-text').value = 'Jangan simpan'; f.node('canned-back').events.click();
  assert.equal(f.node('canned-editor').hidden, true);
  assert.equal(f.calls.some(call => call.method === 'PUT'), false);
  assert.equal(f.data.canned_responses[2].text, 'Halo B');
});
