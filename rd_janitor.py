import os
import time
import sqlite3
import requests
from datetime import datetime, timezone

API_TOKEN = os.getenv("RD_API_TOKEN")
if not API_TOKEN:
    raise ValueError("RD_API_TOKEN tidak ditemukan! Pastikan sudah dipasang di GitHub Secrets.")

BASE_URL = "https://api.real-debrid.com/rest/1.0"
HEADERS = {"Authorization": f"Bearer {API_TOKEN}"}
DB_PATH = "rd_vault.db"

# --- KONFIGURASI SMART FILTER ---
FILTER_CONFIG = {
    # 1. Kata kunci yang DILARANG dihapus (case-insensitive)
    "whitelist_keywords": ["backup", "flac", "collection", "manga", "komik", "autocad"],
    
    # 2. Hapus file besar yang sudah tua (Time-To-Live)
    "max_size_gb": 20.0,        # Batas ukuran file dalam GB
    "max_age_days": 30,         # Hapus jika lebih tua dari 30 hari (dan ukuran > max_size_gb)
    
    # 3. Hapus torrent yang macet/stuck (0% progress terlalu lama)
    "stuck_hours": 48,          # Hapus jika masih downloading/queued 0% setelah 48 jam
}

DEAD_STATUSES = {"magnet_error", "error", "virus", "dead"}
STUCK_STATUSES = {"downloading", "queued", "magnet_conversion"}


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


def rd_request(method, endpoint, **kwargs):
    url = f"{BASE_URL}{endpoint}"
    while True:
        resp = requests.request(method, url, headers=HEADERS, **kwargs)
        if resp.status_code == 429:
            time.sleep(2)
            continue
        resp.raise_for_status()
        return resp.json() if resp.content else None


def get_all_items(endpoint):
    items = []
    page = 1
    while True:
        batch = rd_request("GET", endpoint, params={"limit": 100, "page": page})
        if not batch:
            break
        items.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return items


def is_whitelisted(filename):
    if not filename:
        return False
    name_lower = filename.lower()
    return any(kw.lower() in name_lower for kw in FILTER_CONFIG["whitelist_keywords"])


def get_age_hours(added_iso_str):
    if not added_iso_str:
        return 0
    added_dt = datetime.fromisoformat(added_iso_str.replace("Z", "+00:00"))
    now_dt = datetime.now(timezone.utc)
    return (now_dt - added_dt).total_seconds() / 3600.0


def evaluate_torrent(torrent, seen_hashes):
    t_id = torrent["id"]
    filename = torrent.get("filename", "Unknown")
    status = torrent.get("status", "")
    t_hash = torrent.get("hash")
    progress = torrent.get("progress", 0)
    size_gb = torrent.get("bytes", 0) / (1024 ** 3)
    age_hours = get_age_hours(torrent.get("added"))
    age_days = age_hours / 24.0

    whitelisted = is_whitelisted(filename)

    # Filter 1: Status mati / error
    if status in DEAD_STATUSES:
        return True, f"Status mati ({status})"

    # Filter 2: Duplikat Hash (pertahankan yang paling baru)
    if t_hash:
        if t_hash in seen_hashes:
            return True, "Duplikat hash"
        seen_hashes[t_hash] = t_id

    # Jika masuk whitelist, lewati pengecekan usia, ukuran, dan stuck
    if whitelisted:
        return False, "Dilindungi Whitelist"

    # Filter 3: Torrent macet (0% progress melebihi batas jam)
    if status in STUCK_STATUSES and progress == 0 and age_hours > FILTER_CONFIG["stuck_hours"]:
        return True, f"Stuck 0% selama {int(age_hours)} jam"

    # Filter 4: Ukuran jumbo + usia kadaluarsa (TTL)
    if size_gb > FILTER_CONFIG["max_size_gb"] and age_days > FILTER_CONFIG["max_age_days"]:
        return True, f"Ukuran besar ({size_gb:.1f} GB) & usia {int(age_days)} hari"

    return False, "Aman"


def clean_torrents(dry_run=True):
    torrents = get_all_items("/torrents")
    print(f"Total torrent dipindai: {len(torrents)}\n")

    seen_hashes = {}
    to_delete = []

    torrents.sort(key=lambda x: x.get("added", ""), reverse=True)

    for t in torrents:
        should_delete, reason = evaluate_torrent(t, seen_hashes)
        if should_delete:
            to_delete.append((t["id"], t.get("filename"), reason))

    if not to_delete:
        print("Tidak ada torrent yang memenuhi kriteria penghapusan.")
        return

    for t_id, name, reason in to_delete:
        mode = "DRY-RUN" if dry_run else "DELETED"
        print(f"[{mode}] {name} -> Alasan: {reason}")
        if not dry_run:
            rd_request("DELETE", f"/torrents/delete/{t_id}")
            time.sleep(0.3)


def archive_downloads(conn):
    downloads = get_all_items("/downloads")
    cur = conn.cursor()
    new_records = 0

    for d in downloads:
        cur.execute("""
            INSERT OR IGNORE INTO archived_downloads 
            (rd_id, filename, filesize, original_link, host, generated_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            d["id"],
            d.get("filename"),
            d.get("filesize"),
            d.get("link"),
            d.get("host"),
            d.get("generated")
        ))
        if cur.rowcount > 0:
            new_records += 1

    conn.commit()
    print(f"Arsip SQLite diperbarui: +{new_records} entri baru.\n")


if __name__ == "__main__":
    db_conn = init_db()
    archive_downloads(db_conn)
    # Biarkan True untuk tes pertama (simulasi). Ubah ke False nanti kalau sudah yakin ingin menghapus sungguhan.
    clean_torrents(dry_run=False)
    db_conn.close()
