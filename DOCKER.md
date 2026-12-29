# Instalasi produksi dengan Docker Compose

Kebutuhan: server Linux dengan Docker Compose v2.21 atau lebih baru, serta domain yang dikelola Cloudflare. Tidak ada port yang perlu dibuka di server.

## 1. Buat tunnel

Di Cloudflare Zero Trust, buka **Networks > Tunnels**, buat tunnel baru (tipe Cloudflared), lalu salin tokennya. Tambahkan **Public Hostname** pada tunnel tersebut:

| Kolom | Isi |
|---|---|
| Subdomain / domain | hostname chat Anda, misalnya `livechat` + `example.com` |
| Service | `HTTP` → `127.0.0.1:8000` |

Gunakan tunnel khusus untuk instalasi ini. Jangan menjalankan token yang sama di instalasi lain.

## 2. Pasang

```bash
git clone https://github.com/jericojonas/onaxchat.git
cd onaxchat
cp .env.example .env
nano .env            # isi origin, IP admin, dan token tunnel
chmod 600 .env
docker compose up -d --build
```

## 3. Login admin

Jika `CHAT_ADMIN_PASSWORD` dikosongkan, lihat password awal:

```bash
docker compose exec app cat data/initial-admin-password.txt
```

Buka `https://hostname-anda/agent` dan login. Aktifkan **Menerima chat** di menu profil (pojok kiri bawah) agar chat masuk ditugaskan kepada Anda. Simpan password di pengelola password, lalu hapus file tersebut:

```bash
docker compose exec app rm data/initial-admin-password.txt
```

Halaman chat pelanggan dan kode pemasangan widget tersedia dari dashboard.

## Operasional

**IP internet Anda berubah** (panel agen menampilkan "IP tidak diizinkan"): perbarui `CHAT_ALLOWED_IPS` di `.env`, lalu jalankan `docker compose up -d`.

**Menambah akun** juga bisa lewat dashboard, atau:

```bash
docker compose exec app python manage.py create-agent --role admin
```

**Update:**

```bash
git pull && docker compose up -d --build
```

**Backup** (nama file tujuan harus belum ada):

```bash
docker compose exec app python manage.py backup --output data/backup.sqlite3
docker compose cp app:/app/data/backup.sqlite3 ./backup.sqlite3
docker compose exec app rm data/backup.sqlite3
```

Seluruh data ada di volume `onaxchat_data`. `docker compose down` mempertahankannya; `docker compose down -v` **menghapusnya**.

Database perkiraan lokasi ([IP Geolocation by DB-IP](https://db-ip.com), CC BY 4.0) diunduh otomatis dan diperbarui saat `docker compose up` bila sudah lebih dari 35 hari.

## Batasan

Paket ini memakai satu server dengan SQLite, tanpa worker AI, tanpa CAPTCHA pada chat pelanggan, dan tanpa backup terjadwal. Atur backup berkala ke luar server sebelum dipakai untuk pelanggan.
