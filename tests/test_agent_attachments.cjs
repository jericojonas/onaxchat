const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../static/agent.js'), 'utf8');
const shared = fs.readFileSync(path.join(__dirname, '../static/chat-ui.js'), 'utf8');
function section(start, end) {
  const from = source.indexOf(start), to = source.indexOf(end, from);
  assert.ok(from >= 0 && to > from, `Missing source section: ${start}`);
  return source.slice(from, to);
}
function file(name = 'demo.png') {
  const blob = new Blob([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])]);
  blob.name = name;
  return blob;
}
function fixture() {
  const nodes = new Map(), events = new Map(), revoked = [], delivered = [];
  function node(id) {
    if (!nodes.has(id)) nodes.set(id, {
      value: '', textContent: '', files: [], dataset: {}, classList: {toggle() {}, remove() {}},
      setAttribute(name, value) { this[name] = value; },
      removeAttribute(name) { delete this[name]; },
      addEventListener(name, callback) { events.set(`${id}:${name}`, callback); },
      contains() { return false; }
    });
    return nodes.get(id);
  }
  const context = vm.createContext({
    selectedImage: null, imageVersion: 0, imageValidating: false,
    epoch: 1, selected: 'chat-1', activeChat: {agent_id: 'agent', thread: {id: 'thread-1'}},
    me: {id: 'agent'}, messageSending: false, imageSending: false, privateMode: false,
    actionSending: false, transferSending: false,
    CannedResponses: {sync() {}, clear() {}},
    $: node, document: {querySelector() { return node('composer'); }},
    window: {addEventListener(name, callback) { events.set(`window:${name}`, callback); }},
    URL: {revokeObjectURL(url) { revoked.push(url); }},
    ChatUI: {async imagePreview() { return 'blob:preview'; }},
    ownsChat() { return context.activeChat.agent_id === context.me.id; },
    canSuperviseNote() { return false; },
    AbortController, setTimeout, clearTimeout,
    request() {},
    async deliver(...args) { delivered.push(args); },
    async refresh() {}
  });
  vm.runInContext(section('function showError(', 'function ownsChat('), context);
  vm.runInContext(section('function imageStatus(', 'function closeTransfer('), context);
  vm.runInContext(section('async function sendImage()', "$('attach-image').addEventListener"), context);
  vm.runInContext(section("$('message').addEventListener('paste'", "document.addEventListener('click'"), context);
  node('message').value = 'Draf jangan terkirim sebagai caption';
  return {context, node, events, revoked, delivered};
}

test('shared preview checks actual headers, size and decode, and releases failed URLs', async () => {
  const created = [], revoked = [];
  let broken = false;
  const context = vm.createContext({
    Blob, Uint8Array, TextDecoder,
    URL: {
      createObjectURL(blob) { created.push(blob.type); return `blob:${created.length}`; },
      revokeObjectURL(url) { revoked.push(url); }
    },
    Image: class { async decode() { if (broken) throw new Error('Decode failed'); } }
  });
  vm.runInContext(`${shared}\nglobalThis.preview = ChatUI.imagePreview;`, context);
  for (const bytes of [
    [137, 80, 78, 71, 13, 10, 26, 10], [255, 216, 255],
    [82, 73, 70, 70, 0, 0, 0, 0, 87, 69, 66, 80]
  ]) await context.preview(new Blob([new Uint8Array(bytes)], {type: 'text/plain'}));
  assert.deepEqual(created, ['image/png', 'image/jpeg', 'image/webp']);
  await assert.rejects(context.preview(new Blob(['not an image'], {type: 'image/png'})), /PNG, JPEG, WebP, atau PDF/);
  const exactLimit = new Blob([file(), new Uint8Array(10 * 1024 * 1024 - file().size)]);
  await assert.rejects(context.preview(new Blob([exactLimit, 'x'])), /terlalu besar/);
  await context.preview(exactLimit);
  broken = true;
  await assert.rejects(context.preview(file()), /tidak dapat dibaca/);
  assert.deepEqual(revoked, ['blob:5']);
});

test('PDF preview validates its bytes and completeness without creating an inline document URL', async () => {
  const context = vm.createContext({
    Blob, Uint8Array, TextDecoder,
    URL: {createObjectURL() { assert.fail('PDF must not become an inline preview'); }}
  });
  vm.runInContext(`${shared}\nglobalThis.preview = ChatUI.imagePreview;`, context);
  assert.equal(await context.preview(new Blob(['%PDF-1.7\nsynthetic\n%%EOF\n'])), null);
  await assert.rejects(context.preview(new Blob(['%PDF-1.7\nbroken'])), /PDF tidak lengkap/);
});

test('customers may select video containers up to 10 MB without decoding them as images; agents may not', async () => {
  const context = vm.createContext({Blob, Uint8Array, TextDecoder,
    URL: {createObjectURL() { assert.fail('Video must not decode as an image'); }}});
  vm.runInContext(`${shared}\nglobalThis.preview = ChatUI.imagePreview;`, context);
  const mp4 = new Blob([new Uint8Array([0, 0, 0, 20]), 'ftypisom', new Uint8Array(4), 'isom']);
  const mov = new Blob([new Uint8Array([0, 0, 0, 20]), 'ftypqt  ', new Uint8Array(4), 'qt  ']);
  const webm = new Blob([new Uint8Array([26, 69, 223, 163, 135, 66, 130, 132]), 'webm']);
  for (const file of [mp4, mov, webm]) {
    assert.equal(await context.preview(file, {allowVideo: true}), null);
    await assert.rejects(context.preview(file), /Hanya gambar/);
  }
  const exact = new Blob([mp4, new Uint8Array(10 * 1024 * 1024 - mp4.size)]);
  assert.equal(await context.preview(exact, {allowVideo: true}), null);
  await assert.rejects(context.preview(new Blob([exact, 'x']), {allowVideo: true}), /maksimal 10 MB/);
  for (const body of ['not a video', '\x00\x00\xff\xffftypisom', '\x1a\x45\xdf\xa3matroska']) {
    await assert.rejects(context.preview(new Blob([body], {type: 'video/mp4'}), {allowVideo: true}), /yang didukung/);
  }
});

test('supervised chat offers notes only and disables public replies and attachments', () => {
  const f = fixture();
  f.context.view = 'supervise';
  f.context.activeChat = {agent_id: 'other', status: 'active', current_thread_id: 'thread-1', thread: {id: 'thread-1'}};
  f.context.privateMode = true;
  f.node('message').value = 'Catatan sintetis';
  vm.runInContext(section('function canSuperviseNote()', 'function renderProfile()'), f.context);
  f.context.renderComposer();
  assert.equal(f.node('message-form').hidden, false);
  assert.equal(f.node('send').disabled, false);
  assert.equal(f.node('reply-mode').disabled, true);
  assert.equal(f.node('attach-image').disabled, true);
  f.context.privateMode = false;
  f.context.renderComposer();
  assert.equal(f.node('message-form').hidden, true);
  assert.equal(f.node('send').disabled, true);
  f.context.activeChat.thread.id = 'old-thread';
  f.context.privateMode = true;
  f.context.renderComposer();
  assert.equal(f.node('message-form').hidden, true);
});

test('paste and drop prepare the same thumbnail without sending or consuming the text draft', async () => {
  for (const name of ['message:paste', 'composer:drop']) {
    const f = fixture(), image = file();
    let prevented = false;
    await f.events.get(name)({
      clipboardData: {files: [image]}, dataTransfer: {files: [image]},
      preventDefault() { prevented = true; }
    });

    assert.equal(prevented, true);
    assert.equal(f.context.selectedImage.file, image);
    assert.equal(f.node('image-preview').src, 'blob:preview');
    assert.equal(f.node('image-name').textContent, 'demo.png');
    assert.equal(f.node('image-size').textContent, '1 KB');
    assert.equal(f.node('message').value, 'Draf jangan terkirim sebagai caption');
    assert.equal(f.node('send').disabled, false);
    assert.equal(f.delivered.length, 0);
  }
  const f = fixture();
  f.events.get('message:paste')({clipboardData: {files: []}, preventDefault() { assert.fail('Text paste must remain native'); }});
  assert.equal(f.context.selectedImage, null);
});

test('late validation is released and cannot replace a new chat preview or release its busy state', async () => {
  const f = fixture(), resolvers = [];
  f.context.ChatUI.imagePreview = () => new Promise(resolve => resolvers.push(resolve));
  const old = f.context.selectAttachment([file('old.png')]);
  f.context.clearImage();
  f.context.selected = 'chat-2'; f.context.activeChat.thread.id = 'thread-2';
  const current = f.context.selectAttachment([file('new.png')]);
  resolvers[0]('blob:old'); await old;
  assert.equal(f.context.imageValidating, true);
  assert.deepEqual(f.revoked, ['blob:old']);
  resolvers[1]('blob:new'); await current;
  assert.equal(f.context.selectedImage.url, 'blob:new');
  assert.equal(f.context.selectedImage.threadId, 'thread-2');
});

test('read-only, internal notes and stale file-picker contexts reject attachment selection', async () => {
  for (const mode of ['readonly', 'private', 'stale']) {
    const f = fixture();
    f.context.ChatUI.imagePreview = () => { assert.fail('Forbidden selection must not decode'); };
    if (mode === 'readonly') f.context.activeChat.agent_id = 'another-agent';
    if (mode === 'private') f.context.privateMode = true;
    await f.context.selectAttachment([file()], mode === 'stale' ? {epoch: 0, chatId: 'chat-1', threadId: 'thread-1'} : null);
    assert.equal(f.context.selectedImage, null);
    assert.match(f.node('error').textContent, /Lampiran tidak dapat digunakan/);
  }
});

test('a valid preview clears only its own stale-picker warning, not an unrelated delivery failure', async () => {
  for (const unrelated of [false, true]) {
    const f = fixture();
    await f.context.selectAttachment([file()], {epoch: 0, chatId: 'chat-1', threadId: 'thread-1'});
    assert.match(f.node('error').textContent, /Lampiran tidak dapat digunakan/);
    if (unrelated) f.context.showError(new Error('Pesan belum terkonfirmasi'));
    await f.context.selectAttachment([file()]);
    assert.equal(f.node('error').textContent, unrelated ? 'Pesan belum terkonfirmasi' : '');
  }
});

test('invalid or multiple images are not sendable and retain an unconfirmed-delivery warning', async () => {
  for (const multiple of [false, true]) {
    const f = fixture();
    await f.context.selectAttachment([file()]);
    f.context.selectedImage.failed = true;
    f.context.ChatUI.imagePreview = async () => { throw new Error('File tidak valid'); };
    await f.context.selectAttachment(multiple ? [file(), file()] : [file()]);
    assert.equal(f.context.selectedImage, null);
    assert.equal(f.node('send').disabled, false);
    assert.match(f.node('agent-image-status').textContent, /Kiriman sebelumnya belum terkonfirmasi/);
    assert.deepEqual(f.revoked, ['blob:preview']);
    f.node('message').value = ''; f.context.renderComposer();
    assert.equal(f.node('send').disabled, true);
  }
});

test('failed image delivery keeps its preview, retries the same file and leaves the text draft intact', async () => {
  const f = fixture(), image = file();
  await f.context.selectAttachment([image]);
  f.context.deliver = async (...args) => {
    f.delivered.push(args);
    if (f.delivered.length === 1) throw new Error('ACK hilang');
  };
  await f.context.sendImage();
  assert.equal(f.context.selectedImage.failed, true);
  assert.equal(f.node('image-preview').src, 'blob:preview');
  assert.match(f.node('agent-image-status').textContent, /belum terkonfirmasi/);
  await f.context.sendImage();
  assert.equal(f.context.selectedImage, null);
  assert.deepEqual(f.revoked, ['blob:preview']);
  assert.equal(f.delivered.length, 2);
  for (const [, url, payload, headers] of f.delivered) {
    assert.equal(url, '/api/agent/chats/chat-1/files');
    assert.equal(payload, image);
    assert.equal(headers['X-Chat-Thread'], 'thread-1');
  }
  assert.equal(f.node('message').value, 'Draf jangan terkirim sebagai caption');
});

test('an image send without a selected file surfaces the validation error without throwing again', async () => {
  const f = fixture();
  await f.context.sendImage();
  assert.match(f.node('agent-image-status').textContent, /Pilih lampiran terlebih dahulu/);
  assert.equal(f.context.imageSending, false);
  assert.equal(f.delivered.length, 0);
});
