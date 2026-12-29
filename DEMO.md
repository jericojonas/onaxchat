# Demo publik OnaxChat

Branch `demo` berisi demo publik: setiap pengunjung mendapat sandbox sendiri, dilindungi Cloudflare Turnstile. Branch `main` tetap versi produk dan branch ini tidak di-merge ke sana.

## Pasang di server baru

Kebutuhan: Linux dengan Git, Docker, dan Docker Compose, serta domain yang dikelola Cloudflare.

### 1. Siapkan Cloudflare

- **Turnstile:** buat widget untuk domain demo, lalu catat site key dan secret key.
- **Tunnel:** buat tunnel (atau pakai tunnel demo yang lama), salin token connector-nya, lalu buat public hostname domain demo dengan service `http://onaxchat-demo:8000`.

### 2. Jalankan

```sh
git clone -b demo https://github.com/jericojonas/onaxchat.git
cd onaxchat
cp .env.example .env
chmod 600 .env
nano .env
docker compose up -d --build
```

Proses pertama mengunduh image dan database lokasi IP, sehingga butuh beberapa menit. Setelah itu buka `https://<domain-demo>`.

Jika pindah server dengan token yang sama, matikan connector di server lama. Selama keduanya aktif, pengunjung bisa diarahkan ke server mana saja.

## Perawatan

| Keperluan | Perintah |
| --- | --- |
| Status | `docker compose ps` |
| Log | `docker compose logs -f app cloudflared` |
| Ambil versi terbaru | `git pull && docker compose up -d --build` |
| Matikan | `docker compose down` |
| Hapus juga semua data demo | `docker compose down -v` |

Database lokasi IP diperbarui saat `docker compose up` jika usianya lebih dari 35 hari; jalankan `docker compose restart app` agar versi baru terpakai.

Data sandbox bersifat sementara dan tidak perlu dipindahkan.

## Memperbarui dari `main`

```sh
git checkout demo
git merge main
```

Lisensi mengikuti repositori (AGPL-3.0). Perkiraan lokasi memakai [IP Geolocation by DB-IP](https://db-ip.com) (CC BY 4.0).
