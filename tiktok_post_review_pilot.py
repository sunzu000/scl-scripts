"""PC94 historical TikTok review pilot. No rendering, posting or Supabase writes."""
import argparse
import hashlib
import html
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode, urlsplit, parse_qs
from urllib.request import Request, urlopen
import unicodedata

SNAPSHOT = "31f53e56dd11cd0d2dab29e596ac7b7decedc2359948a620e5a421d0bbff6776"
DEFAULT_CLASS = r"F:\SCL\Google Drive\TEMP\M\TEST\PC94_ProjectClassification_20261129T002439Z.json"
DEFAULT_ROOT = r"F:\SCL\TikTok"
DB_ORIGIN = "https://anijyugrqffxlnlijtnb.supabase.co"
PATTERN = re.compile(r"^(\d{8})_(\d+)_(\d+)_(.+)\.mp4$", re.I)
STATES = {"approved": "投稿候補", "excluded": "投稿対象外", "repair": "要修正", "pending": "未確認"}

def load_ids(path, expected):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("完成ID一覧のSHA256が一致しません")
    d = json.loads(raw)
    ids = d["completed_ids"]
    if (d.get("host") != "USER-PC94" or not isinstance(ids, list)
            or any(type(i) is not int or i <= 0 for i in ids)
            or len(set(ids)) != d["completed"] or len(set(ids)) != len(ids)
            or set(ids).intersection(d["unavailable_ids"])):
        raise ValueError("完成ID一覧の形式が不正です")
    return set(ids), d["as_of_utc"]

def safe_path(path, root):
    try:
        return path.is_file() and path.resolve() == path.absolute() and path.resolve().is_relative_to(root)
    except OSError:
        return False

def scan(root, ids):
    found = {}
    for p in root.glob("????/??????/*_LIVE/song_clips_historical/*.mp4"):
        m = PATTERN.fullmatch(p.name)
        if not m or p.stem.lower().endswith("_tiktok"):
            continue
        date, no, sid, title = m.groups()
        sid = int(sid)
        if (sid not in ids or not re.fullmatch(re.escape(date) + r"(?:_\d+)?_LIVE", p.parent.parent.name, re.I)
                or date[:6] != p.parent.parent.parent.name
                or date[:4] != p.parent.parent.parent.parent.name
                or not safe_path(p, root)):
            continue
        found.setdefault(sid, []).append((p, date, int(no), title))
    return {i: v[0] for i, v in found.items() if len(v) == 1}, {i for i, v in found.items() if len(v) > 1}

def rest(table, params):
    origin = os.environ.get("SUPABASE_URL", "").rstrip("/")
    key = os.environ.get("SUPABASE_SECRET_KEY", "")
    if origin != DB_ORIGIN or not key:
        raise RuntimeError("既存のSUPABASE_URL / SUPABASE_SECRET_KEYを確認してください")
    headers = {"apikey": key, "Accept": "application/json"}
    if key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + key
    req = Request(origin + "/rest/v1/" + table + "?" + urlencode(params), headers=headers)
    try:
        with urlopen(req, timeout=15) as r:
            result = json.load(r)
        if not isinstance(result, list):
            raise ValueError()
        return result
    except Exception:
        raise RuntimeError("Supabase読み取り失敗: " + table) from None

def batched(table, field, values, select):
    vals = sorted(set(values))
    result = []
    for n in range(0, len(vals), 50):
        items = vals[n:n+50]
        if not all(re.fullmatch(r"[A-Za-z0-9_-]+", str(x)) for x in items):
            raise ValueError("Unexpected catalog identifier")
        result += rest(table, {"select": select, field: "in.(" + ",".join(map(str, items)) + ")"})
    return result

def catalog(ids):
    rows = batched("tiktok_live_songs", "live_song_id", ids,
                   "live_song_id,live_id,song_no,title,song_id,cover_song_id,needs_review,tiktok_video_id,tiktok_url,updated_at")
    lives = {x["live_id"]: x["live_date"] for x in batched("tiktok_lives", "live_id", [x["live_id"] for x in rows], "live_id,live_date")}
    songs = {x["song_id"]: x for x in batched("songs", "song_id", [x["song_id"] for x in rows if x["song_id"]], "song_id,song_title,artist_name,first_performed_date")}
    covers = {x["cover_song_id"]: x for x in batched("cover_songs", "cover_song_id", [x["cover_song_id"] for x in rows if x["cover_song_id"]], "cover_song_id,song_title,artist_name")}
    out = {}
    for x in rows:
        original = songs.get(x["song_id"])
        cover = covers.get(x["cover_song_id"])
        m = original or cover or {}
        out[x["live_song_id"]] = dict(x, date=lives.get(x["live_id"]), master_title=m.get("song_title"),
            kind="オリジナル曲" if original and not x["cover_song_id"] else "カバー曲" if cover and not x["song_id"] else "要確認",
            master_artist=m.get("artist_name"), first_date=m.get("first_performed_date"))
    return out

def fingerprint(p):
    s = p.stat()
    return str(s.st_size) + ":" + str(s.st_mtime_ns)

def normalize(s):
    return "".join(c for c in unicodedata.normalize("NFKC", s or "").casefold() if c.isalnum())

def eligibility(item, row):
    if not row:
        return "DB情報なし"
    if row.get("tiktok_url") or row.get("tiktok_video_id"):
        return "投稿済・要確認"
    p, date, no, title = item
    if str(row.get("date", "")).replace("-", "") != date or row.get("song_no") != no:
        return "日付・曲順不一致"
    if row["kind"] == "要確認" or not row["master_title"]:
        return "曲マスター未確定"
    if normalize(title) != normalize(row["master_title"]):
        return "ファイル名・正式曲名不一致"
    return ""

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=Path(DEFAULT_ROOT))
    ap.add_argument("--classification", type=Path, default=Path(DEFAULT_CLASS))
    ap.add_argument("--sha256", default=SNAPSHOT)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--state", type=Path, default=Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PC94_TikTok_review_pilot.sqlite3")
    args = ap.parse_args()
    root = args.root.resolve(strict=True)
    ids, asof = load_ids(args.classification, args.sha256)
    items, duplicates = scan(root, ids)
    db_error = ""
    try:
        rows = catalog(ids)
    except RuntimeError as e:
        rows, db_error = {}, str(e)
    token = secrets.token_urlsafe(32)
    with sqlite3.connect(args.state) as c:
        c.execute("create table if not exists review (id integer primary key, path text not null, fingerprint text not null, decision text not null, db_version text not null)")
    def state(i, p, row):
        with sqlite3.connect(args.state) as c:
            r = c.execute("select path,fingerprint,decision,db_version from review where id=?", (i,)).fetchone()
        if r and r[0] == str(p) and r[1] == fingerprint(p) and r[3] == str(row.get("updated_at")):
            return r[2]
        return "pending"
    def esc(x):
        return html.escape(str(x if x is not None else ""), quote=True)
    def page(body):
        return ("<!doctype html><html lang=ja><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
                "<title>PC94 TikTok投稿確認</title><style>body{font:16px system-ui,sans-serif;color:#222;background:#f6f7f9;max-width:1050px;margin:30px auto;padding:12px}h1{font-size:26px}a{color:#234f83}table{border-collapse:collapse;width:100%;background:white}td,th{padding:10px;text-align:left;border-bottom:1px solid #ddd}video{display:block;max-width:100%;max-height:67vh;margin:auto;background:#111}button,select{font:inherit;padding:9px;margin:5px}small{color:#666}section{background:white;padding:16px;border-radius:8px}.warn{color:#a34b16}</style>"
                "<h1>PC94 TikTok投稿確認・試験版</h1><p><a href='/'>一覧へ</a> ｜ 元動画・公開DB変更なし ｜ 加工・投稿は未実装</p>" + body).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass
        def valid_host(self):
            return self.headers.get("Host") in (f"127.0.0.1:{args.port}", f"localhost:{args.port}")
        def send_page(self, body, status=200):
            data = page(body)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; media-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            if not self.valid_host():
                self.send_error(403); return
            u = urlsplit(self.path)
            if u.path == "/":
                q = parse_qs(u.query)
                filter_state = q.get("state", ["all"])[0]
                try: n = max(1, int(q.get("page", ["1"])[0]))
                except ValueError: n = 1
                counts = dict.fromkeys(STATES, 0)
                counts["blocked"] = 0
                visible = []
                for i, item in sorted(items.items(), key=lambda x: (x[1][1], x[1][2], x[0]), reverse=True):
                    p = item[0]; row = rows.get(i, {})
                    try:
                        reason = eligibility(item, row)
                        s = "blocked" if reason or not safe_path(p, root) else state(i, p, row)
                    except OSError:
                        s, reason = "blocked", "ファイル変更"
                    counts[s] += 1
                    if filter_state in ("all", s):
                        visible.append((i, item, row, s, reason))
                labels = dict(STATES, blocked="保留")
                head = "<p>完成ID " + str(len(ids)) + " ｜ 一意動画 " + str(len(items)) + " ｜ 未発見 " + str(len(ids)-len(items)-len(duplicates)) + " ｜ 重複 " + str(len(duplicates)) + "</p><small>完成一覧基準: " + esc(asof) + "。新規完成は未取込。DB情報は起動時取得。</small>"
                head += "<p>" + " ｜ ".join(f"<a href='/?state={s}'>{esc(labels[s])} {counts[s]}</a>" for s in counts) + " ｜ <a href='/'>全件</a></p>"
                if db_error: head += "<p class=warn>" + esc(db_error) + "（判定保存不可）</p>"
                table = "<table><tr><th>日付</th><th>ID</th><th>曲名</th><th>状態</th><th>操作</th></tr>"
                for i, item, row, s, reason in visible[(n-1)*25:n*25]:
                    table += f"<tr><td>{esc(item[1])}</td><td>{i}</td><td>{esc(row.get('master_title') or item[3])}</td><td>{esc(reason or labels[s])}</td><td><a href='/review/{i}'>確認</a></td></tr>"
                nav = "".join(f"<a href='/?state={esc(filter_state)}&amp;page={k}'>{k}</a>　" for k in range(1, (len(visible)+24)//25+1))
                self.send_page(head + table + "</table><p>" + nav + "</p>")
                return
            m = re.fullmatch(r"/(review|video)/(\d+)", u.path)
            if not m or int(m[2]) not in items:
                self.send_error(404); return
            i = int(m[2]); item = items[i]; p = item[0]
            if not safe_path(p, root):
                self.send_error(404); return
            if m[1] == "video":
                self.video(p); return
            row = rows.get(i, {})
            reason = eligibility(item, row)
            form = ""
            if not reason:
                fp = fingerprint(p)
                form = f"<form method=post action='/review/{i}'><input type=hidden name=csrf value='{token}'><input type=hidden name=fp value='{esc(fp)}'><p>現在: {esc(STATES[state(i,p,row)])}</p>" + "".join(f"<button name=decision value='{s}'>{esc(label)}</button>" for s,label in STATES.items()) + "</form>"
            else:
                form = "<p class=warn>判定保存不可: " + esc(reason) + "</p>"
            self.send_page(f"<section><h2>{esc(row.get('master_title') or item[3])}</h2><p>ID {i} ｜ {esc(item[1])} ｜ {esc(row.get('kind'))} ｜ {esc(row.get('master_artist'))}</p><small>{esc(p.name)}</small><video controls preload=metadata src='/video/{i}'></video>{form}<p><small>判定はPC内の仮記録です。投稿候補は公開許諾の確定・投稿済を意味しません。</small></p></section>")
        def do_POST(self):
            if not self.valid_host():
                self.send_error(403); return
            m = re.fullmatch(r"/review/(\d+)", self.path)
            try: length = int(self.headers.get("Content-Length", "0"))
            except ValueError: length = 0
            if not m or int(m[1]) not in items or not 0 < length <= 4096:
                self.send_error(400); return
            form = parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
            get = lambda k: form.get(k, [""])[0]
            if not secrets.compare_digest(get("csrf"), token) or get("decision") not in STATES:
                self.send_error(403); return
            i = int(m[1]); item = items[i]; p = item[0]
            try:
                fresh = catalog({i}).get(i, {})
                if (not safe_path(p, root) or fingerprint(p) != get("fp")
                        or eligibility(item, fresh) or fresh != rows.get(i)):
                    raise ValueError("動画またはDB情報が変わりました。再起動して確認してください。")
                with sqlite3.connect(args.state) as c:
                    c.execute("insert into review values(?,?,?,?,?) on conflict(id) do update set path=excluded.path,fingerprint=excluded.fingerprint,decision=excluded.decision,db_version=excluded.db_version",
                              (i, str(p), get("fp"), get("decision"), str(fresh.get("updated_at"))))
            except (RuntimeError, ValueError, OSError, sqlite3.Error) as e:
                self.send_page("<p class=warn>" + esc(str(e)) + "</p>", 409); return
            self.send_response(303)
            self.send_header("Location", "/review/" + str(i))
            self.end_headers()
        def video(self, p):
            try:
                with p.open("rb") as f:
                    size = os.fstat(f.fileno()).st_size
                    start, end = 0, size-1
                    range_value = self.headers.get("Range")
                    if range_value:
                        m = re.fullmatch(r"bytes=(\d*)-(\d*)", range_value)
                        if not m or not (m[1] or m[2]):
                            self.send_error(416); return
                        if m[1]:
                            start = int(m[1]); end = min(end, int(m[2])) if m[2] else end
                        else:
                            start = max(0, size-int(m[2]))
                    if start > end or start >= size:
                        self.send_response(416); self.send_header("Content-Range", f"bytes */{size}"); self.end_headers(); return
                    self.send_response(206 if range_value else 200)
                    self.send_header("Content-Type", "video/mp4")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Length", str(end-start+1))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    if range_value: self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.end_headers()
                    f.seek(start); left = end-start+1
                    while left:
                        chunk = f.read(min(left, 256*1024))
                        if not chunk: break
                        self.wfile.write(chunk); left -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"http://127.0.0.1:{args.port} | completed={len(ids)} | unique={len(items)} | duplicate={len(duplicates)}", flush=True)
    if db_error: print(db_error, flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()

if __name__ == "__main__":
    main()
