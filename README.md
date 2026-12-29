# OnaxChat

**Platform live chat open source yang dapat Anda host sendiri.**

[English](README.en.md) · [GitHub](https://github.com/jericojonas/onaxchat) · [Laporan bug](https://github.com/jericojonas/onaxchat/issues)

[![CI](https://github.com/jericojonas/onaxchat/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/jericojonas/onaxchat/actions/workflows/ci.yml)

OnaxChat membantu tim melayani percakapan pelanggan melalui widget website dan inbox agen. Proyek ini berfokus pada pengalaman yang ringkas dan bersih, dengan opsi AI yang dapat dikonfigurasi sendiri.

## Latar belakang

OnaxChat lahir dari pengalaman menggunakan layanan live chat berbayar: biayanya bisa tinggi, termasuk model harga yang bertambah untuk setiap agen. Integrasi AI juga dapat menambah biaya—baik biaya layanan maupun harga penggunaan API. Di sisi lain, beberapa pilihan gratis memiliki fitur yang terlalu terbatas untuk dipakai sehari-hari.

Tujuan OnaxChat adalah menyediakan alternatif open source yang dapat di-host sendiri, tanpa biaya lisensi per agen dari OnaxChat, dengan fitur operasional yang praktis dan opsi integrasi AI. Onax berarti **On Axis**; huruf **O** juga mengingatkan pada *open source*.

Self-hosting bukan berarti tanpa biaya sama sekali: server, domain, backup, dan penggunaan API pihak ketiga tetap dapat menimbulkan biaya. OnaxChat tidak menyertakan kredit API.

## Arah pengembangan

Poros pengembangan OnaxChat:

- **Cepat dan praktis** untuk alur kerja dukungan pelanggan.
- **Ringkas dan mudah** dipahami, termasuk oleh pengguna baru.
- **Antarmuka bersih** yang mengutamakan informasi dan tindakan penting.
- **AI yang opsional dan dapat dikonfigurasi**, dengan kendali tetap di tangan operator dan agen.

## Fitur

### Widget pelanggan

- Widget per situs/grup dengan sapaan, pesan pembuka, logo, dan pengaturan routing.
- Formulir pra-chat yang dapat disesuaikan, termasuk pilihan grup dan field khusus.
- Riwayat percakapan pelanggan dan lampiran gambar, PDF, serta video.
- Halaman chat langsung yang dapat dibagikan atau ditautkan dari situs.

### Inbox agen

- Inbox real-time dengan pencarian dan filter.
- Assignment, transfer, takeover, supervisi, dan arsip percakapan.
- Tag, catatan internal, dan canned responses.
- Pengelolaan tim, grup, role (`admin`, `agent`, `bot`), kapasitas, dan status penerimaan chat.

### Laporan

- Ringkasan chat masuk, terlewat, antrean, waktu respons, dan durasi.
- Aktivitas dan performa agen serta ringkasan berdasarkan tag dan formulir.
- Ekspor laporan ke CSV.

### Integrasi AI (opsional)

- Provider yang didukung mencakup Gemini, OpenAI, dan Qwen.
- Knowledge Base untuk memberi konteks pada jawaban AI.
- Tool AI yang dikonfigurasi admin, serta handoff ke agen manusia.
- Kredensial dan pengaturan AI dikelola melalui AI Vault di sisi server.

AI perlu dikonfigurasi oleh operator dan tidak aktif sebagai layanan berbiaya yang disediakan OnaxChat. Jawaban AI dapat keliru; agen tetap perlu meninjau percakapan. Jika provider AI eksternal diaktifkan, data yang dikirim tunduk pada konfigurasi dan kebijakan provider tersebut.

## Memulai

### Persyaratan

- Python 3.11 atau lebih baru.
- SQLite (database bawaan). PostgreSQL HA memerlukan konfigurasi terpisah yang disiapkan operator dan hanya menerima host IPv4 privat RFC 1918.

### Instalasi lokal

```bash
git clone https://github.com/jericojonas/onaxchat.git
cd onaxchat
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Buat akun admin pertama. Perintah akan meminta nama akun dan kata sandi secara interaktif; kata sandi minimal 12 karakter.

```bash
python manage.py create-agent --role admin
```

Jalankan server lokal:

```bash
uvicorn app:app --host 127.0.0.1 --port 8000
```

Buka `http://127.0.0.1:8000/agent` dan masuk dengan akun admin yang dibuat. Data SQLite lokal dibuat di direktori `data/`.

### Lupa password

Admin lain dapat mereset password lewat menu **Tim**. Jika tidak ada admin lain, jalankan di server:

```bash
python manage.py reset-password --name NAMA_AKUN
```

Untuk instalasi Docker, lihat [Lupa password di DOCKER.md](DOCKER.md#lupa-password).

### Menghubungkan widget ke situs

Setelah membuat widget di pengaturan agent, OnaxChat menyediakan URL pratinjau dan snippet embed. Contoh bentuk snippet:

```html
<script defer src="https://CHAT_HOST/static/embed.js" data-widget="WIDGET_ID"></script>
```

Ganti host dan ID dengan nilai dari instalasi Anda, lalu atur origin situs yang diizinkan pada pengaturan widget. **Catatan:** loader embed yang tersedia saat ini tidak aktif pada browser sentuh/mobile. Untuk pengunjung mobile, gunakan halaman chat langsung `/chat/WIDGET_ID` atau integrasikan halaman tersebut dengan cara lain.

## Teknologi

- **Backend:** Python, FastAPI
- **Antarmuka:** HTML, CSS, JavaScript
- **Database:** SQLite secara default; PostgreSQL HA didukung dengan konfigurasi terpisah dan host IPv4 privat RFC 1918

Tes yang dijalankan CI:

```bash
python -m unittest discover -s tests
node --test tests/*.cjs
```

CI menggunakan Python 3.11 dan Node.js 20.

## Keamanan, biaya, dan batasan

- OnaxChat adalah perangkat lunak yang Anda host dan operasikan sendiri, bukan layanan hosting terkelola.
- Tidak ada biaya lisensi per agen dari OnaxChat dan tidak ada kredit penggunaan API yang disertakan. Biaya server, domain, backup, dan provider AI menjadi tanggung jawab operator.
- Survei/penilaian kepuasan pelanggan belum tersedia.
- Loader embed yang disediakan belum mendukung browser sentuh/mobile; lihat petunjuk integrasi di atas.
- Tersedia paket [Docker Compose dengan Cloudflare Tunnel](DOCKER.md) untuk satu server. Backup terjadwal, monitoring, dan pengamanan server tetap tanggung jawab operator.
- Jangan publikasikan kredensial atau data pelanggan. Gunakan HTTPS untuk deployment yang dapat diakses melalui jaringan dan tinjau kebijakan privasi provider sebelum mengaktifkan AI eksternal.

## Kontribusi

Laporan bug, saran, dan pull request dipersilakan melalui [GitHub Issues](https://github.com/jericojonas/onaxchat/issues) dan [Pull Requests](https://github.com/jericojonas/onaxchat/pulls). Baca [Panduan Kontribusi](CONTRIBUTING.md) dan [Code of Conduct](CODE_OF_CONDUCT.md). Untuk masalah keamanan, ikuti [Kebijakan Keamanan](SECURITY.md) dan jangan unggah detail kerentanan yang belum diperbaiki ke issue publik.

## Lisensi

OnaxChat dilisensikan di bawah [GNU AGPL-3.0-only](LICENSE). AGPLv3 memiliki ketentuan khusus untuk versi yang dimodifikasi dan memungkinkan interaksi jarak jauh melalui jaringan, termasuk kewajiban menawarkan Corresponding Source kepada pengguna yang berinteraksi dengannya. Baca [LICENSE](LICENSE) untuk ketentuan lengkap; ringkasan ini bukan nasihat hukum. Lihat [THIRD-PARTY-NOTICES](THIRD-PARTY-NOTICES) untuk atribusi dependensi.
