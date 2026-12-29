const $ = id => document.getElementById(id);
let me = null, selected = null, activeChat = null, team = [];
let epoch = 0, detailTicket = 0, loading = false, again = false, messageSending = false;
let imageSending = false, transferSending = false, actionSending = false, transferContext = null;
let imagePickerContext = null, queuedSend = null;
let selectedImage = null, imageVersion = 0, imageValidating = false;
let viewedThread = null;
let detailLoad = null;
let view = 'open', privateMode = false, cursor = -1, notificationChat = null;
let inboxLimit = 30, inboxCount = 0, inboxTotal = 0, inboxQuery = '';
let inboxSnapshot = null;
let reportInboxSnapshot = null;
let searchTimer, archiveSearchTimer, desktopNotification;
let archiveDates = {};
let reportArchive = null;
let archiveTagTicket = 0;
let serverClock = null;
let routingRevision = 0;
const archiveDisclosures = ['archive-add-filter', 'archive-date-filter', 'archive-agent-filter', 'archive-group-filter', 'archive-tag-filter'];
let closeContext = null, closeTicket = 0;
const unread = new Set();
const timeline = ChatUI.threadTimeline($('messages'), 'agent', async id =>
  (await request(`/api/agent/chats/${encodeURIComponent(selected)}/files/${encodeURIComponent(id)}`)).blob(),
  async (chatId, threadId) => (await request(
    `/api/agent/chats/${encodeURIComponent(chatId)}?thread_id=${encodeURIComponent(threadId)}`)).json(),
  error => showError(new Error(`Riwayat belum dapat dimuat: ${error.message}`), 'history'),
  id => `/api/agent/chats/${encodeURIComponent(selected)}/files/${encodeURIComponent(id)}`);
ChatUI.connection = {
  role: 'agent', request, changed: refresh, error: showError,
  current: () => ({
    streamPath: me ? '/api/agent/stream' : '',
    chatId: selected, threadId: activeChat?.thread.id, snapshot: activeChat,
    canCompose: ownsChat(), canRead: ownsChat(), privateMode
  })
};
// Tiga baris peringatan global bisa berisi instruksi yang sama; tampilkan sekali saja.
new MutationObserver(() => {
  const seen = new Set();
  for (const node of document.querySelectorAll('.global-alerts > p')) {
    const text = node.textContent.trim();
    node.style.display = text && seen.has(text) ? 'none' : '';
    if (text) seen.add(text);
  }
}).observe(document.querySelector('.global-alerts'), {subtree: true, childList: true, characterData: true});

async function request(path, options = {}) {
  const stamp = epoch;
  let response;
  for (let attempt = 0; ; attempt++) {
    response = await fetch(path, {...options, headers: {'X-Requested-With': 'chat-platform', ...options.headers}});
    // Penanda "safe" hanya dikirim bila server membatalkan transaksi sebelum ada perubahan tersimpan.
    if (response.status !== 503 || response.headers.get('X-Chat-Retry') !== 'safe' || attempt >= 3) break;
    await new Promise(resolve => setTimeout(resolve, 1000 * (attempt + 1)));
  }
  if (!response.ok && response.status !== 304) {
    let message = `Kesalahan HTTP ${response.status}`;
    try { message = (await response.json()).detail || message; } catch (_) {}
    if (response.status === 401 && stamp === epoch) {
      resetSession(); me = null; $('dashboard').hidden = true;
      $('session-loading').hidden = true; $('login').hidden = false;
    }
    const error = new Error(typeof message === 'string' ? message : 'Data tidak valid');
    error.status = response.status;
    throw error;
  }
  const serverTime = Date.parse(response.headers.get('Date'));
  if (stamp === epoch && Number.isFinite(serverTime)) serverClock = {now: serverTime, receivedAt: performance.now()};
  return response;
}
function showError(error, source = '') { $('error').textContent = alertText(error); $('error').dataset.source = source; }
// Gangguan jaringan/stream tampil sebagai satu instruksi sederhana bagi CS, bukan pesan teknis browser.
function alertText(error) {
  const message = String(error?.message || '');
  return error?.name === 'TypeError' ||
    /NetworkError|Failed to fetch|Load failed|network error|input stream|ERR_(?:NETWORK|INTERNET|CONNECTION)/i.test(message)
    ? 'Halaman perlu di refresh' : message;
}
function ownsChat() {
  return !['supervise', 'closed', 'reports'].includes(view) && !!me && !!activeChat && ['active', 'inactive'].includes(activeChat.status) &&
    activeChat.agent_id === me.id && activeChat.thread.id === activeChat.current_thread_id;
}
function canSuperviseNote() {
  return view === 'supervise' && !!me && !!activeChat && ['active', 'inactive'].includes(activeChat.status) &&
    !!activeChat.agent_id && activeChat.agent_id !== me.id && activeChat.thread.id === activeChat.current_thread_id;
}
function canTransferChat() {
  return ownsChat() || canSuperviseNote();
}
function renderProfile() {
  $('agent-name').textContent = me.name;
  ChatUI.avatar($('agent-avatar'), me.name, me.has_photo ? `/api/agent/agents/${encodeURIComponent(me.id)}/photo${me.photo_version ? '?v=' + me.photo_version : ''}` : null);
  $('routing').textContent = me.accepting ? 'Menerima chat' : 'Tidak menerima chat';
  $('routing').classList.toggle('accepting', !!me.accepting);
  $('routing').setAttribute('aria-pressed', String(!!me.accepting));
  $('profile-toggle').classList.toggle('accepting', !!me.accepting);
  $('profile-toggle').title = `${me.name} · ${$('routing').textContent}`;
  $('profile-toggle').setAttribute('aria-label', `Profil ${me.name} · ${$('routing').textContent}`);
  $('my-policy').textContent = `${me.role} · Akses: ${me.visible_groups.map(groupName).join(', ')}. Grup auto: ${me.groups.map(groupName).join(', ') || '-'}. Kapasitas: ${me.chat_limit}.`;
  $('workspace-notice').textContent = me.accepting ? 'Prototipe lokal · Menerima chat otomatis sesuai keanggotaan grup dan kapasitas.' : 'Prototipe lokal · Anda tidak menerima chat otomatis. Pelanggan tetap dapat meninggalkan pesan.';
}
function renderTheme(dark) {
  document.body.classList.toggle('theme-light', !dark);
  $('theme-toggle').setAttribute('aria-checked', String(dark));
  $('theme-toggle').title = dark ? 'Dark mode aktif. Klik untuk Light.' : 'Light mode aktif. Klik untuk Dark.';
}
function initializeTheme() {
  renderTheme(true);
  if (!me?.id) return;
  try {
    const saved = localStorage.getItem(`chat-platform-theme:${me.id}`);
    if (saved !== null && !['dark', 'light'].includes(saved)) throw new Error('Preferensi tersimpan tidak valid. Pilih ulang Dark mode.');
    renderTheme(saved !== 'light');
    if ($('error').dataset.source === 'theme') { $('error').textContent = ''; delete $('error').dataset.source; }
  } catch (error) {
    showError(new Error(`Tema tidak dapat dimuat: ${error.message}`), 'theme');
  }
}
function toggleTheme() {
  if (!me?.id) { showError(new Error('Masuk sebagai agen sebelum mengubah tema.'), 'theme'); return; }
  const dark = $('theme-toggle').getAttribute('aria-checked') !== 'true';
  renderTheme(dark);
  try {
    localStorage.setItem(`chat-platform-theme:${me.id}`, dark ? 'dark' : 'light');
    if ($('error').dataset.source === 'theme') { $('error').textContent = ''; delete $('error').dataset.source; }
  } catch (error) {
    showError(new Error(`Tampilan sudah berubah, tetapi pilihan tema tidak dapat disimpan: ${error.message}`), 'theme');
  }
}
function imageStatus(text = '', error = false) {
  $('agent-image-status').textContent = text;
  $('agent-image-status').className = `attachment-status ${error ? 'error' : 'muted'}`;
}
function clearImage(text = '', error = false) {
  imageVersion++;
  if (selectedImage) URL.revokeObjectURL(selectedImage.url);
  selectedImage = null; imageValidating = false; $('image').value = '';
  $('image-preview').removeAttribute('src');
  $('image-name').textContent = ''; $('image-name').title = ''; $('image-size').textContent = '';
  imageStatus(text, error);
}
async function selectAttachment(files, context = null) {
  if (!files.length) return;
  if (!ownsChat() || privateMode || imageSending || messageSending || imageValidating ||
      context && (context.epoch !== epoch || context.chatId !== selected || context.threadId !== activeChat.thread.id)) {
    showError(new Error('Lampiran tidak dapat digunakan: chat, kunjungan, mode, atau status pengiriman telah berubah. Pilih ulang pada balasan yang benar.'), 'attachment');
    $('image').value = '';
    return;
  }
  const unconfirmed = selectedImage?.failed;
  clearImage();
  const ticket = imageVersion, stamp = epoch, chatId = selected, threadId = activeChat.thread.id;
  let url = null;
  imageValidating = true; imageStatus('Memeriksa lampiran...'); renderComposer();
  try {
    if (files.length !== 1) throw new Error('Lampirkan satu file setiap pengiriman.');
    const file = files[0];
    url = await ChatUI.imagePreview(file);
    if (ticket !== imageVersion || stamp !== epoch || chatId !== selected ||
        threadId !== activeChat?.thread.id || !ownsChat() || privateMode) {
      URL.revokeObjectURL(url); url = null; return;
    }
    selectedImage = {file, url, chatId, threadId, failed: false};
    $('image-preview').hidden = !url;
    if (url) $('image-preview').src = url;
    url = null;
    $('image-name').textContent = file.name; $('image-name').title = file.name;
    $('image-size').textContent = file.size >= 1024 * 1024 ?
      `${(file.size / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.ceil(file.size / 1024))} KB`;
    if ($('error').dataset.source === 'attachment') { $('error').textContent = ''; delete $('error').dataset.source; }
    imageStatus(unconfirmed ? 'Kiriman sebelumnya belum terkonfirmasi; mengganti preview tidak membatalkan kiriman tersebut.' : '', !!unconfirmed);
  } catch (error) {
    if (url) URL.revokeObjectURL(url);
    if (ticket === imageVersion && stamp === epoch) imageStatus(error.message +
      (unconfirmed ? ' Kiriman sebelumnya belum terkonfirmasi; mengganti preview tidak membatalkan kiriman tersebut.' : ''), true);
  } finally {
    if (ticket === imageVersion) { imageValidating = false; $('image').value = ''; renderComposer(); }
  }
}
function renderComposer() {
  CannedResponses.sync();
  const own = ownsChat(), superviseNote = canSuperviseNote(), canCompose = own || superviseNote && privateMode;
  if ((!own || selectedImage && (selectedImage.chatId !== selected || selectedImage.threadId !== activeChat?.thread.id)) &&
      (selectedImage || imageValidating)) {
    clearImage();
    showError(new Error('Preview lampiran dibersihkan karena chat tidak dapat dibalas. Kiriman yang sudah dimulai mungkin telah diterima.'), 'attachment');
  }
  const busy = messageSending || imageSending || imageValidating, file = selectedImage?.file;
  $('message-form').hidden = !canCompose;
  $('image-form').hidden = !own || privateMode || !file;
  $('message').required = !file;
  $('message-form').setAttribute('aria-busy', String(busy));
  $('send').textContent = privateMode ? 'Simpan' : 'Send';
  const label = privateMode ? 'Simpan catatan internal' : selectedImage?.failed ? 'Coba kirim lampiran lagi; teks tetap sebagai draf' :
    file ? 'Kirim lampiran; teks tetap sebagai draf' : 'Kirim balasan ke pelanggan';
  $('send').setAttribute('aria-label', label);
  $('send').title = `${label} · Enter; Shift + Enter untuk baris baru`;
  // Pesan berikutnya boleh diantrekan saat teks sebelumnya masih dikirim; lampiran tetap menunggu.
  $('send').disabled = !canCompose || (file ? busy : imageSending || imageValidating) ||
    (!!file && file.size > 10 * 1024 * 1024) || (!file && !$('message').value.trim());
  $('attach-image').disabled = !own || busy || privateMode;
  $('cancel-image').disabled = messageSending || imageSending;
  const attachLabel = file ? 'Ganti lampiran' : 'Lampirkan gambar atau PDF';
  $('attach-image').setAttribute('aria-label', attachLabel);
  $('attach-image').title = `${attachLabel} · PNG, JPEG, WebP, PDF · maksimal 10 MB`;
  $('reply-mode').disabled = busy || superviseNote; $('note-mode').disabled = busy;
  for (const id of ['open-transfer', 'supervise-transfer', 'close', 'claim', 'takeover', 'supervise-takeover']) $(id).disabled = busy || actionSending || transferSending;
  $('confirm-close').disabled = busy || actionSending || transferSending;
}
function closeTransfer() {
  if ($('transfer-dialog').open && $('transfer-error').textContent) showError(new Error($('transfer-error').textContent));
  transferContext = null;
  if ($('transfer-dialog').open) $('transfer-dialog').close();
}
function groupName(id) { return me?.group_catalog.find(group => group.id === id)?.name || id; }
function groupIdentity(id, name = groupName(id), className = '') {
  const identity = ChatUI.element('span', `group-identity ${className}`.trim());
  const logo = me?.group_catalog.find(group => group.id === id)?.logo_url;
  if (logo) {
    const image = ChatUI.element('img', 'group-identity-logo');
    image.src = logo; image.alt = ''; image.setAttribute('aria-hidden', 'true');
    identity.append(image);
  }
  identity.append(ChatUI.element('span', '', name || id));
  return identity;
}
function clearChat() {
  ChatUI.connection.stopTyping?.();
  CannedResponses.clear();
  cancelCloseChat();
  closeTransfer(); $('composer-mode').open = false;
  $('supervise-actions').open = false; $('supervise-actions').hidden = true;
  detailTicket++; selected = null; activeChat = null; viewedThread = null;
  timeline.clear(); $('chat').hidden = true; $('empty').hidden = false;
  $('customer-details').hidden = true; $('details-empty').hidden = false;
  delete $('customer-local-time').dataset.timeZone;
  $('message').value = ''; clearImage(); $('chat-title').textContent = '';
  $('chat-info').textContent = ''; $('target').replaceChildren();
  $('dashboard').classList.remove('chat-selected', 'details-open');
  $('details-toggle').setAttribute('aria-expanded', 'false');
  $('thread-select').replaceChildren();
  $('technical-details').open = false;
  ChatUI.connection.update?.();
  $('visitor-details').open = true; $('prechat-details').open = true; $('page-details').open = false;
  $('customer-details').closest('.details-panel').scrollTop = 0;
  for (const id of ['detail-name', 'detail-login', 'detail-brand', 'detail-category', 'detail-owner', 'detail-created', 'detail-duration', 'detail-id', 'detail-customer', 'detail-thread']) $(id).textContent = '';
  for (const id of ['notice', 'ip', 'source', 'agent', 'page', 'referrer', 'first', 'last']) $(`visitor-${id}`).textContent = '';
}
function resetSession() {
  ChatUI.workspace?.clear();
  Team.clear();
  $('dashboard').classList.remove('team-open');
  Reports.leave();
  $('reports-panel').hidden = true; $('dashboard').classList.remove('reports-open');
  resetArchiveFilters();
  $('inbox-filters').open = false;
  Settings.clear(); $('nav-settings').hidden = true; $('nav-automate').hidden = true;
  if ($('nav-extension')) $('nav-extension').hidden = true;
  $('agent-profile').open = false; $('account-details').open = false;
  if ($('own-password-dialog')?.open) $('own-password-dialog').close();
  $('profile-toggle').classList.remove('accepting');
  $('profile-toggle').title = 'Profil dan status agen';
  $('profile-toggle').setAttribute('aria-label', 'Profil dan status agen');
  $('routing').disabled = false;
  epoch++; serverClock = null; clearChat(); team = []; cursor = -1; unread.clear(); notificationChat = null;
  $('accepting-agents').open = false; renderAcceptingAgents();
  $('chat-list').replaceChildren();
  $('my-policy').textContent = ''; $('agent-name').textContent = ''; $('agent-avatar').textContent = '';
  delete $('agent-avatar').dataset.avatarKey;
  $('notification-toast').hidden = true; $('search').value = ''; resetInbox(); view = 'open';
  $('brand').replaceChildren(new Option('Semua grup yang diizinkan', ''));
  $('owner').replaceChildren(new Option('Semua agen', ''), new Option('Saya', 'mine'));
  $('owner').value = 'mine';
  $('status-filter').value = '';
  updateQuickFilters();
  for (const name of ['open', 'queued', 'mine']) $(`count-${name}`).textContent = '0';
  $('archive-total').textContent = '';
  $('inbox-tabs').hidden = true;
  $('waiting-count').textContent = '0'; $('my-chats-count').textContent = '0';
  if (desktopNotification) desktopNotification.close();
  ChatUI.connection.disconnect?.();
}
function cancelCloseChat() {
  closeTicket++;
  const trigger = closeContext?.trigger;
  closeContext = null;
  if ($('close-dialog').open) $('close-dialog').close();
  if (trigger?.isConnected) trigger.focus();
}
async function openCloseChat(id, trigger) {
  const ticket = ++closeTicket, stamp = epoch;
  try {
    if (!me || !id || ['supervise', 'closed', 'reports'].includes(view) || messageSending || imageSending || imageValidating || actionSending || transferSending) {
      throw new Error('Tutup chat hanya tersedia pada chat milik sendiri setelah pengiriman selesai.');
    }
    // Chat terbuka sudah tervalidasi milik sendiri; server tetap memeriksa thread saat close.
    const data = id === selected && activeChat?.id === id && ownsChat() ? activeChat :
      await (await request(`/api/agent/chats/${encodeURIComponent(id)}`)).json();
    if (ticket !== closeTicket || stamp !== epoch || !me) return;
    if (data.agent_id !== me.id || !['active', 'inactive'].includes(data.status) ||
        data.thread.id !== data.current_thread_id) throw new Error('Chat bukan lagi kunjungan berjalan milik Anda.');
    closeContext = {chatId: id, threadId: data.thread.id, stamp, trigger};
    $('close-description').textContent = `Tutup percakapan dengan ${data.name}?`;
    $('close-tag-reminder').hidden = !data.tag_reminder || !!data.tags?.length;
    $('close-error').textContent = '';
    $('close-dialog').showModal();
    $('confirm-close').focus();
  } catch (error) { if (stamp === epoch) showError(error); }
}
async function confirmCloseChat() {
  if (actionSending) return;
  const context = closeContext, stamp = epoch;
  actionSending = true;
  renderComposer();
  try {
    if (!me || !context || context.stamp !== stamp || ['supervise', 'closed', 'reports'].includes(view) ||
        messageSending || imageSending || imageValidating || transferSending) throw new Error('Konfirmasi tutup chat sudah tidak berlaku.');
    await post(`/api/agent/chats/${encodeURIComponent(context.chatId)}/close`, {}, context.threadId);
    if (stamp === epoch && closeContext === context) {
      cancelCloseChat(); $('error').textContent = '';
      if (selected === context.chatId) clearChat();
      await refresh();
    }
  } catch (error) {
    if (stamp === epoch) {
      const message = `Tutup chat belum terkonfirmasi: ${error.message}`;
      if (closeContext === context && $('close-dialog').open) $('close-error').textContent = message;
      else showError(new Error(message));
    }
  } finally { actionSending = false; renderComposer(); }
}
function draftKey(id = selected, agentId = me.id, note = privateMode, threadId = activeChat?.thread.id) {
  if (!threadId) throw new Error('Thread belum tersedia untuk menyimpan draf.');
  return `chat-draft:${agentId}:${id}:${threadId}${note ? ':internal' : ''}`;
}
function readDraft() {
  try {
    const key = draftKey(), current = sessionStorage.getItem(key);
    if (current !== null) return current;
    if (activeChat.thread.sequence === 1) {
      const legacyKey = `chat-draft:${me.id}:${selected}${privateMode ? ':internal' : ''}`;
      const legacy = sessionStorage.getItem(legacyKey);
      if (legacy !== null) { sessionStorage.setItem(key, legacy); sessionStorage.removeItem(legacyKey); return legacy; }
    }
    return '';
  }
  catch (error) { showError(new Error(`Draf tidak dapat dibaca: ${error.message}`)); return ''; }
}
function saveDraft() {
  if (!me || !selected || !activeChat) return;
  try { sessionStorage.setItem(draftKey(), $('message').value); }
  catch (error) { showError(new Error(`Draf tidak dapat disimpan: ${error.message}`)); }
}
function setMode(note) {
  if (note && (selectedImage || imageValidating)) clearImage('Preview dibersihkan saat beralih ke catatan internal; kiriman server tidak dibatalkan.');
  privateMode = note;
  $('message-form').classList.toggle('internal-composer', note);
  for (const [id, active] of [['reply-mode', !note], ['note-mode', note]]) {
    $(id).classList.toggle('selected', active); $(id).setAttribute('aria-pressed', String(active));
  }
  $('note-hint').hidden = !note;
  $('composer-mode-label').textContent = note ? 'Note' : 'Message';
  $('compose-hint').textContent = note ? 'Hanya untuk agen. Enter menyimpan, Shift + Enter membuat baris baru.' : 'Ke pelanggan. Enter mengirim, Shift + Enter membuat baris baru.';
  $('message').placeholder = note ? 'Tulis catatan untuk tim...' : 'Tulis balasan untuk pelanggan... Ketik # untuk template.';
  renderComposer();
}
async function selectChat(id, thread = null) {
  clearChat(); selected = id; viewedThread = thread; unread.delete(id); setMode(false);
  $('dashboard').classList.add('chat-selected');
  markCards();
  const card = [...$('chat-list').querySelectorAll('.chat-card')].find(item =>
    item.dataset.chatId === id && (!thread || item.dataset.threadId === thread));
  $('chat-title').textContent = card?.dataset.customerName || 'Percakapan';
  $('customer-avatar').textContent = ChatUI.initials($('chat-title').textContent);
  $('chat-info').textContent = 'Memuat percakapan...';
  for (const name of ['claim', 'takeover', 'supervise-actions', 'close', 'message-form', 'chat-actions']) $(name).hidden = true;
  $('read-only').hidden = false; $('read-only').textContent = 'Memuat pesan...';
  $('empty').hidden = true; $('chat').hidden = false;
  await loadChat();
}
function markCards() {
  for (const button of $('chat-list').querySelectorAll('.chat-card')) {
    const active = button.dataset.chatId === selected && (!button.dataset.threadId || button.dataset.threadId === viewedThread);
    button.classList.toggle('selected', active);
    button.classList.toggle('unread', unread.has(button.dataset.chatId));
    button.firstElementChild.setAttribute('aria-pressed', String(active));
  }
}
function options(id, values, placeholder) {
  const select = $(id), old = select.value;
  const entries = [['', placeholder], ...values];
  if (JSON.stringify([...select.options].map(item => [item.value, item.text])) !== JSON.stringify(entries)) {
    select.replaceChildren(...entries.map(([value, name]) => new Option(name, value)));
    if (entries.some(([value]) => value === old)) select.value = old;
  }
}
function params() {
  const archived = view === 'closed';
  const archiveTag = $('archive-tag').value;
  return new URLSearchParams({view: archived ? 'closed' : 'open',
    brand: $(archived ? 'archive-group' : 'brand').value,
    scope: view === 'supervise' ? 'supervise' : '',
    owner: $(archived ? 'archive-owner' : 'owner').value, status: archived ? '' : $('status-filter').value,
    q: $(archived ? 'archive-search' : 'search').value,
    tag: archived && archiveTag.startsWith('tag:') ? archiveTag.slice(4) : '',
    offset: 0, limit: inboxLimit,
    ...(archived ? {...archiveDates, sort: $('archive-sort').value, archive_visits: true,
      ...(archiveTag === 'untagged' ? {untagged: true} : {}), ...(reportArchive || {})} : {})}).toString();
}
function resetInbox() {
  inboxLimit = 30; inboxCount = 0; inboxTotal = 0; inboxQuery = '';
  inboxSnapshot = null;
  reportInboxSnapshot = null;
  $('chat-list').replaceChildren();
  $('chat-list').scrollTop = 0;
  $('list-empty').hidden = true;
  $('page-info').textContent = 'Memuat percakapan...';
  $('archive-total').textContent = '';
}
async function loadInbox(query, stamp) {
  if (!me || epoch !== stamp || query !== params()) return null;
  const pageQuery = new URLSearchParams(query), limit = Number(pageQuery.get('limit')), agentId = me.id;
  if (view === 'closed' && reportArchive) {
    if (reportInboxSnapshot?.query === query && reportInboxSnapshot.agentId === agentId &&
        performance.now() - reportInboxSnapshot.at < 10000) {
      const currentCounts = await (await request('/api/agent/inbox?view=open&limit=1', {cache: 'no-store'})).json();
      if (me?.id !== agentId || epoch !== stamp || query !== params()) return null;
      return {...reportInboxSnapshot.data, counts: currentCounts.counts, unread_count: currentCounts.unread_count};
    }
    for (const key of ['view', 'scope', 'status', 'archive_visits']) pageQuery.delete(key);
    pageQuery.set('metric', pageQuery.get('report_metric')); pageQuery.delete('report_metric');
    pageQuery.delete('offset'); pageQuery.delete('limit');
    const current = () => me?.id === agentId && epoch === stamp && query === params();
    const [countsResponse, firstResponse] = await Promise.all([
      request('/api/agent/inbox?view=open&limit=1', {cache: 'no-store'}),
      request(`/api/agent/reports/visits?${pageQuery}&offset=0&limit=100`, {cache: 'no-store'})
    ]);
    const inboxCounts = await countsResponse.json(), first = await firstResponse.json();
    const items = [...first.items];
    while (items.length < Math.min(limit, first.total)) {
      if (!current()) return null;
      const page = await (await request(`/api/agent/reports/visits?${pageQuery}&offset=${items.length}&limit=100&expected_revision=${first.revision}`,
        {cache: 'no-store'})).json();
      if (!page.items.length) throw new Error('Halaman hasil laporan tidak lengkap. Muat ulang Reports.');
      items.push(...page.items);
    }
    if (!current()) return null;
    const data = {...first, counts: inboxCounts.counts, unread_count: inboxCounts.unread_count,
      items: items.slice(0, limit)};
    reportInboxSnapshot = {query, agentId, at: performance.now(), data};
    return data;
  }
  pageQuery.delete('offset'); pageQuery.delete('limit');
  const key = pageQuery.toString();
  const cached = inboxSnapshot?.query === key && inboxSnapshot.agentId === agentId ? inboxSnapshot : null;
  const current = () => me?.id === agentId && epoch === stamp && query === params();
  if (!current()) return null;
  pageQuery.set('pagination', 'cursor'); pageQuery.set('limit', 30);
  const response = await request(`/api/agent/inbox?${pageQuery}`,
    {cache: 'no-store', headers: cached?.etag ? {'If-None-Match': cached.etag} : {}});
  if (!current()) return null;
  let data, etag, items, next;
  if (response.status === 304) {
    if (!cached) throw new Error('Inbox mengirim status tidak berubah tanpa data lokal. Muat ulang halaman.');
    ({data, etag, next} = cached); items = new Map(cached.items);
  } else {
    data = await response.json(); etag = response.headers.get('ETag');
    if (data.pagination !== 'cursor' || !etag) throw new Error('Protokol pagination inbox tidak lengkap. Muat ulang halaman.');
    if (view === 'closed' && data.archive_visits !== true) throw new Error('Server belum mendukung arsip per kunjungan. Muat ulang setelah pembaruan.');
    items = new Map(data.items.map(chat => [chat.thread_id || chat.id, chat])); next = data.next_page_id;
  }
  while (items.size < limit && next) {
    if (!current()) return null;
    pageQuery.set('page_id', next);
    const page = await (await request(`/api/agent/inbox?${pageQuery}`, {cache: 'no-store'})).json();
    if (page.pagination !== 'cursor') throw new Error('Halaman inbox tidak memakai pagination cursor.');
    if (view === 'closed' && page.archive_visits !== true) throw new Error('Server belum mendukung arsip per kunjungan. Muat ulang setelah pembaruan.');
    for (const chat of page.items) items.set(chat.thread_id || chat.id, chat);
    if (page.revision !== data.revision) etag = '';
    if (page.next_page_id === next) throw new Error('Penanda halaman inbox tidak bergerak.');
    next = page.next_page_id;
  }
  if (!current()) return null;
  inboxSnapshot = {query: key, agentId, data, etag, items, next};
  return {...data, items: [...items.values()].slice(0, limit), offset: 0};
}
function loadMoreInbox() {
  const list = $('chat-list');
  if (!me || loading || !inboxCount || inboxCount >= inboxTotal || inboxQuery !== params() ||
      !list.clientHeight || list.scrollHeight - list.scrollTop - list.clientHeight > 120) return;
  if (view !== 'closed' && ![...list.querySelectorAll('.inbox-section')].some(section => section.open)) return;
  inboxLimit = inboxCount + 30;
  $('page-info').textContent = 'Memuat percakapan...';
  refresh();
}
function resetArchiveFilters() {
  clearTimeout(archiveSearchTimer);
  archiveTagTicket++;
  reportArchive = null;
  archiveDates = {};
  for (const id of ['archive-search', 'archive-group', 'archive-owner', 'archive-date-preset', 'archive-date-from', 'archive-date-to']) $(id).value = '';
  $('archive-tag').replaceChildren(new Option('All tags', ''), new Option('Not tagged', 'untagged'));
  $('archive-tag').value = ''; $('archive-tag-status').textContent = '';
  $('archive-sort').value = 'newest'; $('archive-custom-dates').hidden = true; $('archive-date-error').textContent = '';
  for (const kind of ['date', 'agent', 'group', 'tag']) {
    $(`archive-${kind}-filter`).hidden = true;
    $(`archive-${kind}-label`).textContent = {date: 'Date', agent: 'Agent', group: 'Group', tag: 'Tag'}[kind];
    $(`archive-add-${kind}`).disabled = false;
  }
  for (const id of archiveDisclosures) $(id).open = false;
}
function archiveFilterChanged() {
  clearTimeout(archiveSearchTimer);
  renderArchiveFilterLabels();
  resetInbox(); clearChat(); refresh();
}
function renderArchiveFilterLabels() {
  for (const [id, kind, label] of [['archive-owner', 'agent', 'Agent'], ['archive-group', 'group', 'Group']]) {
    $(`archive-${kind}-label`).textContent = $(id).value ? `${label}: ${$(id).selectedOptions[0].textContent}` : label;
  }
  const value = $('archive-tag').value;
  $('archive-tag-label').textContent = value === 'untagged' ? 'Tag: Not tagged' :
    value.startsWith('tag:') ? `Tag: ${$('archive-tag').selectedOptions[0]?.textContent || value.slice(4)}` : 'Tag';
}
function selectArchiveTag(tag) {
  const select = $('archive-tag'), value = tag ? `tag:${tag}` : '';
  if (tag && ![...select.options].some(option => option.value === value)) select.append(new Option(tag, value));
  select.value = value;
}
async function loadArchiveTags() {
  const ticket = ++archiveTagTicket, stamp = epoch, agentId = me?.id;
  const current = () => ticket === archiveTagTicket && stamp === epoch && me?.id === agentId &&
    view === 'closed' && $('archive-tag-filter').open;
  $('archive-tag-status').textContent = 'Loading tags...';
  try {
    const data = await (await request('/api/agent/archive-tags', {cache: 'no-store'})).json();
    if (!current()) return;
    const select = $('archive-tag'), selected = select.value;
    const choices = data.items.map(item => new Option(item.name, `tag:${item.tag}`));
    if (selected.startsWith('tag:') && !choices.some(option => option.value === selected)) {
      choices.push(new Option(select.selectedOptions[0]?.textContent || selected.slice(4), selected));
    }
    select.replaceChildren(new Option('All tags', ''), new Option('Not tagged', 'untagged'), ...choices);
    select.value = selected;
    $('archive-tag-status').textContent = '';
    renderArchiveFilterLabels();
  } catch (error) {
    if (current()) $('archive-tag-status').textContent = `Daftar tag tidak dapat dimuat: ${error.message}. Buka ulang filter untuk mencoba lagi.`;
  }
}
function dateRange(preset, start = '', end = '') {
  let from = null, until = null;
  if (preset === 'custom') {
    if (!start || !end || start > end) throw new Error('Isi tanggal awal dan akhir yang valid; tanggal akhir tidak boleh sebelum tanggal awal.');
    from = new Date(`${start}T00:00:00`); until = new Date(`${end}T00:00:00`);
    until.setDate(until.getDate() + 1);
  } else if (preset) {
    if (!serverClock) throw new Error('Waktu server belum tersedia. Muat ulang halaman sebelum memilih periode tanggal.');
    const today = new Date(serverClock.now + performance.now() - serverClock.receivedAt);
    today.setHours(0, 0, 0, 0);
    from = new Date(today); until = new Date(today); until.setDate(until.getDate() + 1);
    if (preset === 'yesterday') { from.setDate(from.getDate() - 1); until = new Date(today); }
    if (preset === 'last7') from.setDate(from.getDate() - 6);
    if (preset === 'last30') from.setDate(from.getDate() - 29);
    if (preset === 'month') from.setDate(1);
    if (preset === 'lastmonth') { until = new Date(today.getFullYear(), today.getMonth(), 1); from = new Date(today.getFullYear(), today.getMonth() - 1, 1); }
  }
  return from ? {date_from: from.toISOString(), date_to: until.toISOString()} : {};
}
function applyArchiveDates() {
  const preset = $('archive-date-preset').value;
  $('archive-custom-dates').hidden = preset !== 'custom';
  $('archive-date-error').textContent = '';
  try {
    archiveDates = dateRange(preset, $('archive-date-from').value, $('archive-date-to').value);
    if (!preset && reportArchive) reportArchive = null;
    $('archive-date-label').textContent = preset === 'custom' ?
      `Date: ${$('archive-date-from').value} - ${$('archive-date-to').value}` :
      preset ? `Date: ${$('archive-date-preset').selectedOptions[0].textContent}` : 'Date';
    $('archive-date-filter').open = false;
    archiveFilterChanged();
  } catch (error) { $('archive-date-error').textContent = error.message; }
}
function renderUnreadCount(count) {
  ChatUI.workspace?.syncUnread?.(count);
  const badge = $('count-open');
  if (!Number.isSafeInteger(count) || count < 0) {
    badge.hidden = true;
    $('nav-open').setAttribute('aria-label', 'Chats · jumlah pesan belum dibaca belum tersedia');
    return;
  }
  badge.textContent = count > 99 ? '99+' : String(count);
  badge.hidden = count === 0;
  $('nav-open').setAttribute('aria-label', `Chats · ${count} pesan belum dibaca`);
}
function renderInbox(data) {
  renderUnreadCount(data.unread_count);
  for (const name of ['queued', 'mine']) $(`count-${name}`).textContent = data.counts[name];
  const reportLabel = reportArchive && view === 'closed' ?
    `kunjungan hasil laporan (${reportArchive.report_metric}${reportArchive.report_tag ? `: ${reportArchive.report_tag}` : ''}${reportArchive.hour != null ? `, ${String(reportArchive.hour).padStart(2, '0')}:00` : ''})` : 'chats';
  $('archive-total').textContent = `${data.total.toLocaleString('en-US')} ${reportLabel}`;
  $('waiting-chats').hidden = data.counts.queued === 0;
  $('inbox-tabs').hidden = view === 'closed' || view === 'supervise' ||
    data.counts.queued === 0 && $('owner').value === 'mine' && $('status-filter').value !== 'queued';
  $('waiting-count').textContent = data.counts.queued;
  $('my-chats-count').textContent = data.counts.mine;
  const waitingLabel = `Belum assign: ${data.counts.queued} chat menunggu agen. Lihat semua chat menunggu dalam akses akun, di luar filter saat ini.`;
  $('waiting-chats').title = waitingLabel; $('waiting-chats').setAttribute('aria-label', waitingLabel);
  const mineLabel = `My chats: ${data.counts.mine} chat milik Anda yang belum diarsipkan. Lihat tanpa pencarian atau filter tambahan.`;
  $('my-chats').title = mineLabel; $('my-chats').setAttribute('aria-label', mineLabel);
  updateQuickFilters();
  inboxCount = data.items.length; inboxTotal = data.total; inboxQuery = params();
  const progress = data.total ? `${inboxCount} dari ${data.total} percakapan` : '0 percakapan';
  if ($('page-info').textContent !== progress) $('page-info').textContent = progress;
  $('list-empty').hidden = data.items.length !== 0;
  const list = $('chat-list');
  const scrollTop = list.scrollTop;
  const existing = new Map([...list.querySelectorAll('.chat-card')].map(node => [node.dataset.chatKey || node.dataset.chatId, node]));
  const headings = new Map([...list.querySelectorAll('[data-section]')].map(node => [node.dataset.section, node]));
  const nodes = [];
  const groups = view === 'closed' ? [['closed', '', data.items]] : [
    ['mine', 'My chats', data.items.filter(chat => chat.status !== 'queued' && chat.agent_id === me.id)],
    ['other', view === 'supervise' ? 'Supervised chats' : $('status-filter').value === 'queued' ? 'Menunggu agen' : 'Chats lainnya',
      data.items.filter(chat => chat.status === 'queued' || chat.agent_id !== me.id)]
  ];
  if (view !== 'closed' && data.items.length) {
    const scope = headings.get('page') || ChatUI.element('p', 'inbox-page-scope sr-only', 'Pembagian percakapan yang sudah dimuat');
    scope.dataset.section = 'page';
    scope.title = 'Filter tetap berlaku. Gulir untuk memuat percakapan lainnya; urutan terbaru dipertahankan di dalam setiap bagian.';
    nodes.push(scope);
  }
  for (const [key, label, chats] of groups) {
    if (!chats.length) continue;
    if (view !== 'closed') {
      let section = headings.get(key);
      if (!section) {
        section = ChatUI.element('details', 'inbox-section');
        section.dataset.section = key; section.open = true;
        section.append(ChatUI.element('summary', 'inbox-section-heading'));
      }
      section.firstElementChild.textContent = `${label} (${chats.length})`;
      section.firstElementChild.title = 'Jumlah percakapan yang sudah dimuat, sesuai filter.';
      nodes.push(section);
    }
    for (const [index, chat] of chats.entries()) {
      const key = chat.thread_id ? JSON.stringify([chat.id, chat.thread_id]) : chat.id;
      let button = existing.get(key);
      if (!button) {
        button = ChatUI.element('div', 'chat-card');
        button.dataset.chatId = chat.id;
        button.dataset.chatKey = key;
        if (chat.thread_id) button.dataset.threadId = chat.thread_id;
        const select = ChatUI.element('button', 'chat-select');
        select.addEventListener('click', () => selectChat(button.dataset.chatId, button.dataset.threadId || null));
        const close = ChatUI.element('button', 'chat-card-close');
        close.type = 'button';
        close.setAttribute('aria-label', `Close and archive: ${chat.customer_name}`);
        close.title = 'Close and archive';
        const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        icon.setAttribute('viewBox', '0 0 24 24'); icon.setAttribute('aria-hidden', 'true');
        const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
        path.setAttribute('d', 'm6 6 12 12M18 6 6 18'); icon.append(path); close.append(icon);
        close.addEventListener('click', () => openCloseChat(chat.id, close));
        button.append(select, close);
      }
      const signature = JSON.stringify([view, chat]);
      button.dataset.customerName = chat.customer_name;
      if (button.dataset.content !== signature) {
        button.children[1].setAttribute('aria-label', `Close and archive: ${chat.customer_name}`);
        const avatar = ChatUI.element('span', 'avatar', ChatUI.initials(chat.customer_name));
        const content = ChatUI.element('span', 'chat-card-content');
        const title = ChatUI.element('span', 'chat-card-title');
        const timeValue = view === 'closed' ? chat.started_at || chat.created_at || chat.updated_at : chat.updated_at;
        const time = ChatUI.element('time', '', view === 'closed' ? ChatUI.date(timeValue) : ChatUI.time(timeValue));
        time.title = `${ChatUI.date(timeValue)} · ${ChatUI.time(timeValue)}`;
        title.append(ChatUI.element('strong', '', chat.customer_name), time);
        const meta = ChatUI.element('span', 'chat-card-meta sr-only');
        meta.append(ChatUI.element('span', `status-chip ${chat.status}`, ChatUI.statuses[chat.status]),
          ChatUI.element('span', '', chat.group_name));
        const owner = !chat.agent_id ? 'Menunggu agen' :
          chat.agent_id === me.id ? 'Ditangani Anda' : `Ditangani ${chat.agent_name || 'agen lain'}`;
        const displayedOwner = view === 'supervise' && chat.agent_id ?
          chat.agent_name || (chat.agent_id === me.id ? 'Anda' : 'agen lain') : owner;
        if (view === 'closed') content.append(title,
          ChatUI.element('span', 'archive-card-agent', `Agent: ${chat.agent_name || 'Belum ditugaskan'}`),
          ChatUI.element('span', 'chat-preview', chat.preview || 'Belum ada pesan.'),
          groupIdentity(chat.brand, chat.group_name, 'archive-card-group'));
        else content.append(title, groupIdentity(chat.brand, chat.group_name, 'chat-card-brand'), meta,
          ChatUI.element('span', 'chat-preview', chat.preview || 'Belum ada pesan.'),
          ChatUI.element('span', chat.status === 'queued' || view === 'supervise' ? 'chat-owner' : 'chat-owner sr-only', displayedOwner));
        button.title = `${chat.group_name} · ${ChatUI.statuses[chat.status]} · ${owner}`;
        button.firstElementChild.replaceChildren(avatar, content);
        button.dataset.content = signature;
      }
      const closable = !['supervise', 'closed', 'reports'].includes(view) && chat.agent_id === me.id && ['active', 'inactive'].includes(chat.status);
      button.classList.toggle('can-close', closable);
      button.children[1].hidden = !closable;
      button.children[1].disabled = messageSending || imageSending || imageValidating || actionSending || transferSending;
      if (view === 'closed') nodes.push(button);
      else {
        const section = nodes[nodes.length - 1];
        if (section.children[index + 1] !== button) {
          section.insertBefore(button, section.children[index + 1] || null);
        }
      }
    }
    if (view !== 'closed') {
      const section = nodes[nodes.length - 1], ids = new Set(chats.map(chat => chat.id));
      for (const card of [...section.querySelectorAll('.chat-card')]) if (!ids.has(card.dataset.chatId)) card.remove();
    }
  }
  const retained = new Set(nodes);
  for (const node of [...list.children]) if (!retained.has(node)) node.remove();
  nodes.forEach((node, index) => {
    if (list.children[index] !== node) list.insertBefore(node, list.children[index] || null);
  });
  list.scrollTop = scrollTop;
  markCards();
}
function renderAcceptingAgents(people = null) {
  const accepting = people?.filter(person => person.online && person.accepting && !person.suspended);
  const key = JSON.stringify(accepting ?? null), panel = $('accepting-agents');
  if (panel.dataset.rosterKey === key) return;
  panel.dataset.rosterKey = key;
  const avatars = $('accepting-avatars'), list = $('accepting-list');
  avatars.replaceChildren(); list.replaceChildren();
  if (people === null) {
    $('accepting-count').textContent = 'ACC —';
    $('accepting-hint').textContent = 'Status agen belum dapat dimuat. Menunggu sinkronisasi.';
    return;
  }
  $('accepting-count').textContent = `ACC ${accepting.length}`;
  $('accepting-hint').textContent = accepting.length
    ? 'Online dan ACC aktif. Pembagian chat tetap mengikuti grup dan kapasitas.'
    : 'Belum ada agen online dengan ACC aktif.';
  for (const [index, person] of accepting.entries()) {
    const photo = person.has_photo ? `/api/agent/agents/${encodeURIComponent(person.id)}/photo${person.photo_version ? '?v=' + person.photo_version : ''}` : null;
    if (index < 4) {
      const avatar = ChatUI.element('span', 'avatar small accepting-avatar');
      ChatUI.avatar(avatar, person.name, photo);
      avatars.append(avatar);
    }
    const row = ChatUI.element('li', 'accepting-person');
    const avatar = ChatUI.element('span', 'avatar small accepting-avatar');
    ChatUI.avatar(avatar, person.name, photo);
    const info = ChatUI.element('span', 'accepting-person-info');
    info.append(ChatUI.element('strong', '', person.name),
      ChatUI.element('span', 'muted', `${Team.roleLabel(person)} · ${person.active_chats}/${person.chat_limit} chat aktif`));
    row.append(avatar, info); list.append(row);
  }
}
function renderTeam() {
  renderAcceptingAgents(team);
  Team.render(team, me);
}
function chattingTime(seconds) {
  const total = Math.max(0, Math.floor(seconds)), hours = Math.floor(total / 3600);
  const minutes = Math.floor(total % 3600 / 60), rest = total % 60;
  return hours ? `${hours} h ${minutes} min` : minutes ? `${minutes} min ${rest} s` : `${rest} s`;
}
function renderChattingTime() {
  const node = $('detail-duration'), thread = activeChat?.thread;
  if (!thread) { node.textContent = ''; return; }
  // Jam server (header Date) dipakai agar jam PC agen yang meleset tidak mengubah durasi.
  const start = Date.parse(thread.created_at), end = thread.closed_at ? Date.parse(thread.closed_at) :
    serverClock ? serverClock.now + performance.now() - serverClock.receivedAt : Date.now();
  node.textContent = Number.isFinite(start) && Number.isFinite(end) ? chattingTime((end - start) / 1000) : 'Belum tersedia';
}
function renderCustomerLocalTime() {
  const node = $('customer-local-time'), zone = node.dataset.timeZone;
  node.textContent = '';
  if (!zone) return;
  if (!serverClock) { node.textContent = 'Jam lokal belum tersedia'; return; }
  try {
    const time = new Intl.DateTimeFormat('en-GB', {timeZone: zone, hour: '2-digit',
      minute: '2-digit', hourCycle: 'h23'}).format(serverClock.now + performance.now() - serverClock.receivedAt);
    node.textContent = `${time} waktu lokal`;
    node.title = zone;
  } catch (error) {
    if (!(error instanceof RangeError)) throw error;
    node.textContent = 'Zona waktu belum didukung browser';
    node.title = zone;
  }
}
function renderCustomerLocation(visitor) {
  const location = visitor?.geolocation, available = location?.status === 'available';
  const parts = available ? [...new Set([location.city, location.region, location.country].filter(Boolean))] : [];
  $('customer-location').textContent = parts.length ? parts.join(', ') : 'Lokasi IP belum tersedia';
  $('customer-location').title = 'Perkiraan berdasarkan IP koneksi pelanggan. Kota berbeda belum membuktikan VPN.';
  delete $('customer-local-time').dataset.timeZone;
  $('customer-local-time').title = '';
  if (available && location.timezone) $('customer-local-time').dataset.timeZone = location.timezone;
  renderCustomerLocalTime();
  const coordinates = available && Number.isFinite(location.latitude) && Math.abs(location.latitude) <= 90 &&
    Number.isFinite(location.longitude) && Math.abs(location.longitude) <= 180;
  $('customer-location-map').hidden = !coordinates;
  $('customer-location-attribution').hidden = !available || coordinates;
  if (coordinates) {
    const x = location.longitude + 180, y = 90 - location.latitude;
    $('customer-map-viewport').setAttribute('viewBox', `${x - 36} ${y - 18} 72 36`);
    $('customer-map-pin').setAttribute('transform', `translate(${x} ${y})`);
    $('customer-map-title').textContent = `Perkiraan lokasi IP: ${parts.join(', ')}`;
  }
}
function renderDetails(data, own) {
  $('details-empty').hidden = true; $('customer-details').hidden = false;
  $('detail-avatar').textContent = ChatUI.initials(data.name); $('detail-name').textContent = data.name;
  $('detail-status').textContent = data.handoff_pending ? 'Menunggu CS manusia' : ChatUI.statuses[data.status];
  $('detail-status').className = `status-chip ${data.status}`;
  for (const [id, value] of Object.entries({login: data.login_id || '-', category: data.category || '-',
    owner: data.agent_name || 'Belum ditugaskan', created: `${ChatUI.date(data.created_at)} · ${ChatUI.time(data.created_at)}`,
    id: data.id, customer: data.customer_id, thread: data.thread.id})) {
    $(`detail-${id}`).textContent = value;
  }
  $('detail-brand').replaceChildren(groupIdentity(data.group_id || data.brand, data.group_name));
  options('thread-select', data.threads.map(thread => [thread.id,
    `#${thread.sequence} · ${ChatUI.date(thread.created_at)} · ${thread.closed_at ? 'Ditutup' : 'Berlangsung'}`]), 'Kunjungan terbaru');
  $('thread-select').value = viewedThread || '';
  const visitor = data.visitor;
  renderCustomerLocation(visitor);
  $('visitor-notice').textContent = !visitor ? 'Belum ada pengamatan pelanggan untuk chat lama ini. IP tidak ditebak dari koneksi agen.' :
    visitor.ip_scope === 'loopback' ? 'Uji lokal: ini alamat loopback, bukan IP publik pelanggan. Tidak diteruskan ke reset bot.' :
    !visitor.bot_ip ? 'IP nonpublik tidak diteruskan ke reset bot.' : 'IP bukan bukti identitas atau izin reset.';
  const observed = value => value ? `${ChatUI.date(value)} · ${ChatUI.time(value)}` : 'Belum tersedia';
  for (const [id, value] of Object.entries({
    ip: visitor?.ip, source: visitor ? `${visitor.ip_source === 'cloudflare_tunnel' ? 'Cloudflare Tunnel tervalidasi' : 'Koneksi server langsung'} · ${visitor.bot_ip ? 'kandidat IP publik; adapter bot belum aktif' : 'tidak layak untuk reset bot'}` : null,
    agent: visitor?.user_agent, page: visitor?.page_url, referrer: visitor?.referrer,
    first: observed(visitor?.first_seen_at), last: observed(visitor?.last_seen_at)
  })) $(`visitor-${id}`).textContent = value || 'Belum tersedia';
  const transferable = canTransferChat();
  const eligible = team.filter(person => person.id !== me.id && person.id !== data.agent_id && person.online && person.accepting && !person.suspended &&
    (person.role === 'admin' || person.groups.includes($('transfer-group')?.value || data.brand)) &&
    (data.status === 'inactive' || person.active_chats < person.chat_limit));
  if (transferContext && (!transferable || transferContext.chatId !== data.id ||
      transferContext.threadId !== data.thread.id || transferContext.ownerId !== data.agent_id)) closeTransfer();
  const search = $('transfer-search').value.trim().toLocaleLowerCase();
  const matches = eligible.filter(person => person.name.toLocaleLowerCase().includes(search));
  options('target', matches.map(person => [person.id, `${person.name} · ${Team.roleLabel(person)} · ${person.active_chats}/${person.chat_limit} chat aktif`]), 'Pilih agen tujuan');
  $('target').disabled = !transferable || transferSending;
  $('transfer-search').disabled = transferSending;
  $('transfer').disabled = !transferable || transferSending || (!$('target').value && !($('transfer-group')?.value && $('transfer-group').value !== data.brand));
  $('transfer-dialog').setAttribute('aria-busy', String(transferSending));
  $('transfer-cancel').title = transferSending ? 'Tutup dialog; transfer yang berjalan tidak dibatalkan' : 'Tutup dialog transfer';
  $('transfer-hint').textContent = !transferable ? 'Transfer tidak tersedia pada kunjungan ini.' :
    !eligible.length ? 'Belum ada agen tujuan yang memenuhi syarat.' :
      !matches.length ? 'Tidak ada agen sesuai pencarian.' : 'Hanya agen online dengan ACC aktif, akses grup dan kapasitas yang tersedia.';
}
async function loadChat() {
  if (!me || !selected) return;
  if (detailLoad?.ticket === detailTicket && detailLoad.id === selected &&
      detailLoad.thread === viewedThread && detailLoad.agentId === me.id) return detailLoad.promise;
  const flight = {id: selected, thread: viewedThread, agentId: me.id, ticket: ++detailTicket};
  detailLoad = flight;
  $('chat').setAttribute('aria-busy', 'true');
  flight.promise = loadChatDetail(flight, epoch);
  try { await flight.promise; }
  finally {
    if (detailLoad === flight) {
      detailLoad = null;
      $('chat').setAttribute('aria-busy', 'false');
    }
  }
}
async function loadChatDetail({id, thread, agentId, ticket}, stamp) {
  const contextCurrent = () => !!me && me.id === agentId && epoch === stamp &&
    selected === id && viewedThread === thread;
  const current = () => contextCurrent() && ticket === detailTicket;
  try {
    const data = await (await request(`/api/agent/chats/${encodeURIComponent(id)}${thread ? `?thread_id=${encodeURIComponent(thread)}` : ''}`)).json();
    if (!current()) return;
    if (data.id !== id) { await selectChat(data.id, thread ? data.thread.id : null); return; }
    const changed = activeChat?.thread.id !== data.thread.id;
    if (changed && activeChat) saveDraft();
    activeChat = data;
    if (changed) { clearImage(); timeline.clear(); }
    $('empty').hidden = true; $('chat').hidden = false;
    $('chat-title').textContent = data.name; $('customer-avatar').textContent = ChatUI.initials(data.name);
    $('chat-info').textContent = `${data.group_name} · Kunjungan #${data.thread.sequence} · ${data.handoff_pending ? 'Menunggu CS manusia' : ChatUI.statuses[data.status]} · ${data.agent_name || 'Belum ditugaskan'}`;
    const assigned = ['active', 'inactive'].includes(data.status), own = ownsChat();
    if (closeContext?.chatId === data.id && (!own || closeContext.threadId !== data.thread.id)) {
      cancelCloseChat();
      showError(new Error('Konfirmasi tutup dibatalkan karena kunjungan atau penanggung jawab chat berubah.'));
    }
    $('claim').hidden = ['supervise', 'closed', 'reports'].includes(view) || data.status !== 'queued';
    $('takeover').hidden = ['supervise', 'closed', 'reports'].includes(view) || !assigned ||
      data.agent_id === me.id || data.owner_online;
    $('supervise-actions').hidden = !canSuperviseNote();
    $('close').hidden = !own; $('message-form').hidden = !own;
    $('chat-actions').hidden = !own;
    $('read-only').hidden = own;
    $('read-only').textContent = view === 'closed' || data.status === 'closed' ? 'Arsip percakapan. Pesan baru tidak dapat dikirim dari Archives.' :
      view === 'supervise' ? `Supervise · ${data.agent_name || 'Agen sudah tidak menangani chat ini'} · Catatan hanya untuk agen.` :
      data.status === 'queued' ? 'Ambil chat untuk mulai membalas pelanggan.' : 'Percakapan sedang ditangani agen lain.';
    setMode(canSuperviseNote() || (changed ? false : privateMode));
    if (changed) $('message').value = readDraft();
    renderComposer();
    renderDetails(data, own);
    renderChattingTime();
    await timeline.render(data, contextCurrent);
    if (!current()) return;
    if (data.read_state?.unread_count === 0) { unread.delete(id); markCards(); }
    ChatUI.connection.update?.();
    ChatUI.workspace?.update(data, me, team);
  } catch (error) {
    if (current()) { clearChat(); showError(error); }
  }
}
function notify(events) {
  if (!events.length) return;
  const preferences = ChatUI.workspace?.notifications();
  const relevant = events.filter(item => preferences?.[item.category || (['message', 'file'].includes(item.kind) ? 'message' : 'activity')] !== false &&
    (item.chat_id !== selected || document.visibilityState !== 'visible' || !document.hasFocus() ||
      item.kind === 'whisper' && !$('whisper-panel')?.open));
  if (!relevant.length) return;
  for (const item of relevant) unread.add(item.chat_id);
  const latest = relevant[relevant.length - 1]; notificationChat = latest.chat_id;
  $('notification-text').textContent = `${relevant.length} aktivitas baru · ${latest.customer_name} · ${groupName(latest.brand)}`;
  $('notification-toast').hidden = false;
  ChatUI.workspace?.notify(relevant);
  if (preferences?.desktop !== false && 'Notification' in window && Notification.permission === 'granted' && document.visibilityState !== 'visible') {
    try {
      if (desktopNotification) desktopNotification.close();
      desktopNotification = new Notification(`Aktivitas chat baru · ${groupName(latest.brand)}`,
        {body: 'Buka workspace untuk memeriksa chat menunggu atau pesan pelanggan.', tag: 'backup-chat'});
      desktopNotification.onclick = () => { window.focus(); openNotification(); };
    } catch (error) { showError(new Error(`Notifikasi desktop gagal: ${error.message}`)); }
  }
  markCards();
}
async function refresh() {
  if (!me) return;
  if (loading) { again = true; return; }
  loading = true;
  $('chat-list').setAttribute('aria-busy', 'true');
  const stamp = epoch, profileRevision = routingRevision;
  try {
    // Semua request memakai sesi yang sama; dijalankan paralel agar menu hanya menunggu satu
    // perjalanan jaringan (±200 ms lewat Cloudflare), bukan 2–3 secara berurutan.
    const query = params(), inboxVisible = ['open', 'closed', 'supervise'].includes(view);
    ChatUI.workspace?.profile(me);
    const [identity, inbox, agents, updates] = await Promise.all([
      request('/api/agent/me').then(response => response.json()),
      inboxVisible ? loadInbox(query, stamp) :
        request('/api/agent/inbox?view=open&limit=1', {cache: 'no-store'}).then(response => response.json()),
      request('/api/agent/agents').then(response => response.json()),
      request(`/api/agent/updates?after=${cursor}`).then(response => response.json()),
      loadChat()
    ]);
    if (!me || epoch !== stamp) return;
    const changedAgent = me.id !== identity.id;
    if (!changedAgent && (profileRevision !== routingRevision || $('routing').disabled)) identity.accepting = me.accepting;
    me = identity;
    if (changedAgent) { $('routing').disabled = false; initializeTheme(); ChatUI.workspace?.profile(me); }
    team = ChatUI.operationalAgents(agents); cursor = updates.cursor; notify(updates.events);
    $('sync-error').textContent = '';
    renderProfile();
    if ($('transfer-group')) options('transfer-group', me.group_catalog.map(group => [group.id, group.name]), 'Grup saat ini');
    options('brand', me.visible_groups.map(id => [id, groupName(id)]), 'Semua grup yang diizinkan');
    options('owner', [['mine', 'Saya'], ...team.map(person => [person.id, person.name])], 'Semua agen');
    options('archive-group', me.visible_groups.map(id => [id, groupName(id)]), 'All groups');
    options('archive-owner', [['mine', 'Saya'], ...team.map(person => [person.id, person.name])], 'All agents');
    renderArchiveFilterLabels();
    renderTeam();
    if (inboxVisible && query === params() && inbox) {
      for (const chat of inbox.items) {
        if (typeof chat.unread_count === 'number') {
          if (chat.unread_count) unread.add(chat.id); else unread.delete(chat.id);
        }
      }
      renderInbox(inbox);
    } else if (inboxVisible) again = true;
    else if (inbox) renderUnreadCount(inbox.unread_count);
    if (activeChat) {
      renderDetails(activeChat, ownsChat());
      ChatUI.workspace?.update(activeChat, me, team);
    }
    ChatUI.connection.update?.();
  } catch (error) {
    if (me && epoch === stamp) {
      renderAcceptingAgents();
      $('sync-error').textContent = alertText(error);
      $('page-info').textContent = 'Daftar belum dapat dimuat. Akan dicoba lagi.';
    }
  }
  finally {
    loading = false;
    $('chat-list').setAttribute('aria-busy', 'false');
    if (again) { again = false; refresh(); }
    else loadMoreInbox();
  }
}
function rememberView(next, page = '') {
  try {
    history.replaceState(history.state, '', `#${next}${page ? '/' + page : ''}`);
  } catch (error) {
    if (error.name !== 'SecurityError') throw error;
    showError(new Error(`Menu aktif tidak dapat disimpan untuk reload: ${error.message}`), 'navigation');
  }
}
function restoreView() {
  let [next, page = '', ...extra] = location.hash.slice(1).split('/');
  if (!next) { setView('open'); return; }
  if (next === 'settings' && page === 'knowledge' && !extra.length && $('nav-extension')) next = 'extension';
  if (next === 'extension' && page === 'harness' && !extra.length) page = 'panels';
  if (!['open', 'supervise', 'closed', 'team', 'reports', 'settings', 'automate', 'extension'].includes(next) ||
      extra.length || page && !['settings', 'extension'].includes(next) ||
      next === 'extension' && (!$('nav-extension') || page && !['knowledge', 'api', 'ai', 'panels'].includes(page)) ||
      ['automate', 'extension'].includes(next) && me.role !== 'admin') {
    setView('open');
    showError(new Error('Menu pada alamat tidak tersedia untuk akun ini.'));
    return;
  }
  setView(next, '', page);
}
function setView(next, agentId = '', settingsPage = '') {
  if (next === 'extension' && !$('nav-extension')) { showError(new Error('Menu Extension tidak tersedia.')); return; }
  if (['automate', 'extension'].includes(next) && me.role !== 'admin') { showError(new Error('Hanya admin yang dapat mengubah pengaturan.')); return; }
  if (next !== 'closed' && reportArchive) reportArchive = null;
  Settings.leaveCanned();
  Settings.clearOffice();
  Settings.clearAI?.();
  Reports.leave();
  Team.leave();
  clearTimeout(archiveSearchTimer);
  view = next; rememberView(next); resetInbox(); clearChat();
  $('conversation-workspace').hidden = ['team', 'settings', 'automate', 'extension', 'reports'].includes(next); $('team-panel').hidden = next !== 'team';
  $('settings-panel').hidden = !['settings', 'extension'].includes(next);
  $('automate-panel').hidden = next !== 'automate'; $('dashboard').classList.toggle('automate-open', next === 'automate');
  $('dashboard').classList.toggle('archive-open', next === 'closed');
  $('dashboard').classList.toggle('reports-open', next === 'reports'); $('reports-panel').hidden = next !== 'reports';
  $('dashboard').classList.toggle('settings-open', ['settings', 'extension'].includes(next));
  $('dashboard').classList.toggle('team-open', next === 'team');
  $('archive-tools').hidden = next !== 'closed'; $('chats-heading').hidden = next === 'closed';
  $('empty-title').textContent = next === 'closed' ? 'Select a chat' : 'Percakapan dimulai di sini.';
  $('empty-description').textContent = next === 'closed' ? 'Pilih arsip di sebelah kiri untuk membaca riwayat percakapan.' : 'Pilih chat di sebelah kiri untuk melihat pesan dan membantu pelanggan.';
  $('empty-hint').textContent = next === 'closed' ? 'Gunakan pencarian dan filter untuk menemukan chat. Archives hanya-baca.' : 'Chat masuk otomatis ke AI yang menerima, lalu CS manusia yang menerima jika AI tidak tersedia.';
  for (const id of archiveDisclosures) $(id).open = false;
  $('workspace-title').textContent = next === 'reports' ? 'Reports' : next === 'automate' ? 'Automate' : next === 'extension' ? 'Extension' : next === 'settings' ? 'Pengaturan' : next === 'team' ? 'Team' : next === 'closed' ? 'Archives' : next === 'supervise' ? 'Supervised chats' : 'Chats';
  $('inbox-title').textContent = next === 'closed' ? 'Arsip percakapan' : next === 'supervise' ? 'Supervised chats' : 'Chats';
  $('inbox-filters').open = false;
  $('search-form').hidden = ['closed', 'team', 'settings', 'automate', 'extension', 'reports'].includes(next);
  $('quick-filters').hidden = ['closed', 'supervise'].includes(next);
  $('status-filter').disabled = next === 'closed';
  for (const name of ['open', 'supervise', 'closed', 'team', 'reports', 'settings', 'automate', 'extension']) {
    if (!$(`nav-${name}`)) continue;
    const current = name === next;
    $(`nav-${name}`).classList.toggle('selected', current);
    if (current) $(`nav-${name}`).setAttribute('aria-current', 'page');
    else $(`nav-${name}`).removeAttribute('aria-current');
  }
  if (next === 'team') Team.open(me, team, {
    policy: id => setView('settings', id), groups: () => setView('settings'), performance: id => setView('reports', id),
    createAgent: agent => request('/api/admin/agents', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(agent)
    }),
    refreshAgents: () => refresh(),
    createGroup: async group => {
      const result = await request('/api/admin/groups', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(group)
      }).then(response => response.json());
      await refresh(); return result;
    },
    updateGroup: async (id, group) => {
      await request(`/api/admin/groups/${encodeURIComponent(id)}/definition`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(group)
      });
      await refresh();
    },
    deleteGroup: async id => {
      await request(`/api/admin/groups/${encodeURIComponent(id)}`, {method: 'DELETE'});
      await refresh();
    },
    resetPassword: (id, password) => request(`/api/admin/agents/${encodeURIComponent(id)}/password`, {
      method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({password})
    }),
    resetLoginAttempts: id => request(`/api/admin/agents/${encodeURIComponent(id)}/login-attempts`, {
      method: 'DELETE'
    }).then(response => response.json()),
    updateProfile: async (id, profile) => {
      await request(`/api/admin/agents/${encodeURIComponent(id)}/profile`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(profile)
      });
      await refresh();
    },
    setStatus: async (id, status) => {
      await request(`/api/admin/agents/${encodeURIComponent(id)}/status`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({status})
      });
      if (id === me?.id && status === 'logged_out') {
        resetSession(); me = null; $('dashboard').hidden = true; $('login').hidden = false;
        $('login-notice').textContent = 'Sesi akun dicabut dari menu Team. Silakan login ulang.';
      } else await refresh();
    },
    setSuspended: async (id, suspended) => {
      const result = await request(`/api/admin/agents/${encodeURIComponent(id)}/suspension`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({suspended})
      });
      await refresh(); return result;
    },
    changeRole: async (id, role) => {
      await request(`/api/admin/agents/${encodeURIComponent(id)}/role`, {
        method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({role})
      });
      if (id === me?.id) {
        resetSession(); me = null; $('dashboard').hidden = true; $('login').hidden = false;
        $('login-notice').textContent = 'Role akun berubah. Silakan login ulang.';
      } else await refresh();
    }
  });
  if (next === 'reports') Reports.open(request, me, team, dateRange, agentId, openReportArchive).catch(showError);
  if (['settings', 'automate', 'extension'].includes(next)) Settings.open(request, me, own => {
    if (own) {
      resetSession(); me = null; $('dashboard').hidden = true; $('login').hidden = false;
      $('login-notice').textContent = 'Pengaturan akun disimpan. Sesi dicabut; silakan login ulang.';
    } else refresh();
  }, next === 'automate' ? 'canned-page' : next === 'extension' ? 'extension' : 'settings', agentId, {
    settings: page => rememberView(next === 'extension' ? 'extension' : 'settings', page),
    reports: (group, tag) => { setView('reports'); Reports.tagUsage(group, tag); },
    archives: (group, tag) => {
      setView('closed'); $('archive-group').value = group; selectArchiveTag(tag);
      $('archive-group-filter').hidden = false; $('archive-add-group').disabled = true;
      if (tag) { $('archive-tag-filter').hidden = false; $('archive-add-tag').disabled = true; }
      renderArchiveFilterLabels(); filterChanged();
    }
  }, settingsPage).catch(showError);
  refresh();
}
function openReportArchive(selection) {
  setView('closed');
  resetArchiveFilters();
  archiveDates = {date_from: selection.date_from, date_to: selection.date_to};
  $('archive-date-filter').hidden = false; $('archive-add-date').disabled = true;
  $('archive-date-label').textContent = `Date: ${selection.date_label}`;
  for (const [kind, field, value] of [['group', 'group', selection.brand], ['agent', 'owner', selection.owner]]) {
    $(`archive-${field}`).value = value;
    if (value) {
      $(`archive-${kind}-filter`).hidden = false;
      $(`archive-add-${kind}`).disabled = true;
    }
  }
  selectArchiveTag(selection.tag || '');
  if (selection.tag) { $('archive-tag-filter').hidden = false; $('archive-add-tag').disabled = true; }
  reportArchive = {report_metric: selection.metric, report_tag: selection.report_tag || '', tz: selection.tz};
  if (selection.hour != null) reportArchive.hour = selection.hour;
  archiveFilterChanged();
}
function filterChanged() { resetInbox(); clearChat(); updateQuickFilters(); refresh(); }
function updateQuickFilters() {
  const active = $('status-filter').value === 'queued' ? 'queued' : $('owner').value === 'mine' ? 'mine' : 'all';
  for (const name of ['all', 'queued', 'mine']) {
    $(`filter-${name}`).classList.toggle('selected', name === active);
    $(`filter-${name}`).setAttribute('aria-pressed', String(name === active));
  }
  for (const [id, name] of [['my-chats', 'mine'], ['waiting-chats', 'queued']]) {
    $(id).classList.toggle('selected', active === name);
    $(id).setAttribute('aria-pressed', String(active === name));
  }
}
async function post(path, body, threadId) {
  return request(path, {method: 'POST', headers: {'Content-Type': 'application/json',
    ...(threadId ? {'X-Chat-Thread': threadId} : {})}, body: JSON.stringify(body)});
}
async function action(button, suffix, body = {}) {
  if (actionSending) return;
  actionSending = true;
  const stamp = epoch, id = selected; button.disabled = true;
  const threadId = activeChat?.thread.id;
  renderComposer();
  try {
    if (!activeChat) throw new Error('Pilih kunjungan sebelum bertindak.');
    const supervisedTakeover = suffix === 'supervise-takeover';
    if (supervisedTakeover) {
      if (!canSuperviseNote()) throw new Error('Chat supervisi sudah berubah; muat ulang sebelum mengambil alih.');
      body = {owner_id: activeChat.agent_id};
    }
    await post(`/api/agent/chats/${encodeURIComponent(id)}/${suffix}`, body, threadId);
    if (me && epoch === stamp && selected === id && activeChat?.thread.id === threadId) {
      $('error').textContent = '';
      if (supervisedTakeover) { setView('open'); await selectChat(id); }
      else await refresh();
    }
  } catch (error) { if (epoch === stamp) showError(error); }
  finally {
    actionSending = false;
    if (epoch === stamp) {
      button.disabled = false;
      if (activeChat) renderDetails(activeChat, ownsChat());
      renderComposer();
    }
  }
}
async function enter() {
  resetSession(); const stamp = epoch;
  const identity = await (await request('/api/agent/me')).json();
  if (epoch !== stamp) return false;
  me = identity; initializeTheme(); renderProfile();
  $('nav-settings').hidden = false;
  $('nav-automate').hidden = me.role !== 'admin';
  if ($('nav-extension')) $('nav-extension').hidden = me.role !== 'admin';
  $('session-loading').hidden = true; $('login').hidden = true; $('dashboard').hidden = false; restoreView();
  return true;
}
async function restoreSession() {
  $('login').hidden = true; $('dashboard').hidden = true; $('session-loading').hidden = false;
  $('session-status').textContent = 'Memeriksa sesi...'; $('session-retry').hidden = true;
  $('error').textContent = '';
  try { await enter(); }
  catch (error) {
    if (error.status === 401) return;
    $('session-status').textContent = 'Sesi belum dapat diperiksa. Coba hubungkan kembali.';
    $('session-retry').hidden = false; showError(error);
  }
}
$('session-retry').addEventListener('click', restoreSession);
$('login-form').addEventListener('submit', async event => {
  event.preventDefault();
  if ($('login-submit').disabled) return;
  $('login-submit').disabled = true; $('login-submit').textContent = 'Sedang masuk...';
  $('login-form').setAttribute('aria-busy', 'true');
  $('name').readOnly = true; $('password').readOnly = true; $('error').textContent = '';
  try {
    await post('/api/agent/login', {name: $('name').value, password: $('password').value});
    if (await enter()) $('password').value = '';
  }
  catch (error) { showError(error); }
  finally {
    $('login-submit').disabled = false; $('login-submit').textContent = 'Masuk ke workspace';
    $('login-form').removeAttribute('aria-busy'); $('name').readOnly = false; $('password').readOnly = false;
  }
});
function clearOwnPassword() {
  $('own-password-form').reset();
  $('own-password-error').textContent = ''; $('own-password-done').textContent = '';
}
$('open-own-password').addEventListener('click', () => {
  clearOwnPassword(); $('agent-profile').open = false; $('own-password-dialog').showModal();
});
$('own-password-cancel').addEventListener('click', () => $('own-password-dialog').close());
$('own-password-dialog').addEventListener('close', clearOwnPassword);
$('own-password-form').addEventListener('submit', async event => {
  event.preventDefault();
  if ($('own-password-submit').disabled) return;
  const password = $('own-password-new').value;
  $('own-password-error').textContent = ''; $('own-password-done').textContent = '';
  if (password !== $('own-password-confirm').value) {
    $('own-password-error').textContent = 'Password baru dan ulangannya tidak sama.';
    return;
  }
  $('own-password-submit').disabled = true;
  try {
    await request('/api/agent/password', {method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({current_password: $('own-password-current').value, password})});
    $('own-password-form').reset();
    $('own-password-done').textContent = 'Password sudah diganti.';
  }
  catch (error) { $('own-password-error').textContent = error.message; }
  finally { $('own-password-submit').disabled = false; }
});
$('logout').addEventListener('click', async () => {
  try { await post('/api/agent/logout', {}); resetSession(); me = null; $('dashboard').hidden = true; $('login').hidden = false; }
  catch (error) { showError(error); }
});
$('routing').addEventListener('click', async () => {
  if (!me || $('routing').disabled) return;
  const stamp = epoch, agentId = me.id, accepting = !me.accepting;
  routingRevision++;
  $('routing').disabled = true;
  try {
    const confirmed = await (await post('/api/agent/routing', {accepting})).json();
    if (epoch !== stamp || me?.id !== agentId) return;
    if (confirmed?.accepting !== accepting) throw new Error('Perubahan penerimaan chat belum terkonfirmasi.');
    me.accepting = accepting; routingRevision++;
    $('error').textContent = '';
    renderProfile();
    ChatUI.workspace?.profile(me);
    $('routing').disabled = false;
    refresh();
  }
  catch (error) { if (epoch === stamp && me?.id === agentId) showError(error); }
  finally { if (epoch === stamp && me?.id === agentId) $('routing').disabled = false; }
});
for (const name of ['open', 'closed', 'team', 'reports', 'settings', 'automate', 'extension']) $(`nav-${name}`)?.addEventListener('click', () => {
  if (name === 'open') { $('owner').value = 'mine'; $('status-filter').value = ''; updateQuickFilters(); }
  if (name === 'closed') resetArchiveFilters();
  setView(name);
});
$('nav-supervise').addEventListener('click', () => {
  clearTimeout(searchTimer); $('search').value = ''; $('brand').value = ''; $('owner').value = ''; $('status-filter').value = '';
  updateQuickFilters(); setView('supervise');
});
for (const id of ['brand', 'owner', 'status-filter']) $(id).addEventListener('change', filterChanged);
for (const name of ['all', 'queued', 'mine']) $(`filter-${name}`).addEventListener('click', () => {
  $('owner').value = name === 'mine' ? 'mine' : ''; $('status-filter').value = name === 'queued' ? 'queued' : '';
  if (view === 'supervise') { updateQuickFilters(); setView('open'); } else filterChanged();
});
for (const [id, filter] of [['my-chats', 'mine'], ['waiting-chats', 'queued']]) $(id).addEventListener('click', () => {
  clearTimeout(searchTimer); $('search').value = ''; $('brand').value = '';
  $(`filter-${filter}`).click();
  $(id).focus();
});
$('search-form').addEventListener('submit', event => { event.preventDefault(); clearTimeout(searchTimer); filterChanged(); });
$('search').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(filterChanged, 250); });
$('archive-search').addEventListener('input', () => { clearTimeout(archiveSearchTimer); archiveSearchTimer = setTimeout(archiveFilterChanged, 250); });
$('archive-search').addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); archiveFilterChanged(); }
});
for (const kind of ['date', 'agent', 'group', 'tag']) {
  $(`archive-add-${kind}`).addEventListener('click', () => {
    for (const id of archiveDisclosures) $(id).open = false;
    $(`archive-${kind}-filter`).hidden = false; $(`archive-${kind}-filter`).open = true;
    $(`archive-add-${kind}`).disabled = true;
  });
  $(`archive-remove-${kind}`).addEventListener('click', () => {
    $(`archive-${kind}-filter`).hidden = true; $(`archive-${kind}-filter`).open = false;
    $(`archive-add-${kind}`).disabled = false;
    $(`archive-${kind}-label`).textContent = {date: 'Date', agent: 'Agent', group: 'Group', tag: 'Tag'}[kind];
    if (kind === 'date') {
      archiveDates = {}; $('archive-date-preset').value = ''; $('archive-custom-dates').hidden = true;
      if (reportArchive) reportArchive = null;
      $('archive-date-from').value = ''; $('archive-date-to').value = ''; $('archive-date-error').textContent = '';
    } else if (kind === 'tag') {
      archiveTagTicket++; $('archive-tag').value = ''; $('archive-tag-status').textContent = '';
    } else $(kind === 'agent' ? 'archive-owner' : 'archive-group').value = '';
    archiveFilterChanged();
  });
}
$('archive-tag-filter').addEventListener('toggle', () => {
  if ($('archive-tag-filter').open && me) loadArchiveTags();
  else archiveTagTicket++;
});
$('archive-tag').addEventListener('change', () => { $('archive-tag-filter').open = false; archiveFilterChanged(); });
for (const [id, kind] of [['archive-owner', 'agent'], ['archive-group', 'group']]) $(id).addEventListener('change', () => {
  $(`archive-${kind}-filter`).open = false; archiveFilterChanged();
});
$('archive-date-preset').addEventListener('change', () => {
  $('archive-custom-dates').hidden = $('archive-date-preset').value !== 'custom';
  $('archive-date-error').textContent = '';
  if ($('archive-date-preset').value !== 'custom') applyArchiveDates();
});
$('archive-apply-dates').addEventListener('click', applyArchiveDates);
$('archive-sort').addEventListener('change', archiveFilterChanged);
$('archive-reset').addEventListener('click', () => { resetArchiveFilters(); archiveFilterChanged(); });
$('chat-list').addEventListener('scroll', loadMoreInbox, {passive: true});
$('chat-list').addEventListener('toggle', loadMoreInbox, true);
$('target').addEventListener('change', () => { if (activeChat) renderDetails(activeChat, ownsChat()); });
$('transfer-group')?.addEventListener('change', () => { $('target').value = ''; if (activeChat) renderDetails(activeChat, ownsChat()); });
$('transfer-search').addEventListener('input', () => { if (activeChat) renderDetails(activeChat, ownsChat()); });
$('thread-select').addEventListener('change', () => { viewedThread = $('thread-select').value || null; loadChat(); });
$('back-to-inbox').addEventListener('click', clearChat);
$('details-toggle').addEventListener('click', () => {
  const open = $('dashboard').classList.toggle('details-open');
  $('details-toggle').setAttribute('aria-expanded', String(open));
});
$('details-close').addEventListener('click', () => {
  $('dashboard').classList.remove('details-open'); $('details-toggle').setAttribute('aria-expanded', 'false');
});
for (const suffix of ['claim', 'takeover']) $(suffix).addEventListener('click', () => {
  action($(suffix), suffix);
});
$('supervise-takeover').addEventListener('click', () => {
  $('supervise-actions').open = false;
  action($('supervise-takeover'), 'supervise-takeover');
});
$('close').addEventListener('click', () => openCloseChat(selected, $('close')));
$('confirm-close').addEventListener('click', confirmCloseChat);
$('cancel-close').addEventListener('click', cancelCloseChat);
$('close-dialog').addEventListener('cancel', event => { event.preventDefault(); cancelCloseChat(); });
function openTransfer() {
  try {
    if (!canTransferChat() || messageSending || imageSending || imageValidating || actionSending || transferSending) throw new Error('Transfer hanya tersedia pada chat aktif yang dapat diakses setelah pengiriman selesai.');
    $('transfer-search').value = ''; $('target').value = '';
    if ($('transfer-group')) $('transfer-group').value = '';
    if ($('transfer-note')) $('transfer-note').value = '';
    $('transfer-error').textContent = '';
    transferContext = {chatId: selected, threadId: activeChat.thread.id, ownerId: activeChat.agent_id,
      supervised: canSuperviseNote()};
    renderDetails(activeChat, ownsChat()); $('transfer-dialog').showModal();
  } catch (error) { showError(error); }
}
$('supervise-transfer').addEventListener('click', () => {
  $('supervise-actions').open = false;
  openTransfer();
});
$('open-transfer').addEventListener('click', openTransfer);
$('transfer-cancel').addEventListener('click', closeTransfer);
$('transfer-dialog').addEventListener('close', () => {
  transferContext = null;
  if (!$('chat').hidden) {
    if (!$('supervise-actions').hidden) $('supervise-actions').querySelector('summary').focus();
    else if (!$('chat-actions').hidden) $('open-transfer').focus();
  }
});
$('transfer-dialog').addEventListener('cancel', event => { event.preventDefault(); closeTransfer(); });
$('transfer-dialog').addEventListener('click', event => {
  const rect = $('transfer-dialog').getBoundingClientRect();
  if (event.target === $('transfer-dialog') && (event.clientX < rect.left || event.clientX > rect.right ||
      event.clientY < rect.top || event.clientY > rect.bottom)) closeTransfer();
});
$('transfer').addEventListener('click', async () => {
  if (transferSending) return;
  const context = transferContext, stamp = epoch, target = $('target').value;
  const group = $('transfer-group')?.value || activeChat?.brand, note = $('transfer-note')?.value || '';
  transferSending = true;
  try {
    if (!context || !canTransferChat() || selected !== context.chatId || activeChat.thread.id !== context.threadId ||
        activeChat.agent_id !== context.ownerId || context.supervised !== canSuperviseNote() ||
        (!target && group === activeChat.brand) || (target && ![...$('target').options].some(option => option.value === target))) {
      throw new Error('Chat berubah atau tujuan tidak tersedia; buka ulang dialog transfer.');
    }
    renderDetails(activeChat, ownsChat());
    renderComposer();
    await post(`/api/agent/chats/${encodeURIComponent(context.chatId)}/transfer`, {
      ...(context.supervised ? {owner_id: context.ownerId} : {}),
      ...(target ? {agent_id: target} : {}), ...(group !== activeChat.brand ? {group_id: group} : {}),
      ...(note.trim() ? {note: note.trim()} : {})
    }, context.threadId);
    if (me && epoch === stamp && selected === context.chatId && activeChat?.thread.id === context.threadId) {
      $('transfer-error').textContent = ''; closeTransfer(); $('error').textContent = ''; await refresh();
    }
  } catch (error) {
    if (epoch === stamp) {
      const message = `Transfer belum terkonfirmasi: ${error.message}`;
      if (transferContext === context && $('transfer-dialog').open) $('transfer-error').textContent = message;
      else showError(new Error(message));
    }
  } finally {
    transferSending = false;
    if (me && epoch === stamp && activeChat) renderDetails(activeChat, ownsChat());
    renderComposer();
  }
});
for (const [id, note] of [['reply-mode', false], ['note-mode', true]]) $(id).addEventListener('click', () => {
  if (!note && canSuperviseNote()) return;
  ChatUI.connection.stopTyping?.();
  saveDraft(); setMode(note); $('message').value = readDraft(); renderComposer(); $('composer-mode').open = false; $('message').focus();
});
$('message').addEventListener('input', () => { saveDraft(); renderComposer(); });
$('message-form').addEventListener('submit', async event => {
  event.preventDefault();
  if (messageSending && !imageSending && !imageValidating && !selectedImage && me && selected && $('message').value.trim()) {
    queuedSend = {chatId: selected, threadId: activeChat?.thread.id, note: privateMode, stamp: epoch};
    $('send').textContent = 'Antre…'; return;
  }
  if (messageSending || imageSending || imageValidating || !me || !selected) return;
  if (!privateMode && selectedImage) { await sendImage(); return; }
  const id = selected, agentId = me.id, stamp = epoch, note = privateMode, text = $('message').value;
  const threadId = activeChat?.thread.id;
  const controller = new AbortController();
  let pending, cleared = false, timeout, delivered = false;
  const sameThread = () => !!me && epoch === stamp && selected === id && activeChat?.thread.id === threadId;
  const current = () => sameThread() && privateMode === note;
  function updateDelivery(status, eventId) {
    if (pending && sameThread()) timeline.delivery({...pending, status, eventId});
  }
  messageSending = true; renderComposer();
  try {
    if (!ownsChat() && !(note && canSuperviseNote())) throw new Error('Pilih kunjungan aktif yang dapat Anda tangani sebelum mengirim.');
    if (!threadId) throw new Error('Pilih kunjungan sebelum mengirim pesan.');
    sessionStorage.setItem(draftKey(id, agentId, note, threadId), '');
    $('message').value = ''; cleared = true;
    renderComposer();
    timeout = setTimeout(() => controller.abort(), 30000);
    const result = await deliver((path, options) => request(path, {...options, signal: controller.signal}),
      `/api/agent/chats/${encodeURIComponent(id)}/messages${note ? '?private=true' : ''}`,
      JSON.stringify({text}), {'Content-Type': 'application/json', 'X-Chat-Thread': threadId}, `${agentId}:${threadId}`,
      'event_id', requestId => {
        pending = {chatId: id, threadId, requestId, content: text, private: note, retry() {
          if (!sameThread() || messageSending || imageSending || imageValidating ||
              (!ownsChat() && !(note && canSuperviseNote()))) return;
          if (privateMode !== note) {
            showError(new Error(`Pilih mode ${note ? 'Note' : 'Message'} sebelum mencoba ulang pesan ini.`)); return;
          }
          if (selectedImage) { showError(new Error('Batalkan lampiran sebelum mencoba ulang pesan ini.')); return; }
          if ($('message').value && $('message').value !== text) {
            showError(new Error('Simpan atau kirim draf baru sebelum mencoba ulang pesan ini.')); return;
          }
          $('message').value = text; saveDraft(); renderComposer(); $('message-form').requestSubmit();
        }};
        updateDelivery('sending');
      });
    if (!me || epoch !== stamp) return;
    updateDelivery('confirmed', result.event_id);
    delivered = true;
    if (sameThread()) $('error').textContent = '';
    refresh();
  } catch (error) {
    if (epoch === stamp) {
      updateDelivery('failed');
      let message = `Pengiriman belum terkonfirmasi: ${controller.signal.aborted ? 'Batas waktu kirim tercapai.' : error.message}`;
      if (cleared) {
        try {
          const key = draftKey(id, agentId, note, threadId);
          if (!sessionStorage.getItem(key)) sessionStorage.setItem(key, text);
        } catch (storageError) {
          message += ` Draf tidak dapat disimpan: ${storageError.message}`;
        }
        if (current() && !$('message').value) $('message').value = text;
      }
      showError(new Error(message));
    }
  }
  finally {
    clearTimeout(timeout); messageSending = false;
    const queued = queuedSend; queuedSend = null;
    renderComposer();
    if (queued && delivered && me && epoch === queued.stamp && selected === queued.chatId &&
        activeChat?.thread.id === queued.threadId && privateMode === queued.note && $('message').value.trim()) {
      $('message-form').requestSubmit();
    }
  }
});
async function sendImage() {
  if (messageSending || imageSending || imageValidating) return;
  const id = selected, stamp = epoch, image = selectedImage, file = image?.file;
  const threadId = activeChat?.thread.id, agentId = me?.id;
  const controller = new AbortController();
  let timeout;
  imageSending = true; renderComposer();
  try {
    if (!ownsChat() || privateMode) throw new Error('Lampiran hanya dapat dikirim sebagai balasan publik pada chat milik sendiri.');
    if (!threadId) throw new Error('Pilih kunjungan sebelum mengirim lampiran.');
    if (!file) throw new Error('Pilih lampiran terlebih dahulu.');
    if (image.chatId !== id || image.threadId !== threadId) throw new Error('Pilih lampiran pada kunjungan yang sedang dibalas.');
    if (file.size > 10 * 1024 * 1024) throw new Error('Lampiran terlalu besar (maksimal 10 MB)');
    imageStatus('Sedang mengirim lampiran...');
    timeout = setTimeout(() => controller.abort(), 30000);
    await deliver((path, options) => request(path, {...options, signal: controller.signal}),
      `/api/agent/chats/${encodeURIComponent(id)}/files`, file,
      {'Content-Type': 'application/octet-stream', 'X-Chat-Thread': threadId}, `${agentId}:${threadId}`);
    if (epoch !== stamp || selected !== id || activeChat?.thread.id !== threadId) return;
    if (selectedImage === image) clearImage('Lampiran terkirim.');
    $('error').textContent = ''; await refresh();
  } catch (error) {
    if (epoch === stamp) {
      const message = `Pengiriman lampiran belum terkonfirmasi. ${controller.signal.aborted ? 'Batas waktu kirim tercapai.' : error.message}`;
      if (selected === id && activeChat?.thread.id === threadId) {
        if (image && selectedImage === image) image.failed = true;
        imageStatus(`${message} Periksa lampiran atau coba kirim ulang file yang sama.`, true);
      }
      else showError(new Error(message));
    }
  } finally { clearTimeout(timeout); imageSending = false; renderComposer(); }
}
$('attach-image').addEventListener('click', () => {
  if (!ownsChat() || privateMode || imageSending || messageSending || imageValidating) {
    showError(new Error('Lampiran hanya tersedia pada balasan chat milik sendiri setelah pengiriman selesai.')); return;
  }
  imagePickerContext = {epoch, chatId: selected, threadId: activeChat.thread.id};
  $('image').click();
});
$('image').addEventListener('change', () => {
  const files = [...$('image').files], context = imagePickerContext;
  imagePickerContext = null;
  return selectAttachment(files, context);
});
$('cancel-image').addEventListener('click', () => {
  clearImage('Preview dibatalkan; kiriman server tidak dihapus.', !!selectedImage?.failed); renderComposer();
});
$('message').addEventListener('paste', event => {
  const files = [...(event.clipboardData?.files || [])];
  if (files.length) { event.preventDefault(); return selectAttachment(files); }
});
const composer = document.querySelector('.composer-area');
composer.addEventListener('dragover', event => {
  if (event.dataTransfer?.types.includes('Files')) {
    event.preventDefault();
    const allowed = ownsChat() && !privateMode && !messageSending && !imageSending && !imageValidating;
    event.dataTransfer.dropEffect = allowed ? 'copy' : 'none';
    composer.classList.toggle('dragging', allowed);
  }
});
composer.addEventListener('dragleave', event => {
  if (!composer.contains(event.relatedTarget)) composer.classList.remove('dragging');
});
composer.addEventListener('drop', event => {
  composer.classList.remove('dragging');
  if (!event.dataTransfer?.files.length) return;
  event.preventDefault();
  return selectAttachment([...event.dataTransfer.files]);
});
window.addEventListener('pagehide', () => clearImage());
document.addEventListener('click', event => {
  for (const id of ['composer-mode', 'agent-profile', 'inbox-filters', 'accepting-agents', ...archiveDisclosures]) {
    if (!$(id).contains(event.target) && !(archiveDisclosures.includes(id) && event.target.closest('.archive-filter-menu'))) $(id).open = false;
  }
});
document.addEventListener('keydown', event => {
  if (event.key !== 'Escape' || event.isComposing || event.defaultPrevented || event.repeat) return;
  if (shortcutsDialog?.open) { event.preventDefault(); shortcutsDialog.close(); return; }
  if ($('close-dialog').open) { event.preventDefault(); cancelCloseChat(); return; }
  if ($('transfer-dialog').open) { event.preventDefault(); closeTransfer(); return; }
  if (document.querySelector('dialog[open]')) return;
  for (const id of ['composer-mode', 'agent-profile', 'inbox-filters', 'accepting-agents', 'supervise-actions', 'tag-picker', ...archiveDisclosures]) {
    if ($(id).open) {
      $(id).open = false; $(id).querySelector('summary').focus(); event.preventDefault(); return;
    }
  }
  if (event.target?.tagName === 'SELECT') return;
  if (me && !$('dashboard').hidden && selected && ['open', 'supervise'].includes(view)) {
    event.preventDefault(); clearChat();
  }
});
// Shortcut mengikuti menu Keyboard shortcuts LiveChat; ⌥ (Option) di Mac = Alt di Windows.
const SHORTCUTS = [
  ['Search', ['⌘/Ctrl', 'K']], ['Display keyboard shortcuts', ['Shift', '/']],
  ['Previous chat', ['⌥/Alt', '↑']], ['Next chat', ['⌥/Alt', '↓']],
  ['Close chat', ['Ctrl', '⌥/Alt', 'Backspace']], ['Tag chat', ['Ctrl', '⌥/Alt', 'M']],
  ['Pick customer from the queue', ['Ctrl', '⌥/Alt', 'J']], ['Add filter in the archives', ['Ctrl', 'Shift', 'L']],
  ['Use canned response', ['#']], ['Upload file', ['Ctrl', '⌥/Alt', 'U']],
  ['Switch textarea mode', ['Ctrl', '⌥/Alt', 'P']], ['Focus on suggested response', ['Shift', 'Tab']]
];
let shortcutsDialog = null;
function showShortcuts() {
  if (!shortcutsDialog) {
    shortcutsDialog = ChatUI.element('dialog', 'transfer-dialog shortcuts-dialog');
    shortcutsDialog.setAttribute('aria-label', 'Keyboard shortcuts');
    const header = ChatUI.element('header'), close = ChatUI.element('button', 'agent-icon-button', '×');
    close.type = 'button'; close.setAttribute('aria-label', 'Tutup daftar shortcut');
    close.addEventListener('click', () => shortcutsDialog.close());
    header.append(ChatUI.element('h2', '', 'Keyboard shortcuts'), close);
    const list = ChatUI.element('dl', 'shortcuts-list');
    for (const [label, keys] of SHORTCUTS) {
      const row = ChatUI.element('div'), combo = ChatUI.element('dd');
      combo.append(...keys.map(key => ChatUI.element('kbd', '', key)));
      row.append(ChatUI.element('dt', '', label), combo); list.append(row);
    }
    shortcutsDialog.append(header, list);
    document.body.append(shortcutsDialog);
  }
  if (!shortcutsDialog.open) shortcutsDialog.showModal();
}
function visibleChatCards() {
  return [...$('chat-list').querySelectorAll('.chat-card')].filter(card => !card.closest('details:not([open])'));
}
async function pickQueuedCustomer() {
  if (view !== 'open' || actionSending) throw new Error('Ambil antrean hanya tersedia di Chats.');
  const query = new URLSearchParams({view: 'open', brand: '', scope: '', owner: '', status: 'queued', q: '', tag: '',
    sort: 'oldest', offset: 0, limit: 1});
  const next = (await (await request(`/api/agent/inbox?${query}`)).json()).items?.[0];
  if (!next) throw new Error('Tidak ada pelanggan di antrean.');
  await selectChat(next.id);
  if (selected === next.id && activeChat?.status === 'queued' && !$('claim').hidden) await action($('claim'), 'claim');
}
function handleShortcut(event) {
  const code = event.code, ctrlAlt = event.ctrlKey && event.altKey && !event.metaKey && !event.shiftKey;
  const typing = event.target instanceof HTMLElement && event.target.matches('input, textarea, select, [contenteditable]');
  if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && ['ArrowUp', 'ArrowDown'].includes(code)) {
    if (!['open', 'supervise', 'closed'].includes(view)) return false;
    const cards = visibleChatCards();
    if (!cards.length) return true;
    const index = cards.findIndex(card => card.dataset.chatId === selected &&
      (!card.dataset.threadId || card.dataset.threadId === viewedThread));
    const next = cards[index < 0 ? 0 : Math.min(cards.length - 1, Math.max(0, index + (code === 'ArrowDown' ? 1 : -1)))];
    if (next.dataset.chatId !== selected || (next.dataset.threadId || null) !== viewedThread) {
      next.scrollIntoView?.({block: 'nearest'});
      selectChat(next.dataset.chatId, next.dataset.threadId || null);
    }
    return true;
  }
  if (ctrlAlt && code === 'Backspace') { openCloseChat(selected, $('close')); return true; }
  if (ctrlAlt && code === 'KeyM') {
    if (!$('tag-picker') || $('tag-picker').hidden) throw new Error('Tag hanya tersedia pada chat yang dapat diberi tag.');
    $('tag-picker').open = true; return true;
  }
  if (ctrlAlt && code === 'KeyJ') { pickQueuedCustomer().catch(showError); return true; }
  if (ctrlAlt && code === 'KeyU') {
    if ($('message-form').hidden || $('attach-image').disabled) throw new Error('Upload file hanya tersedia pada balasan chat milik sendiri.');
    $('attach-image').click(); return true;
  }
  if (ctrlAlt && code === 'KeyP') {
    const target = $(privateMode ? 'reply-mode' : 'note-mode');
    if ($('message-form').hidden || target.disabled) return true;
    target.click(); $('message').focus(); return true;
  }
  if (event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey && code === 'KeyL' && view === 'closed') {
    $('archive-add-filter').open = true; $('archive-add-filter').querySelector('summary').focus(); return true;
  }
  if ((event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey && code === 'KeyK') {
    const search = $(view === 'closed' ? 'archive-search' : 'search');
    if (search && !search.closest('[hidden]')) { search.focus(); search.select(); }
    return true;
  }
  if (event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey && code === 'Slash' && !typing) {
    showShortcuts(); return true;
  }
  if (event.shiftKey && code === 'Tab' && event.target === $('message')) {
    const suggestion = $('suggested-responses')?.querySelector('button');
    if (!suggestion || $('suggested-responses').hidden) return false;
    suggestion.focus(); return true;
  }
  return false;
}
document.addEventListener('keydown', event => {
  if (!me || event.isComposing || event.repeat || event.defaultPrevented || $('dashboard').hidden ||
      document.querySelector('dialog[open]')) return;
  try { if (handleShortcut(event)) event.preventDefault(); }
  catch (error) { event.preventDefault(); showError(error); }
});
async function openNotification() {
  if (!notificationChat || !me) return;
  const id = notificationChat; $('search').value = ''; $('brand').value = ''; $('owner').value = ''; $('status-filter').value = '';
  updateQuickFilters();
  setView('open'); $('notification-toast').hidden = true; await selectChat(id);
}
$('notification-open').addEventListener('click', openNotification);
$('notification-dismiss').addEventListener('click', () => { $('notification-toast').hidden = true; });
$('theme-toggle').addEventListener('click', toggleTheme);
$('notifications').addEventListener('click', async () => {
  try {
    if (!('Notification' in window)) throw new Error('Notifikasi desktop tidak didukung. Pemberitahuan dalam aplikasi tetap tersedia.');
    const permission = await Notification.requestPermission();
    if (permission !== 'granted') throw new Error('Izin notifikasi desktop belum diberikan. Pemberitahuan dalam aplikasi tetap tersedia.');
    $('notifications').textContent = 'Notifikasi desktop aktif'; $('notification-settings-error').textContent = ''; $('error').textContent = '';
  } catch (error) { $('notification-settings-error').textContent = error.message; showError(error); }
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') refresh();
});
CannedResponses.init({
  request,
  current: () => ownsChat() && !privateMode && !messageSending && !imageSending && !imageValidating ? {
    key: `${epoch}:${selected}:${activeChat.thread.id}`, groupId: activeChat.brand, groupName: activeChat.group_name
  } : null,
  changed: () => { saveDraft(); renderComposer(); },
  error: error => showError(error, 'canned'),
  recovered: () => {
    if ($('error').dataset.source === 'canned') { $('error').textContent = ''; delete $('error').dataset.source; }
  }
});
ChatUI.workspace?.init({request, current: () => ({me, chat: activeChat, team}), changed: refresh, error: showError, activity: notify});
ChatUI.sendOnEnter($('message'), $('message-form'), $('send'));
initializeTheme();
restoreSession();
setInterval(() => { if (!ChatUI.connection.connected) refresh(); }, 3000);
setInterval(renderCustomerLocalTime, 30000);
setInterval(renderChattingTime, 1000);
