# YouTube Live Streaming (Streamlit + FFmpeg)

Aplikasi Streamlit untuk melakukan live streaming ke YouTube (atau server RTMP lain) menggunakan **FFmpeg** dengan dukungan **Seamless Loop (bebas jeda)** dan dua mode:
1. **5 Video Playlist** — Memutar 1 hingga 5 video secara berurutan (bisa dari upload perangkat, link langsung, atau Google Drive).
2. **Video + MP3** — Memutar 1 video background secara loop tanpa jeda dengan playlist hingga 5 file MP3.

### Fitur Seamless Loop (Ultra-Smooth)
- **Ping-Pong Halus (Maju ↔ Mundur, Tanpa Potongan)**: Memutar video maju lalu mundur per segmen (hemat RAM) dengan menghapus frame duplikat di titik balik, sehingga tidak ada potongan maupun efek fade/bayangan ganda. Ideal untuk pemandangan, air, awan, api, partikel, dan animasi latar.
- **Crossfade Panjang (Melebur Halus)**: Menggabungkan ujung video dengan awal video dan antar-video dengan transisi dissolve panjang (`0.5–6.0` detik, default `2.5` detik) pada `30 fps` tanpa B-frame stutter serta sinkronisasi PTS presisi (`setts`) agar terasa mengalir terus.
- **Seamless Cepat**: Langsung memulai streaming tanpa pre-render (cocok untuk video berdurasi sangat panjang).

### Fitur Auto Caption (Teks Berwarna Otomatis)
- **Transkrip Suara Otomatis (Speech-to-Text)**: Mendeteksi ucapan atau lirik dari video maupun MP3 secara otomatis menggunakan `faster-whisper` (tanpa perlu upload SRT manual).
- **Gaya Teks Berwarna Per Kata**: Tersedia pilihan *Highlight Kata Aktif (TikTok/Reels)*, *Warna-Warni Per Kata (Rainbow Pop)*, *Karaoke Fill*, dan *Warna Tunggal*.
- **Kustomisasi Lengkap**: Slider ukuran teks (`24–110 px`), jumlah kata per baris, posisi (`Bawah`/`Tengah`/`Atas`), huruf kapital (`CAPS`), kotak latar transparan, serta *Color Picker* untuk warna teks utama, highlight aktif, dan garis tepi (*outline*), lengkap dengan pratinjau langsung.

## Struktur File
- `app.py` — Script utama aplikasi Streamlit.
- `requirements.txt` — Dependensi Python (`streamlit`, `gdown`, `faster-whisper`).
- `packages.txt` — Dependensi sistem untuk Streamlit Cloud (`ffmpeg`, `fonts-liberation`, `fonts-dejavu-core`).
- `.streamlit/config.toml` — Konfigurasi batas upload maksimal 600 MB.
- `.gitignore` — Mencegah folder sementara `uploads/` ikut terunggah ke GitHub.

## Cara Upload ke GitHub & Jalankan di Streamlit Cloud

1. **Upload ke GitHub**
   Buat repository baru di GitHub, lalu push seluruh isi folder ini:
   ```bash
   git init
   git add .
   git commit -m "Initial commit: Streamlit YouTube Live Streaming"
   git branch -M main
   git remote add origin https://github.com/<username>/<nama-repo>.git
   git push -u origin main
   ```

2. **Deploy di Streamlit Community Cloud**
   - Buka [share.streamlit.io](https://share.streamlit.io) dan login dengan akun GitHub Anda.
   - Klik **Create app** / **New app**.
   - Pilih repository GitHub Anda, branch `main`, dan **Main file path**: `app.py`.
   - Klik **Deploy**. Streamlit akan otomatis memasang `ffmpeg` dari `packages.txt` dan library Python dari `requirements.txt`.

3. **Menjalankan Secara Lokal (Opsional)**
   Pastikan `ffmpeg` sudah terpasang di sistem Anda, lalu jalankan:
   ```bash
   pip install -r requirements.txt
   streamlit run app.py
   ```
