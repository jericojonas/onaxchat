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
const start = source.indexOf("$('routing').addEventListener('click', async () => {");
const end = source.indexOf("\nfor (const name of ['open', 'closed', 'team', 'reports', 'settings', 'automate', 'extension'])", start);
assert.ok(start >= 0 && end > start, 'Routing handler must be available');

function acceptingFixture() {
  const nodes = new Map();
  const element = (tag, className = '', textContent = '') => ({
    tag, className, textContent, children: [], dataset: {}, attributes: {},
    setAttribute(key, value) { this.attributes[key] = value; },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; }
  });
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, element('div'));
    return nodes.get(id);
  };
  const context = vm.createContext({
    $: node,
    ChatUI: {element, avatar(node, name, url) { node.textContent = name; node.photo = url; }},
    Team: {roleLabel}
  });
  vm.runInContext(source.slice(source.indexOf('function renderAcceptingAgents('),
    source.indexOf('function renderTeam(')), context);
  return {node, context, render: people => context.renderAcceptingAgents(people)};
}

function locationFixture() {
  const f = acceptingFixture();
  Object.assign(f.context, {
    serverClock: {now: Date.parse('2026-11-24T19:00:00Z'), receivedAt: 0},
    performance: {now: () => 60000}, Intl, RangeError
  });
  vm.runInContext(source.slice(source.indexOf('function renderCustomerLocalTime('),
    source.indexOf('function renderDetails(')), f.context);
  return f;
}

test('location displays GeoIP city/region/country, live customer time and a same-origin pin', () => {
  const f = locationFixture();
  f.context.renderCustomerLocation({geolocation: {status: 'available', city: 'Bekasi', region: 'West Java',
    country: 'Indonesia', latitude: -6.2, longitude: 106.8, timezone: 'Asia/Jakarta'}});
  assert.equal(f.node('customer-location').textContent, 'Bekasi, West Java, Indonesia');
  assert.equal(f.node('customer-local-time').textContent, '02:01 waktu lokal');
  assert.equal(f.node('customer-location-map').hidden, false);
  assert.equal(f.node('customer-map-pin').attributes.transform, 'translate(286.8 96.2)');
  f.context.performance.now = () => 120000;
  f.context.renderCustomerLocalTime();
  assert.equal(f.node('customer-local-time').textContent, '02:02 waktu lokal');
});

test('switching to an unknown location clears the previous customer clock and map', () => {
  const f = locationFixture();
  f.context.renderCustomerLocation({geolocation: {status: 'available', city: 'Colombo', country: 'Sri Lanka',
    latitude: 6.9, longitude: 79.8, timezone: 'Asia/Colombo'}});
  f.context.renderCustomerLocation({geolocation: {status: 'not_found'}});
  assert.equal(f.node('customer-location').textContent, 'Lokasi IP belum tersedia');
  assert.equal(f.node('customer-local-time').textContent, '');
  assert.equal(f.node('customer-location-map').hidden, true);
  assert.equal(f.node('customer-location-attribution').hidden, true);
});

test('country-only GeoIP keeps attribution but does not invent a city pin or timezone', () => {
  const f = locationFixture();
  f.context.renderCustomerLocation({geolocation: {status: 'available', country: 'Indonesia',
    latitude: null, longitude: null}});
  assert.equal(f.node('customer-location').textContent, 'Indonesia');
  assert.equal(f.node('customer-local-time').textContent, '');
  assert.equal(f.node('customer-location-map').hidden, true);
  assert.equal(f.node('customer-location-attribution').hidden, false);
});

test('customer clock explicitly reports missing server time or unsupported IANA timezone', () => {
  const f = locationFixture();
  f.node('customer-local-time').dataset.timeZone = 'Invalid/Timezone';
  f.context.renderCustomerLocalTime();
  assert.match(f.node('customer-local-time').textContent, /belum didukung/);
  f.context.serverClock = null;
  f.context.renderCustomerLocalTime();
  assert.match(f.node('customer-local-time').textContent, /belum tersedia/);
});

test('header ACC includes online accepting humans and AI, but excludes offline, paused and suspended accounts', () => {
  const f = acceptingFixture();
  const person = {id: 'human', name: 'Agen Contoh', online: true, accepting: 1,
    suspended: 0, role: 'agent', active_chats: 3, chat_limit: 3};
  f.render([person, {...person, id: 'ai', name: 'AI Contoh', role: 'admin', is_ai: true},
    {...person, id: 'owner', role: 'admin', is_owner: true},
    {...person, online: false}, {...person, accepting: 0}, {...person, suspended: 1}]);
  assert.equal(f.node('accepting-count').textContent, 'ACC 3');
  const rows = f.node('accepting-list').children;
  assert.equal(rows.length, 3);
  assert.equal(rows[0].children[1].children[1].textContent, 'Agent · 3/3 chat aktif');
  assert.equal(rows[1].children[1].children[1].textContent, 'Admin · AI · 3/3 chat aktif');
  assert.equal(rows[2].children[1].children[1].textContent, 'Admin · Owner · 3/3 chat aktif');
});

test('header limits the avatar stack, retains every name in the list and uses versioned same-origin photos', () => {
  const f = acceptingFixture();
  const people = Array.from({length: 7}, (_, i) => ({
    id: `agent/${i}`, name: `Agen ${i}`, online: true, accepting: true, has_photo: true,
    photo_version: 12, role: 'agent', active_chats: 0, chat_limit: 5
  }));
  f.render(people);
  assert.equal(f.node('accepting-count').textContent, 'ACC 7');
  assert.equal(f.node('accepting-avatars').children.length, 4);
  assert.equal(f.node('accepting-list').children.length, 7);
  assert.equal(f.node('accepting-avatars').children[0].photo, '/api/agent/agents/agent%2F0/photo?v=12');
  const firstAvatar = f.node('accepting-avatars').children[0];
  f.render(people);
  assert.equal(f.node('accepting-avatars').children[0], firstAvatar);
  f.render(people.slice(0, 1));
  assert.equal(f.node('accepting-list').children.length, 1);
  assert.equal(f.node('accepting-avatars').children.length, 1);
});

test('unavailable roster removes stale names and differs from a confirmed zero accepting agents', () => {
  const f = acceptingFixture();
  f.render([{id: 'a', name: 'Agen Contoh', online: true, accepting: true}]);
  f.render();
  assert.equal(f.node('accepting-count').textContent, 'ACC —');
  assert.equal(f.node('accepting-list').children.length, 0);
  assert.equal(f.node('accepting-avatars').children.length, 0);
  assert.match(f.node('accepting-hint').textContent, /sinkronisasi/);
  f.render([]);
  assert.equal(f.node('accepting-count').textContent, 'ACC 0');
  assert.match(f.node('accepting-hint').textContent, /Belum ada agen online/);
});

function routingFixture() {
  let handler, resolve, reject, calls = 0;
  const response = new Promise((yes, no) => { resolve = yes; reject = no; });
  const button = {disabled: false, addEventListener(_, callback) { handler = callback; }};
  const error = {textContent: 'Peringatan sesi baru'};
  const context = vm.createContext({
    epoch: 1, routingRevision: 0, me: {id: 'agent-1', accepting: false}, refreshed: 0, rendered: 0,
    $(id) { return id === 'routing' ? button : error; },
    post: async (url, body) => {
      calls++;
      assert.equal(url, '/api/agent/routing');
      assert.deepEqual(JSON.parse(JSON.stringify(body)), {accepting: true});
      return {json: async () => await response};
    },
    showError(problem) { error.textContent = problem.message; },
    renderProfile() { context.rendered++; },
    ChatUI: {workspace: {profile() {}}},
    async refresh() { context.refreshed++; }
  });
  vm.runInContext(source.slice(start, end), context);
  return {context, button, error, handler, resolve, reject, calls: () => calls};
}

function authFixture() {
  const nodes = new Map(), node = id => {
    if (!nodes.has(id)) nodes.set(id, {
      hidden: true, disabled: false, value: '', textContent: '', handlers: {}, attributes: {},
      addEventListener(name, callback) { this.handlers[name] = callback; },
      setAttribute(name, value) { this.attributes[name] = value; },
      removeAttribute(name) { delete this.attributes[name]; }
    });
    return nodes.get(id);
  };
  let resolveIdentity, posts = 0;
  const identity = new Promise(resolve => { resolveIdentity = resolve; });
  const context = vm.createContext({
    $: node, epoch: 0, me: null,
    resetSession() { context.epoch++; },
    initializeTheme() {}, renderProfile() {}, restoreView() {},
    request: async () => ({json: async () => identity}),
    post: async () => { posts++; },
    showError(error) { node('error').textContent = error.message; }
  });
  const from = source.indexOf('async function enter()'), to = source.indexOf("$('routing').addEventListener", from);
  vm.runInContext(source.slice(from, to), context);
  return {context, node, resolveIdentity, posts: () => posts};
}

test('login retains the masked password and blocks duplicate submits until the workspace opens', async () => {
  const f = authFixture(); f.node('login').hidden = false; f.node('password').value = 'synthetic-only';
  const submit = () => f.node('login-form').handlers.submit({preventDefault() {}});
  const first = submit(); await new Promise(setImmediate);
  const whileEntering = {password: f.node('password').value, disabled: f.node('login-submit').disabled};
  const second = submit();
  f.resolveIdentity({id: 'agent-1', role: 'agent'});
  await Promise.all([first, second]);
  assert.equal(whileEntering.password, 'synthetic-only');
  assert.equal(whileEntering.disabled, true);
  assert.equal(f.posts(), 1);
  assert.equal(f.node('dashboard').hidden, false);
  assert.equal(f.node('password').value, '');
  assert.equal(f.node('login-submit').disabled, false);
});

test('session restore keeps login hidden and offers retry rather than login on a transport failure', async () => {
  const f = authFixture();
  f.node('session-loading').hidden = false;
  const pending = f.context.restoreSession();
  assert.equal(f.node('login').hidden, true);
  f.resolveIdentity({id: 'agent-1', role: 'agent'}); await pending;
  assert.equal(f.node('session-loading').hidden, true);
  assert.equal(f.node('dashboard').hidden, false);
  f.context.request = async () => { throw new Error('synthetic offline'); };
  await f.context.restoreSession();
  assert.equal(f.node('login').hidden, true);
  assert.equal(f.node('session-loading').hidden, false);
  assert.equal(f.node('session-retry').hidden, false);
  assert.match(f.node('error').textContent, /synthetic offline/);
});

test('only an unauthorized session shows login; an HTTP 500 keeps session retry visible', async () => {
  for (const status of [401, 500]) {
    const f = authFixture();
    f.context.fetch = async () => ({ok: false, status, json: async () => ({detail: 'synthetic response'})});
    vm.runInContext(source.slice(source.indexOf('async function request('), source.indexOf('function showError(')), f.context);
    await f.context.restoreSession();
    assert.equal(f.node('login').hidden, status !== 401);
    assert.equal(f.node('session-loading').hidden, status === 401);
    assert.equal(f.node('session-retry').hidden, status === 401);
  }
});

test('failed login preserves the password and releases the form for retry', async () => {
  const f = authFixture(); f.node('password').value = 'synthetic-only';
  f.context.post = async () => { throw new Error('synthetic login rejected'); };
  await f.node('login-form').handlers.submit({preventDefault() {}});
  assert.equal(f.node('password').value, 'synthetic-only');
  assert.equal(f.node('password').readOnly, false);
  assert.equal(f.node('login-submit').disabled, false);
  assert.match(f.node('error').textContent, /synthetic login rejected/);
});

test('routing errors remain visible and release the current session control', async () => {
  const fixture = routingFixture();
  const sending = fixture.handler();
  assert.equal(fixture.button.disabled, true);
  fixture.reject(new Error('Routing ditolak'));
  await sending;
  assert.equal(fixture.error.textContent, 'Routing ditolak');
  assert.equal(fixture.button.disabled, false);
});

test('routing renders confirmed state and releases the switch before dashboard refresh finishes', async () => {
  const f = routingFixture();
  f.context.refresh = () => { f.context.refreshed++; return new Promise(() => {}); };
  const sending = f.handler();
  assert.equal(f.context.me.accepting, false);
  assert.equal(f.context.rendered, 0);
  f.resolve({accepting: true});
  await sending;
  assert.equal(f.context.me.accepting, true);
  assert.equal(f.context.rendered, 1);
  assert.equal(f.button.disabled, false);
  assert.equal(f.context.refreshed, 1);
});

test('repeated clicks while saving send only one request and malformed confirmation never enables ACC', async () => {
  const f = routingFixture();
  const sending = f.handler();
  await f.handler();
  f.resolve({ok: true});
  await sending;
  assert.equal(f.context.me.accepting, false);
  assert.match(f.error.textContent, /konfirmasi/i);
  assert.equal(f.context.refreshed, 0);
  assert.equal(f.button.disabled, false);
  assert.equal(f.calls(), 1);
});

for (const failure of [false, true]) for (const changed of ['session', 'account']) {
  test(`late routing ${failure ? 'failure' : 'confirmation'} leaves the new ${changed} untouched`, async () => {
    const fixture = routingFixture();
    const sending = fixture.handler();
    if (changed === 'session') fixture.context.epoch++;
    else fixture.context.me = {id: 'agent-2', accepting: false};
    fixture.button.disabled = true;
    if (failure) fixture.reject(new Error('Kesalahan sesi lama'));
    else fixture.resolve({accepting: true});
    await sending;
    assert.equal(fixture.error.textContent, 'Peringatan sesi baru');
    assert.equal(fixture.button.disabled, true);
    assert.equal(fixture.context.refreshed, 0);
  });
}

function themeFixture(storage = new Map()) {
  const classes = new Set(), nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {
      attributes: {}, dataset: {}, textContent: '', open: true, handlers: {},
      setAttribute(key, value) { this.attributes[key] = value; },
      getAttribute(key) { return this.attributes[key]; },
      addEventListener(name, callback) { this.handlers[name] = callback; }
    });
    return nodes.get(id);
  };
  const context = vm.createContext({
    $: node, me: {id: 'agent-1', accepting: false},
    document: {body: {classList: {toggle(name, on) { on ? classes.add(name) : classes.delete(name); }}}},
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value)
    },
    showError(error, source) { node('error').textContent = error.message; node('error').dataset.source = source; },
    post() { assert.fail('Changing the theme must not mutate routing or account policy'); }
  });
  const from = source.indexOf('function renderTheme('), to = source.indexOf('function imageStatus(', from);
  assert.ok(from >= 0 && to > from);
  vm.runInContext(source.slice(from, to), context);
  const handler = source.indexOf("$('theme-toggle').addEventListener");
  vm.runInContext(source.slice(handler, source.indexOf("$('notifications').addEventListener", handler)), context);
  return {context, classes, node, storage, click: () => node('theme-toggle').handlers.click()};
}

test('profile Dark mode switch changes the workspace immediately without closing the menu or changing routing', () => {
  const f = themeFixture(); f.context.initializeTheme();
  assert.equal(f.node('theme-toggle').attributes['aria-checked'], 'true');
  f.click();
  assert.equal(f.classes.has('theme-light'), true);
  assert.equal(f.node('theme-toggle').attributes['aria-checked'], 'false');
  assert.equal(f.node('agent-profile').open, true);
  assert.equal(f.context.me.accepting, false);
  f.click();
  assert.equal(f.classes.has('theme-light'), false);
  assert.equal(f.node('theme-toggle').attributes['aria-checked'], 'true');
  const html = fs.readFileSync(path.join(__dirname, '../static/agent.html'), 'utf8');
  assert.match(html, /id="theme-toggle"[^>]+role="switch"/);
});

test('theme preference is restored in a fresh page for both Light and Dark', () => {
  const storage = new Map(), f = themeFixture(storage);
  f.context.initializeTheme(); f.click();
  const reloaded = themeFixture(storage); reloaded.context.initializeTheme();
  assert.equal(reloaded.classes.has('theme-light'), true);
  assert.equal(reloaded.node('theme-toggle').attributes['aria-checked'], 'false');
  reloaded.click();
  const next = themeFixture(storage); next.context.initializeTheme();
  assert.equal(next.classes.has('theme-light'), false);
});

test('switching signed-in agents restores only their own theme and ignores the legacy shared preference', async () => {
  const storage = new Map([['chat-platform-theme', 'light']]), f = themeFixture(storage);
  f.context.epoch = 0;
  f.context.resetSession = () => { f.context.epoch++; };
  f.context.renderProfile = () => {};
  f.context.restoreView = () => {};
  const from = source.indexOf('async function enter()'), to = source.indexOf("$('login-form').addEventListener", from);
  assert.ok(from >= 0 && to > from);
  vm.runInContext(source.slice(from, to), f.context);
  const login = async id => {
    f.context.request = async () => ({json: async () => ({id, role: 'agent'})});
    await f.context.enter();
  };
  await login('agent-1');
  assert.equal(f.classes.has('theme-light'), false);
  f.click();
  assert.equal(f.classes.has('theme-light'), true);
  await login('agent-2');
  assert.equal(f.classes.has('theme-light'), false);
  f.click(); f.click();
  await login('agent-1');
  assert.equal(f.classes.has('theme-light'), true);
  await login('agent-2');
  assert.equal(f.classes.has('theme-light'), false);
  const reloaded = themeFixture(storage);
  reloaded.context.initializeTheme();
  assert.equal(reloaded.classes.has('theme-light'), true);
});

test('an anonymous page does not load or save another agent theme', () => {
  const f = themeFixture(new Map([['chat-platform-theme:agent-1', 'light']]));
  f.context.me = null;
  f.context.localStorage.getItem = () => { assert.fail('Anonymous pages must not read agent preferences'); };
  f.context.initializeTheme();
  assert.equal(f.classes.has('theme-light'), false);
  f.click();
  assert.match(f.node('error').textContent, /Masuk sebagai agen/);
  assert.equal(f.storage.size, 1);
});

test('refresh restores the new agent theme when another tab changes the signed-in account', async () => {
  const f = themeFixture();
  f.context.initializeTheme(); f.click();
  const identity = {id: 'agent-2', accepting: false, group_catalog: [], visible_groups: []};
  Object.assign(f.context, {
    epoch: 1, routingRevision: 0, loading: false, again: false, cursor: -1,
    view: 'open', alertText: error => error.message,
    params: () => '', loadInbox: async () => ({items: []}),
    request: async path => ({json: async () => path === '/api/agent/me' ? {...identity} :
      path === '/api/agent/agents' ? [] : {cursor: 0, events: []}}),
    notify() {}, renderProfile() {}, options() {}, renderArchiveFilterLabels() {},
    renderTeam() {}, renderAcceptingAgents() {}, renderInbox() {}, loadMoreInbox() {}, async loadChat() {},
    ChatUI: {operationalAgents, connection: {}}
  });
  const from = source.indexOf('async function refresh()'), to = source.indexOf('function setView(', from);
  assert.ok(from >= 0 && to > from);
  vm.runInContext(source.slice(from, to), f.context);
  f.node('routing').disabled = true;
  await f.context.refresh();
  assert.equal(f.context.me.id, 'agent-2');
  assert.equal(f.node('routing').disabled, false);
  assert.equal(f.classes.has('theme-light'), false);
  identity.id = 'agent-1';
  await f.context.refresh();
  assert.equal(f.classes.has('theme-light'), true);
});

for (const state of ['confirmed', 'pending']) {
  test(`an old profile poll cannot overwrite ${state} routing state`, async () => {
    const f = themeFixture();
    let resolve;
    Object.assign(f.context, {
      epoch: 1, routingRevision: 0, loading: false, again: false, cursor: -1,
      view: 'open', alertText: error => error.message,
      params: () => '', loadInbox: async () => ({items: []}),
      request: async path => path === '/api/agent/me' ? new Promise(yes => { resolve = yes; }) :
        {json: async () => path === '/api/agent/agents' ? [] : {cursor: 0, events: []}},
      notify() {}, renderProfile() {}, options() {}, renderArchiveFilterLabels() {},
      renderTeam() {}, renderAcceptingAgents() {}, renderInbox() {}, loadMoreInbox() {}, async loadChat() {},
      ChatUI: {operationalAgents, connection: {}}
    });
    const from = source.indexOf('async function refresh()'), to = source.indexOf('function setView(', from);
    vm.runInContext(source.slice(from, to), f.context);
    const refresh = f.context.refresh();
    f.context.me.accepting = true;
    if (state === 'confirmed') f.context.routingRevision++;
    else f.node('routing').disabled = true;
    resolve({json: async () => ({id: 'agent-1', accepting: false, group_catalog: [], visible_groups: []})});
    await refresh;
    assert.equal(f.context.me.accepting, true);
  });
}

test('unavailable or invalid storage is reported, the current appearance still works, and unrelated errors survive a successful toggle', () => {
  const f = themeFixture();
  f.context.localStorage.getItem = () => { throw new Error('Storage blocked'); };
  f.context.initializeTheme();
  assert.match(f.node('error').textContent, /Tema tidak dapat dimuat.*Storage blocked/);
  f.context.localStorage.setItem = () => { throw new Error('Quota'); };
  f.click();
  assert.equal(f.classes.has('theme-light'), true);
  assert.match(f.node('error').textContent, /Tampilan sudah berubah.*tidak dapat disimpan.*Quota/);
  f.context.localStorage.setItem = () => {};
  f.click(); assert.equal(f.node('error').textContent, '');
  f.node('error').textContent = 'Pesan belum terkirim'; f.node('error').dataset.source = 'delivery';
  f.click(); assert.equal(f.node('error').textContent, 'Pesan belum terkirim');
  const invalid = themeFixture(new Map([['chat-platform-theme:agent-1', 'invalid']]));
  invalid.context.initializeTheme();
  assert.match(invalid.node('error').textContent, /Preferensi tersimpan tidak valid/);
  assert.equal(invalid.classes.has('theme-light'), false);
});
