# Contributing to OnaxChat

## Bahasa Indonesia

Terima kasih sudah tertarik berkontribusi. Untuk perubahan besar, perubahan API, atau perubahan skema/data, buka issue terlebih dahulu agar arah dan dampaknya dapat dibahas.

### Sebelum mengirim pull request

- Buat perubahan yang terfokus dan sertakan tes untuk perilaku baru atau yang diperbaiki.
- Perbarui README Bahasa Indonesia dan Inggris jika perubahan memengaruhi penggunaan atau fitur yang terlihat pengguna.
- Jangan menyertakan kredensial, data pelanggan, database lokal, konfigurasi deployment privat, atau keluaran/log yang sensitif.
- Pastikan kontribusi milik Anda atau Anda berhak untuk mengirimkannya. Cantumkan atribusi dan lisensi untuk materi pihak ketiga; jangan menyalin materi yang lisensinya tidak kompatibel.

### Menjalankan tes

Gunakan Python 3.11 dan Node.js 20:

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests
node --test tests/*.cjs
```

Pada pull request, jelaskan masalah yang diselesaikan, perubahan penting, tes yang dijalankan, serta keterbatasan yang diketahui. Untuk perubahan UI, sertakan tangkapan layar bila membantu dan aman untuk dibagikan.

## English

Thanks for your interest in contributing. For substantial changes, API changes, or schema/data changes, open an issue first so the direction and impact can be discussed.

### Before opening a pull request

- Keep changes focused and include tests for new or changed behavior.
- Update both Indonesian and English READMEs when a change affects user-facing features or usage.
- Do not include credentials, customer data, local databases, private deployment configuration, or sensitive logs/output.
- Ensure you own the contribution or have the right to submit it. Attribute and license third-party material; do not copy material with incompatible terms.

### Running tests

Use Python 3.11 and Node.js 20:

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests
node --test tests/*.cjs
```

In your pull request, explain the problem being solved, important changes, tests run, and known limitations. For UI changes, include a screenshot when useful and safe to share.
