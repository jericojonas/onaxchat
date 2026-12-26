const $ = id => document.getElementById(id);
const widgetId = decodeURIComponent(location.pathname.split('/').pop());
const directChat = document.body.dataset.chatPage === 'true';
const fixedGroup = document.body.dataset.chatGroup || '';
if (directChat) document.body.classList.add('widget-direct');
const identityKey = `backup-chat:${widgetId}`;
const popupKey = `backup-widget:${widgetId}`, readKey = `backup-widget-read:${widgetId}`;
let recoveryKey = identityKey;
let config = null;
let identity = null, loading = false, again = false, queuedPush = null, messageSending = false, revision = 0;
let popupOpen = false, readMarker = null, latestSnapshot = null, unreadCount = 0;
let minimizedScroll = null, revealNewest = false;
let startingVisit = false, viewedThread = null, viewedChat = null;
let selectedImage = null, imageValidating = false, imageSending = false, imageVersion = 0, composeAllowed = false;
let closeContext = null, closingChat = false;
let agentPhotoKey = '', agentPhotoUrl = null;
const timeline = ChatUI.threadTimeline($('messages'), 'customer', async id =>
  (await request(`${chatPath()}/files/${encodeURIComponent(id)}`)).blob(),
  async (chatId, threadId) => (await request(
    `/api/customer/chats/${encodeURIComponent(chatId)}?thread_id=${encodeURIComponent(threadId)}`)).json(),
  error => showError(new Error(`Riwayat belum dapat dimuat: ${error.message}`)));
ChatUI.connection = {
  role: 'customer', request, changed: refresh, error: showError,
  current: () => ({
    streamPath: identity ? `/api/customer/chats/${encodeURIComponent(identity.chat_id)}/stream` : '',
    chatId: identity?.chat_id, threadId: identity?.thread_id, snapshot: latestSnapshot,
    canCompose: composeAllowed, canRead: popupOpen && latestView() && !!identity, privateMode: false
  })
};

function launcherNotice() {
  const text = popupOpen ? '' : $('error').textContent || $('sync-error').textContent ||
    ($('attachment-status').dataset.state === 'error' ? $('attachment-status').textContent : '');
  if ($('launcher-status').textContent !== text) $('launcher-status').textContent = text;
}
function showError(error) { $('error').textContent = error.message; launcherNotice(); }
function latestView() { return !viewedChat && (!viewedThread || viewedThread === identity?.thread_id); }
function renderHeader(title, photo = null, brand = false) {
  $('widget-title').textContent = title;
  $('brand-avatar').classList.toggle('brand-logo', brand && !!photo);
  ChatUI.avatar($('brand-avatar'), title, photo, brand ? 'Logo brand gagal dimuat' : 'Foto agen gagal dimuat');
}
function clearAgentPhoto() {
  if (agentPhotoUrl) URL.revokeObjectURL(agentPhotoUrl);
  agentPhotoUrl = null; agentPhotoKey = '';
}
async function renderAgentPhoto(data, history, id, stamp) {
  const key = !history && data.agent_id && data.agent_has_photo ? `${id}:${data.agent_id}:${data.agent_photo_version || 0}` : '';
  if (key !== agentPhotoKey) clearAgentPhoto();
  const brand = !history && !data.agent_id;
  renderHeader(history ? data.group_name : data.agent_name || config.title,
    agentPhotoUrl || (brand ? config.logo_url : null), brand);
  if (!key || key === agentPhotoKey) return;
  agentPhotoKey = key;
  try {
    const response = await request(`/api/customer/chats/${encodeURIComponent(id)}/agent-photo/${encodeURIComponent(data.agent_id)}`);
    const blob = await response.blob();
    if (!identity || revision !== stamp || identity.chat_id !== id || !latestView() ||
        agentPhotoKey !== key || agentPhotoUrl) return;
    agentPhotoUrl = URL.createObjectURL(blob);
    renderHeader(data.agent_name || config.title, agentPhotoUrl);
  } catch (error) {
    if (agentPhotoKey === key) agentPhotoKey = '';
    throw error;
  }
}
function renderPopup() {
  $('widget').hidden = !popupOpen;
  document.body.dataset.widgetOpen = String(popupOpen);
  const label = popupOpen ? 'Minimalkan chat' : `Buka chat bantuan${unreadCount ? ` (${unreadCount} pesan baru)` : ''}`;
  $('launcher').setAttribute('aria-expanded', String(popupOpen));
  $('launcher').setAttribute('aria-label', label); $('launcher').title = label;
  $('customer-unread').hidden = !unreadCount;
  $('customer-unread').textContent = unreadCount > 9 ? '9+' : String(unreadCount);
  $('latest-unread').hidden = !popupOpen || !unreadCount || latestView();
  $('latest-unread').textContent = `${unreadCount} pesan baru di kunjungan terbaru`;
  launcherNotice();
  ChatUI.widget?.popup(popupOpen);
}
function loadPopup() {
  try {
    const saved = JSON.parse(localStorage.getItem(popupKey) || 'null');
    if (saved) {
      if (typeof saved.open !== 'boolean') throw new Error('Format keadaan popup tidak valid.');
      popupOpen = saved.open;
    }
  } catch (error) { showError(new Error(`Keadaan popup tidak dapat dipulihkan: ${error.message}`)); }
  try {
    const saved = JSON.parse(localStorage.getItem(readKey) || 'null');
    if (saved) {
      const validId = value => typeof value === 'string' && value.length === 36;
      const validChatId = value => validId(value) || typeof value === 'string' && /^[A-Z0-9]{10}$/.test(value);
      if (!validId(saved.customer_id) || !validChatId(saved.chat_id) || !validChatId(saved.thread_id) ||
          saved.seen_event_id !== null && !validId(saved.seen_event_id)) throw new Error('Format penanda pesan tidak valid.');
      readMarker = {customer_id: saved.customer_id, chat_id: saved.chat_id, thread_id: saved.thread_id,
        seen_event_id: saved.seen_event_id};
    }
  } catch (error) { showError(new Error(`Penanda pesan tidak dapat dipulihkan: ${error.message}`)); }
  if (directChat) popupOpen = true;
  renderPopup();
}
function updateUnread(data) {
  if (!identity || data.id !== identity.chat_id || data.current_thread_id !== identity.thread_id) return;
  if (data.read_state) {
    unreadCount = data.read_state.unread_count; latestSnapshot = data; renderPopup(); return;
  }
  const before = JSON.stringify(readMarker), last = data.events.at(-1)?.id || null;
  if (!readMarker || readMarker.customer_id !== data.customer_id || readMarker.chat_id !== data.id ||
      readMarker.thread_id !== data.current_thread_id) {
    const sameCustomer = readMarker?.customer_id === data.customer_id;
    readMarker = {customer_id: data.customer_id, chat_id: data.id, thread_id: data.current_thread_id,
      seen_event_id: sameCustomer ? null : last};
  }
  if (popupOpen && latestView()) readMarker.seen_event_id = last;
  let seen = readMarker.seen_event_id ? data.events.findIndex(item => item.id === readMarker.seen_event_id) : -1;
  if (readMarker.seen_event_id && seen === -1) {
    showError(new Error('Penanda pesan tidak ditemukan; badge disinkronkan ulang tanpa menebak riwayat.'));
    readMarker.seen_event_id = last; seen = data.events.length - 1;
  }
  unreadCount = data.events.slice(seen + 1).filter(item =>
    !item.private && ['agent', 'bot'].includes(item.sender_role) && ['message', 'file'].includes(item.kind)).length;
  latestSnapshot = data;
  if (before !== JSON.stringify(readMarker)) {
    try { localStorage.setItem(readKey, JSON.stringify(readMarker)); }
    catch (error) { showError(new Error(`Penanda pesan belum tersimpan untuk reload: ${error.message}`)); }
  }
  renderPopup();
}
function attachmentStatus(text, state = 'ready') {
  const node = $('attachment-status');
  node.textContent = text; node.dataset.state = state;
  node.className = `attachment-status ${state === 'error' ? 'error' : 'muted'}`;
  launcherNotice();
}
function renderComposer() {
  const busy = messageSending || imageSending;
  $('message-form').hidden = !composeAllowed;
  $('image-form').hidden = !composeAllowed || !selectedImage;
  $('message-form').setAttribute('aria-busy', String(busy || imageValidating));
  $('message').required = !selectedImage;
  if (!$('message').value) $('message').style.removeProperty('height');
  $('attach-image').disabled = busy || imageValidating || !composeAllowed;
  $('cancel-image').disabled = busy;
  const attachLabel = selectedImage ? 'Ganti lampiran' : 'Lampirkan gambar, PDF, atau video';
  $('attach-image').title = attachLabel; $('attach-image').setAttribute('aria-label', attachLabel);
  const sendLabel = imageSending ? 'Sedang mengirim lampiran' : messageSending ? 'Sedang mengirim pesan' :
    selectedImage?.failed ? 'Coba kirim lagi' : selectedImage ? 'Kirim lampiran' : 'Kirim pesan';
  $('send-label').textContent = sendLabel; $('send').title = `${sendLabel} · Enter; Shift + Enter untuk baris baru`;
  $('send').disabled = busy || imageValidating || !composeAllowed || (!selectedImage && !$('message').value.trim());
}
function clearAttachment(text = '', state = 'ready') {
  imageVersion++;
  if (selectedImage) URL.revokeObjectURL(selectedImage.url);
  selectedImage = null; imageValidating = false; $('image').value = '';
  $('attachment-image').removeAttribute('src'); $('attachment-name').textContent = '';
  $('attachment-name').title = ''; $('attachment-size').textContent = '';
  attachmentStatus(text, state); renderComposer();
}
async function selectAttachment(files) {
  if (!files.length) return;
  if (messageSending || imageSending) { showError(new Error('Tunggu pengiriman yang sedang berjalan sebelum mengganti lampiran.')); return; }
  const unconfirmed = selectedImage?.failed;
  clearAttachment();
  const ticket = imageVersion, stamp = revision;
  let url = null;
  imageValidating = true; renderComposer(); attachmentStatus('Memeriksa lampiran...');
  try {
    if (!composeAllowed) throw new Error('Pilih kunjungan aktif untuk melampirkan file.');
    if (files.length !== 1) throw new Error('Lampirkan satu file setiap pengiriman.');
    const file = files[0];
    url = await ChatUI.imagePreview(file, {allowVideo: true});
    if (ticket !== imageVersion || stamp !== revision) { URL.revokeObjectURL(url); url = null; return; }
    selectedImage = {file, url, chatId: identity.chat_id, threadId: identity.thread_id, failed: false};
    $('attachment-image').hidden = !url;
    if (url) $('attachment-image').src = url;
    url = null;
    $('attachment-name').textContent = file.name; $('attachment-name').title = file.name;
    $('attachment-size').textContent = file.size >= 1024 * 1024 ?
      `${(file.size / (1024 * 1024)).toFixed(1)} MB` : `${Math.max(1, Math.ceil(file.size / 1024))} KB`;
    attachmentStatus(unconfirmed ? 'Kiriman sebelumnya belum terkonfirmasi; mengganti preview tidak membatalkan kiriman tersebut.' :
      'Lampiran siap dikirim.', unconfirmed ? 'error' : 'ready');
  } catch (error) {
    if (url) URL.revokeObjectURL(url);
    if (ticket === imageVersion && stamp === revision) attachmentStatus(error.message +
      (unconfirmed ? ' Kiriman sebelumnya belum terkonfirmasi; mengganti preview tidak membatalkan kiriman tersebut.' : ''), 'error');
  } finally {
    if (ticket === imageVersion) { imageValidating = false; $('image').value = ''; renderComposer(); }
  }
}
async function sendImage() {
  if (imageSending || messageSending) return;
  const image = selectedImage, stamp = revision;
  const controller = new AbortController();
  let timeout;
  imageSending = true; renderComposer();
  try {
    if (!composeAllowed || !image) throw new Error('Pilih lampiran pada kunjungan aktif terlebih dahulu.');
    if (image.chatId !== identity.chat_id || image.threadId !== identity.thread_id) {
      throw new Error('Lampiran berasal dari kunjungan lama; pilih ulang pada kunjungan terbaru.');
    }
    attachmentStatus('Sedang mengirim lampiran. Tunggu konfirmasi server...', 'sending');
    timeout = setTimeout(() => controller.abort(), 30000);
    await deliver((path, options) => request(path, {...options, signal: controller.signal}),
      `/api/customer/chats/${encodeURIComponent(image.chatId)}/files`, image.file,
      {'Content-Type': 'application/octet-stream', 'X-Chat-Thread': image.threadId}, `${image.chatId}:${image.threadId}`);
    if (revision !== stamp || selectedImage !== image) return;
    clearAttachment('Lampiran terkirim.', 'sent');
    await refresh();
  } catch (error) {
    if (revision === stamp && selectedImage === image) {
      if (image) image.failed = true;
      attachmentStatus(image ? `Pengiriman belum terkonfirmasi. Coba lagi dengan file yang sama. ${controller.signal.aborted ?
        'Batas waktu kirim tercapai.' : error.message}` : error.message, 'error');
    }
  } finally { clearTimeout(timeout); imageSending = false; renderComposer(); }
}
function chatPath() { return `/api/customer/chats/${encodeURIComponent(viewedChat || identity.chat_id)}`; }
const ipv4Probed = new Set();
function probeIpv4(chatId, threadId) {
  // Panel hanya mencocokkan riwayat login IPv4; gateway IPv4 mencatat IPv4 asli pelanggan IPv6. Kegagalan tidak memengaruhi chat.
  const origin = config?.ipv4_probe_origin;
  if (!origin || !identity || !threadId || ipv4Probed.has(threadId)) return;
  ipv4Probed.add(threadId);
  fetch(`${origin}/api/customer/chats/${encodeURIComponent(chatId)}/ipv4`, {
    method: 'POST', mode: 'cors', credentials: 'omit', cache: 'no-store',
    headers: {'X-Requested-With': 'chat-platform', Authorization: `Bearer ${identity.token}`}
  }).then(response => { if (!response.ok) console.warn(`Probe IPv4 HTTP ${response.status}`); })
    .catch(error => console.warn(`Probe IPv4 gagal: ${error.name}`));
}
function saveIdentity() {
  try { localStorage.setItem(identityKey, JSON.stringify(identity)); }
  catch (error) { showError(new Error(`Sesi aktif, tetapi belum tersimpan untuk reload: ${error.message}`)); }
}
function historyOptions(id, items, selected, title, label) {
  const select = $(id);
  const entries = [['', title], ...items.map(item => [item.id, label(item)])];
  if (JSON.stringify([...select.options].map(o => [o.value, o.text])) !== JSON.stringify(entries)) {
    select.replaceChildren(...entries.map(([value, text]) => new Option(text, value)));
  }
  select.value = selected || '';
}
async function request(path, options = {}) {
  const headers = {'X-Requested-With': 'chat-platform', ...options.headers};
  if (identity) headers.Authorization = `Bearer ${identity.token}`;
  let response;
  for (let attempt = 0; ; attempt++) {
    response = await fetch(path, {...options, headers});
    // Penanda "safe" hanya dikirim bila server membatalkan transaksi sebelum ada perubahan tersimpan.
    if (response.status !== 503 || response.headers.get('X-Chat-Retry') !== 'safe' || attempt >= 3) break;
    await new Promise(resolve => setTimeout(resolve, 1000 * (attempt + 1)));
  }
  if (!response.ok) {
    let message = `Kesalahan HTTP ${response.status}`;
    try { message = (await response.json()).detail || message; } catch (_) {}
    if (response.status === 404 && identity && !path.includes('/agent-photo/')) $('reset-chat').hidden = false;
    throw Object.assign(new Error(typeof message === 'string' ? message : 'Data tidak valid'), {status: response.status});
  }
  return response;
}
function showWidget(open) {
  if (directChat) open = true;
  if (!open) minimizedScroll = $('messages').scrollTop;
  else if (unreadCount && latestView()) revealNewest = true;
  popupOpen = open;
  try { if (!directChat) localStorage.setItem(popupKey, JSON.stringify({open})); }
  catch (error) { showError(new Error(`Keadaan popup belum tersimpan untuk reload: ${error.message}`)); }
  if (latestSnapshot) updateUnread(latestSnapshot);
  renderPopup();
  if (open) {
    if (!revealNewest && minimizedScroll !== null) $('messages').scrollTop = minimizedScroll;
    $('widget').focus(); refresh();
  }
  else $('launcher').focus();
}
async function refresh(pushed) {
  if (!identity || startingVisit) return;
  // Pemanggil terakhir menentukan: snapshot stream terbaru dipakai, permintaan biasa tetap mengambil ulang.
  if (loading) { again = true; queuedPush = pushed?.chat ? pushed : null; return; }
  loading = true;
  const id = identity.chat_id;
  let stamp = revision;
  try {
    // Snapshot dari stream hanya berlaku untuk percakapan terkini yang sedang dibuka; riwayat tetap diambil.
    const snapshot = pushed?.chat?.id === id && !viewedChat && !viewedThread ? pushed.chat : null;
    const [data, current] = snapshot ? [snapshot, null] : await Promise.all([
      request(`${chatPath()}${viewedThread ? `?thread_id=${encodeURIComponent(viewedThread)}` : ''}`).then(r => r.json()),
      viewedChat || viewedThread ? request(`/api/customer/chats/${encodeURIComponent(id)}`).then(r => r.json()) : null
    ]);
    const latest = current || data;
    if (!identity || revision !== stamp || identity.chat_id !== id) return;
    $('sync-error').textContent = '';
    if (latest.id !== identity.chat_id) {
      identity.chat_id = latest.id;
      revision++; timeline.clear(); saveIdentity(); setTimeout(refresh, 0); return;
    }
    if (latest.continuation && latest.continuation.chat_id !== identity.chat_id) {
      if (!viewedChat && viewedThread) viewedChat = id;
      identity.chat_id = latest.continuation.chat_id; identity.thread_id = latest.continuation.thread_id;
      if ($('message').value || selectedImage || imageValidating) showError(new Error('Percakapan berubah; draf lama tidak dikirim ke kunjungan baru.'));
      $('message').value = ''; clearAttachment();
      revision++; timeline.clear(); saveIdentity(); setTimeout(refresh, 0); return;
    }
    {
      const changed = identity.thread_id && identity.thread_id !== latest.current_thread_id;
      if (changed) {
        revision++; stamp = revision; timeline.clear();
        if ($('message').value || selectedImage || imageValidating) showError(new Error('Kunjungan berubah; draf lama tidak dikirim ke thread baru.'));
        $('message').value = ''; clearAttachment();
      }
      if (identity.thread_id !== latest.current_thread_id || identity.customer_id !== latest.customer_id) {
        identity.thread_id = latest.current_thread_id; identity.customer_id = latest.customer_id; saveIdentity();
      }
    }
    if (viewedChat === identity.chat_id) viewedChat = null;
    if (viewedThread === identity.thread_id) viewedThread = null;
    $('conversation-history').hidden = data.conversations.length < 2;
    historyOptions('conversation-select', data.conversations.filter(item => item.id !== identity.chat_id), viewedChat, 'Percakapan terkini',
      item => `${item.group_name} · ${ChatUI.date(item.created_at)}`);
    $('thread-history').hidden = data.threads.length < 2;
    historyOptions('thread-select', data.threads.filter(item => item.id !== data.current_thread_id), viewedThread, 'Kunjungan terbaru',
      item => `#${item.sequence} · ${ChatUI.date(item.created_at)} · ${ChatUI.time(item.created_at)}`);
    $('history-controls').hidden = $('conversation-history').hidden && $('thread-history').hidden;
    $('start').hidden = true; $('chat').hidden = false;
    $('status').textContent = {
      queued: 'Anda berada di antrean. Silakan tinggalkan pesan.',
      active: '',
      inactive: '',
      closed: 'Percakapan selesai.'
    }[data.status];
    if (data.handoff_pending) $('status').textContent = 'Menunggu CS manusia. Permintaan belum dikonfirmasi selesai.';
    const history = !latestView();
    renderAgentPhoto(data, history, id, stamp).catch(error => {
      if (revision === stamp) { $('sync-error').textContent = `Foto agen gagal dimuat: ${error.message}`; launcherNotice(); }
    });
    if (!identity || revision !== stamp || identity.chat_id !== id) return;
    if (history) $('status').textContent = 'Riwayat kunjungan (hanya baca). Pilih percakapan/kunjungan terkini untuk melanjutkan.';
    composeAllowed = !history && data.status !== 'closed';
    $('close-chat').hidden = !composeAllowed;
    if (!composeAllowed && (selectedImage || imageValidating)) {
      showError(new Error('Preview lampiran dibersihkan karena kunjungan hanya baca. Kiriman yang sudah dimulai mungkin sudah diterima.'));
      clearAttachment();
    }
    renderComposer();
    $('new-chat').hidden = history || data.status !== 'closed';
    updateUnread(latest);
    const version = revision;
    if (popupOpen) {
      await timeline.render(data, () => !!identity && identity.chat_id === id && revision === version);
      if (popupOpen && revision === version && revealNewest) {
        $('messages').scrollTop = $('messages').scrollHeight; revealNewest = false;
      }
    }
    ChatUI.connection.update?.();
    if (!history && data.status !== 'closed') probeIpv4(identity.chat_id, latest.current_thread_id);
  } catch (error) { if (revision === stamp) { $('sync-error').textContent = error.message; launcherNotice(); } }
  finally {
    loading = false;
    if (again) { const next = queuedPush; again = false; queuedPush = null; setTimeout(() => refresh(next), 0); }
  }
}
function resetChat() {
  try {
    localStorage.removeItem(recoveryKey); localStorage.removeItem(identityKey);
    revision++; identity = null; readMarker = null; latestSnapshot = null; unreadCount = 0; clearAgentPhoto();
    localStorage.removeItem(readKey);
    startingVisit = false; viewedChat = null; viewedThread = null; timeline.clear();
    $('chat').hidden = true; $('start').hidden = false; $('error').textContent = ''; $('sync-error').textContent = '';
    $('reset-chat').hidden = true; $('message').value = ''; composeAllowed = false; $('close-chat').hidden = true; clearAttachment();
    renderPopup();
    ChatUI.connection.update?.();
  } catch (error) { showError(new Error(`Sesi belum dapat dihapus: ${error.message}`)); }
}
$('minimize').addEventListener('click', () => showWidget(false));
$('launcher').addEventListener('click', () => showWidget(!popupOpen));
$('close-chat').addEventListener('click', () => {
  if (!identity || !composeAllowed || messageSending || imageSending || imageValidating) {
    showError(new Error('Tunggu pengiriman selesai dan pilih kunjungan aktif sebelum menutup obrolan.'));
    return;
  }
  closeContext = {chatId: identity.chat_id, threadId: identity.thread_id};
  $('customer-close-error').textContent = '';
  $('customer-close-dialog').showModal();
});
$('customer-close-cancel').addEventListener('click', () => {
  if (!closingChat) { closeContext = null; $('customer-close-dialog').close(); }
});
$('customer-close-dialog').addEventListener('cancel', event => {
  if (closingChat) event.preventDefault();
  else closeContext = null;
});
$('customer-close-confirm').addEventListener('click', async () => {
  if (!closeContext || closingChat) return;
  const context = closeContext;
  closingChat = true;
  $('customer-close-confirm').disabled = true; $('customer-close-cancel').disabled = true;
  $('customer-close-error').textContent = '';
  try {
    await request(`/api/customer/chats/${encodeURIComponent(context.chatId)}/close`, {
      method: 'POST', headers: {'X-Chat-Thread': context.threadId}
    });
    closeContext = null; $('customer-close-dialog').close();
    await refresh();
  } catch (error) {
    $('customer-close-error').textContent = `Obrolan belum terkonfirmasi ditutup: ${error.message}`;
    await refresh();
  } finally {
    closingChat = false;
    $('customer-close-confirm').disabled = false; $('customer-close-cancel').disabled = false;
  }
});
$('latest-unread').addEventListener('click', () => {
  viewedChat = null; viewedThread = null; revealNewest = true; revision++; timeline.clear(); refresh();
});
document.addEventListener('keydown', event => {
  if (!directChat && event.key === 'Escape' && popupOpen && !$('customer-close-dialog').open && !event.defaultPrevented && !event.isComposing && event.target.tagName !== 'SELECT') {
    event.preventDefault(); showWidget(false);
  }
});
$('new-chat').addEventListener('click', async () => {
  startingVisit = true; viewedChat = null; viewedThread = null; revision++;
  composeAllowed = false; $('close-chat').hidden = true; clearAttachment();
  $('chat').hidden = true; $('start').hidden = true; $('widget-loading').hidden = false;
  await initialize();
});
$('reset-chat').addEventListener('click', resetChat);
for (const [id, field] of [['conversation-select', 'chat'], ['thread-select', 'thread']]) {
  $(id).addEventListener('change', () => {
    if (field === 'chat') { viewedChat = $(id).value || null; viewedThread = null; }
    else viewedThread = $(id).value || null;
    if (selectedImage || imageValidating) showError(new Error(imageSending || selectedImage?.failed ?
      'Preview dibersihkan saat membuka riwayat. Kiriman yang sudah dimulai tidak dibatalkan.' :
      'Preview lampiran dibatalkan saat membuka riwayat; pilih ulang untuk mengirim.'));
    composeAllowed = false; $('close-chat').hidden = true; clearAttachment();
    revision++; timeline.clear(); refresh();
  });
}
function pageContext(value) {
  if (!value) return null;
  const url = new URL(value);
  if (!['http:', 'https:'].includes(url.protocol)) return null;
  url.username = ''; url.password = ''; url.search = ''; url.hash = '';
  return url.href;
}
function clearRequiredError(field) {
  const id = field.dataset.requiredError;
  if (!id) return;
  document.getElementById(id)?.remove();
  const descriptions = (field.getAttribute('aria-describedby') || '').split(/\s+/).filter(value => value && value !== id);
  if (descriptions.length) field.setAttribute('aria-describedby', descriptions.join(' '));
  else field.removeAttribute('aria-describedby');
  field.removeAttribute('aria-invalid');
  delete field.dataset.requiredError;
}
$('start-form').addEventListener('invalid', event => {
  const field = event.target;
  if (!field.validity.valueMissing) return;
  event.preventDefault();
  const id = `${field.id}-required-error`;
  if (!field.dataset.requiredError) {
    const message = document.createElement('span');
    message.id = id; message.className = 'prechat-field-error';
    message.textContent = 'Silakan mengisi kolom yang diwajibkan.';
    (field.closest('label') || field).insertAdjacentElement('afterend', message);
    field.dataset.requiredError = id;
    field.setAttribute('aria-describedby', [field.getAttribute('aria-describedby'), id].filter(Boolean).join(' '));
    field.setAttribute('aria-invalid', 'true');
  }
  if ($('start-form').querySelector(':invalid') === field) field.focus();
}, true);
for (const name of ['input', 'change']) $('start-form').addEventListener(name, event => {
  if (event.target.dataset.requiredError && !event.target.validity.valueMissing) clearRequiredError(event.target);
});
$('start-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('start-form').querySelector('button'); button.disabled = true;
  try {
    const login = $('login-id').value.trim();
    if (!config) throw new Error('Konfigurasi widget belum tersedia.');
    const answers = ChatUI.widget?.answers() || {};
    const body = {widget_id: widgetId, name: login, login_id: login, category: $('category').value,
      ...(Object.keys(answers).length ? {answers} : {}),
      ...ChatUI.widget?.visitor(),
      visit: {page_url: ChatUI.widget?.pageUrl() || pageContext(location.href), referrer: pageContext(document.referrer)},
      ...(config.select_group ? {group_id: $('group').value} : {})};
    if (startingVisit && identity) {
      body.previous_thread_id = identity.thread_id;
      identity = await deliver(request, `${chatPath()}/threads`, JSON.stringify(body),
        {'Content-Type': 'application/json'}, `start:${identity.chat_id}:${identity.thread_id}`, 'thread_id');
    } else {
      identity = await (await request('/api/customer/chats', {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
      })).json();
    }
    recoveryKey = identityKey;
    startingVisit = false; revision++; timeline.clear(); $('error').textContent = '';
    $('message').value = ''; clearAttachment(); saveIdentity();
    await refresh();
  } catch (error) { showError(error); }
  finally { button.disabled = false; }
});
$('message-form').addEventListener('submit', async event => {
  event.preventDefault(); if (!identity || messageSending || imageSending || imageValidating) return;
  if (!composeAllowed) { showError(new Error('Riwayat hanya baca; pilih kunjungan terbaru untuk mengirim.')); return; }
  if (selectedImage) { await sendImage(); return; }
  messageSending = true;
  const text = $('message').value, id = identity.chat_id, threadId = identity.thread_id, stamp = revision;
  let pending;
  function updateDelivery(status, eventId) {
    if (pending && revision === stamp) timeline.delivery({...pending, status, eventId});
  }
  renderComposer();
  try {
    const result = await deliver(request, `${chatPath()}/messages`, JSON.stringify({text}),
      {'Content-Type': 'application/json', 'X-Chat-Thread': threadId}, `${id}:${threadId}`, 'event_id', requestId => {
        if (revision !== stamp) return;
        pending = {chatId: id, threadId, requestId, content: text, retry() {
          if (revision !== stamp || !composeAllowed || messageSending || imageSending || imageValidating) return;
          if (selectedImage) { showError(new Error('Batalkan lampiran sebelum mencoba ulang pesan ini.')); return; }
          if ($('message').value && $('message').value !== text) {
            showError(new Error('Simpan atau kirim draf baru sebelum mencoba ulang pesan ini.')); return;
          }
          $('message').value = text; renderComposer(); $('message-form').requestSubmit();
        }};
        updateDelivery('sending');
        if ($('message').value === text) $('message').value = '';
        renderComposer();
      });
    if (revision !== stamp) return;
    updateDelivery('confirmed', result.event_id);
    // Stream yang tersambung sudah mengirim snapshot pesan ini; ambil ulang hanya saat realtime terputus.
    $('error').textContent = ''; if (!ChatUI.connection.connected) refresh();
  } catch (error) {
    if (revision === stamp) {
      updateDelivery('failed');
      if (!$('message').value) $('message').value = text;
      showError(error);
    }
  }
  finally { messageSending = false; renderComposer(); }
});
$('image-form').addEventListener('submit', async event => {
  event.preventDefault(); await sendImage();
});
$('attach-image').addEventListener('click', () => $('image').click());
$('image').addEventListener('change', () => selectAttachment([...$('image').files]));
$('cancel-image').addEventListener('click', () => {
  if (imageSending || messageSending) return;
  const failed = selectedImage?.failed;
  clearAttachment(failed ? 'Preview dibatalkan; kiriman sebelumnya mungkin sudah diterima. Periksa riwayat.' :
    'Lampiran dibatalkan.', failed ? 'error' : 'ready');
});
$('message').addEventListener('input', () => {
  $('message').style.height = 'auto';
  $('message').style.height = `${Math.min($('message').scrollHeight, 100)}px`;
  renderComposer();
});
ChatUI.sendOnEnter($('message'), $('message-form'), $('send'));
$('message').addEventListener('paste', event => {
  const files = [...(event.clipboardData?.files || [])];
  if (files.length) { event.preventDefault(); selectAttachment(files); }
});
const composer = document.querySelector('.customer-composer');
composer.addEventListener('dragover', event => {
  if (composeAllowed && event.dataTransfer.types.includes('Files')) {
    event.preventDefault(); composer.classList.add('dragging');
  }
});
composer.addEventListener('dragleave', event => {
  if (!composer.contains(event.relatedTarget)) composer.classList.remove('dragging');
});
composer.addEventListener('drop', event => {
  composer.classList.remove('dragging');
  if (!event.dataTransfer?.files.length) return;
  event.preventDefault();
  selectAttachment([...event.dataTransfer.files]);
});
window.addEventListener('pagehide', () => clearAttachment());
async function initialize() {
  try {
    config = await (await request(`/api/widgets/${encodeURIComponent(widgetId)}`)).json();
    ChatUI.widget?.configure(config);
    for (const field of $('start-form').querySelectorAll('[data-required-error]')) clearRequiredError(field);
    renderHeader(config.title, config.logo_url, true);
    $('welcome-text').textContent = config.greeting;
    if (fixedGroup && !(config.select_group ? config.allowed_groups : [config.group_id]).includes(fixedGroup)) {
      throw new Error('Grup tidak lagi tersedia pada widget ini. Buka kembali Chat page.');
    }
    $('group-field').hidden = !config.select_group || !!fixedGroup; $('group').required = config.select_group;
    $('group').replaceChildren(new Option('Pilih grup tujuan', ''),
      ...config.groups.map(group => new Option(group.name, group.id)));
    if (fixedGroup && config.select_group) $('group').value = fixedGroup;
    $('category-field').hidden = !config.categories.length;
    $('category').required = config.category_required;
    $('category-label').textContent = `Keperluan yang bisa kami bantu${config.category_required ? ' *' : ' (opsional)'}`;
    $('category').replaceChildren(new Option(config.category_required ? 'Pilih keperluan' : 'Tidak memilih keperluan', ''),
      ...config.categories.map(category => new Option(category, category)));
    $('widget-loading').hidden = true; $('start').hidden = false; $('retry-widget').hidden = true;
  } catch (error) {
    showError(error); $('retry-widget').hidden = false; return;
  }
  try {
    const own = localStorage.getItem(identityKey);
    recoveryKey = own ? identityKey : 'backup-chat';
    const saved = JSON.parse(own || localStorage.getItem('backup-chat') || 'null');
    if (saved && (typeof saved.chat_id !== 'string' || typeof saved.token !== 'string')) {
      throw new Error('Format sesi tidak valid.');
    }
    if (saved && !own) {
      const previous = await (await request(`/api/customer/chats/${encodeURIComponent(saved.chat_id)}`,
        {headers: {Authorization: `Bearer ${saved.token}`}})).json();
      if (config.select_group || previous.brand !== config.group_id) return;
      localStorage.setItem(identityKey, JSON.stringify(saved)); localStorage.removeItem('backup-chat');
    }
    recoveryKey = identityKey;
    identity = saved;
  } catch (error) {
    identity = null; showError(new Error(`Sesi tidak dapat dibaca: ${error.message}`)); $('reset-chat').hidden = false;
  }
  await refresh();
}
$('retry-widget').addEventListener('click', () => {
  $('error').textContent = ''; launcherNotice(); initialize();
});
loadPopup();
initialize();
setInterval(() => { if (!ChatUI.connection.connected) refresh(); }, 3000);
