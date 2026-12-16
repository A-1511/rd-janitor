import os
import time
import sqlite3
import requests
import pandas as pd
import streamlit as st
from datetime import datetime, timezone

# --- KONFIGURASI HALAMAN ---
st.set_page_config(
    page_title="Real-Debrid Vault & Janitor",
    page_icon="⚡",
    layout="wide"
)

BASE_URL = "https://api.real-debrid.com/rest/1.0"
DB_PATH = "rd_vault.db"

DEFAULT_WHITELIST = ["backup", "flac", "collection", "manga", "komik", "autocad"]
DEAD_STATUSES = {"magnet_error", "error", "virus", "dead"}
STUCK_STATUSES = {"downloading", "queued", "magnet_conversion"}


# --- FUNGSI PEMBANTU ---
def get_headers(token):
    return {"Authorization": f"Bearer {token}"}


def rd_request(method, endpoint, token, **kwargs):
    url = f"{BASE_URL}{endpoint}"
    while True:
        resp = requests.request(method, url, headers=get_headers(token), **kwargs)
        if resp.status_code == 429:
            time.sleep(2)
            continue
        resp.raise_for_status()
        return resp.json() if resp.content else None


@st.cache_data(ttl=60)
def fetch_all_items(endpoint, token):
    items = []
    page = 1
    while True:
        batch = rd_request("GET", endpoint, token, params={"limit": 100, "page": page})
        if not batch:
            break
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return items


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS archived_downloads (
            rd_id TEXT PRIMARY KEY,
            filename TEXT,
            filesize INTEGER,
            original_link TEXT,
            host TEXT,
            generated_at TEXT
        )
    """)
    conn.commit()
    return conn


def format_size(size_bytes):
    if not size_bytes:
        return "0 B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.2f} PB"


def get_age_hours(iso_str):
    if not iso_str:
        return 0
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    now_dt = datetime.now(timezone.utc)
    return (now_dt - dt).total_seconds() / 3600.0


# --- SIDEBAR (PENGATURAN & AKSI) ---
with st.sidebar:
    st.title("⚡ RD Control Panel")
    api_token = st.text_input(
        "Real-Debrid API Token",
        value=os.getenv("RD_API_TOKEN", ""),
        type="password",
        help="Otomatis terisi jika RD_API_TOKEN diset di Secrets"
    )

    if st.button("🔄 Refresh Data Cloud", use_container_width=True):
        st.cache_data.clear()
        st.rerun()

    st.divider()
    st.subheader("⚙️ Filter Janitor")
    max_days = st.number_input("Hapus usia > (hari)", min_value=1, max_value=730, value=180)
    max_size_gb = st.number_input("Hapus ukuran > (GB) jika > 30 hari", min_value=1.0, value=20.0)
    whitelist_input = st.text_input(
        "Whitelist Keywords (pisahkan koma)",
        value=", ".join(DEFAULT_WHITELIST)
    )
    whitelist_keywords = [w.strip().lower() for w in whitelist_input.split(",") if w.strip()]
    dry_run_mode = st.checkbox("Mode Simulasi (Dry Run)", value=True)


# --- KONTEN UTAMA ---
st.title("Real-Debrid Vault & Smart Janitor")

if not api_token:
    st.warning("Masukkan **Real-Debrid API Token** di sidebar sebelah kiri untuk memuat data.")
    st.stop()

try:
    torrents = fetch_all_items("/torrents", api_token)
    downloads = fetch_all_items("/downloads", api_token)
except Exception as e:
    st.error(f"Gagal terhubung ke Real-Debrid API: {e}")
    st.stop()

# Koneksi Database Lokal & Deduplikasi Tampilan
conn = init_db()
df_vault_raw = pd.read_sql_query(
    "SELECT filename, filesize, original_link, host, generated_at FROM archived_downloads ORDER BY generated_at DESC",
    conn
)
df_vault = df_vault_raw.assign(
    _fname_lower=df_vault_raw["filename"].str.strip().str.lower()
).drop_duplicates(subset=["_fname_lower", "filesize"]).drop(columns=["_fname_lower"])

# --- METRIK RINGKASAN ---
total_cloud_bytes = sum(t.get("bytes", 0) for t in torrents)
col1, col2, col3, col4 = st.columns(4)
col1.metric("Torrent Aktif", f"{len(torrents)} item")
col2.metric("Total Ukuran Cloud", format_size(total_cloud_bytes))
col3.metric("Riwayat Downloads Aktif", f"{len(downloads)} item")
col4.metric("Arsip Unik (SQLite)", f"{len(df_vault)} item")

st.divider()

# --- TABS NAVIGASI ---
tab_vault, tab_janitor, tab_unrestrict = st.tabs([
    "🗄️ Arsip Lokal (rd_vault.db)",
    "🧹 Smart Janitor",
    "🔗 Quick Unrestrict"
])

# TAB 1: ARSIP LOKAL & RE-UNRESTRICT
with tab_vault:
    st.subheader("Pencarian Arsip Unduhan")
    search_query = st.text_input("Cari nama file di database...", placeholder="Ketik judul film, anime, atau software...")

    filtered_df = df_vault.copy()
    if search_query:
        filtered_df = filtered_df[filtered_df["filename"].str.contains(search_query, case=False, na=False)]

    if filtered_df.empty:
        st.info("Belum ada data arsip yang cocok.")
    else:
        display_df = filtered_df.copy()
        display_df["Ukuran"] = display_df["filesize"].apply(format_size)
        display_df = display_df[["filename", "Ukuran", "host", "generated_at", "original_link"]]
        display_df.columns = ["Nama File", "Ukuran", "Hoster", "Tanggal", "Original Link"]
        st.dataframe(display_df, use_container_width=True, hide_index=True)

        st.markdown("#### Generate Ulang Direct Link dari Arsip")
        selected_file = st.selectbox("Pilih file untuk di-unrestrict ulang:", filtered_df["filename"].tolist())
        if st.button("⚡ Generate Direct Download Link"):
            orig_link = filtered_df[filtered_df["filename"] == selected_file]["original_link"].iloc[0]
            try:
                res = rd_request("POST", "/unrestrict/link", api_token, data={"link": orig_link})
                st.success(f"Berhasil! Ukuran: {format_size(res.get('filesize'))}")
                st.code(res.get("download"), language="text")
            except Exception as e:
                st.error(f"Gagal unrestrict: {e}")

# TAB 2: SMART JANITOR (TORRENTS + DOWNLOADS)
with tab_janitor:
    st.subheader("Pemindaian & Pembersihan Cloud (Torrents & Downloads)")

    candidates = []

    # 1. Pindai Torrents
    seen_hashes = {}
    sorted_torrents = sorted(torrents, key=lambda x: x.get("added", ""), reverse=True)

    for t in sorted_torrents:
        t_id = t["id"]
        fname = t.get("filename", "Unknown")
        status = t.get("status", "")
        t_hash = t.get("hash")
        progress = t.get("progress", 0)
        size_bytes = t.get("bytes", 0)
        size_gb = size_bytes / (1024 ** 3)
        age_hours = get_age_hours(t.get("added"))
        age_days = age_hours / 24.0
        whitelisted = any(kw in fname.lower() for kw in whitelist_keywords)

        reason = None
        if status in DEAD_STATUSES:
            reason = f"Status mati ({status})"
        elif t_hash and t_hash in seen_hashes:
            reason = "Duplikat hash"
        elif not whitelisted:
            if status in STUCK_STATUSES and progress == 0 and age_hours > 48:
                reason = f"Stuck 0% ({int(age_hours)} jam)"
            elif age_days > max_days:
                reason = f"Usia > {max_days} hari ({int(age_days)} hari)"
            elif size_gb > max_size_gb and age_days > 30:
                reason = f"Ukuran jumbo ({size_gb:.1f} GB) & usia {int(age_days)} hari"

        if t_hash and t_hash not in seen_hashes:
            seen_hashes[t_hash] = t_id

        if reason:
            candidates.append({
                "id": t_id,
                "Tipe": "Torrent",
                "Nama File": fname,
                "Ukuran": format_size(size_bytes),
                "Usia (Hari)": int(age_days),
                "Alasan": reason
            })

    # 2. Pindai Riwayat Downloads (Duplikat Nama+Ukuran & Usia)
    seen_downloads = set()
    sorted_downloads = sorted(downloads, key=lambda x: x.get("generated", ""), reverse=True)

    for d in sorted_downloads:
        d_id = d["id"]
        fname = d.get("filename", "Unknown")
        size_bytes = d.get("filesize") or 0
        age_days = get_age_hours(d.get("generated")) / 24.0
        whitelisted = any(kw in fname.lower() for kw in whitelist_keywords)
        dedup_key = (fname.strip().lower(), size_bytes)

        reason = None
        if dedup_key in seen_downloads:
            reason = "Duplikat nama & ukuran"
        else:
            seen_downloads.add(dedup_key)
            if not whitelisted and age_days > max_days:
                reason = f"Usia > {max_days} hari ({int(age_days)} hari)"

        if reason:
            candidates.append({
                "id": d_id,
                "Tipe": "Download",
                "Nama File": fname,
                "Ukuran": format_size(size_bytes),
                "Usia (Hari)": int(age_days),
                "Alasan": reason
            })

    if not candidates:
        st.success("Akun Real-Debrid bersih! Tidak ada torrent maupun riwayat download duplikat/kadaluarsa.")
    else:
        st.warning(f"Ditemukan **{len(candidates)} item** yang memenuhi kriteria penghapusan:")
        st.dataframe(pd.DataFrame(candidates).drop(columns=["id"]), use_container_width=True, hide_index=True)

        btn_label = "🔍 Jalankan Simulasi (Dry Run)" if dry_run_mode else f"🗑️ Hapus {len(candidates)} Item Sekarang"
        if st.button(btn_label, type="primary"):
            if dry_run_mode:
                st.info("Mode simulasi aktif. Hilangkan centang 'Mode Simulasi (Dry Run)' di sidebar untuk menghapus sungguhan.")
            else:
                progress_bar = st.progress(0)
                for idx, item in enumerate(candidates):
                    endpoint = (
                        f"/torrents/delete/{item['id']}"
                        if item["Tipe"] == "Torrent"
                        else f"/downloads/delete/{item['id']}"
                    )
                    rd_request("DELETE", endpoint, api_token)
                    time.sleep(0.3)
                    progress_bar.progress((idx + 1) / len(candidates))
                st.success(f"Selesai! {len(candidates)} item berhasil dihapus.")
                st.cache_data.clear()
                time.sleep(1)
                st.rerun()

# TAB 3: QUICK UNRESTRICT
with tab_unrestrict:
    st.subheader("Unrestrict Link Hoster / Magnet")
    raw_link = st.text_area("Tempel satu atau beberapa link (pisahkan dengan baris baru):", height=120)
    if st.button("🚀 Proses Semua Link"):
        links = [l.strip() for l in raw_link.splitlines() if l.strip()]
        if not links:
            st.warning("Masukkan minimal satu link.")
        else:
            for link in links:
                try:
                    if link.startswith("magnet:"):
                        res = rd_request("POST", "/torrents/addMagnet", api_token, data={"magnet": link})
                        st.success(f"Magnet ditambahkan (ID: {res.get('id')})")
                    else:
                        res = rd_request("POST", "/unrestrict/link", api_token, data={"link": link})
                        st.write(f"**{res.get('filename')}** ({format_size(res.get('filesize'))})")
                        st.code(res.get("download"), language="text")
                except Exception as e:
                    st.error(f"Gagal memproses {link}: {e}")

conn.close()
