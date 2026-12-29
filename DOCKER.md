# Instalasi produksi dengan Docker Compose

Kebutuhan: server Linux dengan Docker Compose v2.21 atau lebih baru, serta domain yang dikelola Cloudflare. Tidak ada port yang perlu dibuka di server.

## 1. Buat tunnel

Jika server sudah menjalankan `cloudflared` di Docker, lewati langkah ini dan lihat [Memakai tunnel yang sudah ada](#memakai-tunnel-yang-sudah-ada).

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

Buka `https://hostname-anda/agent` dan login. Aktifkan **Menerima chat** di menu profil (pojok kiri bawah) agar chat masuk ditugaskan kepada Anda. Password sendiri dapat diganti lewat **Ganti password** di menu yang sama. Simpan password di pengelola password, lalu hapus file tersebut:

```bash
docker compose exec app rm data/initial-admin-password.txt
```

Halaman chat pelanggan dan kode pemasangan widget tersedia dari dashboard.

## Lupa password

- **Agen, atau admin yang punya rekan admin:** minta admin lain membuka menu **Tim**, pilih akun, lalu **··· > Reset password agen**.
- **Satu-satunya admin:** jalankan di server, dari folder instalasi:

```bash
docker compose exec app python manage.py reset-password --name admin
```

Ganti `admin` dengan nama akun Anda (huruf besar/kecil bebas). Jika nama salah, daftar akun ditampilkan. Ketik password baru dua kali (minimal 12 karakter; tidak tampil saat diketik). Semua sesi akun tersebut keluar, blokir percobaan login akun dihapus, dan **Menerima chat** perlu diaktifkan lagi. Data chat tidak berubah.

## Memakai tunnel yang sudah ada

Buat jaringan khusus yang hanya berisi `cloudflared` dan aplikasi ini, lalu sambungkan kontainer `cloudflared` Anda (ganti `nama-cloudflared`). Jangan sambungkan kontainer lain ke jaringan ini. Jika subnet sudah terpakai, pilih subnet lain dan isi `CHAT_EDGE_APP_IP` serta `CHAT_TRUSTED_PROXY_IPS` sesuai subnet tersebut.

```bash
docker network create --subnet 172.30.0.0/24 onaxchat-edge
docker network connect --ip 172.30.0.2 onaxchat-edge nama-cloudflared
```

Di `.env`, biarkan `TUNNEL_TOKEN` kosong dan isi:

```bash
COMPOSE_FILE=docker-compose.yml:docker-compose.shared-tunnel.yml
CHAT_TRUSTED_PROXY_IPS=172.30.0.2
```

Jalankan `docker compose up -d --build`, lalu tambahkan **Public Hostname** pada tunnel Anda dengan service `HTTP` → `onaxchat-livechat:8000`. Jika tunnel memiliki aturan wildcard (`*.domain`), letakkan hostname ini di atasnya.

Aplikasi hanya menerima koneksi dari IP `cloudflared` tersebut, dan hanya untuk hostname publik. Jika kontainer `cloudflared` dibuat ulang, jalankan lagi `docker network connect` di atas.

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
