const Reports = (() => {
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => ChatUI.element(tag, cls, text);
  function groupIdentity(groupId, name) {
    const label = el('span', 'group-identity', '');
    const group = identity?.group_catalog?.find(item => item.id === groupId);
    if (group?.logo_url) {
      const image = el('img', 'group-identity-logo', '');
      image.src = group.logo_url; image.alt = ''; image.setAttribute('aria-hidden', 'true');
      label.append(image);
    }
    label.append(el('span', '', name || groupId));
    return label;
  }
  const catalog = [
    {title: 'Summary', items: [['last7', 'Last 7 days'], ['dashboard', 'Dashboard']]},
    {title: 'Chats', items: [
      ['total', 'Total chats'],
      ['missed', 'Missed chats'],
      ['tags', 'Tags usage'],
      ['satisfaction', 'Chat satisfaction', 'Widget belum mengumpulkan penilaian pelanggan.'],
      ['availability', 'Chat availability'],
      ['forms', 'Chat forms'],
      ['duration', 'Chat duration']
    ]},
    {title: 'Agents', items: [
      ['performance', 'Agent performance'], ['response', 'Chat response times'],
      ['activity', 'Agent activity']
    ]},
    {title: 'Customers', items: [
      ['queued', 'Queued customers'],
      ['abandonment', 'Queue abandonment']
    ]},
    {items: [['export', 'Export raw data']]}
  ];
  const definitions = new Map(catalog.flatMap(group => group.items.map(item => [item[0], item])));
  const number = value => value == null ? '\u2014' : value.toLocaleString('en-US', {maximumFractionDigits: 1});
  const seconds = value => value == null ? '\u2014' : `${Math.floor(Math.round(value) / 60)}m ${Math.round(value) % 60}s`;
  const duration = value => value == null ? '\u2014' : value >= 3600 ?
    `${Math.floor(value / 3600)}h ${Math.floor(value % 3600 / 60)}m` : seconds(value);
  const colors = ['#3277ee', '#15a87c', '#9c6ade', '#ed9654', '#d96385', '#4ca8b8'];
  const statusLabels = {accepting: 'Accepting chats', not_accepting: 'Not accepting chats', logged_out: 'Logged out', unknown: 'Belum diketahui'};
  let request, identity, resolveRange, openArchive, active = false, revision = 0, current = 'last7', data = null;
  const canExportRaw = () => identity?.role === 'admin';
  let applied = null, saved = [], savedKey = '', appliedPeriod = 'last7', appliedStart = '', appliedEnd = '';
  let selectedTags = null, hideInactive = false;
  const chartDraws = new Map();
  const chartObserver = new ResizeObserver(entries => {
    for (const {target} of entries) chartDraws.get(target)?.();
  });
  function clearCharts() { chartObserver.disconnect(); chartDraws.clear(); }

  function button(text, action, cls = 'report-button') {
    const node = el('button', cls, text); node.type = 'button'; node.addEventListener('click', action); return node;
  }
  function csv(columns, rows) {
    const cell = value => {
      let text = value == null ? '' : String(value);
      if (typeof value === 'string' && /^\s*[=+\-@]|^[\t\r]/.test(text)) text = `'${text}`;
      return `"${text.replaceAll('"', '""')}"`;
    };
    return [columns.map(column => cell(column[1])).join(','),
      ...rows.map(row => columns.map(column => cell(row[column[0]])).join(','))].join('\r\n');
  }
  function download(columns, rows) {
    const url = URL.createObjectURL(new Blob(['\ufeff', csv(columns, rows)], {type: 'text/csv;charset=utf-8'}));
    const link = el('a', '');
    link.href = url; link.download = `reports-${current}-${data.daily[0].date}-${data.daily.at(-1).date}.csv`;
    document.body.append(link); link.click(); link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  function menu() {
    const root = $('reports-menu'); root.replaceChildren();
    root.append(button('My saved views', () => select('saved'), 'report-nav-item'));
    for (const group of catalog) {
      const parent = group.title ? el('details', 'report-nav-group') : root;
      if (group.title) {
        parent.open = group.title === 'Summary' || group.items.some(item => item[0] === current);
        parent.append(el('summary', '', group.title)); root.append(parent);
      }
      for (const [id, title, reason] of group.items) {
        if (id === 'export' && !canExportRaw()) continue;
        const node = button(title, () => select(id), 'report-nav-item');
        node.dataset.report = id;
        if (reason) { node.title = `Belum tersedia: ${reason}`; node.append(el('span', 'report-unavailable-dot', 'Belum tersedia')); }
        parent.append(node);
      }
    }
    for (const node of root.querySelectorAll('[data-report]')) {
      node.classList.toggle('selected', node.dataset.report === current);
      if (node.dataset.report === current) node.setAttribute('aria-current', 'page');
    }
    root.firstElementChild.classList.toggle('selected', current === 'saved');
  }
  function dateLabel() {
    $('reports-date-label').textContent = appliedPeriod === 'custom' ?
      `Date is ${appliedStart} - ${appliedEnd}` : `Date is ${$('reports-period').selectedOptions[0].textContent}`;
  }
  function drill(metric, point = {}, reportTag = '') {
    if (!active || !data || !openArchive) return;
    const range = point.date ? resolveRange('custom', point.date, point.date) : applied;
    openArchive({...range, tz: data.timezone, brand: point.brand || $('reports-group').value,
      owner: point.owner || $('reports-owner').value, metric, report_tag: reportTag, tag: reportTag,
      hour: point.hour, date_label: point.date || `${data.daily[0].date} - ${data.daily.at(-1).date}`});
  }
  function metricFor(key) {
    if (key.startsWith('tag:')) return ['tag', key.slice(4)];
    const metric = {total_chats: 'total', closed_chats: 'closed', missed_chats: 'missed',
      tagged: 'tagged', untagged: 'untagged', online: 'online', offline: 'offline', unknown: 'unknown',
      total: 'total'}[key];
    return metric ? [metric, ''] : null;
  }
  function drillButton(value, metric, point = {}, reportTag = '') {
    return button(value, () => drill(metric, point, reportTag), 'report-drill-link');
  }
  function table(title, columns, rows, preview = false, cellDrill = null) {
    const section = el('section', 'report-card');
    const header = el('header', 'report-card-heading'); header.append(el('h3', '', title),
      button('Export CSV', () => download(columns, rows)));
    section.append(header);
    if (preview) section.append(el('p', 'report-note', `Preview ${Math.min(10, rows.length)} dari ${number(rows.length)} baris. CSV memuat seluruh hasil filter.`));
    const wrap = el('div', 'report-table-scroll'), grid = el('table', 'report-table');
    const head = el('thead', ''), tr = el('tr', '');
    for (const column of columns) { const th = el('th', '', column[1]); th.scope = 'col'; tr.append(th); }
    head.append(tr); grid.append(head);
    const body = el('tbody', '');
    for (const row of preview ? rows.slice(0, 10) : rows) {
      const line = el('tr', '');
      for (const [key, , format] of columns) {
        const value = format ? format(row[key]) : row[key] == null ? '\u2014' : String(row[key]);
        const cell = el('td', '');
        const target = row[key] > 0 && cellDrill?.(row, key);
        if (target) cell.append(drillButton(value, ...target)); else cell.textContent = value;
        line.append(cell);
      }
      body.append(line);
    }
    grid.append(body); wrap.append(grid); section.append(wrap);
    if (!rows.length) section.append(el('p', 'report-note', 'Tidak ada data sesuai filter.'));
    $('reports-content').append(section);
  }
  function chart(title, rows, key, format = number, total = data.summary[key], series = [{key, label: title, color: colors[0]}]) {
    const section = el('section', 'report-card'), header = el('header', 'report-card-heading');
    header.append(el('h3', '', title)); section.append(header);
    const totalMetric = title === 'Tags usage' ? ['tagged', ''] :
      title === 'Number of chats by status' ? ['total', ''] : metricFor(key);
    const summary = el('strong', 'report-chart-value');
    if (total > 0 && totalMetric) summary.append(drillButton(format(total), totalMetric[0], {}, totalMetric[1]));
    else summary.textContent = format(total);
    section.append(summary);
    if (!rows.some(row => series.some(item => row[item.key] != null))) {
      section.append(el('p', 'report-note', 'Belum ada sampel yang dapat diukur.')); $('reports-content').append(section); return;
    }
    if (series.length > 1) {
      const legend = el('div', 'report-legend');
      for (const item of series) {
        const label = el('span', '', item.label), dot = el('i', 'report-legend-dot');
        dot.style.backgroundColor = item.color; label.append(dot); legend.append(label);
      }
      section.append(legend);
    }
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('role', 'group');
    svg.setAttribute('aria-label', `${title}; rincian angka tersedia di tabel.`);
    svg.classList.add('reports-chart');
    const shape = (tag, attributes, text) => {
      const node = document.createElementNS(svg.namespaceURI, tag);
      for (const [name, value] of Object.entries(attributes)) node.setAttribute(name, String(value));
      if (text !== undefined) node.textContent = text;
      return node;
    };
    const draw = () => {
      const chartWidth = Math.max(100, svg.getBoundingClientRect().width);
      svg.setAttribute('viewBox', `0 0 ${chartWidth} 200`); svg.replaceChildren();
      const max = Math.ceil(rows.reduce((max, row) => Math.max(max, ...series.map(item => row[item.key] ?? 0)), 4) / 4) * 4;
      for (let tick = 0; tick <= 4; tick++) {
        const y = 160 - tick * 35;
        svg.append(shape('line', {x1: 65, x2: chartWidth - 20, y1: y, y2: y, class: 'report-grid-line'}));
        svg.append(shape('text', {x: 59, y: y + 4, 'text-anchor': 'end'}, format(max * tick / 4)));
      }
      const plotWidth = chartWidth - 85, width = plotWidth / rows.length;
      const labelStep = Math.ceil(rows.length / Math.max(1, Math.floor(plotWidth / 80)));
      rows.forEach((row, index) => {
        const label = row.date || `${String(row.hour).padStart(2, '0')}:00`;
        for (const [offset, item] of series.entries()) {
          if (row[item.key] == null) continue;
          const height = row[item.key] / max * 140;
          const bar = shape('rect', {x: 67 + (index + offset / series.length * 0.8) * width, y: 160 - height,
            width: Math.max(0.2, width * 0.7 / series.length), height, rx: 2});
          bar.style.fill = item.color;
          const target = metricFor(item.key);
          if (target && row[item.key] > 0) {
            bar.setAttribute('role', 'button'); bar.setAttribute('tabindex', '0');
            bar.setAttribute('aria-label', `${label} ${item.label}: ${format(row[item.key])}`);
            bar.classList.add('report-drill-bar');
            const activate = () => drill(target[0], row, target[1]);
            bar.addEventListener('click', activate);
            bar.addEventListener('keydown', event => {
              if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); activate(); }
            });
          }
          bar.append(shape('title', {}, `${label} \u00b7 ${item.label}: ${format(row[item.key])}`)); svg.append(bar);
        }
        if (index % labelStep === 0) svg.append(shape('text',
          {x: 67 + (index + 0.3) * width, y: 184, 'text-anchor': 'middle'}, row.date ? label.slice(5) : label));
      });
    };
    section.append(svg); $('reports-content').append(section);
    chartDraws.set(svg, draw); draw(); chartObserver.observe(svg);
  }
  function pivot(title, rows, series, format = number) {
    table(title, [['series', 'Series'], ...rows.map((row, index) => [String(index), row.date || `${String(row.hour).padStart(2, '0')}:00`, format]),
      ['total', 'Total', format]], series.map(([key, label]) => ({
      series: label, metric_key: key, ...Object.fromEntries(rows.map((row, index) => [index, row[key]])),
      total: rows.some(row => row[key] != null) ? rows.reduce((sum, row) => sum + (row[key] || 0), 0) : null
    })), false, (row, key) => {
      const target = metricFor(row.metric_key);
      if (!target || key === 'series') return null;
      return [target[0], key === 'total' ? {} : rows[Number(key)], target[1]];
    });
  }
  function metricCards(items) {
    const cards = el('div', 'report-kpis');
    for (const [label, value, metric, count] of items) {
      const card = el('section', 'report-card report-kpi');
      const strong = el('strong', '');
      if (metric && count > 0) strong.append(drillButton(value, metric)); else strong.textContent = value;
      card.append(el('h3', '', label), strong); cards.append(card);
    }
    $('reports-content').append(cards);
  }
  function missedReport() {
    const rows = $('reports-hourly').checked ? data.missed.hourly : data.missed.daily;
    chart('Missed chats', rows, 'missed_chats', number, data.missed.total);
    pivot('Missed chats breakdown', rows, [['missed_chats', 'Missed chats']]);
    const section = el('section', 'report-card'), heading = el('header', 'report-card-heading');
    const columns = [['hour', 'Hour'], ...data.missed.daily.map(row => [row.date, row.date])];
    const heatRows = data.missed.hourly.map(({hour}) => ({hour: `${String(hour).padStart(2, '0')}:00`,
      ...Object.fromEntries(data.missed.daily.map(row => [row.date, row.hours[hour]]))}));
    heading.append(el('h3', '', 'Missed chats heatmap'), button('Export CSV', () => download(columns, heatRows)));
    const scroll = el('div', 'report-table-scroll'), grid = el('table', 'report-table report-heatmap');
    const head = el('thead', ''), line = el('tr', '');
    for (const [, label] of columns) line.append(el('th', '', label));
    head.append(line); grid.append(head);
    const body = el('tbody', ''), max = Math.max(1, ...data.missed.hourly.map(row => row.missed_chats));
    for (const row of heatRows) {
      const tr = el('tr', ''); tr.append(el('th', '', row.hour));
      for (const day of data.missed.daily) {
        const cell = el('td', '');
        if (row[day.date] > 0) cell.append(drillButton(number(row[day.date]), 'missed',
          {date: day.date, hour: Number(row.hour.slice(0, 2))}));
        else cell.textContent = number(row[day.date]);
        cell.style.setProperty('--heat', row[day.date] ? String(0.15 + 0.75 * row[day.date] / max) : '0');
        cell.title = `${day.date} ${row.hour}: ${row[day.date]}`;
        tr.append(cell);
      }
      body.append(tr);
    }
    grid.append(body); scroll.append(grid); section.append(heading, scroll); $('reports-content').append(section);
    $('reports-content').append(el('p', 'report-note',
      `Kunjungan selesai tanpa balasan publik agen/AI, setelah pelanggan mengirim pesan/lampiran atau form pre-chat. Catatan internal bukan balasan. ${number(data.missed.unknown_legacy)} kunjungan legacy tidak diklasifikasikan karena bukti historis tidak lengkap.`));
  }
  function tagsReport() {
    const usage = data.tag_usage, total = usage.tagged + usage.untagged;
    metricCards([['Tagged chats', `${number(usage.tagged)} (${number(total ? usage.tagged / total * 100 : 0)}%)`, 'tagged', usage.tagged],
      ['Not tagged chats', `${number(usage.untagged)} (${number(total ? usage.untagged / total * 100 : 0)}%)`, 'untagged', usage.untagged]]);
    if (selectedTags === null) selectedTags = new Set(usage.rows.slice(0, 1).map(row => row.tag));
    const series = usage.rows.filter(row => selectedTags.has(row.tag)).map((row, index) =>
      ({key: `tag:${row.tag}`, label: row.tag, color: colors[index % colors.length]}));
    series.push({key: 'untagged', label: 'Not tagged chats', color: '#a2aab7'});
    const rows = usage.daily.map(row => ({date: row.date, untagged: row.untagged,
      ...Object.fromEntries(Object.entries(row.tags).map(([tag, value]) => [`tag:${tag}`, value]))}));
    for (const row of rows) for (const item of series) row[item.key] ??= 0;
    const plotted = $('reports-hourly').checked ? Array.from({length: 24}, (_, hour) => {
      const visits = data.rows.filter(row => new Date(row.created_at).getHours() === hour);
      return {hour, untagged: visits.filter(row => !row.tags.length).length,
        ...Object.fromEntries(series.filter(item => item.key !== 'untagged').map(item =>
          [item.key, visits.filter(row => row.tags.includes(item.label)).length]))};
    }) : rows;
    chart('Tags usage', plotted, 'untagged', number, usage.tagged, series);
    const selector = el('section', 'report-card'), header = el('header', 'report-card-heading');
    header.append(el('h3', '', 'Tags usage breakdown'), button('Export CSV', () =>
      download([['tag', 'Tag'], ['visits', 'No. of chats with this tag'], ['percentage', '% of tagged chats']], usage.rows)));
    selector.append(header);
    const scroll = el('div', 'report-table-scroll'), grid = el('table', 'report-table');
    const head = el('thead', ''), titles = el('tr', '');
    for (const title of ['Tag', 'No. of chats with this tag', '% of tagged chats']) titles.append(el('th', '', title));
    head.append(titles); grid.append(head);
    const body = el('tbody', '');
    for (const row of usage.rows) {
      const tr = el('tr', ''), cell = el('td', ''), label = el('label', 'report-check', row.tag), input = el('input', '');
      input.type = 'checkbox'; input.checked = selectedTags.has(row.tag);
      input.addEventListener('change', () => { input.checked ? selectedTags.add(row.tag) : selectedTags.delete(row.tag); render(); });
      label.append(input); cell.append(label);
      const count = el('td', ''); count.append(drillButton(number(row.visits), 'tag', {}, row.tag));
      tr.append(cell, count, el('td', '', `${number(row.percentage)}%`)); body.append(tr);
    }
    grid.append(body); scroll.append(grid); selector.append(scroll);
    if (!usage.rows.length) selector.append(el('p', 'report-note', 'Belum ada kunjungan dengan tag.'));
    $('reports-content').append(selector, el('p', 'report-note',
      'Pilih tag untuk ditampilkan pada grafik. Persentase memakai jumlah kunjungan bertag; satu kunjungan dapat memiliki beberapa tag, sehingga total persentase dapat melebihi 100%.'));
  }
  function availabilityReport() {
    const report = data.availability;
    chart('Chat availability', report.daily, 'available_seconds', duration, report.seconds);
    pivot('Chat availability breakdown', report.daily, [['available_seconds', 'Availability']], duration);
    const total = Object.values(report.chats).reduce((sum, count) => sum + count, 0);
    metricCards([['Online \u00b7 Accepting chats', `${number(report.chats.online)} (${number(total ? report.chats.online / total * 100 : 0)}%)`, 'online', report.chats.online],
      ['Offline \u00b7 Not accepting chats', `${number(report.chats.offline)} (${number(total ? report.chats.offline / total * 100 : 0)}%)`, 'offline', report.chats.offline]]);
    const rows = $('reports-hourly').checked ? report.chat_hourly : report.chat_daily;
    chart('Number of chats by status', rows, 'online', number, total, [
      {key: 'online', label: 'Online', color: colors[0]}, {key: 'offline', label: 'Offline', color: colors[1]},
      {key: 'unknown', label: 'Belum diketahui', color: '#a2aab7'}]);
    pivot('Number of chats by status breakdown', rows.map(row => ({...row, total: row.online + row.offline + row.unknown})),
      [['total', 'Total'], ['online', 'Online'], ['offline', 'Offline'], ['unknown', 'Belum diketahui']]);
    $('reports-content').append(el('p', 'report-note',
      `Availability adalah gabungan waktu ketika setidaknya satu agen dapat menerima chat, bukan penjumlahan jam agen. Terukur: ${duration(report.known_seconds)}; belum diketahui: ${duration(report.unknown_seconds)}. Status saat kunjungan dimulai belum tercatat untuk ${number(report.chats.unknown)} kunjungan. Periode sebelum telemetry/jeda layanan tidak dianggap offline.`));
  }
  function queryParams() {
    return new URLSearchParams({...applied, tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
      brand: $('reports-group').value, owner: $('reports-owner').value});
  }
  async function rawDownload(source, format, control, formId = '') {
    const ticket = revision, query = queryParams();
    query.set('source', source); query.set('format', format);
    if (formId) query.set('form_id', formId);
    control.disabled = true; $('reports-error').textContent = '';
    try {
      const response = await request(`/api/agent/reports/export?${query}`), blob = await response.blob();
      if (!active || ticket !== revision) return;
      const url = URL.createObjectURL(blob), link = el('a', '');
      link.href = url; link.download = `reports-${source}-${data.daily[0].date}-${data.daily.at(-1).date}.${format}`;
      document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      if (active && ticket === revision) $('reports-error').textContent = error.message;
    } finally { control.disabled = false; }
  }
  function formsReport() {
    $('reports-content').append(el('p', 'report-note', 'Form is Pre-chat form. Jawaban dikelompokkan menurut widget, grup, dan versi pertanyaan saat form diisi.' +
      (canExportRaw() ? ' Ekspor memuat jawaban asli, termasuk ID/Username dan field teks pelanggan.' : '')));
    for (const form of data.forms) {
      const section = el('details', 'report-card report-form'); section.open = true;
      const heading = el('summary', 'report-card-heading', '');
      heading.append(document.createTextNode('Pre-chat form · '),
        groupIdentity(form.group_id, form.group_name),
        document.createTextNode(form.widget_id ? ` · ${form.widget_id}` : ''));
      section.append(heading);
      const meta = el('div', 'report-form-meta');
      meta.append(el('span', '', `First recorded in period: ${ChatUI.date(form.first_recorded)}`),
        el('span', '', `Filled out: ${number(form.filled)} times`), el('span', '', `Group: ${form.group_name}`));
      if (canExportRaw()) {
        const exportButton = button('Export CSV', () => rawDownload('forms', 'csv', exportButton, form.id));
        meta.append(exportButton);
      }
      section.append(meta);
      if (form.legacy_schema) section.append(el('p', 'report-note', 'Form historis: jenis/opsi pertanyaan lama tidak direkonstruksi dari pengaturan terbaru.'));
      for (const question of form.questions) {
        const block = el('div', 'report-question');
        block.append(el('h4', '', `${question.label} (${number(question.answers)} answers)`),
          el('p', 'report-note', `${question.type === 'unknown' ? 'Jenis lama tidak tercatat' : question.type}${question.required ? ' \u00b7 Required' : ''}`));
        if (!question.choices.length) block.append(el('p', 'report-note', canExportRaw() ?
          'Jawaban teks tersedia di ekspor form; tidak dikelompokkan menjadi statistik pilihan.' :
          'Jawaban teks tidak dikelompokkan menjadi statistik pilihan.'));
        for (const choice of question.choices) {
          const line = el('div', 'report-answer'), track = el('div', 'report-answer-track'), fill = el('span', '');
          fill.style.width = `${choice.percentage}%`; track.append(fill);
          line.append(el('span', '', choice.answer), track, el('strong', '', `${number(choice.percentage)}%`));
          line.title = `${number(choice.count)} / ${number(question.answers)} answers`; block.append(line);
        }
        section.append(block);
      }
      $('reports-content').append(section);
    }
    if (!data.forms.length) $('reports-content').append(el('p', 'report-empty', 'Tidak ada form pre-chat yang diisi sesuai filter.'));
  }
  function activityDay(value) {
    $('reports-period').value = 'custom'; $('reports-from').value = value; $('reports-to').value = value;
    try { applyDates(); } catch (error) { $('reports-error').textContent = error.message; }
  }
  function activityReport() {
    const section = el('section', 'report-card'), header = el('header', 'report-card-heading'), controls = el('div', 'report-activity-controls');
    header.append(el('h3', '', 'Agent activity'), button('Export CSV', () =>
      download([['date', 'Date'], ['name', 'Agent'], ['accepting_seconds', 'Accepting chats (seconds)'],
        ['not_accepting_seconds', 'Not accepting chats (seconds)'], ['logged_out_seconds', 'Logged out (seconds)'],
        ['unknown_seconds', 'Unknown (seconds)']], data.status_activity.days.flatMap(day => day.agents.map(agent => ({...agent, date: day.date}))))));
    const day = data.status_activity.days[0], date = el('input', '');
    date.type = 'date'; date.value = day.date; date.setAttribute('aria-label', 'Agent activity date');
    date.addEventListener('change', () => { if (date.value) activityDay(date.value); });
    const move = offset => {
      const value = new Date(`${day.date}T12:00:00Z`); value.setUTCDate(value.getUTCDate() + offset);
      activityDay(value.toISOString().slice(0, 10));
    };
    const label = el('label', 'report-check', 'HIDE INACTIVE AGENTS'), input = el('input', '');
    input.type = 'checkbox'; input.checked = hideInactive;
    input.addEventListener('change', () => { hideInactive = input.checked; render(); }); label.append(input);
    const previous = button('\u2039', () => move(-1)), next = button('\u203a', () => move(1));
    previous.setAttribute('aria-label', 'Previous day'); next.setAttribute('aria-label', 'Next day');
    controls.append(previous, date, next, label);
    section.append(header, controls);
    const legend = el('div', 'report-legend');
    for (const [state, title] of Object.entries(statusLabels)) {
      const item = el('span', '', title); item.append(el('i', `report-legend-dot report-status-${state}`)); legend.append(item);
    }
    section.append(legend);
    for (const day of data.status_activity.days) {
      const scroll = el('div', 'report-table-scroll'), grid = el('div', 'report-activity-grid');
      const heading = el('div', 'report-activity-row report-activity-head'), axis = el('div', 'report-activity-axis');
      const start = Date.parse(day.start), end = Date.parse(day.end), length = end - start;
      const clock = value => new Intl.DateTimeFormat('en-GB', {hour: '2-digit', minute: '2-digit', timeZone: data.timezone}).format(new Date(value));
      for (let position = start; position < end; position += 4 * 3600000) {
        const tick = el('span', '', clock(position)); tick.style.left = `${(position - start) / length * 100}%`; axis.append(tick);
      }
      const last = el('span', 'report-axis-end', clock(end)); axis.append(last);
      heading.append(el('span', '', day.date), axis);
      grid.append(heading);
      const agents = day.agents.filter(agent => !hideInactive || agent.accepting_seconds + agent.not_accepting_seconds > 0);
      for (const agent of agents) {
        const row = el('div', 'report-activity-row'), identity = el('div', 'report-activity-agent');
        const avatar = el('span', 'avatar'); ChatUI.avatar(avatar, agent.name);
        identity.append(avatar, el('span', '', agent.name));
        const timeline = el('div', 'report-activity-timeline'), track = el('div', 'report-activity-track');
        track.setAttribute('role', 'img'); track.setAttribute('aria-label', `${agent.name}, ${day.date}. Belum diketahui: ${duration(agent.unknown_seconds)}.`);
        for (const segment of agent.segments) {
          const bar = el('span', `report-status-${segment.state}`);
          bar.style.left = `${(Date.parse(segment.start) - start) / length * 100}%`;
          bar.style.width = `${(Date.parse(segment.end) - Date.parse(segment.start)) / length * 100}%`;
          bar.title = `${statusLabels[segment.state]}: ${clock(Date.parse(segment.start))} - ${clock(Date.parse(segment.end))}`;
          track.append(bar);
        }
        const summary = el('div', 'report-activity-summary');
        for (const key of ['accepting', 'not_accepting', 'logged_out']) {
          const item = el('span', '', `${statusLabels[key]}: `);
          item.append(el('strong', '', duration(agent.unknown_seconds && agent[`${key}_seconds`] === 0 ? null : agent[`${key}_seconds`])));
          summary.append(item);
        }
        timeline.append(track, summary); row.append(identity, timeline);
        grid.append(row);
      }
      scroll.append(grid); section.append(scroll);
      if (!agents.length) section.append(el('p', 'report-note', 'Tidak ada agen sesuai filter ini.'));
    }
    section.append(el('p', 'report-note', 'Bagian bergaris belum memiliki rekaman status atau di luar scope grup, bukan Logged out. Masa mendatang tetap kosong. Timeline mengikuti panjang hari lokal (termasuk hari DST 23/25 jam).'));
    $('reports-content').append(section);
  }
  function exportReport() {
    const section = el('section', 'report-card'), header = el('header', 'report-card-heading');
    header.append(el('h3', '', 'Generate report')); section.append(header);
    const fields = el('div', 'report-export-fields'), source = el('select', ''), format = el('select', '');
    source.setAttribute('aria-label', 'Data source'); format.setAttribute('aria-label', 'File format');
    source.replaceChildren(...[['chats', 'Chats'], ['tags', 'Tags usage'], ['activity', 'Agent activity'], ['forms', 'Chat form answers']]
      .map(([value, name]) => new Option(name, value)));
    format.replaceChildren(...['CSV', 'XLSX'].map(value => new Option(value, value.toLowerCase())));
    for (const [text, control] of [['Data source', source], ['File format', format]]) {
      const label = el('label', '', text); label.append(control); fields.append(label);
    }
    const generate = button('Download report', () => rawDownload(source.value, format.value, generate));
    fields.append(el('p', 'report-note', `Date range: ${data.daily[0].date} - ${data.daily.at(-1).date}. Filter grup/agen di atas tetap berlaku.`),
      generate, el('p', 'report-note', 'Unduh langsung CSV/XLSX. Tidak mengirim email atau menjadwalkan laporan. Catatan privat dan whisper tidak diekspor. Chat form answers memuat jawaban asli, termasuk ID/Username dan field teks pelanggan.'));
    section.append(fields); $('reports-content').append(section);
  }
  const dailyColumns = [['date', 'Date'], ['total_chats', 'Total chats', number], ['closed_chats', 'Closed chats', number],
    ['first_response_seconds', 'First response (seconds)', seconds], ['duration_seconds', 'Duration (seconds)', seconds]];
  // Matches LiveChat Agent performance: chats per assigned agent and their share of all chats in the filter.
  const agentColumns = [['name', 'Agent'], ['assigned_chats', 'Total chats', number],
    ['chat_share', '% of all chats', value => value == null ? '\u2014' : `${number(value)}%`],
    ['first_response_seconds', 'First resp.', seconds], ['duration_seconds', 'Chatting time', seconds],
    ['public_replies', 'Public replies', number]];
  const agentRows = () => data.agents.map(row => ({...row, chat_share: data.summary.total_chats
    ? row.assigned_chats / data.summary.total_chats * 100 : null}));
  function render() {
    clearCharts();
    const root = $('reports-content'); root.replaceChildren();
    if (!data) return;
    const s = data.summary;
    if (['last7', 'dashboard'].includes(current)) {
      const cards = el('div', 'report-kpis');
      for (const [label, value, metric, count] of [['Total chats', number(s.total_chats), 'total', s.total_chats], ['Closed chats', number(s.closed_chats), 'closed', s.closed_chats],
        ['Customers', number(s.customers)], ['First response time', seconds(s.first_response_seconds)],
        ['Chat duration', seconds(s.duration_seconds)], ['Public replies', number(s.agent_messages)]]) {
        const card = el('section', 'report-card report-kpi');
        const strong = el('strong', '');
        if (metric && count > 0) strong.append(drillButton(value, metric)); else strong.textContent = value;
        card.append(el('h3', '', label), strong); cards.append(card);
      }
      chart('Total chats', data.daily, 'total_chats'); root.append(cards);
      table('Chats by group', [['name', 'Group'], ['total_chats', 'Total chats', number], ['customers', 'Customers', number]], data.groups,
        false, (row, key) => key === 'total_chats' ? ['total', {brand: row.id}] : null);
    } else if (['total', 'duration', 'response'].includes(current)) {
      const key = current === 'duration' ? 'duration_seconds' : current === 'response' ? 'first_response_seconds' : 'total_chats';
      chart(definitions.get(current)[1], current === 'total' && $('reports-hourly').checked ? data.hourly : data.daily,
        key, current === 'total' ? number : seconds);
      if (current === 'total' && $('reports-hourly').checked) table('24-hour distribution',
        [['hour', 'Hour (local)'], ['total_chats', 'Total chats', number]], data.hourly,
        false, (row, key) => key === 'total_chats' ? ['total', row] : null);
      else table('Daily results', dailyColumns, data.daily, false, (row, key) => {
        const target = metricFor(key);
        return target ? [target[0], row, target[1]] : null;
      });
      if (current === 'response') table('First responding agents', agentColumns, agentRows(), false,
        (row, key) => key === 'assigned_chats' ? ['total', {owner: row.id}] : null);
    } else if (current === 'performance') {
      table('Agent performance', agentColumns, agentRows(), false,
        (row, key) => key === 'assigned_chats' ? ['total', {owner: row.id}] : null);
    } else if (current === 'tags') {
      tagsReport();
    } else if (current === 'missed') {
      missedReport();
    } else if (current === 'availability') {
      availabilityReport();
    } else if (current === 'forms') {
      formsReport();
    } else if (current === 'queued' || current === 'abandonment') {
      table('Antrean tercatat sejak fitur diaktifkan', [
        ['completed', 'Episode antrean sampai assignment'], ['wait_seconds', 'Rata-rata tunggu (detik)', seconds],
        ['abandoned', 'Ditutup saat masih mengantre'], ['data_since', 'Sampel pertama']
      ], [data.queue]);
      root.append(el('p', 'report-note', 'Hanya memakai transisi yang benar-benar tercatat. Antrean yang masih berjalan tidak dianggap selesai; histori sebelum fitur ini tidak direkonstruksi.'));
    } else if (current === 'activity') {
      activityReport();
    } else if (current === 'export') {
      exportReport();
    }
    if (['last7', 'dashboard', 'total', 'duration', 'response', 'performance'].includes(current)) {
      root.append(el('p', 'report-note', 'Durasi: kunjungan selesai non-legacy. First response: pesan pelanggan pertama ke balasan publik pertama agen/AI, tanpa catatan internal. Agen penanggung jawab = agen terakhir; waktu respons dikreditkan ke pengirim balasan pertama. Sampel yang tidak dapat diukur ditampilkan \u2014, bukan 0.'));
    }
    $('reports-generated').textContent = `This report was generated on ${ChatUI.date(data.generated_at)} at ${ChatUI.time(data.generated_at)}.`;
  }
  function showSaved() {
    const root = $('reports-content'); root.replaceChildren();
    const visible = saved.filter(entry => entry.report !== 'export' || canExportRaw());
    if (!visible.length) root.append(el('p', 'report-empty', 'Belum ada saved view. Buka laporan lalu pilih Save view.'));
    for (const entry of visible) {
      const node = button(entry.name, () => {
        $('reports-period').value = entry.period; $('reports-from').value = entry.start; $('reports-to').value = entry.end;
        $('reports-group').value = entry.group; $('reports-owner').value = entry.owner;
        if ($('reports-group').value !== entry.group || $('reports-owner').value !== entry.owner) {
          $('reports-error').textContent = 'Filter saved view tidak lagi tersedia untuk akun ini.'; return;
        }
        $('reports-group-filter').hidden = !entry.group; $('reports-agent-filter').hidden = !entry.owner;
        $('reports-add-group').disabled = !!entry.group; $('reports-add-agent').disabled = !!entry.owner;
        $('reports-hourly').checked = entry.hourly;
        try { applyDates(false); select(entry.report, true); } catch (error) { $('reports-error').textContent = error.message; }
      }, 'report-saved-view');
      node.append(el('span', '', definitions.get(entry.report)[1])); root.append(node);
    }
  }
  function select(id, preserve = false) {
    if (id === 'export' && !canExportRaw()) return;
    clearCharts();
    if (id === 'last7' && preserve && appliedPeriod !== 'last7') id = 'dashboard';
    revision++; data = null; current = id; selectedTags = null; menu();
    const definition = definitions.get(id), unavailable = definition?.[2];
    $('reports-title').textContent = id === 'saved' ? 'My saved views' : definition[1];
    $('reports-error').textContent = ''; $('reports-generated').textContent = '';
    $('reports-content').replaceChildren(); $('reports-content').removeAttribute('aria-busy');
    $('reports-filters').hidden = id === 'saved' || !!unavailable;
    $('reports-save-view').disabled = id === 'saved' || !!unavailable;
    $('reports-refresh').hidden = id === 'saved' || !!unavailable;
    $('reports-hourly-label').hidden = !['total', 'missed', 'tags', 'availability'].includes(id);
    $('reports-date-filter').hidden = id === 'activity';
    if (unavailable) {
      const panel = el('section', 'report-empty');
      panel.append(el('h3', '', 'Belum tersedia'), el('p', '', unavailable), el('p', '', 'Tidak ada angka perkiraan atau angka nol pengganti data.'));
      $('reports-content').append(panel); return;
    }
    if (id === 'saved') { showSaved(); return; }
    if (id === 'last7' && !preserve) { $('reports-period').value = 'last7'; applyDates(false); }
    if (id === 'activity' && !preserve) { $('reports-period').value = 'today'; applyDates(false); }
    load();
  }
  function applyDates(refresh = true) {
    const range = resolveRange($('reports-period').value, $('reports-from').value, $('reports-to').value);
    applied = range; appliedPeriod = $('reports-period').value;
    appliedStart = $('reports-from').value; appliedEnd = $('reports-to').value;
    if (current === 'last7' && appliedPeriod !== 'last7') {
      current = 'dashboard'; menu(); $('reports-title').textContent = 'Dashboard';
    }
    dateLabel(); $('reports-date-filter').open = false;
    if (refresh) load();
  }
  async function load() {
    clearCharts();
    const ticket = ++revision;
    data = null; $('reports-content').replaceChildren(el('p', 'report-empty', 'Memuat laporan...'));
    $('reports-content').setAttribute('aria-busy', 'true'); $('reports-error').textContent = '';
    $('reports-generated').textContent = '';
    try {
      const query = queryParams();
      const result = await (await request(`/api/agent/reports?${query}`)).json();
      if (!active || ticket !== revision) return;
      data = result;
      data.agents = ChatUI.operationalAgents(data.agents);
      for (const day of data.status_activity.days) day.agents = ChatUI.operationalAgents(day.agents);
      render();
    } catch (error) {
      if (active && ticket === revision) { $('reports-content').replaceChildren(); $('reports-error').textContent = error.message; }
    } finally { if (active && ticket === revision) $('reports-content').removeAttribute('aria-busy'); }
  }
  function leave() {
    clearCharts();
    active = false; revision++; data = null;
    $('reports-content').replaceChildren(); $('reports-error').textContent = ''; $('reports-generated').textContent = '';
    $('reports-content').removeAttribute('aria-busy');
    if ($('reports-save-dialog').open) $('reports-save-dialog').close();
  }
  async function open(fetcher, user, agents, range, agentId = '', archiveCallback = null) {
    request = fetcher; identity = user; resolveRange = range; openArchive = archiveCallback; active = true;
    $('reports-error').textContent = '';
    $('reports-timezone').textContent = `All reports are displayed in your local time - ${Intl.DateTimeFormat().resolvedOptions().timeZone}.`;
    const populate = (id, entries) => {
      $(id).replaceChildren(...entries.map(([value, name]) => new Option(name, value)));
    };
    populate('reports-group', [['', 'All groups'], ...user.visible_groups.map(id => [id, user.group_catalog.find(group => group.id === id)?.name || id])]);
    populate('reports-owner', [['', 'All agents'], ['mine', 'My stats'], ...agents.map(person => [person.id, person.name])]);
    $('reports-group-filter').hidden = true; $('reports-agent-filter').hidden = true;
    $('reports-add-group').disabled = false; $('reports-add-agent').disabled = false;
    $('reports-period').value = 'last7'; $('reports-hourly').checked = false; $('reports-custom-dates').hidden = true;
    if (agentId) {
      if (!agents.some(person => person.id === agentId)) throw new Error('Agen tidak lagi tersedia. Buka kembali Team.');
      $('reports-owner').value = agentId; $('reports-agent-filter').hidden = false; $('reports-add-agent').disabled = true;
    }
    applyDates(false); select(agentId ? 'performance' : 'last7', true);
    savedKey = `chat-platform-report-views:${identity.id}`;
    try {
      const values = JSON.parse(localStorage.getItem(savedKey) || '[]');
      if (!Array.isArray(values) || !values.every(item => item && typeof item.name === 'string' &&
        definitions.has(item.report) && !definitions.get(item.report)[2] &&
        ['today', 'yesterday', 'last7', 'last30', 'lastmonth', 'month', 'custom'].includes(item.period) &&
        ['start', 'end', 'group', 'owner'].every(key => typeof item[key] === 'string') && typeof item.hourly === 'boolean')) {
        throw new Error('Data saved views tidak valid.');
      }
      saved = values;
    } catch (error) { saved = []; $('reports-error').textContent = `Saved views gagal dibaca: ${error.message}`; }
  }
  for (const [kind, field] of [['group', 'group'], ['agent', 'owner']]) {
    $(`reports-add-${kind}`).addEventListener('click', () => {
      $(`reports-${kind}-filter`).hidden = false; $(`reports-add-${kind}`).disabled = true;
      $('reports-add-filter').open = false; $(`reports-${field}`).focus();
    });
    $(`reports-remove-${kind}`).addEventListener('click', () => {
      $(`reports-${field}`).value = ''; $(`reports-${kind}-filter`).hidden = true; $(`reports-add-${kind}`).disabled = false; load();
    });
    $(`reports-${field}`).addEventListener('change', load);
  }
  $('reports-period').addEventListener('change', () => {
    $('reports-custom-dates').hidden = $('reports-period').value !== 'custom';
    if ($('reports-period').value !== 'custom') {
      try { applyDates(); } catch (error) { $('reports-error').textContent = error.message; }
    }
  });
  $('reports-apply-dates').addEventListener('click', () => {
    try { applyDates(); } catch (error) { $('reports-error').textContent = error.message; }
  });
  $('reports-refresh').addEventListener('click', () => {
    try {
      if (appliedPeriod !== 'custom') applied = resolveRange(appliedPeriod);
      load();
    } catch (error) { $('reports-error').textContent = error.message; }
  });
  $('reports-hourly').addEventListener('change', render);
  $('reports-save-view').addEventListener('click', () => {
    $('reports-save-error').textContent = ''; $('reports-view-name').value = ''; $('reports-save-dialog').showModal();
  });
  $('reports-save-cancel').addEventListener('click', () => $('reports-save-dialog').close());
  $('reports-save-form').addEventListener('submit', event => {
    event.preventDefault();
    try {
      const name = $('reports-view-name').value.trim();
      if (!name || name.length > 80) throw new Error('Isi nama view, maksimal 80 karakter.');
      if (saved.some(entry => entry.name.toLowerCase() === name.toLowerCase())) throw new Error('Nama view sudah digunakan.');
      if (saved.length >= 50) throw new Error('Maksimal 50 saved views pada browser ini.');
      const next = [...saved, {name, report: current, period: appliedPeriod, start: appliedStart, end: appliedEnd,
        group: $('reports-group').value, owner: $('reports-owner').value, hourly: $('reports-hourly').checked}];
      localStorage.setItem(savedKey, JSON.stringify(next)); saved = next;
      $('reports-save-dialog').close();
    } catch (error) { $('reports-save-error').textContent = error.message; }
  });
  function tagUsage(group, tag) {
    $('reports-group').value = group;
    $('reports-group-filter').hidden = false; $('reports-add-group').disabled = true;
    select('tags', true); selectedTags = new Set([tag]);
  }
  return {open, leave, csv, tagUsage};
})();
