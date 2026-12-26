async function loadWidgets() {
  try {
    const response = await fetch('/api/widgets');
    if (!response.ok) throw new Error(`Daftar widget gagal dimuat (HTTP ${response.status}).`);
    const widgets = await response.json();
    const list = document.getElementById('widget-list');
    for (const widget of widgets) {
      const card = ChatUI.element('article', 'widget-preview-card');
      card.append(ChatUI.element('span', 'avatar', ChatUI.initials(widget.title)),
        ChatUI.element('h2', '', widget.title),
        ChatUI.element('p', 'muted', widget.select_group ? 'Form dengan pilihan grup tujuan.' : `Tujuan otomatis: ${widget.group_name}`));
      const link = ChatUI.element('a', 'primary preview-link', 'Buka widget');
      link.href = `/widget/${encodeURIComponent(widget.id)}`;
      card.append(link); list.append(card);
    }
  } catch (error) { document.getElementById('preview-error').textContent = error.message; }
}
loadWidgets();
