const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.attributes = {};
    this.textContent = '';
    this.handlers = {};
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this.attributes[name] = value; }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  get value() {
    if (this.tag === 'select') {
      const selected = this.children.find(node => Object.hasOwn(node.attributes, 'selected')) || this.children[0];
      return selected?.attributes.value;
    }
    return this._value || '';
  }
  set value(value) { this._value = value; }
  get options() { return this.children; }
}

async function render(data) {
  const card = new Element('section');
  const document = {
    createElement: tag => new Element(tag),
    getElementById: id => id === 'settings-panels-card' ? card : null
  };
  const source = fs.readFileSync(path.join(__dirname, '../static/harness.js'), 'utf8');
  const harness = vm.runInNewContext(source + '\nHarness;', {document});
  await harness.show('panels', async () => ({status: 200, json: async () => data}));
  function descendants(node) { return [node, ...node.children.flatMap(descendants)]; }
  return descendants(card);
}

test('panel integration offers one structured tool-list field and owner approval', async () => {
  const data = {
    is_owner: true, private_hosts_configured: true,
    connections: [{id: 'p1', name: 'Panel', base_url: 'https://example.test', auth_type: 'none', revision: 1}],
    tools: [{id: 't1', name: 'cek_akun', description: 'Baca akun', connection_id: 'p1',
      access: 'read', method: 'GET', path: '/members/{login_id}', parameters: {}, enabled: false, revision: 1}],
    runs: []
  };
  const nodes = await render(data);
  for (const text of ['Koneksi panel/dashboard admin', 'Panel', 'Tambah koneksi', 'Daftar tool (JSON)',
    'Simpan daftar tool', 'Setujui dan aktifkan tool baca', 'Nonaktifkan tool baca',
    'Riwayat eksekusi tool (50 terbaru)']) {
    assert.ok(nodes.some(node => node.textContent === text), text);
  }
  const field = nodes.find(node => node.tag === 'textarea');
  assert.equal(JSON.parse(field.value)[0].name, 'cek_akun');
  assert.ok(!nodes.some(node => node.textContent === 'Tambah tool'));
  const adminNodes = await render({...data, is_owner: false});
  assert.ok(!adminNodes.some(node => node.textContent === 'Setujui dan aktifkan tool baca'));
  assert.ok(nodes.some(node => node.textContent.includes('belum membaca tool otomatis')));
  assert.ok(nodes.some(node => node.textContent.includes('tidak dapat dihapus')));
  assert.ok(Object.hasOwn(nodes.find(node => node.textContent === 'Hapus').attributes, 'disabled'));
});

test('panel integration explains how to start when no connection exists', async () => {
  const nodes = await render({is_owner: false, private_hosts_configured: false, connections: [], tools: [], runs: []});
  assert.ok(nodes.some(node => node.textContent === 'Tambah koneksi panel'));
  assert.ok(nodes.some(node => node.textContent === 'Belum ada koneksi panel.'));
  assert.ok(!nodes.some(node => node.textContent.includes('tidak dapat dihapus')));
});
