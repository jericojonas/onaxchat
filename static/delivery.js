let sending = false;

async function deliver(request, path, body, headers, scope, confirmation = 'event_id', prepared) {
  if (sending) throw new Error('Pengiriman sebelumnya masih berjalan. Mohon tunggu.');
  sending = true;
  try {
    const bytes = typeof body === 'string' ? new TextEncoder().encode(body) : await body.arrayBuffer();
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    const fingerprint = [...new Uint8Array(hash)].map(x => x.toString(16).padStart(2, '0')).join('');
    const storageKey = `delivery:${scope}:${path}:${fingerprint}`;
    let key = sessionStorage.getItem(storageKey);
    if (!key) {
      key = crypto.randomUUID();
      sessionStorage.setItem(storageKey, key);
    }
    prepared?.(key);
    const response = await request(path, {
      method: 'POST', headers: {...headers, 'Idempotency-Key': key}, body
    });
    const result = await response.json();
    if (typeof result[confirmation] !== 'string' || !result[confirmation]) throw new Error('Pengiriman belum terkonfirmasi; coba lagi dengan isi yang sama.');
    sessionStorage.removeItem(storageKey);
    return result;
  } finally {
    sending = false;
  }
}
