import os
import sys
import time
import sqlite3
import argparse
import requests
from datetime import datetime, timezone

API_TOKEN = os.getenv("RD_API_TOKEN")
BASE_URL = "https://api.real-debrid.com/rest/1.0"
DB_PATH = "rd_vault.db"

# --- KONFIGURASI DEFAULT ---
DEFAULT_CONFIG = {
    "whitelist_keywords": ["backup", "flac", "collection", "manga", "komik", "autocad"],
    "max_size_gb": 20.0,
    "max_age_days": 30,
    "absolute_max_age_days": 180,
    "stuck_hours": 48,
}

DEAD_STATUSES = {"magnet_error", "error", "virus", "dead"}
STUCK_STATUSES = {"downloading", "queued", "magnet_conversion"}


def get_headers():
    if not API_TOKEN:
        print("Error: Environment variable RD_API_TOKEN belum diset!", file=sys.stderr)
        sys.exit(1)
    return {"Authorization": f"Bearer {API_TOKEN}"}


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
    headers = get_headers()
    while True:
        resp = requests.request(method, url, headers=headers, **kwargs)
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
    return any(kw.lower() in name_lower for kw in DEFAULT_CONFIG["whitelist_keywords"])


def get_age_hours(iso_str):
    if not iso_str:
        return 0
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    now_dt = datetime.now(timezone.utc)
    return (now_dt - dt).total_seconds() / 3600.0


def format_size(size_bytes):
    if not size_bytes:
        return "0 B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size_bytes < 1024:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024
    return f"{size_bytes:.2f} PB"


def evaluate_torrent(torrent, seen_hashes, max_days):
    t_id = torrent["id"]
    filename = torrent.get("filename", "Unknown")
    status = torrent.get("status", "")
    t_hash = torrent.get("hash")
    progress = torrent.get("progress", 0)
    size_gb = torrent.get("bytes", 0) / (1024 ** 3)
    age_hours = get_age_hours(torrent.get("added"))
    age_days = age_hours / 24.0

    if status in DEAD_STATUSES:
        return True, f"Status mati ({status})"

    if t_hash:
        if t_hash in seen_hashes:
            return True, "Duplikat hash"
        seen_hashes[t_hash] = t_id

    if is_whitelisted(filename):
        return False, "Dilindungi Whitelist"

    if status in STUCK_STATUSES and progress == 0 and age_hours > DEFAULT_CONFIG["stuck_hours"]:
        return True, f"Stuck 0% selama {int(age_hours)} jam"

    if age_days > max_days:
        return True, f"Usia > {max_days} hari ({int(age_days)} hari)"

    if size_gb > DEFAULT_CONFIG["max_size_gb"] and age_days > DEFAULT_CONFIG["max_age_days"]:
        return True, f"Ukuran besar ({size_gb:.1f} GB) & usia {int(age_days)} hari"

    return False, "Aman"


def deduplicate_vault_db(conn):
    """Hapus baris duplikat di tabel SQLite berdasarkan (filename, filesize), simpan yang terbaru."""
    cur = conn.cursor()
    cur.execute("""
        DELETE FROM archived_downloads
        WHERE rowid NOT IN (
            SELECT MIN(rowid)
            FROM (
                SELECT rowid, filename, filesize
                FROM archived_downloads
                ORDER BY generated_at DESC
            )
            GROUP BY LOWER(filename), filesize
        )
    """)
    deleted_rows = cur.rowcount
    conn.commit()
    return deleted_rows


# --- SUBCOMMAND HANDLERS ---

def cmd_clean(args):
    conn = init_db()
    dry_run = args.dry_run
    max_days = args.days

    # 1. Arsip & bersihkan /downloads (termasuk duplikat nama + ukuran)
    downloads = get_all_items("/downloads")
    downloads.sort(key=lambda x: x.get("generated", ""), reverse=True)

    cur = conn.cursor()
    new_records = 0
    dl_to_delete = []
    seen_downloads = set()

    for d in downloads:
        filename = d.get("filename", "Unknown")
        filesize = d.get("filesize") or 0
        dedup_key = (filename.strip().lower(), filesize)

        # Cek duplikat nama file + ukuran yang identik
        if dedup_key in seen_downloads:
            dl_to_delete.append((d["id"], filename, "Duplikat nama & ukuran"))
            continue

        seen_downloads.add(dedup_key)

        # Arsipkan versi unik/terbaru ke SQLite
        cur.execute("""
            INSERT OR IGNORE INTO archived_downloads 
            (rd_id, filename, filesize, original_link, host, generated_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            d["id"], filename, filesize,
            d.get("link"), d.get("host"), d.get("generated")
        ))
        if cur.rowcount > 0:
            new_records += 1

        # Cek usia > batas hari (default 180 hari)
        age_days = get_age_hours(d.get("generated")) / 24.0
        if not is_whitelisted(filename) and age_days > max_days:
            dl_to_delete.append((d["id"], filename, f"Usia {int(age_days)} hari"))

    conn.commit()
    print(f"Arsip SQLite diperbarui: +{new_records} entri baru.")

    if not dry_run:
        removed_vault_dups = deduplicate_vault_db(conn)
        if removed_vault_dups > 0:
            print(f"Arsip SQLite dibersihkan: -{removed_vault_dups} baris duplikat dihapus.")

    print(f"Total riwayat downloads dipindai: {len(downloads)}")

    if not dl_to_delete:
        print("-> Tidak ada riwayat downloads yang perlu dihapus.\n")
    else:
        for d_id, name, reason in dl_to_delete:
            mode = "DRY-RUN" if dry_run else "DELETED"
            print(f"[{mode} DOWNLOAD] {name} -> Alasan: {reason}")
            if not dry_run:
                rd_request("DELETE", f"/downloads/delete/{d_id}")
                time.sleep(0.3)
        print()

    # 2. Bersihkan /torrents
    torrents = get_all_items("/torrents")
    print(f"Total torrent dipindai: {len(torrents)}")

    seen_hashes = {}
    t_to_delete = []
    torrents.sort(key=lambda x: x.get("added", ""), reverse=True)

    for t in torrents:
        should_delete, reason = evaluate_torrent(t, seen_hashes, max_days)
        if should_delete:
            t_to_delete.append((t["id"], t.get("filename"), reason))

    if not t_to_delete:
        print("-> Tidak ada torrent yang memenuhi kriteria penghapusan.\n")
    else:
        for t_id, name, reason in t_to_delete:
            mode = "DRY-RUN" if dry_run else "DELETED"
            print(f"[{mode} TORRENT] {name} -> Alasan: {reason}")
            if not dry_run:
                rd_request("DELETE", f"/torrents/delete/{t_id}")
                time.sleep(0.3)
        print()

    conn.close()


def cmd_search(args):
    conn = init_db()
    cur = conn.cursor()
    keyword = f"%{args.query}%"
    cur.execute("""
        SELECT filename, filesize, original_link, generated_at 
        FROM archived_downloads 
        WHERE filename LIKE ? 
        ORDER BY generated_at DESC
    """, (keyword,))
    rows = cur.fetchall()
    conn.close()

    if not rows:
        print(f"Tidak ditemukan arsip dengan kata kunci: '{args.query}'")
        return

    print(f"Ditemukan {len(rows)} arsip untuk '{args.query}':\n")
    for idx, (name, size, link, date_str) in enumerate(rows, 1):
        print(f"{idx}. {name} ({format_size(size)})")
        print(f"   Tanggal : {date_str}")
        print(f"   Link    : {link}\n")


def cmd_unrestrict(args):
    print("Memproses unrestrict ke Real-Debrid...")
    res = rd_request("POST", "/unrestrict/link", data={"link": args.link})
    print(f"\nFile   : {res.get('filename')}")
    print(f"Ukuran : {format_size(res.get('filesize'))}")
    print(f"Direct : {res.get('download')}\n")


def cmd_stats(_args):
    torrents = get_all_items("/torrents")
    total_bytes = sum(t.get("bytes", 0) for t in torrents)
    
    conn = init_db()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*), COALESCE(SUM(filesize), 0) FROM archived_downloads")
    db_count, db_bytes = cur.fetchone()
    conn.close()

    print("=== Statistik Real-Debrid & Vault ===")
    print(f"Torrent Aktif di Cloud : {len(torrents)} item ({format_size(total_bytes)})")
    print(f"Arsip Lokal (SQLite)   : {db_count} item ({format_size(db_bytes)})")


def main():
    parser = argparse.ArgumentParser(
        prog="rd-janitor",
        description="CLI Manager, Archiver, dan Smart Janitor untuk Real-Debrid"
    )
    subparsers = parser.add_subparsers(dest="command")

    p_clean = subparsers.add_parser("clean", help="Arsipkan downloads & bersihkan torrent")
    p_clean.add_argument("--dry-run", action="store_true", help="Simulasi tanpa menghapus file")
    p_clean.add_argument("--days", type=int, default=DEFAULT_CONFIG["absolute_max_age_days"],
                         help="Batas usia maksimal dalam hari (default: 180)")
    p_clean.set_defaults(func=cmd_clean)

    p_search = subparsers.add_parser("search", help="Cari file di database arsip lokal")
    p_search.add_argument("query", help="Kata kunci nama file")
    p_search.set_defaults(func=cmd_search)

    p_unrestrict = subparsers.add_parser("unrestrict", help="Generate direct link dari RD")
    p_unrestrict.add_argument("link", help="Original link / hoster link")
    p_unrestrict.set_defaults(func=cmd_unrestrict)

    p_stats = subparsers.add_parser("stats", help="Tampilkan ringkasan akun & arsip")
    p_stats.set_defaults(func=cmd_stats)

    if len(sys.argv) == 1:
        args = parser.parse_args(["clean"])
    else:
        args = parser.parse_args()

    args.func(args)


if __name__ == "__main__":
    main()
