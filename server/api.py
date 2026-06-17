#!/usr/bin/env python3
"""Doggo backend — accounts, cloud-synced dog profile, stimulation log, social feed.
Pure standard library (http.server + sqlite3). No external dependencies.
Run:  python3 server/api.py   (listens on :4500)
"""
import json, sqlite3, hashlib, hmac, secrets, os, datetime, mimetypes, posixpath, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)  # projektmappe (serverer også frontend-filerne)
DB = os.path.join(os.environ.get("DB_DIR", HERE), "doggo.db")
PORT = int(os.environ.get("PORT", 4500))

GOLD = "https://images.dog.ceo/breeds/"
DEMO_POSTS = [
    ("Luna", "border collie", "Amager Strand", GOLD+"collie-border/n02106166_1460.jpg",
     GOLD+"collie-border/n02106166_6512.jpg", "Strandhygge med Luna 🌊 Hun elsker at jagte bølgerne.", "6,1", "1:05", "410"),
    ("Sjokke", "gravhund", "Frederiksberg Have", GOLD+"dachshund/Dash_Dachshund_With_Hat.jpg",
     GOLD+"dachshund/Stretched_Dachshund.jpg", "Korte ben, langt hjerte ❤️ Sjokke gik faktisk 3 km i dag!", "3,0", "52", "180"),
    ("Bella", "labrador", "Dyrehaven", GOLD+"labrador/Toblerone_1.jpg",
     GOLD+"labrador/n02099712_2120.jpg", "Apportering på højt niveau 🎾 Bella henter ALT.", "5,4", "58", "365"),
]


def db():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE, pw_hash TEXT, salt TEXT, created TEXT);
    CREATE TABLE IF NOT EXISTS dogs(
      user_id INTEGER PRIMARY KEY, name TEXT, breed TEXT, age TEXT, city TEXT, photo TEXT);
    CREATE TABLE IF NOT EXISTS tokens(token TEXT PRIMARY KEY, user_id INTEGER, created TEXT);
    CREATE TABLE IF NOT EXISTS logs(
      user_id INTEGER, date TEXT, activity_id TEXT, UNIQUE(user_id, date, activity_id));
    CREATE TABLE IF NOT EXISTS posts(
      id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
      author_name TEXT, author_breed TEXT, author_place TEXT, author_photo TEXT,
      photo TEXT, caption TEXT, km TEXT, min TEXT, kcal TEXT, created TEXT);
    CREATE TABLE IF NOT EXISTS likes(post_id INTEGER, user_id INTEGER, UNIQUE(post_id, user_id));
    CREATE TABLE IF NOT EXISTS comments(
      id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER, user_id INTEGER, author TEXT, text TEXT, created TEXT);
    CREATE TABLE IF NOT EXISTS stories(user_id INTEGER PRIMARY KEY, photo TEXT, created TEXT);
    """)
    n = c.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
    if n == 0:
        now = datetime.datetime.utcnow().isoformat()
        for p in DEMO_POSTS:
            cur = c.execute("""INSERT INTO posts(user_id,author_name,author_breed,author_place,author_photo,photo,caption,km,min,kcal,created)
                         VALUES(NULL,?,?,?,?,?,?,?,?,?,?)""",
                      (p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8], now))
            pid = cur.lastrowid
            c.execute("INSERT INTO comments(post_id,user_id,author,text,created) VALUES(?,?,?,?,?)",
                      (pid, None, "Buster", "Sikke en flot tur! 🐾", now))
    c.commit()
    c.close()


def today_str():
    return datetime.date.today().isoformat()


def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 100000).hex()


def streak_for(c, uid):
    rows = c.execute("SELECT DISTINCT date FROM logs WHERE user_id=? ORDER BY date DESC", (uid,)).fetchall()
    days = set(r["date"] for r in rows)
    s = 0
    d = datetime.date.today()
    if d.isoformat() not in days:
        d = d - datetime.timedelta(days=1)
    while d.isoformat() in days:
        s += 1
        d = d - datetime.timedelta(days=1)
    return s


def dog_dict(c, uid):
    r = c.execute("SELECT name,breed,age,city,photo FROM dogs WHERE user_id=?", (uid,)).fetchone()
    if not r:
        return None
    return {"name": r["name"], "breed": r["breed"], "age": r["age"], "city": r["city"], "photo": r["photo"] or ""}


def story_for(c, uid):
    r = c.execute("SELECT photo FROM stories WHERE user_id=?", (uid,)).fetchone()
    return r["photo"] if r and r["photo"] else ""


def feed_list(c, uid):
    posts = c.execute("SELECT * FROM posts ORDER BY id DESC").fetchall()
    out = []
    for p in posts:
        likes = c.execute("SELECT COUNT(*) FROM likes WHERE post_id=?", (p["id"],)).fetchone()[0]
        liked = False
        if uid:
            liked = c.execute("SELECT 1 FROM likes WHERE post_id=? AND user_id=?", (p["id"], uid)).fetchone() is not None
        cmts = c.execute("SELECT author,text FROM comments WHERE post_id=? ORDER BY id", (p["id"],)).fetchall()
        out.append({
            "id": p["id"], "name": p["author_name"], "breed": p["author_breed"], "place": p["author_place"],
            "avatar": p["author_photo"], "photo": p["photo"], "caption": p["caption"],
            "km": p["km"], "min": p["min"], "kcal": p["kcal"],
            "likes": likes, "liked": liked,
            "comments": [{"n": x["author"], "t": x["text"]} for x in cmts],
        })
    return out


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode())
        except Exception:
            return {}

    def _uid(self, c):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        tok = auth[7:]
        r = c.execute("SELECT user_id FROM tokens WHERE token=?", (tok,)).fetchone()
        return r["user_id"] if r else None

    def do_OPTIONS(self):
        self._send(200, {})

    def serve_static(self):
        raw = urllib.parse.urlparse(self.path).path
        if raw in ("", "/"):
            raw = "/doggo.html"
        rel = posixpath.normpath(raw).lstrip("/")
        full = os.path.join(ROOT, rel)
        if (not os.path.abspath(full).startswith(os.path.abspath(ROOT))) or (not os.path.isfile(full)):
            self.send_response(404)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b"Not found")
            return
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        try:
            with open(full, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception:
            self.send_response(500)
            self.end_headers()

    def do_GET(self):
        if not self.path.startswith("/api/"):
            return self.serve_static()
        c = db()
        try:
            if self.path == "/api/health":
                return self._send(200, {"ok": True})
            if self.path == "/api/me":
                uid = self._uid(c)
                if not uid:
                    return self._send(401, {"error": "ikke logget ind"})
                u = c.execute("SELECT email FROM users WHERE id=?", (uid,)).fetchone()
                today = [r["activity_id"] for r in c.execute("SELECT activity_id FROM logs WHERE user_id=? AND date=?", (uid, today_str()))]
                return self._send(200, {"email": u["email"], "dog": dog_dict(c, uid), "today": today, "streak": streak_for(c, uid), "story": story_for(c, uid)})
            if self.path == "/api/feed":
                uid = self._uid(c)
                return self._send(200, {"posts": feed_list(c, uid)})
            return self._send(404, {"error": "not found"})
        finally:
            c.close()

    def do_PUT(self):
        c = db()
        try:
            if self.path == "/api/dog":
                uid = self._uid(c)
                if not uid:
                    return self._send(401, {"error": "ikke logget ind"})
                b = self._body()
                c.execute("""UPDATE dogs SET name=?, breed=?, age=?, city=?, photo=? WHERE user_id=?""",
                          (b.get("name", ""), b.get("breed", ""), b.get("age", ""), b.get("city", ""), b.get("photo", ""), uid))
                c.commit()
                return self._send(200, {"dog": dog_dict(c, uid)})
            return self._send(404, {"error": "not found"})
        finally:
            c.close()

    def do_POST(self):
        c = db()
        try:
            b = self._body()
            if self.path == "/api/signup":
                email = (b.get("email") or "").strip().lower()
                pw = b.get("password") or ""
                if not email or len(pw) < 4:
                    return self._send(400, {"error": "ugyldig email eller for kort kodeord (min. 4 tegn)"})
                if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                    return self._send(409, {"error": "der findes allerede en konto med den email"})
                salt = secrets.token_hex(16)
                now = datetime.datetime.utcnow().isoformat()
                cur = c.execute("INSERT INTO users(email,pw_hash,salt,created) VALUES(?,?,?,?)", (email, hash_pw(pw, salt), salt, now))
                uid = cur.lastrowid
                c.execute("INSERT INTO dogs(user_id,name,breed,age,city,photo) VALUES(?,?,?,?,?,?)",
                          (uid, b.get("dogName", "Min hund"), b.get("breed", ""), b.get("age", ""), b.get("city", ""), b.get("photo", "")))
                tok = secrets.token_hex(24)
                c.execute("INSERT INTO tokens(token,user_id,created) VALUES(?,?,?)", (tok, uid, now))
                c.commit()
                return self._send(200, {"token": tok, "email": email, "dog": dog_dict(c, uid), "today": [], "streak": 0, "story": ""})

            if self.path == "/api/login":
                email = (b.get("email") or "").strip().lower()
                pw = b.get("password") or ""
                u = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
                if not u or not hmac.compare_digest(u["pw_hash"], hash_pw(pw, u["salt"])):
                    return self._send(401, {"error": "forkert email eller kodeord"})
                tok = secrets.token_hex(24)
                c.execute("INSERT INTO tokens(token,user_id,created) VALUES(?,?,?)", (tok, u["id"], datetime.datetime.utcnow().isoformat()))
                c.commit()
                uid = u["id"]
                today = [r["activity_id"] for r in c.execute("SELECT activity_id FROM logs WHERE user_id=? AND date=?", (uid, today_str()))]
                return self._send(200, {"token": tok, "email": email, "dog": dog_dict(c, uid), "today": today, "streak": streak_for(c, uid), "story": story_for(c, uid)})

            uid = self._uid(c)
            if self.path == "/api/activity/toggle":
                if not uid:
                    return self._send(401, {"error": "ikke logget ind"})
                aid = b.get("id")
                date = b.get("date") or today_str()
                exists = c.execute("SELECT 1 FROM logs WHERE user_id=? AND date=? AND activity_id=?", (uid, date, aid)).fetchone()
                if exists:
                    c.execute("DELETE FROM logs WHERE user_id=? AND date=? AND activity_id=?", (uid, date, aid))
                else:
                    c.execute("INSERT OR IGNORE INTO logs(user_id,date,activity_id) VALUES(?,?,?)", (uid, date, aid))
                c.commit()
                today = [r["activity_id"] for r in c.execute("SELECT activity_id FROM logs WHERE user_id=? AND date=?", (uid, date))]
                return self._send(200, {"today": today, "streak": streak_for(c, uid)})

            if self.path == "/api/feed":  # create post
                if not uid:
                    return self._send(401, {"error": "ikke logget ind"})
                d = dog_dict(c, uid)
                now = datetime.datetime.utcnow().isoformat()
                c.execute("""INSERT INTO posts(user_id,author_name,author_breed,author_place,author_photo,photo,caption,km,min,kcal,created)
                             VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                          (uid, d["name"], d["breed"], d["city"], d["photo"], b.get("photo", d["photo"]),
                           b.get("caption", ""), b.get("km", "—"), b.get("min", "—"), b.get("kcal", "—"), now))
                c.commit()
                return self._send(200, {"posts": feed_list(c, uid)})

            if self.path == "/api/feed/like":
                if not uid:
                    return self._send(401, {"error": "ikke logget ind"})
                pid = b.get("id")
                if c.execute("SELECT 1 FROM likes WHERE post_id=? AND user_id=?", (pid, uid)).fetchone():
                    c.execute("DELETE FROM likes WHERE post_id=? AND user_id=?", (pid, uid))
                else:
                    c.execute("INSERT OR IGNORE INTO likes(post_id,user_id) VALUES(?,?)", (pid, uid))
                c.commit()
                likes = c.execute("SELECT COUNT(*) FROM likes WHERE post_id=?", (pid,)).fetchone()[0]
                liked = c.execute("SELECT 1 FROM likes WHERE post_id=? AND user_id=?", (pid, uid)).fetchone() is not None
                return self._send(200, {"likes": likes, "liked": liked})

            if self.path == "/api/story":
                if not uid:
                    return self._send(401, {"error": "ikke logget ind"})
                c.execute("INSERT OR REPLACE INTO stories(user_id,photo,created) VALUES(?,?,?)",
                          (uid, b.get("photo", ""), datetime.datetime.utcnow().isoformat()))
                c.commit()
                return self._send(200, {"ok": True})

            if self.path == "/api/feed/comment":
                if not uid:
                    return self._send(401, {"error": "ikke logget ind"})
                d = dog_dict(c, uid)
                c.execute("INSERT INTO comments(post_id,user_id,author,text,created) VALUES(?,?,?,?,?)",
                          (b.get("id"), uid, d["name"], b.get("text", ""), datetime.datetime.utcnow().isoformat()))
                c.commit()
                return self._send(200, {"ok": True})

            return self._send(404, {"error": "not found"})
        finally:
            c.close()


if __name__ == "__main__":
    init_db()
    print("Doggo API kører på http://0.0.0.0:%d (nåbar fra samme WiFi)" % PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
