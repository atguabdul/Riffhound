#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Riffhound — يلقى أي أغنية ويضيفها
===========================================
تطبيق بواجهة رسومية يضيف أغاني وألبومات لسبوتيفاي من:
  • أسماء مكتوبة (سطر لكل أغنية)
  • روابط سبوتيفاي
  • صور (غلاف ألبوم، سكرين شوت لأغنية، قائمة أسماء…) عبر Gemini أو Ollama أو Claude
  • مقاطع فيديو/صوت أو روابطها (تيك توك، انستقرام، يوتيوب…): يتعرف على الأغاني مثل شازام،
    ويدوّر عليها في Spotify و YouTube Music و SoundCloud

التشغيل:
    pip install -r requirements.txt   (اختياري: النافذة المستقلة وميزة المقاطع)
    python riffhound.py
"""

import base64
import hashlib
import http.server
import importlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor

APP_TITLE = "Riffhound"
HERE = os.path.dirname(os.path.abspath(__file__))
# أيقونتك الشخصية (icon.png / icon.ico) إذا موجودة، وإلا الأيقونة الأصلية في assets/
ICON_PNG = os.path.join(HERE, "icon.png")
ICON_ICO = os.path.join(HERE, "icon.ico")
if not os.path.exists(ICON_PNG):
    ICON_PNG = os.path.join(HERE, "assets", "riffhound.png")
if not os.path.exists(ICON_ICO):
    ICON_ICO = os.path.join(HERE, "assets", "riffhound.ico")
PRESET_BG_DIR = os.path.join(HERE, "backgrounds")
PORT = 8888
BASE_URL = f"http://127.0.0.1:{PORT}"
REDIRECT_URI = f"{BASE_URL}/callback"
SCOPES = ("playlist-modify-public playlist-modify-private playlist-read-private "
          "playlist-read-collaborative user-library-modify user-library-read")
SPOTIFY_API = "https://api.spotify.com/v1"
DATA_DIR = os.path.join(os.path.expanduser("~"), ".riffhound")
_OLD_DATA_DIR = os.path.join(os.path.expanduser("~"), ".spotify_quick_add")
if not os.path.exists(DATA_DIR) and os.path.isdir(_OLD_DATA_DIR):
    try:
        os.rename(_OLD_DATA_DIR, DATA_DIR)   # ننقل إعداداتك من الاسم القديم
    except OSError:
        DATA_DIR = _OLD_DATA_DIR
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
CUSTOM_BG_DIR = os.path.join(DATA_DIR, "backgrounds")
BG_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]{1,80}\.(?:jpg|jpeg|png|webp)$")
DEFAULT_MODEL = "claude-sonnet-5-5"
MODELS = ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"]
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-flash-latest"]
OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_MODEL = "gemma3"
PROVIDERS = ("gemini", "ollama", "claude")
APP_TOKEN = secrets.token_urlsafe(24)   # يمنع أي موقع ثاني يكلم التطبيق

# ── سيرفر الحسابات ──
# حط هنا رابط الـ Worker حقك بعد ما ترفعه على Cloudflare (شوف server/README.md).
# إذا تركته فاضي، التطبيق يشتغل بدون حسابات.
AUTH_SERVER = "https://sqa-auth.kiritoatgu.workers.dev"


def auth_server():
    return (os.environ.get("SQA_AUTH_SERVER") or AUTH_SERVER or "").strip().rstrip("/")


# ── اللغة ──
_req = threading.local()


def cur_lang():
    lang = getattr(_req, "lang", None) or store.get("lang") or "ar"
    return "en" if lang == "en" else "ar"


def T(ar, en):
    return en if cur_lang() == "en" else ar


def MSG_PLAYLIST_LINK():
    return T("روابط البلاي لست ما تنفع هنا، حط روابط الأغاني", "Playlist links don't work here, use song links")


# ═══════════════════════════ التخزين ═══════════════════════════

class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {}
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def update(self, **kw):
        with self.lock:
            for k, v in kw.items():
                if v is None:
                    self.data.pop(k, None)
                else:
                    self.data[k] = v
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass


store = Store(CONFIG_PATH)
pending_logins = {}  # state -> code_verifier


# ═══════════════════════════ HTTP ═══════════════════════════

class ApiError(Exception):
    def __init__(self, status, message, service="spotify", retry_after=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.service = service
        self.retry_after = retry_after


USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Riffhound/1.0"


def http_json(method, url, headers=None, body=None, form=None, timeout=30, service="spotify"):
    headers = dict(headers or {})
    headers.setdefault("User-Agent", USER_AGENT)
    headers.setdefault("Accept", "application/json")
    data = None
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "ignore")
        msg = raw
        try:
            j = json.loads(raw)
            err = j.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or raw
            elif isinstance(err, str):
                msg = j.get("error_description") or err
        except ValueError:
            pass
        ra = e.headers.get("Retry-After") if e.headers else None
        raise ApiError(e.code, msg, service, int(ra) if ra and ra.isdigit() else None) from None
    except urllib.error.URLError as e:
        raise ApiError(0, T(f"ما فيه اتصال بالنت ({e.reason})", f"No internet connection ({e.reason})"), service) from None
    if not raw.strip():
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return {}


# ═══════════════════════════ تسجيل الدخول لسبوتيفاي ═══════════════════════════

_token_lock = threading.Lock()


def _store_token(tok):
    old = store.get("token") or {}
    tok = dict(tok)
    tok.setdefault("refresh_token", old.get("refresh_token"))
    tok["expires_at"] = time.time() + int(tok.get("expires_in", 3600)) - 90
    store.update(token=tok)
    return tok


def build_login_url():
    client_id = store.get("client_id")
    if not client_id:
        raise ApiError(400, T("حط الـ Client ID أول", "Add your Client ID first"), "app")
    verifier = secrets.token_urlsafe(64)[:100]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    pending_logins[state] = verifier
    return "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "state": state,
        "show_dialog": "true",
    })


def finish_login(code, state):
    verifier = pending_logins.pop(state, None)
    if not verifier:
        raise ApiError(400, T("انتهت جلسة الربط، جرّب مرة ثانية", "Sign-in expired, try again"), "app")
    tok = http_json("POST", "https://accounts.spotify.com/api/token", form={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "client_id": store.get("client_id"),
        "code_verifier": verifier,
    }, service="spotify_auth")
    _store_token(tok)
    me = spotify("GET", "/me")
    store.update(user={
        "id": me.get("id"),
        "name": me.get("display_name") or me.get("id"),
        "image": (me.get("images") or [{}])[0].get("url"),
    })


def access_token(force_refresh=False):
    with _token_lock:
        tok = store.get("token")
        if not tok:
            raise ApiError(401, "not logged in", "spotify_auth")
        if not force_refresh and time.time() < tok.get("expires_at", 0):
            return tok["access_token"]
        try:
            new = http_json("POST", "https://accounts.spotify.com/api/token", form={
                "grant_type": "refresh_token",
                "refresh_token": tok.get("refresh_token"),
                "client_id": store.get("client_id"),
            }, service="spotify_auth")
        except ApiError as e:
            if e.status in (400, 401):
                store.update(token=None)
                raise ApiError(401, "انتهت جلسة الدخول", "spotify_auth") from None
            raise
        return _store_token(new)["access_token"]


def spotify(method, path, params=None, body=None):
    url = path if path.startswith("http") else SPOTIFY_API + path
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    refreshed = False
    for attempt in range(4):
        headers = {"Authorization": f"Bearer {access_token()}"}
        try:
            return http_json(method, url, headers=headers, body=body)
        except ApiError as e:
            if e.status == 429 and attempt < 3:
                time.sleep(min(e.retry_after or 2, 15) + 0.5)
                continue
            if e.status == 401 and not refreshed:
                refreshed = True
                access_token(force_refresh=True)
                continue
            if e.status in (500, 502, 503) and attempt < 2:
                time.sleep(1.5)
                continue
            raise
    raise ApiError(429, T("سبوتيفاي رافض الطلبات حالياً", "Spotify is rejecting requests right now"), "spotify")


# ═══════════════════════════ أدوات سبوتيفاي ═══════════════════════════

def _pick_image(images):
    images = images or []
    if not images:
        return None
    images = sorted(images, key=lambda i: i.get("width") or 0)
    for img in images:
        if (img.get("width") or 0) >= 160:
            return img.get("url")
    return images[-1].get("url")


def norm_track(t):
    if not t or not t.get("uri"):
        return None
    album = t.get("album") or {}
    return {
        "type": "track",
        "uri": t["uri"],
        "id": t.get("id"),
        "name": t.get("name", ""),
        "artists": ", ".join(a.get("name", "") for a in t.get("artists") or []),
        "album": album.get("name", ""),
        "image": _pick_image(album.get("images")),
        "duration_ms": t.get("duration_ms"),
        "url": (t.get("external_urls") or {}).get("spotify"),
    }


def norm_album(a):
    if not a or not a.get("uri"):
        return None
    return {
        "type": "album",
        "uri": a["uri"],
        "id": a.get("id"),
        "name": a.get("name", ""),
        "artists": ", ".join(x.get("name", "") for x in a.get("artists") or []),
        "image": _pick_image(a.get("images")),
        "total_tracks": a.get("total_tracks"),
        "year": (a.get("release_date") or "")[:4],
        "url": (a.get("external_urls") or {}).get("spotify"),
    }


def search(q, kind="track", limit=5):
    q = q.strip()[:250]
    if not q:
        return []
    res = spotify("GET", "/search", {"q": q, "type": kind, "limit": min(limit, 10), "market": "from_token"})
    if kind == "album":
        return [x for x in (norm_album(a) for a in (res.get("albums") or {}).get("items") or []) if x]
    return [x for x in (norm_track(t) for t in (res.get("tracks") or {}).get("items") or []) if x]


def get_track(tid):
    return norm_track(spotify("GET", f"/tracks/{tid}", {"market": "from_token"}))


def get_album(aid):
    return norm_album(spotify("GET", f"/albums/{aid}", {"market": "from_token"}))


def album_track_uris(aid):
    uris, url = [], f"/albums/{aid}/tracks"
    params = {"limit": 50, "market": "from_token"}
    while url:
        res = spotify("GET", url, params)
        params = None
        uris += [t["uri"] for t in res.get("items") or [] if t and t.get("uri")]
        url = res.get("next")
    return uris


def playlist_uris(pid):
    uris, url = [], f"/playlists/{pid}/items"
    params = {"limit": 50}
    while url:
        res = spotify("GET", url, params)
        params = None
        for entry in res.get("items") or []:
            it = (entry or {}).get("item") or (entry or {}).get("track") or {}
            if it.get("uri"):
                uris.append(it["uri"])
        url = res.get("next")
    return uris


def my_playlists():
    me_id = (store.get("user") or {}).get("id")
    out, url, params = [], "/me/playlists", {"limit": 50}
    while url:
        res = spotify("GET", url, params)
        params = None
        for p in res.get("items") or []:
            if not p:
                continue
            owner = (p.get("owner") or {}).get("id")
            if owner != me_id and not p.get("collaborative"):
                continue
            count = (p.get("items") or p.get("tracks") or {}).get("total")
            out.append({"id": p["id"], "name": p.get("name") or T("بدون اسم", "Untitled"),
                        "image": _pick_image(p.get("images")), "count": count})
        url = res.get("next")
    return out


def create_playlist(name, public=False):
    p = spotify("POST", "/me/playlists", body={
        "name": name[:100], "public": public,
        "description": "Riffhound",
    })
    return {"id": p["id"], "name": p.get("name", name), "url": (p.get("external_urls") or {}).get("spotify")}


def add_to_playlist(pid, uris):
    for i in range(0, len(uris), 100):
        spotify("POST", f"/playlists/{pid}/items", body={"uris": uris[i:i + 100]})


def library_contains(uris):
    out = []
    for i in range(0, len(uris), 40):
        chunk = uris[i:i + 40]
        res = spotify("GET", "/me/library/contains", {"uris": ",".join(chunk)})
        out += list(res) if isinstance(res, list) else [False] * len(chunk)
    return out


def save_to_library(uris):
    for i in range(0, len(uris), 40):
        spotify("PUT", "/me/library", {"uris": ",".join(uris[i:i + 40])})


# ═══════════════════════════ فهم المدخلات ═══════════════════════════

LINK_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-z\-]+/)?(?:embed/)?|spotify:)(track|album|playlist)[/:]([A-Za-z0-9]{22})")
SHORT_RE = re.compile(r"https?://(?:spotify\.link|spotify\.app\.link)/\S+")
ALBUM_PREFIX = re.compile(r"^\s*(?:ألبوم|البوم|album)\s*[:：\-]\s*", re.I)
TRACK_PREFIX = re.compile(r"^\s*(?:أغنية|اغنية|أغنيه|اغنيه|song|track)\s*[:：\-]\s*", re.I)


def expand_short_link(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as r:
            final = r.geturl()
            if LINK_RE.search(final):
                return final
            html = r.read(200000).decode("utf-8", "ignore")
            m = LINK_RE.search(html)
            return m.group(0) if m else url
    except Exception:
        return url


def clean_line(line):
    s = line.strip()
    s = re.sub(r"^[\-•\*●▪·]+\s*", "", s)
    s = re.sub(r"^\(?\d{1,3}[\.\)\-:]\s+", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def result(query, source, matches, note=""):
    return {
        "query": query,
        "source": source,
        "status": "found" if matches else "missing",
        "match": matches[0] if matches else None,
        "alternatives": matches[1:],
        "note": note,
    }


def resolve_line(line, default_kind):
    s = clean_line(line)
    if not s:
        return None
    short = SHORT_RE.search(s)
    if short:
        s = expand_short_link(short.group(0))
    m = LINK_RE.search(s)
    if m:
        kind, sid = m.groups()
        if kind == "track":
            t = get_track(sid)
            return result(s, T("رابط", "Link"), [t] if t else [])
        if kind == "album":
            a = get_album(sid)
            return result(s, T("رابط", "Link"), [a] if a else [])
        return result(s, T("رابط", "Link"), [], MSG_PLAYLIST_LINK())

    kind = default_kind
    if ALBUM_PREFIX.match(s):
        kind, s = "album", ALBUM_PREFIX.sub("", s)
    elif TRACK_PREFIX.match(s):
        kind, s = "track", TRACK_PREFIX.sub("", s)

    q = re.sub(r"\s+[\-–—|/]\s+", " ", s)
    q = re.sub(r"\s+(?:by|ل|لـ)\s+", " ", q)
    matches = search(q, kind, 5)
    return result(s, T("نص", "Text"), matches)


def resolve_ai_item(item, source):
    kind = "album" if item.get("type") == "album" else "track"
    title = (item.get("title") or "").strip()
    artist = (item.get("artist") or "").strip()
    if not title:
        return None
    shown = f"{title} - {artist}" if artist else title
    matches = []
    if artist:
        field = "album" if kind == "album" else "track"
        try:
            matches = search(f"{field}:{title} artist:{artist}", kind, 5)
        except ApiError as e:
            if e.status != 400:
                raise
    if not matches:
        matches = search(f"{title} {artist}".strip(), kind, 5)
    return result(shown, source, matches)


def parallel(fn, items, workers=6):
    lang = cur_lang()

    def run(x):
        _req.lang = lang
        return fn(x)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(run, items))


# ═══════════════════════════ التعرف على الصور ═══════════════════════════

VISION_PROMPT = """You identify music in an image so it can be added to Spotify.
The image may be: an album/single cover (with or without text), a screenshot of a song or "now playing" screen from any app (Spotify, Apple Music, Anghami, YouTube, TikTok, Shazam…), a list of song names (handwritten, notes app, chat message), a tracklist, a poster, etc.

Reply with ONLY this JSON, nothing else:
{"items":[{"type":"track","title":"...","artist":"..."}]}

Rules:
- A cover art on its own → ONE item with "type":"album" (title = album/single name). Recognise well-known covers from your own knowledge even when no text is printed on them.
- A screen focused on one specific song → "type":"track".
- A list of songs → one "track" item per song, in the order shown.
- If the image explicitly says it is an album/EP → "album".
- Keep names exactly as they would appear on Spotify, in their original script (Arabic stays Arabic). Do not translate. Fix obvious OCR typos.
- "artist" is the main artist; use "" if it cannot be determined.
- If no music can be identified → {"items":[]}"""


def _split_data_url(data_url):
    m = re.match(r"data:(image/[\w.+\-]+);base64,(.+)$", data_url, re.S)
    if not m:
        raise ApiError(400, T("صيغة الصورة مو مدعومة", "Unsupported image format"), "app")
    media_type, b64 = m.groups()
    if media_type not in ("image/jpeg", "image/png", "image/gif", "image/webp"):
        media_type = "image/jpeg"
    return media_type, b64


def _parse_items(text):
    try:
        j = json.loads(text[text.index("{"): text.rindex("}") + 1])
        items = j.get("items") or []
    except ValueError:
        items = []
    return [i for i in items if isinstance(i, dict) and i.get("title")][:60]


def ai_provider():
    p = store.get("ai_provider")
    if p in PROVIDERS:
        return p
    return "claude" if store.get("anthropic_key") else "gemini"


def ai_ready():
    p = ai_provider()
    if p == "gemini":
        return bool(store.get("gemini_key"))
    if p == "claude":
        return bool(store.get("anthropic_key"))
    return True  # ollama: نتأكد وقت التشغيل


LYRICS_PROMPT = """Identify the song these lyrics come from. The lyrics may be partial, misremembered, misspelled, translated, or Arabic written in Latin letters (Arabizi). Any language.

Reply with ONLY this JSON, nothing else:
{"items":[{"type":"track","title":"...","artist":"...","confidence":0.0}]}

Rules:
- Up to 3 candidates, best first. confidence is 0..1.
- Names exactly as they would appear on Spotify, in their original script (Arabic stays Arabic). Do not translate titles.
- If you genuinely have no idea → {"items":[]}

Lyrics:
"""


def claude_call(prompt, image=None):
    key = store.get("anthropic_key")
    if not key:
        raise ApiError(400, "need key", "ai_key")
    content = []
    if image:
        content.append({"type": "image", "source": {"type": "base64", "media_type": image[0], "data": image[1]}})
    content.append({"type": "text", "text": prompt})
    res = http_json("POST", "https://api.anthropic.com/v1/messages", headers={
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
    }, body={
        "model": store.get("model") or DEFAULT_MODEL,
        "max_tokens": 2000,
        "messages": [{"role": "user", "content": content}],
    }, timeout=120, service="claude")
    return "".join(b.get("text", "") for b in res.get("content") or [] if b.get("type") == "text")


_gemini_working = {}


def gemini_call(prompt, image=None):
    key = store.get("gemini_key")
    if not key:
        raise ApiError(400, "need key", "ai_key")
    parts = []
    if image:
        parts.append({"inline_data": {"mime_type": image[0], "data": image[1]}})
    parts.append({"text": prompt})
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    chosen = store.get("gemini_model") or GEMINI_MODELS[0]
    # لو الموديل المختار انشال أو ما له طبقة مجانية، نجرب اللي بعده تلقائياً
    order = [_gemini_working.get(chosen, chosen)] + [m for m in GEMINI_MODELS if m != chosen]
    last = None
    for model in dict.fromkeys(order):
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        try:
            try:
                res = http_json("POST", url, headers={"x-goog-api-key": key}, body=payload,
                                timeout=120, service="gemini")
            except ApiError as e:
                if e.status != 401:
                    raise
                # بعض مفاتيح AQ. الجديدة تقبل ?key= بس
                res = http_json("POST", url + "?key=" + urllib.parse.quote(key, safe=""), body=payload,
                                timeout=120, service="gemini")
        except ApiError as e:
            last = e
            if e.status == 404 or (e.status in (400, 429) and "limit: 0" in e.message):
                continue  # موديل غير متاح لهالمفتاح، جرّب اللي بعده
            raise
        _gemini_working[chosen] = model
        cparts = ((res.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return "".join(x.get("text", "") for x in cparts if not x.get("thought"))
    raise last or ApiError(404, "no model", "gemini")


_ollama_tags = {"t": 0, "names": []}


def ollama_installed(force=False):
    if force or time.time() - _ollama_tags["t"] > 60:
        try:
            tags = http_json("GET", f"{OLLAMA_URL}/api/tags", timeout=4, service="ollama")
            _ollama_tags["names"] = [m.get("name") or m.get("model") for m in tags.get("models") or []]
        except ApiError:
            _ollama_tags["names"] = []
        _ollama_tags["t"] = time.time()
    return [n for n in _ollama_tags["names"] if n]


def resolve_ollama_model(name):
    """gemma3 → gemma3:4b إذا هذا اللي مثبت عندك."""
    names = ollama_installed()
    if not names or name in names or f"{name}:latest" in names:
        return name
    base = name.split(":")[0]
    same = [n for n in names if n.split(":")[0] == base]
    if same:
        store.update(ollama_model=same[0])
        return same[0]
    return name


def ollama_call(prompt, image=None):
    model = resolve_ollama_model(store.get("ollama_model") or DEFAULT_OLLAMA_MODEL)
    msg = {"role": "user", "content": prompt}
    if image:
        msg["images"] = [image[1]]
    body = {"model": model, "stream": False, "format": "json", "think": False,
            "options": {"temperature": 0.2}, "messages": [msg]}
    try:
        res = http_json("POST", f"{OLLAMA_URL}/api/chat", body=body, timeout=300, service="ollama")
    except ApiError as e:
        if e.status == 400 and "think" in e.message.lower():
            body.pop("think")  # نسخ Ollama القديمة أو موديلات ما تدعم الخيار
            res = http_json("POST", f"{OLLAMA_URL}/api/chat", body=body, timeout=300, service="ollama")
        else:
            raise
    return (res.get("message") or {}).get("content", "")


PROVIDER_NAMES = {"gemini": "Gemini", "ollama": "Ollama", "claude": "Claude"}
_fallback_notes = []
_fallback_lock = threading.Lock()


def _provider_usable(p):
    if p == "gemini":
        return bool(store.get("gemini_key"))
    if p == "claude":
        return bool(store.get("anthropic_key"))
    return True


def ai_call(prompt, image=None):
    fns = {"gemini": gemini_call, "ollama": ollama_call, "claude": claude_call}
    primary = ai_provider()
    order = [primary]
    if store.get("ai_fallback", True):
        order += [p for p in ("gemini", "ollama", "claude") if p != primary and _provider_usable(p)]
    first_err = None
    for p in order:
        try:
            out = fns[p](prompt, image)
            if p != primary:
                with _fallback_lock:
                    _fallback_notes.append(T(f"{PROVIDER_NAMES[primary]} ما اشتغل ({friendly(first_err)})، استخدمت {PROVIDER_NAMES[p]}",
                                             f"{PROVIDER_NAMES[primary]} failed ({friendly(first_err)}), used {PROVIDER_NAMES[p]}"))
            return out
        except ApiError as e:
            if e.service in ("app",):
                raise
            first_err = first_err or e
    raise first_err


def take_fallback_notes():
    with _fallback_lock:
        notes = list(dict.fromkeys(_fallback_notes))
        _fallback_notes.clear()
    return notes


def identify_image(data_url):
    return _parse_items(ai_call(VISION_PROMPT, image=_split_data_url(data_url)))


def identify_lyrics_ai(text):
    items = _parse_items(ai_call(LYRICS_PROMPT + text[:3000]))
    items.sort(key=lambda i: -float(i.get("confidence") or 0))
    return items[:3]


def ollama_models():
    """يرجع موديلات Ollama المثبتة اللي تدعم الصور."""
    try:
        tags = http_json("GET", f"{OLLAMA_URL}/api/tags", timeout=4, service="ollama")
    except ApiError:
        return {"running": False, "models": []}
    out = []
    for m in tags.get("models") or []:
        name = m.get("name") or m.get("model")
        if not name:
            continue
        try:
            info = http_json("POST", f"{OLLAMA_URL}/api/show", body={"model": name}, timeout=6, service="ollama")
            caps = info.get("capabilities") or []
            vision = "vision" in caps or bool(info.get("projector_info"))
        except ApiError:
            vision = False
        if vision:
            out.append(name)
    return {"running": True, "models": out}


# ═══════════════════════════ الإضافة ═══════════════════════════

def do_add(dest, items, skip_dupes):
    uris_in = []
    for it in items:
        u = (it or {}).get("uri", "")
        if re.match(r"^spotify:(track|album):[A-Za-z0-9]{22}$", u) and u not in uris_in:
            uris_in.append(u)
    if not uris_in:
        raise ApiError(400, T("ما حددت شي", "Nothing selected"), "app")

    kind = dest.get("kind")
    if kind == "liked":
        skipped = 0
        uris = uris_in
        if skip_dupes:
            flags = library_contains(uris)
            uris = [u for u, f in zip(uris, flags) if not f]
            skipped = len(uris_in) - len(uris)
        if uris:
            save_to_library(uris)
        return {"added": len(uris), "skipped": skipped, "name": T("الأغاني المعجبة", "Liked Songs"), "url": None}

    if kind == "new":
        name = (dest.get("name") or "").strip() or time.strftime(T("إضافات %Y-%m-%d", "Added %Y-%m-%d"))
        pl = create_playlist(name, bool(dest.get("public")))
        pid, pname, purl, existing = pl["id"], pl["name"], pl["url"], set()
    elif kind == "playlist" and dest.get("id"):
        pid, pname = dest["id"], dest.get("name", "")
        purl = f"https://open.spotify.com/playlist/{pid}"
        existing = set(playlist_uris(pid)) if skip_dupes else set()
    else:
        raise ApiError(400, T("اختر وين تضيف", "Choose where to add"), "app")

    track_uris = []
    for u in uris_in:
        if u.startswith("spotify:album:"):
            track_uris += album_track_uris(u.split(":")[-1])
        else:
            track_uris.append(u)
    seen, final = set(), []
    for u in track_uris:
        if u in seen:
            continue
        seen.add(u)
        if u not in existing:
            final.append(u)
    skipped = len(seen) - len(final)
    if final:
        add_to_playlist(pid, final)
    return {"added": len(final), "skipped": skipped, "name": pname, "url": purl,
            "playlist": {"id": pid, "name": pname} if kind == "new" else None}


# ═══════════════════════════ المقاطع (التعرف على الأغاني بالصوت) ═══════════════════════════

MEDIA_PKGS = ["shazamio", "imageio-ffmpeg", "ytmusicapi", "yt-dlp"]
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "riffhound_uploads")
UPLOADS = {}          # upload_id -> (path, original name)
MAX_UPLOAD = 1024 * 1024 * 1024
MAX_MEDIA_SECONDS = 30 * 60
_install_lock = threading.Lock()
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _has_module(name):
    importlib.invalidate_caches()
    return importlib.util.find_spec(name) is not None


def find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def deps_status():
    return {
        "shazamio": _has_module("shazamio"),
        "ffmpeg": bool(find_ffmpeg()),
        "ytmusicapi": _has_module("ytmusicapi"),
        "yt_dlp": _has_module("yt_dlp"),
        "python": sys.version.split()[0],
    }


def install_deps(_body=None):
    if not _install_lock.acquire(blocking=False):
        raise ApiError(400, T("التثبيت شغال، انتظر", "Already installing, wait"), "app")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", *MEDIA_PKGS],
            capture_output=True, text=True, timeout=900, creationflags=_NO_WINDOW)
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "")[-600:]
            raise ApiError(400, T("ما ضبط التثبيت. جرّب من التيرمنال:\n", "Install failed. Try in a terminal:\n") +
                                f"python -m pip install {' '.join(MEDIA_PKGS)}\n\n{tail}", "app")
        st = deps_status()
        st["ok"] = True
        return st
    except subprocess.TimeoutExpired:
        raise ApiError(400, T("التثبيت طوّل. جرّبه من التيرمنال", "Install took too long. Try it in a terminal"), "app") from None
    finally:
        _install_lock.release()


def save_upload(handler):
    length = int(handler.headers.get("Content-Length") or 0)
    if length <= 0:
        raise ApiError(400, T("الملف فاضي", "File is empty"), "app")
    if length > MAX_UPLOAD:
        raise ApiError(400, T("الملف أكبر من 1 جيجا", "File is over 1 GB"), "app")
    name = urllib.parse.unquote(handler.headers.get("X-File-Name") or "clip")
    ext = os.path.splitext(name)[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,6}", ext or ""):
        ext = ".bin"
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    uid = secrets.token_hex(8)
    path = os.path.join(UPLOAD_DIR, uid + ext)
    left = length
    with open(path, "wb") as f:
        while left > 0:
            chunk = handler.rfile.read(min(1024 * 1024, left))
            if not chunk:
                break
            f.write(chunk)
            left -= len(chunk)
    UPLOADS[uid] = (path, name)
    return {"upload_id": uid}


def _run_ffmpeg(args, timeout=120):
    ff = find_ffmpeg()
    if not ff:
        raise ApiError(400, "need deps", "deps")
    return subprocess.run([ff, "-hide_banner", *args], capture_output=True, timeout=timeout,
                          creationflags=_NO_WINDOW)


def media_duration(path):
    proc = _run_ffmpeg(["-i", path], timeout=60)
    err = proc.stderr.decode("utf-8", "ignore")
    if "Audio:" not in err:
        raise ApiError(400, T("المقطع ما فيه صوت أو صيغته مو مدعومة", "Clip has no audio or the format isn't supported"), "app")
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if not m:
        return 0.0
    h, mi, se = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(se)


def sample_points(d):
    """وين نسمع بالمقطع. مقطع طويل فيه أكثر من أغنية، فنسمع كل شوي."""
    seg = 12
    if d <= 0:
        return [(0, 15)]
    if d <= 18:
        return [(0, d)]
    if d <= 70:
        pts = [max(0, d * 0.2), max(0, d * 0.6)]
        return [(round(p, 1), min(seg, d - p)) for p in pts]
    step = max(25.0, d / 40)
    pts, t = [], 5.0
    while t + seg <= d and len(pts) < 40:
        pts.append((round(t, 1), seg))
        t += step
    return pts


def _fmt_time(t):
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def shazam_recognize(wav_path):
    from shazamio import Shazam
    import asyncio

    async def go():
        sz = Shazam()
        fn = getattr(sz, "recognize", None) or sz.recognize_song
        return await fn(wav_path)

    for attempt in range(3):
        try:
            return asyncio.run(go()) or {}
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            if attempt < 2 and ("429" in msg or "too many" in msg or "timeout" in msg):
                time.sleep(2 + attempt * 3)
                continue
            return {"_error": str(e)}
    return {}


def _parse_shazam(out):
    tr = (out or {}).get("track") or {}
    if not tr.get("title"):
        return None
    album = ""
    for sec in tr.get("sections") or []:
        for md in sec.get("metadata") or []:
            if (md.get("title") or "").lower() == "album":
                album = md.get("text") or ""
    images = tr.get("images") or {}
    return {
        "key": str(tr.get("key") or f"{tr.get('title')}|{tr.get('subtitle')}"),
        "title": tr.get("title"),
        "artist": tr.get("subtitle") or "",
        "album": album,
        "image": images.get("coverart") or images.get("background"),
        "shazam_url": tr.get("url"),
    }


def download_link(url, workdir):
    if not _has_module("yt_dlp"):
        raise ApiError(400, "need deps", "deps")
    from yt_dlp import YoutubeDL
    opts = {
        "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
        "format": "bestaudio/best",
        "outtmpl": os.path.join(workdir, "media.%(ext)s"),
        "ffmpeg_location": find_ffmpeg(),
        "socket_timeout": 20,
    }
    try:
        with YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("_type") == "playlist":
                raise ApiError(400, T("هذا رابط قائمة، حط رابط مقطع واحد", "That's a playlist link, use a single video link"), "app")
            if (info.get("duration") or 0) > MAX_MEDIA_SECONDS:
                raise ApiError(400, T("المقطع أطول من 30 دقيقة", "Clip is longer than 30 minutes"), "app")
            info = ydl.extract_info(url, download=True)
            path = ydl.prepare_filename(info)
            title = info.get("title") or url
    except ApiError:
        raise
    except Exception as e:  # noqa: BLE001
        msg = re.sub(r"\x1b\[[0-9;]*m", "", str(e))
        if "login" in msg.lower() or "private" in msg.lower() or "cookies" in msg.lower():
            raise ApiError(400, T("المقطع خاص أو يبي تسجيل دخول. نزّله وحطه كملف", "Clip is private or needs sign-in. Download it and add the file"), "app") from None
        if "unsupported url" in msg.lower():
            raise ApiError(400, T("الموقع مو مدعوم. نزّل المقطع وحطه كملف", "Site not supported. Download the clip and add the file"), "app") from None
        raise ApiError(400, T(f"ما قدرت أنزّل المقطع: {msg[-300:]}", f"Couldn't download the clip: {msg[-300:]}"), "app") from None
    if not os.path.exists(path):
        found = [os.path.join(workdir, f) for f in os.listdir(workdir) if f.startswith("media.")]
        if not found:
            raise ApiError(400, T("ما قدرت أنزّل المقطع", "Couldn't download the clip"), "app")
        path = found[0]
    return path, title


def api_recognize(body):
    st = deps_status()
    if not st["shazamio"] or not st["ffmpeg"]:
        raise ApiError(400, "need deps", "deps")
    workdir = tempfile.mkdtemp(prefix="sqa_")
    uploaded = None
    try:
        if body.get("url"):
            url = body["url"].strip()
            if not re.match(r"^https?://", url):
                raise ApiError(400, T("الرابط لازم يبدأ بـ http", "Link must start with http"), "app")
            src, name = download_link(url, workdir)
        else:
            up = UPLOADS.get(body.get("upload_id") or "")
            if not up:
                raise ApiError(400, T("الملف ما وصل، ارفعه مرة ثانية", "File didn't arrive, upload it again"), "app")
            uploaded = body["upload_id"]
            src, name = up
        dur = media_duration(src)
        if dur > MAX_MEDIA_SECONDS:
            raise ApiError(400, T("المقطع أطول من 30 دقيقة، قصّه", "Clip is longer than 30 minutes, trim it"), "app")
        points = sample_points(dur)

        def one(i_pt):
            i, (start, length) = i_pt
            out = os.path.join(workdir, f"s{i}.wav")
            _run_ffmpeg(["-loglevel", "error", "-y", "-ss", str(start), "-t", str(length), "-i", src,
                         "-vn", "-ac", "1", "-ar", "44100", "-f", "wav", out], timeout=90)
            if not os.path.exists(out) or os.path.getsize(out) < 2000:
                return start, None, None
            res = shazam_recognize(out)
            return start, _parse_shazam(res), res.get("_error")

        hits = parallel(one, list(enumerate(points)), workers=3)
        songs, order, errors = {}, [], 0
        for start, song, err in sorted(hits, key=lambda h: h[0]):
            if err:
                errors += 1
            if not song:
                continue
            if song["key"] not in songs:
                song["at"] = _fmt_time(start)
                song["hits"] = 0
                songs[song["key"]] = song
                order.append(song["key"])
            songs[song["key"]]["hits"] += 1
        if not order and errors == len(points):
            raise ApiError(400, T("خدمة التعرف ما ترد، جرّب بعد شوي", "Recognition service isn't responding, try again shortly"), "app")
        return {"name": name, "duration": _fmt_time(dur), "samples": len(points),
                "songs": [songs[k] for k in order]}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
        if uploaded:
            path = UPLOADS.pop(uploaded, (None,))[0]
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass


# ─────────── البحث في المنصات ───────────

_ytm = None
_ytm_lock = threading.Lock()


def _song_query(s):
    q = s.get("query") or f"{s.get('title', '')} {s.get('artist', '')}"
    q = re.sub(r"\s+[\-–—|/]\s+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def _ytm_client():
    global _ytm
    from ytmusicapi import YTMusic
    with _ytm_lock:
        if _ytm is None:
            _ytm = YTMusic()
        return _ytm


def ytmusic_raw_search(q, kind="songs", limit=5):
    return _ytm_client().search(q, filter=kind, limit=limit) or []


def search_ytmusic(s):
    q = _song_query(s)
    is_album = s.get("type") == "album"
    fallback = "https://music.youtube.com/search?q=" + urllib.parse.quote(q)
    if not _has_module("ytmusicapi"):
        return {"items": [], "search_url": fallback, "note": "need_deps"}
    try:
        res = ytmusic_raw_search(q, "albums" if is_album else "songs", 5)
    except Exception as e:  # noqa: BLE001
        return {"items": [], "search_url": fallback, "note": f"error: {e}"[:200]}
    items = []
    for r in res:
        if is_album:
            if not r.get("browseId"):
                continue
            url = f"https://music.youtube.com/browse/{r['browseId']}"
        else:
            if not r.get("videoId"):
                continue
            url = f"https://music.youtube.com/watch?v={r['videoId']}"
        thumbs = r.get("thumbnails") or []
        items.append({
            "name": r.get("title") or "",
            "artists": ", ".join(a.get("name", "") for a in r.get("artists") or []),
            "image": thumbs[-1].get("url") if thumbs else None,
            "url": url,
        })
    return {"items": items[:5], "search_url": fallback}


def search_soundcloud(s):
    q = _song_query(s)
    if s.get("type") == "album":
        return {"items": [], "search_url": "https://soundcloud.com/search/albums?q=" + urllib.parse.quote(q)}
    fallback = "https://soundcloud.com/search/sounds?q=" + urllib.parse.quote(q)
    if not _has_module("yt_dlp"):
        return {"items": [], "search_url": fallback, "note": "need_deps"}
    from yt_dlp import YoutubeDL
    try:
        with YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True,
                        "socket_timeout": 15}) as ydl:
            info = ydl.extract_info(f"scsearch5:{q}", download=False) or {}
    except Exception as e:  # noqa: BLE001
        return {"items": [], "search_url": fallback, "note": f"error: {e}"[:200]}
    items = []
    for e in info.get("entries") or []:
        url = e.get("webpage_url") or e.get("url")
        if not url or "soundcloud.com" not in url:
            continue
        thumbs = e.get("thumbnails") or []
        items.append({
            "name": e.get("title") or url.rsplit("/", 1)[-1],
            "artists": e.get("uploader") or e.get("artist") or "",
            "image": e.get("thumbnail") or (thumbs[-1].get("url") if thumbs else None),
            "url": url,
        })
    return {"items": items[:5], "search_url": fallback}


def spotify_guest_link(s):
    """بدون حساب سبوتيفاي: نعطي رابط يفتح الأغنية أو البحث في سبوتيفاي."""
    if s.get("spotify_url"):
        return {"status": "link", "url": s["spotify_url"]}
    return {"status": "link", "url": "https://open.spotify.com/search/" + urllib.parse.quote(_song_query(s))}


def search_spotify_song(s):
    if not store.get("token"):
        return spotify_guest_link(s)
    shown = s.get("query") or (f"{s.get('title')} - {s.get('artist')}" if s.get("artist") else s.get("title", ""))
    source = s.get("source") or T("بحث", "Search")
    m = s.get("spotify_match")
    if isinstance(m, dict) and re.match(r"^spotify:(track|album):[A-Za-z0-9]{22}$", m.get("uri", "")):
        return result(shown, source, [m])
    kind = "album" if s.get("type") == "album" else "track"
    if s.get("artist"):
        r = resolve_ai_item({"type": kind, "title": s.get("title"), "artist": s.get("artist")}, source)
        r["query"] = shown
        return r
    return result(shown, source, search(_song_query(s), kind, 5))


def api_platforms(body):
    songs = (body.get("songs") or [])[:150]
    plats = [p for p in body.get("platforms") or [] if p in ("spotify", "ytmusic", "soundcloud")]
    if not songs or not plats:
        raise ApiError(400, T("اختر منصة وحدة على الأقل", "Pick at least one platform"), "app")
    fns = {"spotify": search_spotify_song, "ytmusic": search_ytmusic, "soundcloud": search_soundcloud}
    jobs = [(i, p) for i in range(len(songs)) for p in plats]

    def one(job):
        i, p = job
        try:
            return i, p, fns[p](songs[i] or {})
        except ApiError as e:
            msg = friendly(e)
            if msg == "LOGIN_REQUIRED":
                raise
            return i, p, {"error": msg}
    out = [{} for _ in songs]
    for i, p, r in parallel(one, jobs, workers=6):
        out[i][p] = r
    return {"results": out}


# ═══════════════════════════ الحسابات ═══════════════════════════

_auth_cache = {"until": 0, "user": None}
_auth_lock = threading.Lock()
_device = None


def device_id():
    """بصمة ثابتة للجهاز (ما تتغير لو تغير الـ IP)."""
    global _device
    if _device:
        return _device
    parts = []
    try:
        if sys.platform == "win32":
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                               winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0))
            parts.append(str(winreg.QueryValueEx(k, "MachineGuid")[0]))
        elif sys.platform == "darwin":
            out = subprocess.run(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"], capture_output=True,
                                 text=True, timeout=5).stdout
            m = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
            if m:
                parts.append(m.group(1))
        else:
            for f in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
                if os.path.exists(f):
                    parts.append(open(f).read().strip())
                    break
    except Exception:  # noqa: BLE001
        pass
    parts.append(str(uuid.getnode()))
    _device = hashlib.sha256("|".join(parts).encode()).hexdigest()[:40]
    return _device


def auth_call(path, body=None, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return http_json("POST", auth_server() + path, headers=headers, body=dict(body or {}, device=device_id()),
                     timeout=20, service="auth")


def auth_status(force=False):
    if not auth_server():
        return {"enabled": False, "ok": True}
    token = store.get("auth_token")
    if not token:
        return {"enabled": True, "ok": False, "banned": bool(store.get("auth_banned"))}
    with _auth_lock:
        if not force and time.time() < _auth_cache["until"]:
            return {"enabled": True, "ok": True, "user": _auth_cache["user"]}
        try:
            r = auth_call("/me", {}, token)
        except ApiError as e:
            if e.status in (401, 403):
                banned = e.message == "banned"
                store.update(auth_token=None, auth_user=None, auth_banned=True if banned else None)
                _auth_cache.update(until=0, user=None)
                return {"enabled": True, "ok": False, "banned": banned}
            # النت فاصل: نسمح لين 12 ساعة من آخر تأكيد
            if store.get("auth_user") and time.time() - (store.get("auth_last_ok") or 0) < 12 * 3600:
                return {"enabled": True, "ok": True, "user": store.get("auth_user"), "offline": True}
            return {"enabled": True, "ok": False, "offline": True}
        _auth_cache.update(until=time.time() + 300, user=r.get("user"))
        store.update(auth_user=r.get("user"), auth_last_ok=time.time(), auth_banned=None)
        return {"enabled": True, "ok": True, "user": r.get("user")}


def api_auth_login(body):
    if not auth_server():
        raise ApiError(400, T("الحسابات مو مفعلة", "Accounts are not enabled"), "app")
    mode = "/register" if body.get("mode") == "register" else "/login"
    try:
        r = auth_call(mode, {"username": (body.get("username") or "").strip(), "password": body.get("password") or ""})
    except ApiError as e:
        if e.message == "banned":
            store.update(auth_banned=True)
        raise
    store.update(auth_token=r["token"], auth_user=r["user"], auth_last_ok=time.time(), auth_banned=None)
    _auth_cache.update(until=time.time() + 300, user=r["user"])
    return state_payload()


def api_auth_logout(_body):
    token = store.get("auth_token")
    if token and auth_server():
        try:
            auth_call("/logout", {}, token)
        except ApiError:
            pass
    store.update(auth_token=None, auth_user=None)
    _auth_cache.update(until=0, user=None)
    return state_payload()


def _admin(path):
    def fn(body):
        st = auth_status()
        if not st.get("ok") or (st.get("user") or {}).get("role") != "admin":
            raise ApiError(403, "forbidden", "auth")
        return auth_call(path, {k: body[k] for k in ("user_id", "ip", "device") if k in body}, store.get("auth_token"))
    return fn


AUTH_MSGS = {
    "banned": ("حسابك محظور من استخدام البرنامج", "You're banned from using this app"),
    "wrong_login": ("اسم المستخدم أو كلمة المرور غلط", "Wrong username or password"),
    "username_taken": ("اسم المستخدم مأخوذ", "Username is taken"),
    "bad_username": ("اسم المستخدم من 3 إلى 24 حرف أو رقم، بدون مسافات", "Username must be 3-24 letters or numbers, no spaces"),
    "bad_password": ("كلمة المرور 6 أحرف على الأقل", "Password must be at least 6 characters"),
    "too_many_attempts": ("محاولات كثيرة، جرّب بعد ربع ساعة", "Too many attempts, try again in 15 minutes"),
    "no_session": ("انتهت جلستك، سجّل دخول", "Session expired, sign in"),
    "forbidden": ("هذي للأدمن بس", "Admins only"),
    "cant_ban_self": ("ما تقدر تحظر نفسك", "You can't ban yourself"),
    "no_user": ("المستخدم مو موجود", "User not found"),
    "server_not_configured": ("سيرفر الحسابات مو مضبوط (قاعدة البيانات مو مربوطة)", "Accounts server isn't set up (database not bound)"),
}


# ═══════════════════════════ الخلفيات ═══════════════════════════

def _bg_dir(kind):
    return PRESET_BG_DIR if kind == "preset" else CUSTOM_BG_DIR


def _bg_list(kind):
    d = _bg_dir(kind)
    try:
        names = sorted(f for f in os.listdir(d) if BG_NAME_RE.match(f))
    except OSError:
        names = []
    out = []
    for n in names:
        label = re.sub(r"^\d+[-_]", "", os.path.splitext(n)[0]).replace("-", " ").replace("_", " ").title()
        out.append({"id": f"{kind}:{n}", "name": label if kind == "preset" else "", "url": f"/bg/{kind}/{n}"})
    return out


def api_bg_list():
    return {"presets": _bg_list("preset"), "custom": _bg_list("custom")}


def api_bg_upload(body):
    m = re.match(r"data:image/(jpeg|png|webp);base64,(.+)$", body.get("image") or "", re.S)
    if not m:
        raise ApiError(400, T("صيغة الصورة مو مدعومة", "Unsupported image format"), "app")
    ext = "jpg" if m.group(1) == "jpeg" else m.group(1)
    os.makedirs(CUSTOM_BG_DIR, exist_ok=True)
    name = f"bg-{int(time.time())}-{secrets.token_hex(3)}.{ext}"
    with open(os.path.join(CUSTOM_BG_DIR, name), "wb") as f:
        f.write(base64.b64decode(m.group(2)))
    bg = f"custom:{name}"
    store.update(bg=bg)
    return {"id": bg, "list": api_bg_list()}


def api_bg_delete(body):
    bid = body.get("id") or ""
    kind, _, name = bid.partition(":")
    if kind != "custom" or not BG_NAME_RE.match(name):
        raise ApiError(400, T("ما تقدر تحذف هذي", "Can't delete this one"), "app")
    try:
        os.remove(os.path.join(CUSTOM_BG_DIR, name))
    except OSError:
        pass
    if store.get("bg") == bid:
        store.update(bg=None)
    return api_bg_list()


def _bg_valid(bid):
    kind, _, name = (bid or "").partition(":")
    return kind in ("preset", "custom") and BG_NAME_RE.match(name or "") and \
        os.path.exists(os.path.join(_bg_dir(kind), name))


# ═══════════════════════════ رسائل الأخطاء ═══════════════════════════

def friendly(e):
    if isinstance(e, ApiError):
        if e.service == "app":
            return e.message
        if e.service == "deps":
            return "DEPS_REQUIRED"
        if e.service == "auth":
            if e.status == 0:
                return T("ما قدرت أوصل لسيرفر الحسابات. تأكد من النت", "Can't reach the accounts server. Check your internet")
            pair = AUTH_MSGS.get(e.message)
            return (pair[1] if cur_lang() == "en" else pair[0]) if pair else T(f"خطأ من سيرفر الحسابات ({e.status})", f"Accounts server error ({e.status})")
        if e.service == "ai_key":
            return T("التعرف يحتاج إعداد. اختر API من الإعدادات", "Recognition needs setup. Pick an API in Settings")
        if e.service == "gemini":
            m = e.message.lower()
            if "api key" in m or "api_key" in m or e.status in (401, 403):
                return T("مفتاح Gemini غلط. انسخه من جديد من aistudio.google.com", "Gemini key is wrong. Copy it again from aistudio.google.com")
            if e.status == 429:
                return T("خلص حد Gemini المجاني. انتظر شوي أو لبكرة", "Gemini free limit reached. Wait a bit or until tomorrow")
            if e.status == 404:
                return T("موديلات Gemini المجانية مو متاحة لمفتاحك. جرّب Ollama", "Free Gemini models aren't available for your key. Try Ollama")
            if "location" in m or "region" in m:
                return T("Gemini مو متاح في منطقتك. جرّب Ollama", "Gemini isn't available in your region. Try Ollama")
            return T(f"خطأ من Gemini ({e.status}): {e.message}", f"Gemini error ({e.status}): {e.message}")
        if e.service == "ollama":
            model = store.get("ollama_model") or DEFAULT_OLLAMA_MODEL
            if e.status == 0:
                return T("Ollama مطفي. شغّله وجرّب", "Ollama isn't running. Start it and try again")
            if e.status == 404:
                return T(f"الموديل {model} مو موجود. اكتب في التيرمنال: ollama pull {model}", f"Model {model} isn't installed. Run: ollama pull {model}")
            if "image" in e.message.lower() or "vision" in e.message.lower():
                return T(f"الموديل {model} ما يدعم الصور. استخدم gemma3", f"Model {model} doesn't support images. Use gemma3")
            return T(f"خطأ من Ollama ({e.status}): {e.message}", f"Ollama error ({e.status}): {e.message}")
        if e.service == "claude":
            if e.status == 401:
                return T("مفتاح Claude غلط", "Claude key is wrong")
            if e.status == 400 and "credit" in e.message.lower():
                return T("رصيد Claude خلص. اشحنه من console.anthropic.com", "Claude credit is out. Top up at console.anthropic.com")
            if e.status == 404:
                return T("الموديل مو متاح لحسابك. غيّره من الإعدادات", "Model isn't available for your account. Change it in Settings")
            if e.status in (429, 529):
                return T("Claude مزحوم، جرّب بعد دقيقة", "Claude is busy, try again in a minute")
            return T(f"خطأ من Claude ({e.status}): {e.message}", f"Claude error ({e.status}): {e.message}")
        if e.service == "spotify_auth" or e.status == 401:
            return "LOGIN_REQUIRED"
        if e.status == 403:
            return T("سبوتيفاي رفض الطلب (403). صاحب تطبيق المطور لازم يكون Premium، وإيميلك مضاف في User Management",
                     "Spotify refused (403). The developer app owner needs Premium, and your email must be in User Management")
        if e.status == 429:
            return T("طلبات كثيرة على سبوتيفاي، انتظر شوي", "Too many requests to Spotify, wait a bit")
        if e.status == 0:
            return e.message
        return T(f"خطأ من سبوتيفاي ({e.status}): {e.message}", f"Spotify error ({e.status}): {e.message}")
    return T(f"صار خطأ: {e}", f"Something went wrong: {e}")


# ═══════════════════════════ الخادم المحلي ═══════════════════════════

def state_payload():
    key = store.get("anthropic_key") or ""
    return {
        "lang": cur_lang(),
        "auth": auth_status(),
        "bg": store.get("bg") if _bg_valid(store.get("bg")) else "",
        "bg_dim": store.get("bg_dim", 55),
        "bg_blur": store.get("bg_blur", 2),
        "bg_fit": store.get("bg_fit") or "fit",
        "bg_pos": store.get("bg_pos") or "center",
        "client_id": store.get("client_id") or "",
        "logged_in": bool(store.get("token")),
        "guest": bool(store.get("guest")) and not store.get("token"),
        "user": store.get("user"),
        "has_ai": ai_ready(),
        "ai_provider": ai_provider(),
        "ai_key_hint": ("…" + key[-4:]) if key else "",
        "gemini_key_hint": ("…" + store.get("gemini_key")[-4:]) if store.get("gemini_key") else "",
        "gemini_model": store.get("gemini_model") or GEMINI_MODELS[0],
        "gemini_models": GEMINI_MODELS,
        "ollama_model": store.get("ollama_model") or DEFAULT_OLLAMA_MODEL,
        "ai_fallback": bool(store.get("ai_fallback", True)),
        "model": store.get("model") or DEFAULT_MODEL,
        "models": MODELS,
        "redirect_uri": REDIRECT_URI,
    }


def api_config(body):
    cid = body.get("client_id")
    if cid is not None:
        cid = cid.strip()
        if cid and not re.fullmatch(r"[A-Za-z0-9]{20,64}", cid):
            raise ApiError(400, T("الـ Client ID غلط. انسخه من صفحة التطبيق", "Client ID looks wrong. Copy it from your app page"), "app")
        if cid != store.get("client_id"):
            store.update(client_id=cid or None, token=None, user=None)
    key = body.get("anthropic_key")
    if key == "__clear__":
        store.update(anthropic_key=None)
    elif key:
        key = key.strip()
        if not key.startswith("sk-ant-"):
            raise ApiError(400, T("مفتاح Claude يبدأ بـ sk-ant-", "Claude key starts with sk-ant-"), "app")
        store.update(anthropic_key=key)
    if "bg" in body:
        bg = body.get("bg") or ""
        store.update(bg=bg if bg and _bg_valid(bg) else None)
    if body.get("bg_fit") in ("fill", "fit", "stretch", "tile", "center"):
        store.update(bg_fit=body["bg_fit"])
    if body.get("bg_pos") in ("top", "center", "bottom"):
        store.update(bg_pos=body["bg_pos"])
    for k, lo, hi in (("bg_dim", 0, 90), ("bg_blur", 0, 20)):
        if k in body:
            try:
                store.update(**{k: max(lo, min(hi, int(body[k])))})
            except (TypeError, ValueError):
                pass
    if body.get("clear_ban"):
        store.update(auth_banned=None)
    if body.get("lang") in ("ar", "en"):
        store.update(lang=body["lang"])
        _req.lang = body["lang"]
    if "guest" in body:
        store.update(guest=True if body.get("guest") else None)
    model = body.get("model")
    if model in MODELS:
        store.update(model=model)
    if "ai_fallback" in body:
        store.update(ai_fallback=bool(body.get("ai_fallback")))
    prov = body.get("ai_provider")
    if prov in PROVIDERS:
        store.update(ai_provider=prov)
    gkey = body.get("gemini_key")
    if gkey == "__clear__":
        store.update(gemini_key=None)
    elif gkey:
        gkey = gkey.strip()
        gkey = re.sub(r"\s+", "", gkey)
        if not re.fullmatch(r"[A-Za-z0-9_.\-]{20,300}", gkey):
            raise ApiError(400, T("مفتاح Gemini غلط. انسخه كامل", "Gemini key looks wrong. Copy the whole key"), "app")
        store.update(gemini_key=gkey)
    gm = body.get("gemini_model")
    if gm in GEMINI_MODELS:
        store.update(gemini_model=gm)
    om = (body.get("ollama_model") or "").strip()
    if om and re.fullmatch(r"[\w.\-:/]{1,100}", om):
        store.update(ollama_model=om)
    return state_payload()


def api_resolve(body):
    kind = "album" if body.get("type") == "album" else "track"
    lines = [l for l in (body.get("text") or "").splitlines() if clean_line(l)][:300]
    if not lines:
        raise ApiError(400, T("اكتب الأسماء أول", "Type the names first"), "app")

    def one(line):
        try:
            return resolve_line(line, kind)
        except ApiError as e:
            if friendly(e) == "LOGIN_REQUIRED":
                raise
            r = result(clean_line(line), T("نص", "Text"), [], friendly(e))
            return r
    return {"results": [r for r in parallel(one, lines) if r]}


def _song(title, artist="", kind="track", source="", **extra):
    d = {"title": (title or "").strip(), "artist": (artist or "").strip(),
         "type": "album" if kind == "album" else "track", "source": source}
    d.update({k: v for k, v in extra.items() if v})
    return d


def identify_names(text, kind):
    lines = [l for l in text.splitlines() if clean_line(l)][:300]
    if not lines:
        raise ApiError(400, T("اكتب الأسماء أول", "Type the names first"), "app")

    def one(line):
        s = clean_line(line)
        short = SHORT_RE.search(s)
        if short:
            s = expand_short_link(short.group(0))
        m = LINK_RE.search(s)
        if m:
            lk, sid = m.groups()
            if lk == "playlist":
                return None, MSG_PLAYLIST_LINK()
            if not store.get("token"):
                # بدون حساب: نجيب اسم الأغنية من صفحة سبوتيفاي العامة
                try:
                    oe = http_json("GET", "https://open.spotify.com/oembed?url=" + urllib.parse.quote(
                        f"https://open.spotify.com/{lk}/{sid}", safe=""), timeout=15, service="app")
                except ApiError:
                    oe = {}
                if not oe.get("title"):
                    return None, T(f"ما قدرت أقرأ الرابط: {s[:60]}", f"Couldn't read link: {s[:60]}")
                return _song(oe["title"], "", lk, T("رابط", "Link"), image=oe.get("thumbnail_url"),
                             spotify_url=f"https://open.spotify.com/{lk}/{sid}"), None
            mt = get_track(sid) if lk == "track" else get_album(sid)
            if not mt:
                return None, T(f"ما لقيت الرابط: {s[:60]}", f"Link not found: {s[:60]}")
            return _song(mt["name"], mt["artists"], mt["type"], T("رابط", "Link"), image=mt.get("image"), spotify_match=mt), None
        k = kind
        if ALBUM_PREFIX.match(s):
            k, s = "album", ALBUM_PREFIX.sub("", s)
        elif TRACK_PREFIX.match(s):
            k, s = "track", TRACK_PREFIX.sub("", s)
        return _song(s, "", k, T("اسم ألبوم", "Album name") if k == "album" else T("اسم", "Name"), query=s), None

    songs, notes = [], []
    for song, note in parallel(one, lines):
        if song:
            songs.append(song)
        if note:
            notes.append(note)
    return {"songs": songs, "notes": notes}


def identify_lyrics(text):
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()][:10]
    if not blocks:
        raise ApiError(400, T("الصق الكلمات أول", "Paste the lyrics first"), "app")
    have_ai, have_ytm = ai_ready(), _has_module("ytmusicapi")
    if not have_ai and not have_ytm:
        raise ApiError(400, T("البحث بالكلمات يحتاج Gemini أو Ollama من الإعدادات", "Lyrics search needs Gemini or Ollama (Settings)"), "app")

    def one(block):
        cands, err = [], None
        if have_ai:
            try:
                cands += [_song(i.get("title"), i.get("artist"), "track", T("كلمات", "Lyrics")) for i in identify_lyrics_ai(block)]
            except ApiError as e:
                err = friendly(e)
        if have_ytm:
            try:
                for r in ytmusic_raw_search(re.sub(r"\s+", " ", block)[:200], "songs", 3)[:2]:
                    if r.get("title"):
                        cands.append(_song(r["title"], ", ".join(a.get("name", "") for a in r.get("artists") or []),
                                           "track", T("كلمات", "Lyrics")))
            except Exception:  # noqa: BLE001
                pass
        seen, uniq = set(), []
        for c in cands:
            k = (c["title"].lower(), c["artist"].lower())
            if c["title"] and k not in seen:
                seen.add(k)
                uniq.append(c)
        if not uniq:
            return None, err or T(f"ما عرفت الأغنية من: «{block[:40]}…»", f"Couldn't find the song for: \"{block[:40]}…\"")
        best = uniq[0]
        best["lyrics"] = block[:120]
        best["candidates"] = [{"title": c["title"], "artist": c["artist"]} for c in uniq[1:4]]
        return best, None

    take_fallback_notes()
    songs, notes = [], []
    for song, note in parallel(one, blocks, workers=3):
        if song:
            songs.append(song)
        if note:
            notes.append(note)
    return {"songs": songs, "notes": notes, "info": take_fallback_notes()}


def api_identify(body):
    mode = body.get("mode")
    text = body.get("text") or ""
    if mode == "lyrics":
        return identify_lyrics(text)
    return identify_names(text, "album" if body.get("type") == "album" else "track")


def api_image(body):
    images = (body.get("images") or [])[:20]
    if not images:
        raise ApiError(400, T("ما فيه صور", "No images"), "app")
    if not ai_ready():
        raise ApiError(400, "need key", "ai_key")
    workers = 1 if ai_provider() == "ollama" else (2 if ai_provider() == "gemini" else 4)
    take_fallback_notes()
    identified = parallel(identify_image, images, workers=workers)
    songs, empty = [], []
    for idx, items in enumerate(identified, 1):
        if not items:
            empty.append(idx)
        label = T(f"صورة {idx}", f"Image {idx}") if len(images) > 1 else T("صورة", "Image")
        songs += [_song(it.get("title"), it.get("artist"), it.get("type"), label) for it in items]
    return {"songs": songs, "empty_images": empty, "info": take_fallback_notes()}


def api_search(body):
    kind = "album" if body.get("type") == "album" else "track"
    return {"items": search(body.get("q") or "", kind, 8)}


def api_open(body):
    url = body.get("url") or ""
    if re.match(r"^https://(open\.spotify\.com|developer\.spotify\.com|console\.anthropic\.com|www\.anthropic\.com|aistudio\.google\.com|ollama\.com|music\.youtube\.com|www\.youtube\.com|soundcloud\.com|www\.shazam\.com)/", url):
        webbrowser.open(url)
        return {"ok": True}
    raise ApiError(400, T("رابط مو مسموح", "Link not allowed"), "app")


def api_login(_body):
    url = build_login_url()
    webbrowser.open(url)
    return {"url": url}


def api_logout(_body):
    store.update(token=None, user=None)
    return state_payload()


POST_ROUTES = {
    "/api/config": api_config,
    "/api/resolve": api_resolve,
    "/api/identify": api_identify,
    "/api/image": api_image,
    "/api/search": api_search,
    "/api/add": lambda b: do_add(b.get("dest") or {}, b.get("items") or [], bool(b.get("skip_dupes", True))),
    "/api/open": api_open,
    "/api/recognize": api_recognize,
    "/api/platforms": api_platforms,
    "/api/deps/install": install_deps,
    "/api/auth/login": api_auth_login,
    "/api/bg/upload": api_bg_upload,
    "/api/bg/delete": api_bg_delete,
    "/api/auth/logout": api_auth_logout,
    "/api/admin/users": _admin("/admin/users"),
    "/api/admin/ban": _admin("/admin/ban"),
    "/api/admin/unban": _admin("/admin/unban"),
    "/api/admin/delete": _admin("/admin/delete"),
    "/api/login": api_login,
    "/api/logout": api_logout,
}
GET_ROUTES = {
    "/api/state": state_payload,
    "/api/playlists": lambda: {"playlists": my_playlists()},
    "/api/ollama": ollama_models,
    "/api/deps": deps_status,
    "/api/bg/list": api_bg_list,
}

CALLBACK_PAGE = """<!doctype html><html dir="{dir}" lang="{lang}"><meta charset="utf-8">
<title>{title}</title><body style="background:#0f1115;color:#cfd3d9;font-family:'Segoe UI',Tahoma,sans-serif;
display:grid;place-items:center;height:100vh;margin:0;color-scheme:dark"><div style="text-align:center">
<h2 style="font-weight:600">{title}</h2><p style="color:#8b929c">{sub}</p></div>
<script>setTimeout(()=>window.close(),2000)</script></body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "Riffhound/1.0"

    def log_message(self, *args):
        pass

    def _send(self, code, payload, ctype="application/json; charset=utf-8"):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False)
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(payload)

    def _host_ok(self):
        return self.headers.get("Host", "") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def _authed(self):
        _req.lang = self.headers.get("X-Lang") or None
        return secrets.compare_digest(self.headers.get("X-App-Token", ""), APP_TOKEN)

    OPEN_PATHS = {"/api/state", "/api/config", "/api/auth/login", "/api/auth/logout", "/api/open"}

    def _account_ok(self, path):
        """البرنامج كله مقفول لين تسجّل دخول (إذا الحسابات مفعلة)."""
        if path in self.OPEN_PATHS:
            return True
        st = auth_status()
        if st.get("ok"):
            return True
        self._send(401, {"error": T("سجّل دخول أول", "Sign in first") if not st.get("banned")
                         else AUTH_MSGS["banned"][1 if cur_lang() == "en" else 0],
                         "need_auth": True, "banned": bool(st.get("banned"))})
        return False

    def _run(self, fn, *args):
        try:
            self._send(200, fn(*args))
        except Exception as e:  # noqa: BLE001
            msg = friendly(e)
            if msg == "LOGIN_REQUIRED":
                return self._send(401, {"error": T("انتهت جلسة سبوتيفاي، اربط من جديد", "Spotify session expired, connect again"), "login": True})
            if msg == "DEPS_REQUIRED":
                return self._send(400, {"error": T("هذي الميزة تحتاج مكتبات إضافية", "This feature needs extra libraries"), "deps": True})
            self._send(400, {"error": msg})

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        mbg = re.match(r"^/bg/(preset|custom)/([^/]+)$", u.path)
        if mbg:
            kind, name = mbg.groups()
            fpath = os.path.join(_bg_dir(kind), name)
            if not BG_NAME_RE.match(name) or not os.path.isfile(fpath):
                return self._send(404, {"error": "not found"})
            ctype = {"png": "image/png", "webp": "image/webp"}.get(name.rsplit(".", 1)[-1].lower(), "image/jpeg")
            with open(fpath, "rb") as fh:
                return self._send(200, fh.read(), ctype)
        if u.path in ("/icon.png", "/favicon.ico"):
            f = ICON_PNG if os.path.exists(ICON_PNG) else None
            if not f:
                return self._send(404, {"error": "no icon"})
            with open(f, "rb") as fh:
                return self._send(200, fh.read(), "image/png")
        if u.path in ("/", "/index.html"):
            return self._send(200, INDEX_HTML.replace("__APP_TOKEN__", APP_TOKEN), "text/html; charset=utf-8")
        if u.path == "/callback":
            _req.lang = None
            q = urllib.parse.parse_qs(u.query)
            try:
                if q.get("error"):
                    raise ApiError(400, T("رفضت الموافقة", "You declined"), "app")
                finish_login(q.get("code", [""])[0], q.get("state", [""])[0])
                page = CALLBACK_PAGE.format(lang=cur_lang(), dir="rtl" if cur_lang() == "ar" else "ltr",
                                            title=T("تم ربط حسابك", "Account connected"),
                                            sub=T("ارجع للتطبيق", "Go back to the app"))
            except Exception as e:  # noqa: BLE001
                page = CALLBACK_PAGE.format(lang=cur_lang(), dir="rtl" if cur_lang() == "ar" else "ltr", title=T("ما تم الربط", "Couldn't connect"), sub=friendly(e))
            return self._send(200, page, "text/html; charset=utf-8")
        if not self._authed():
            return self._send(403, {"error": "forbidden"})
        if not self._account_ok(u.path):
            return
        fn = GET_ROUTES.get(u.path)
        if not fn:
            return self._send(404, {"error": "not found"})
        self._run(fn)

    def do_POST(self):
        if not self._host_ok() or not self._authed():
            return self._send(403, {"error": "forbidden"})
        path = urllib.parse.urlparse(self.path).path
        if not self._account_ok(path):
            return
        if path == "/api/upload":
            return self._run(save_upload, self)
        fn = POST_ROUTES.get(path)
        if not fn:
            return self._send(404, {"error": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > 80 * 1024 * 1024:
            return self._send(413, {"error": T("الملف كبير", "File too large")})
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._send(400, {"error": T("طلب غلط", "Bad request")})
        self._run(fn, body)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def set_windows_icon():
    """أيقونة البرنامج في النافذة وشريط المهام (ويندوز)."""
    if sys.platform != "win32" or not os.path.exists(ICON_ICO):
        return
    try:
        import ctypes
        u32 = ctypes.windll.user32
        for _ in range(40):
            hwnd = u32.FindWindowW(None, APP_TITLE)
            if hwnd:
                break
            time.sleep(0.25)
        if not hwnd:
            return
        load = u32.LoadImageW
        load.restype = ctypes.c_void_p
        big = load(None, ICON_ICO, 1, 256, 256, 0x10)
        small = load(None, ICON_ICO, 1, 16, 16, 0x10)
        send = u32.SendMessageW
        send.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        if big:
            send(hwnd, 0x80, 1, big)
        if small:
            send(hwnd, 0x80, 0, small)
    except Exception:  # noqa: BLE001
        pass


def hide_console():
    """يخفي نافذة الـ cmd السوداء على ويندوز."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:  # noqa: BLE001
        pass


def msgbox(text, flags=0x40):
    """رسالة ويندوز ظاهرة (البرنامج يشتغل بدون نافذة cmd، فالأخطاء لازم تطلع كذا)."""
    if sys.platform == "win32":
        try:
            import ctypes
            return ctypes.windll.user32.MessageBoxW(None, text, APP_TITLE, flags | 0x40000 | 0x10000)
        except Exception:  # noqa: BLE001
            pass
    print(text)
    return 0


def _focus_existing_window():
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        u32 = ctypes.windll.user32
        for title in (APP_TITLE, "Spotify Quick Add"):
            hwnd = u32.FindWindowW(None, title)
            if hwnd:
                u32.ShowWindow(hwnd, 9)
                u32.SetForegroundWindow(hwnd)
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _port_owner_pid():
    """رقم العملية اللي ماسكة المنفذ 8888 (ويندوز)."""
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                             timeout=8, creationflags=_NO_WINDOW).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 5 and parts[1].endswith(f":{PORT}") and parts[3].upper() == "LISTENING":
                return int(parts[4])
    except Exception:  # noqa: BLE001
        pass
    return None


def _process_name(pid):
    try:
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True,
                             text=True, timeout=8, creationflags=_NO_WINDOW).stdout
        return out.split(",")[0].strip().strip('"').lower()
    except Exception:  # noqa: BLE001
        return ""


def _start_server():
    for attempt in range(2):
        try:
            return Server(("127.0.0.1", PORT), Handler)
        except OSError:
            if attempt:
                break
            # نسخة ثانية شغالة؟ لو لها نافذة نجيبها لقدام
            if _focus_existing_window():
                return None
            pid = _port_owner_pid() if sys.platform == "win32" else None
            name = _process_name(pid) if pid else ""
            if pid and "python" in name:
                ans = msgbox(T("فيه نسخة قديمة من البرنامج شغالة بالخلفية وماسكة المنفذ.\n\nأسكّرها وأفتح البرنامج؟",
                               "An old copy of the app is running in the background.\n\nClose it and open the app?"),
                             0x4 | 0x30)
                if ans == 6:
                    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=10,
                                   creationflags=_NO_WINDOW)
                    time.sleep(1.2)
                    continue
                return None
            msgbox(T(f"المنفذ {PORT} مستخدم من برنامج ثاني ({name or 'غير معروف'}). سكّره وجرب.",
                     f"Port {PORT} is used by another program ({name or 'unknown'}). Close it and try again."), 0x10)
            return None
    msgbox(T(f"ما قدرت أشغّل البرنامج على المنفذ {PORT}.", f"Couldn't start on port {PORT}."), 0x10)
    return None


def create_shortcuts():
    """اختصار على سطح المكتب وقائمة ابدأ بأيقونة البرنامج (ويندوز)."""
    if sys.platform != "win32":
        print("Shortcuts are only created on Windows. Run: python3 riffhound.py")
        return 0
    exe_dir = os.path.dirname(sys.executable)
    pythonw = os.path.join(exe_dir, "pythonw.exe")
    target = pythonw if os.path.exists(pythonw) else sys.executable
    script = os.path.join(HERE, "riffhound.py")
    q = lambda v: v.replace("'", "''")
    ps = f"""
$ws = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'))) {{
  $lnk = $ws.CreateShortcut((Join-Path $dir 'Riffhound.lnk'))
  $lnk.TargetPath = '{q(target)}'
  $lnk.Arguments = '"{q(script)}"'
  $lnk.WorkingDirectory = '{q(HERE)}'
  $lnk.IconLocation = '{q(ICON_ICO)},0'
  $lnk.Description = 'Riffhound'
  $lnk.Save()
}}
"""
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                       capture_output=True, text=True, creationflags=_NO_WINDOW)
    if r.returncode != 0:
        print("Could not create shortcuts:", (r.stderr or r.stdout)[-500:])
        return 1
    print("Shortcut created on the Desktop and in the Start menu.")
    return 0


def main():
    if "--install" in sys.argv:
        sys.exit(create_shortcuts())
    try:
        _main()
    except Exception:  # noqa: BLE001
        import traceback
        err = traceback.format_exc()
        log = os.path.join(HERE, "riffhound_error.log")
        try:
            with open(log, "w", encoding="utf-8") as f:
                f.write(err)
        except OSError:
            log = ""
        msgbox(T("صار خطأ وقفل البرنامج:\n\n", "The app hit an error and closed:\n\n") + err[-900:]
               + (f"\n\n{log}" if log else ""), 0x10)


def _main():
    os.makedirs(DATA_DIR, exist_ok=True)
    server = _start_server()
    if not server:
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()

    use_browser = "--browser" in sys.argv
    if not use_browser:
        try:
            import webview  # pywebview
            hide_console()
            if sys.platform == "win32":
                try:
                    import ctypes
                    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Riffhound.App")
                except Exception:  # noqa: BLE001
                    pass
            webview.create_window(APP_TITLE, BASE_URL, width=1180, height=840, min_size=(860, 620),
                                  background_color="#0c0e12")
            threading.Thread(target=set_windows_icon, daemon=True).start()
            if sys.platform != "win32" and os.path.exists(ICON_PNG):
                try:
                    webview.start(icon=ICON_PNG)   # Linux/Mac
                except TypeError:
                    webview.start()
            else:
                webview.start()   # على ويندوز الأيقونة تنحط من set_windows_icon
            return
        except ImportError:
            print("Install pywebview for a separate window. Opening in the browser.")
        except Exception as e:  # noqa: BLE001
            print(f"Could not open the window ({e}). Opening in the browser.")

    webbrowser.open(BASE_URL)
    print(f"Running at {BASE_URL}  (Ctrl+C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


INDEX_HTML = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>Riffhound</title>
<link rel="icon" href="/icon.png">
<style>
:root{
  color-scheme: dark;
  --bg:#0c0e12; --panel:#13161c; --panel2:#1a1e25; --line:#242932; --line2:#2e3440;
  --text:#d5d9df; --muted:#8a919c; --dim:#626a76;
  --green:#1db954; --green2:#169c46; --greenbg:rgba(29,185,84,.11);
  --red:#e86464; --redbg:rgba(232,100,100,.09); --amber:#d9a54a;
  --r:14px;
}
*{box-sizing:border-box}
html,body{margin:0;height:100%}
html{scrollbar-color:#2a2f39 transparent;background:var(--bg)}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#2a2f39;border-radius:8px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#363c48}
::-webkit-scrollbar-corner{background:transparent}
body{background:var(--bg);color:var(--text);font:15px/1.55 "Segoe UI","SF Arabic","Geeza Pro","Noto Sans Arabic",Tahoma,system-ui,sans-serif;-webkit-font-smoothing:antialiased}
button,input,select,textarea{font:inherit;color:inherit}
select option,select optgroup{background:var(--panel);color:var(--text)}
button{cursor:pointer}
a{color:var(--green)}
::selection{background:rgba(29,185,84,.3)}
.hidden{display:none!important}
svg{flex:none}

header{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:12px;padding:10px 22px;background:rgba(12,14,18,.94);backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.logo{width:76px;height:76px;display:grid;place-items:center;flex:none;margin:-6px 0}
.logo img{width:76px;height:76px;object-fit:contain;filter:drop-shadow(0 2px 6px rgba(0,0,0,.5))}
.logo.noimg{border-radius:50%;background:var(--green)}
.imgtip{max-width:360px;line-height:1.5;text-align:end}
@media (max-width:720px){.imgtip{max-width:none;text-align:start;width:100%}}
header h1{font-size:25px;margin:0;font-weight:800;letter-spacing:.3px}
header .sp{flex:1}
.chip{display:flex;align-items:center;gap:8px;height:36px;padding:0 12px;border-radius:99px;background:var(--panel2);border:1px solid var(--line);font-size:13.5px;color:var(--muted)}
.chip b{color:var(--text);font-weight:600}
.chip img{width:24px;height:24px;border-radius:50%;object-fit:cover;margin-inline-start:-6px}
.chip select{background:transparent;border:0;padding:0;width:auto;height:30px;font-size:13.5px;color:var(--text);outline:none}
.iconbtn{height:36px;min-width:36px;padding:0 10px;border-radius:10px;border:1px solid var(--line);background:var(--panel2);display:grid;place-items:center;color:var(--muted);font-size:13px;font-weight:700}
.iconbtn:hover{border-color:var(--line2);color:var(--text)}

main{max-width:1120px;margin:0 auto;padding:22px 22px 120px}

.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;height:40px;padding:0 18px;border-radius:99px;border:1px solid var(--line2);background:var(--panel2);font-weight:600;white-space:nowrap;transition:.15s;color:var(--text)}
.btn:hover{background:#222731}
.btn.primary{background:var(--green);border-color:var(--green);color:#04110a}
.btn.primary:hover{background:#21c75c}
.btn.danger{color:var(--red);border-color:rgba(232,100,100,.35);background:transparent}
.btn.danger:hover{background:var(--redbg)}
.btn.ghost{background:transparent}
.btn.sm{height:32px;padding:0 13px;font-size:13px}
.btn:disabled{opacity:.45;cursor:not-allowed}
.spin{display:inline-block;width:15px;height:15px;border:2px solid currentColor;border-top-color:transparent;border-radius:50%;animation:sp .7s linear infinite;flex:none}
@keyframes sp{to{transform:rotate(360deg)}}
input[type=text],input[type=password],select,textarea{background:#0e1015;border:1px solid var(--line2);border-radius:10px;padding:10px 12px;outline:none;width:100%}
input:focus,select:focus,textarea:focus{border-color:var(--green2)}
::placeholder{color:var(--dim)}
label.lbl{display:block;font-size:13px;color:var(--muted);margin:0 0 6px}
.muted{color:var(--muted)} .small{font-size:13px}
code{background:#0e1015;border:1px solid var(--line2);border-radius:6px;padding:2px 7px;font-size:13px;direction:ltr;unicode-bidi:embed}
.row{display:flex;gap:10px;align-items:center}

/* auth */
.authbox{max-width:400px;margin:8vh auto 0;padding:26px}
.authbox h2{margin:0 0 4px;font-size:22px}
.authbox .seg{display:flex;margin:18px 0 16px}
.authbox .seg button{flex:1}
.authbox .field{margin-bottom:14px}
.authbox .hint{font-size:12px;color:var(--dim);margin-top:5px}
.banned{max-width:440px;margin:12vh auto 0;padding:30px;text-align:center}
.banned h2{color:var(--red);margin:0 0 8px}

/* setup */
.setup{max-width:720px;margin:10px auto}
.setup h2{font-size:24px;margin:6px 0 4px}
.step{display:flex;gap:16px;padding:20px;margin-top:14px}
.step .num{flex:none;width:30px;height:30px;border-radius:50%;background:var(--panel2);border:1px solid var(--line2);display:grid;place-items:center;font-weight:700;font-size:14px}
.step.done .num{background:var(--green);border-color:var(--green);color:#04110a}
.step.locked{opacity:.5;pointer-events:none}
.step h3{margin:3px 0 6px;font-size:16px}
.step ol{margin:6px 0 0;padding-inline-start:20px;color:var(--muted);font-size:14px}
.step ol li{margin:4px 0}
.copyline{display:flex;gap:8px;align-items:center;margin:8px 0}
.copyline code{flex:1;padding:8px 10px}

/* input panel */
.grid{display:grid;grid-template-columns:minmax(0,1fr);gap:18px}
.tabs{display:flex;gap:6px;padding:6px;border-bottom:1px solid var(--line)}
.tab{flex:1;height:38px;border:0;border-radius:10px;background:transparent;color:var(--muted);font-weight:600;display:flex;gap:8px;align-items:center;justify-content:center}
.tab.on{background:var(--panel2);color:var(--text)}
.pane{padding:16px}
textarea#txt{min-height:150px;resize:vertical;line-height:1.8}
.seg{display:inline-flex;background:#0e1015;border:1px solid var(--line2);border-radius:99px;padding:3px}
.seg button{border:0;background:transparent;height:30px;padding:0 14px;border-radius:99px;color:var(--muted);font-size:13.5px;font-weight:600}
.seg button.on{background:var(--panel2);color:var(--text)}
.toolbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin-top:12px}
.toolbar .sp{flex:1}
.kbd{font-size:12px;color:var(--dim)}
.drop{border:2px dashed var(--line2);border-radius:12px;padding:28px;text-align:center;transition:.15s;cursor:pointer;color:var(--muted)}
.drop:hover,.drop.over{border-color:var(--green2);background:var(--greenbg)}
.drop svg{width:30px;height:30px;opacity:.7}
.drop .h{font-weight:600;margin-top:8px;color:var(--text)}
.thumbs{display:grid;grid-template-columns:repeat(auto-fill,minmax(96px,1fr));gap:10px;margin-top:14px}
.thumb{position:relative;aspect-ratio:1;border-radius:10px;overflow:hidden;border:1px solid var(--line2);background:#000}
.thumb img{width:100%;height:100%;object-fit:cover}
.thumb button{position:absolute;top:5px;inset-inline-start:5px;width:24px;height:24px;border-radius:50%;border:0;background:rgba(0,0,0,.7);color:#ddd;display:grid;place-items:center}
.notice{display:flex;gap:10px;align-items:center;padding:11px 14px;border-radius:10px;background:rgba(217,165,74,.07);border:1px solid rgba(217,165,74,.28);color:#d8c08f;font-size:14px;margin-bottom:12px}
.notice .sp{flex:1}

/* lists */
.reshead{display:flex;align-items:center;gap:10px;padding:14px 16px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.reshead h3{margin:0;font-size:15px}
.reshead .sp{flex:1}
.pill{font-size:12px;padding:2px 9px;border-radius:99px;background:var(--panel2);border:1px solid var(--line2);color:var(--muted)}
.pill.g{color:var(--green);border-color:rgba(29,185,84,.35);background:var(--greenbg)}
.pill.r{color:var(--red);border-color:rgba(232,100,100,.35);background:var(--redbg)}
.empty{padding:40px 20px;text-align:center;color:var(--dim)}
.item{border-bottom:1px solid var(--line)}
.item:last-child{border-bottom:0}
.irow{display:flex;align-items:center;gap:12px;padding:10px 14px}
.item.missing .irow{background:var(--redbg)}
.cb{width:19px;height:19px;accent-color:var(--green);flex:none}
.cover{width:50px;height:50px;border-radius:7px;object-fit:cover;background:var(--panel2);flex:none;display:grid;place-items:center;color:var(--dim)}
.cover svg{width:20px;height:20px}
.cover.alb{border-radius:4px;box-shadow:3px -3px 0 -1px var(--line2)}
.meta{flex:1;min-width:0}
.meta .t{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.meta .a{font-size:13.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.meta .q{font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.badge{font-size:11.5px;font-weight:700;padding:2px 8px;border-radius:5px;background:var(--panel2);color:var(--muted);flex:none}
.badge.alb{color:#b79be6;background:rgba(150,110,230,.12)}
.badge.red{color:var(--red);background:var(--redbg)}
.badge.green{color:var(--green);background:var(--greenbg)}
.ibtns{display:flex;gap:2px;flex:none}
.ib{height:32px;padding:0 9px;border-radius:8px;border:1px solid transparent;background:transparent;color:var(--muted);font-size:13px;display:inline-flex;align-items:center;gap:6px}
.ib:hover{background:var(--panel2);border-color:var(--line2);color:var(--text)}
.ib svg{width:14px;height:14px}
.alts{padding:4px 14px 14px;padding-inline-start:46px;background:#101318}
.alts .srch{display:flex;gap:8px;margin:8px 0}
.alts .srch input{height:36px;padding:6px 10px}
.alt{display:flex;align-items:center;gap:10px;padding:6px 8px;border-radius:8px;cursor:pointer}
.alt:hover{background:var(--panel2)}
.alt .cover{width:38px;height:38px}
.alt .meta .t{font-size:14px}

/* providers */
.provs{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-bottom:12px}
.prov{border:1px solid var(--line2);background:#0e1015;border-radius:12px;padding:10px 12px;text-align:start;transition:.15s}
.prov:hover{border-color:var(--dim)}
.prov.on{border-color:var(--green2);background:var(--greenbg)}
.prov b{display:block;font-size:14.5px}
.prov span{font-size:12px;color:var(--muted)}
.prov .tag{display:inline-block;margin-top:4px;font-size:11px;font-weight:700;padding:1px 7px;border-radius:5px;background:rgba(29,185,84,.14);color:var(--green);font-style:normal}
.prov .tag.paid{background:rgba(217,165,74,.12);color:var(--amber)}
.ppane .help{font-size:13px;color:var(--muted);margin:0 0 10px;line-height:1.75}
.ppane ol.help{padding-inline-start:20px}
.okline{font-size:13px;margin-top:8px}
.okline.ok{color:var(--green)} .okline.bad{color:var(--amber)}
@media (max-width:560px){.provs{grid-template-columns:1fr}}

/* clips */
.clip{display:flex;align-items:center;gap:12px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;margin-top:8px;background:#101318}
.clip .ic{width:36px;height:36px;border-radius:9px;background:var(--panel2);display:grid;place-items:center;flex:none;color:var(--muted)}
.clip .ic svg{width:17px;height:17px}
.clip .meta .t{font-size:14px}
.clip .st{font-size:12.5px;color:var(--muted);flex:none;max-width:45%;text-align:end;display:flex;gap:6px;align-items:center}
.clip .st.ok{color:var(--green)} .clip .st.err{color:var(--red)}
.bar-p{height:4px;background:var(--line);border-radius:4px;overflow:hidden;margin-top:6px}
.bar-p i{display:block;height:100%;background:var(--green);transition:width .2s}

/* found songs */
.platbar{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:12px 0}
.pchip{height:32px;padding:0 13px;border-radius:99px;border:1px solid var(--line2);background:#0e1015;color:var(--muted);font-weight:600;font-size:13px;display:inline-flex;align-items:center;gap:7px}
.pchip .dot{width:8px;height:8px;border-radius:50%;background:currentColor;opacity:.45}
.pchip.on{border-color:currentColor}
.pchip[data-plat=spotify].on{color:var(--green);background:var(--greenbg)}
.pchip[data-plat=ytmusic].on{color:#e8605a;background:rgba(232,96,90,.09)}
.pchip[data-plat=soundcloud].on{color:#e98a35;background:rgba(233,138,53,.09)}
.pchip.on .dot{opacity:1}
.song{border:1px solid var(--line);border-radius:12px;margin-top:10px;overflow:hidden}
.song .irow{background:#101318}
.pills{display:flex;flex-wrap:wrap;gap:6px;padding:0 14px 12px;padding-inline-start:76px;background:#101318}
.pp{display:inline-flex;align-items:center;gap:6px;max-width:100%;height:30px;padding:0 11px;border-radius:99px;border:1px solid var(--line2);background:#0e1015;font-size:12.5px;color:var(--muted);cursor:pointer;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pp svg{width:12px;height:12px}
.pp b{font-weight:700}
.pp.spotify.ok{color:var(--green);border-color:rgba(29,185,84,.38);background:var(--greenbg)}
.pp.ytmusic.ok{color:#e8605a;border-color:rgba(232,96,90,.38);background:rgba(232,96,90,.07)}
.pp.soundcloud.ok{color:#e98a35;border-color:rgba(233,138,53,.38);background:rgba(233,138,53,.07)}
.pp.err{color:var(--red)}
.pp .cp{opacity:.7;display:inline-flex}
.pp .cp:hover{opacity:1}
.cands{padding:0 14px 10px;padding-inline-start:76px;font-size:12.5px;color:var(--muted);display:flex;flex-wrap:wrap;gap:6px;align-items:center;background:#101318}
.cand{border:1px dashed var(--line2);background:transparent;border-radius:99px;height:26px;padding:0 10px;font-size:12.5px;color:var(--text)}
.cand:hover{border-color:var(--green2)}
.autot{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--muted);user-select:none}
@media (max-width:720px){.pills,.cands{padding-inline-start:14px}}

/* bottom bar */
.bar{position:fixed;bottom:0;inset-inline:0;z-index:30;background:rgba(19,22,28,.97);backdrop-filter:blur(12px);border-top:1px solid var(--line)}
.bar .in{max-width:1120px;margin:0 auto;padding:12px 22px;display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.bar select{width:auto;min-width:220px;height:40px;padding:0 12px}
.bar input[type=text]{width:210px;height:40px}
.bar .sp{flex:1}
.check{display:flex;align-items:center;gap:7px;font-size:14px;color:var(--muted);user-select:none}

/* modal */
.modal{position:fixed;inset:0;z-index:50;background:rgba(0,0,0,.65);display:grid;place-items:center;padding:20px}
.modal .box{width:min(560px,100%);max-height:90vh;overflow:auto;padding:22px}
.modal .box.wide{width:min(820px,100%)}
.modal h3{margin:0 0 16px;font-size:17px}
.field{margin-bottom:16px}
.hr{height:1px;background:var(--line);margin:18px 0}

/* admin */
.urow{border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-top:10px;background:#101318}
.urow .top{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.urow .name{font-weight:700}
.urow .det{font-size:12.5px;color:var(--muted);margin-top:6px;display:flex;flex-wrap:wrap;gap:4px 16px}
.urow .det code{font-size:12px;padding:1px 6px}
.urow.isbanned{border-color:rgba(232,100,100,.3)}
.banbox{margin-top:10px;padding:10px 12px;border-radius:10px;background:var(--redbg);border:1px solid rgba(232,100,100,.25);display:flex;flex-wrap:wrap;gap:12px;align-items:center}

/* background */
#bgLayer{position:fixed;inset:-40px;z-index:-3;background:center/cover no-repeat;transition:filter .2s,opacity .3s;opacity:0}
#bgFit{position:fixed;inset:0;z-index:-2;background:center/contain no-repeat;opacity:0;transition:opacity .3s}
body.hasbg.fitmode #bgFit{opacity:1}
#bgShade{position:fixed;inset:0;z-index:-1;background:var(--bg);opacity:0;transition:opacity .2s;pointer-events:none}
body.hasbg{background:transparent}
body.hasbg #bgLayer{opacity:1}
body.hasbg header{background:rgba(12,14,18,.72)}
body.hasbg .card{background:rgba(19,22,28,.80);backdrop-filter:blur(8px)}
body.hasbg .bar{background:rgba(19,22,28,.86)}
.bggrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin:8px 0 18px}
.bgtile{position:relative;aspect-ratio:16/10;border-radius:10px;overflow:hidden;border:2px solid var(--line2);background:#0e1015 center/cover no-repeat;cursor:pointer;display:grid;place-items:center;color:var(--muted);font-size:13px;font-weight:600;padding:0}
.bgtile:hover{border-color:var(--dim)}
.bgtile.on{border-color:var(--green);box-shadow:0 0 0 2px rgba(29,185,84,.35)}
.bgtile .nm{position:absolute;inset-inline:0;bottom:0;padding:14px 8px 5px;font-size:12px;color:#eee;background:linear-gradient(transparent,rgba(0,0,0,.75));text-align:start}
.bgtile .del{position:absolute;top:5px;inset-inline-end:5px;width:24px;height:24px;border-radius:50%;border:0;background:rgba(0,0,0,.7);color:#ddd;display:grid;place-items:center}
.bgtile .del svg{width:13px;height:13px}
.bgsec{font-size:12px;font-weight:800;letter-spacing:1.2px;color:var(--muted);margin-top:4px}
.bgopts{display:flex;flex-wrap:wrap;align-items:center;gap:10px;margin:6px 0}
.bgopts label{width:80px;font-size:13px;color:var(--muted)}
.bgopts .seg button{padding:0 12px}
.range{display:flex;align-items:center;gap:12px;margin:6px 0}
.range label{width:80px;font-size:13px;color:var(--muted)}
.range input{flex:1;accent-color:var(--green)}
.range span{width:38px;font-size:12.5px;color:var(--dim);text-align:end}

/* toasts */
#toasts{position:fixed;bottom:88px;left:50%;transform:translateX(-50%);z-index:60;display:flex;flex-direction:column;gap:8px;align-items:center;pointer-events:none}
.toast{pointer-events:auto;max-width:min(620px,92vw);padding:11px 16px;border-radius:12px;background:#1f242d;border:1px solid var(--line2);box-shadow:0 10px 30px rgba(0,0,0,.5);font-size:14px;display:flex;gap:10px;align-items:center;animation:tin .2s ease}
.toast.ok{border-color:rgba(29,185,84,.45)} .toast.err{border-color:rgba(232,100,100,.5)}
.toast a{cursor:pointer;font-weight:600;white-space:nowrap}
@keyframes tin{from{opacity:0;transform:translateY(8px)}}

#dropover{position:fixed;inset:0;z-index:70;background:rgba(12,14,18,.88);display:grid;place-items:center;border:3px dashed var(--green2);font-size:20px;font-weight:700;color:var(--green);pointer-events:none}

@media (max-width:720px){
  main{padding:14px 12px 170px}
  header{padding:10px 12px}
  header h1{display:none}
  .bar select,.bar input[type=text]{min-width:0;width:100%}
  .ibtns .ib span{display:none}
}
</style>
</head>
<body>
<div id="bgLayer"></div><div id="bgFit"></div><div id="bgShade"></div>

<header>
  <div class="logo"><img src="/icon.png" alt="" onerror="this.parentNode.classList.add('noimg');this.remove()"></div>
  <h1 data-t="app_title"></h1>
  <div class="sp"></div>
  <label id="provQuickWrap" class="chip hidden" data-tt="prov_title"><span data-t="recog_short"></span><select id="provQuick"></select></label>
  <div id="userchip" class="chip hidden"></div>
  <button class="iconbtn" id="btnLang" title="Language"></button>
  <button class="iconbtn hidden" id="btnSettings" data-tt="settings">
    <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg>
  </button>
</header>

<main>
  <!-- Sign in -->
  <section id="authView" class="hidden">
    <div class="card authbox">
      <h2 data-t="auth_title"></h2>
      <div class="muted small" data-t="auth_sub"></div>
      <div class="seg" id="authSeg">
        <button class="on" data-mode="login" data-t="auth_tab_login"></button>
        <button data-mode="register" data-t="auth_tab_register"></button>
      </div>
      <form id="authForm" autocomplete="on">
        <div class="field">
          <label class="lbl" for="aUser" data-t="username"></label>
          <input type="text" id="aUser" autocomplete="username" spellcheck="false" maxlength="24">
          <div class="hint hidden" id="aUserHint" data-t="auth_user_hint"></div>
        </div>
        <div class="field">
          <label class="lbl" for="aPass" data-t="password"></label>
          <input type="password" id="aPass" autocomplete="current-password" maxlength="128">
          <div class="hint hidden" id="aPassHint" data-t="auth_pass_hint"></div>
        </div>
        <button class="btn primary" id="btnAuth" type="submit" style="width:100%"></button>
      </form>
    </div>
  </section>

  <section id="bannedView" class="hidden">
    <div class="card banned">
      <h2 data-t="banned_title"></h2>
      <div class="muted" data-t="banned_sub"></div>
      <button class="btn sm" id="btnRetryBan" style="margin-top:18px" data-t="banned_retry"></button>
    </div>
  </section>

  <!-- Spotify setup -->
  <section id="setup" class="setup hidden">
    <h2 data-t="setup_title"></h2>
    <p class="muted" data-t="setup_sub"></p>
    <div class="notice" style="margin-top:14px">
      <span data-t="guest_note"></span>
      <span class="sp"></span>
      <button class="btn sm" id="btnGuest" data-t="guest_btn"></button>
    </div>

    <div class="card step" id="st1">
      <div class="num">1</div>
      <div style="flex:1;min-width:0">
        <h3 data-t="st1_title"></h3>
        <ol>
          <li data-t="st1_1"></li>
          <li><span data-t="st1_2"></span>
            <div class="copyline"><code id="redir">http://127.0.0.1:8888/callback</code><button class="btn sm" data-copy="redir" data-t="copy"></button></div></li>
          <li data-t="st1_3"></li>
          <li data-t="st1_4"></li>
        </ol>
        <div class="row" style="margin-top:10px">
          <input type="text" id="cid" data-tp="cid_ph" dir="ltr" autocomplete="off" spellcheck="false">
          <button class="btn primary" id="saveCid" data-t="save"></button>
        </div>
        <p class="small muted" style="margin:10px 0 0" data-t="st1_note"></p>
      </div>
    </div>

    <div class="card step locked" id="st2">
      <div class="num">2</div>
      <div style="flex:1">
        <h3 data-t="st2_title"></h3>
        <p class="muted small" style="margin:0 0 12px" data-t="st2_sub"></p>
        <button class="btn primary" id="btnLogin" data-t="st2_btn"></button>
        <span id="loginWait" class="small muted hidden" style="margin-inline-start:10px" data-t="st2_wait"></span>
      </div>
    </div>

    <div class="card step" id="st3">
      <div class="num">3</div>
      <div style="flex:1">
        <h3><span data-t="st3_title"></span> <span class="pill" data-t="optional"></span></h3>
        <p class="muted small" style="margin:0 0 12px" data-t="st3_sub"></p>
        <button class="btn" data-action="settings" data-t="setup_btn"></button>
        <span id="aiState" class="small muted" style="margin-inline-start:10px"></span>
      </div>
    </div>
  </section>

  <!-- Main -->
  <section id="home" class="grid hidden">
    <div class="card">
      <div class="tabs">
        <button class="tab on" data-tab="text" data-t="tab_text"></button>
        <button class="tab" data-tab="img"><span data-t="tab_img"></span> <span id="imgCount" class="pill hidden"></span></button>
        <button class="tab" data-tab="clip"><span data-t="tab_clip"></span> <span id="clipCount" class="pill hidden"></span></button>
      </div>

      <div class="pane" id="pane-text">
        <textarea id="txt"></textarea>
        <div class="toolbar">
          <span class="small muted" data-t="kind_label"></span>
          <div class="seg" id="kindSeg">
            <button class="on" data-kind="track" data-t="kind_track"></button>
            <button data-kind="album" data-t="kind_album"></button>
            <button data-kind="lyrics" data-t="kind_lyrics"></button>
          </div>
          <div class="sp"></div>
          <span class="kbd">Ctrl + Enter</span>
          <button class="btn primary" id="btnFind" data-t="find_btn"></button>
        </div>
      </div>

      <div class="pane hidden" id="pane-img">
        <div id="aiNotice" class="notice hidden">
          <span data-t="ai_notice"></span><span class="sp"></span>
          <button class="btn sm" data-action="settings" data-t="setup_btn"></button>
        </div>
        <div class="drop" id="drop">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg>
          <div class="h" data-t="img_drop"></div>
          <div class="small" style="margin-top:4px" data-t="img_drop_sub"></div>
          <input type="file" id="file" accept="image/*" multiple hidden>
        </div>
        <div class="thumbs" id="thumbs"></div>
        <div class="toolbar">
          <button class="btn ghost sm hidden" id="btnClearImgs" data-t="clear_imgs"></button>
          <div class="sp"></div>
          <span class="small muted imgtip" data-t="img_tip"></span>
          <button class="btn primary" id="btnRecog" disabled data-t="recog_btn"></button>
        </div>
      </div>

      <div class="pane hidden" id="pane-clip">
        <div id="depsNotice" class="notice hidden">
          <span data-t="deps_notice"></span><span class="sp"></span>
          <button class="btn sm" id="btnDeps" data-t="deps_btn"></button>
        </div>
        <div class="drop" id="clipDrop">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="5" width="15" height="14" rx="2"/><path d="M17 10l5-3v10l-5-3"/></svg>
          <div class="h" data-t="clip_drop"></div>
          <div class="small" style="margin-top:4px" data-t="clip_drop_sub"></div>
          <input type="file" id="clipFile" accept="video/*,audio/*,.mkv,.webm,.m4a,.opus,.ogg,.flac" multiple hidden>
        </div>
        <div class="row" style="margin-top:12px">
          <input type="text" id="clipUrl" dir="ltr" data-tp="clip_url_ph">
          <button class="btn" id="btnAddUrl" data-t="add"></button>
        </div>
        <div id="clips"></div>
        <div class="toolbar">
          <button class="btn ghost sm hidden" id="btnClearClips" data-t="clear_clips"></button>
          <div class="sp"></div>
          <span class="small muted imgtip" data-t="clip_tip"></span>
          <button class="btn primary" id="btnShazam" disabled data-t="shazam_btn"></button>
        </div>
      </div>
    </div>

    <div class="card hidden" id="foundCard">
      <div class="reshead">
        <h3 data-t="found_title"></h3><span id="songCount" class="pill g"></span>
        <div class="sp"></div>
        <button class="ib" id="btnCopyLinks" data-t="copy_links"></button><button class="ib" id="btnClearSongs" data-t="clear"></button>
      </div>
      <div class="platbar" style="padding:0 16px">
        <span class="small muted" data-t="where"></span>
        <button class="pchip" data-plat="spotify"><span class="dot"></span>Spotify</button>
        <button class="pchip" data-plat="ytmusic"><span class="dot"></span>YouTube Music</button>
        <button class="pchip" data-plat="soundcloud"><span class="dot"></span>SoundCloud</button>
        <div style="flex:1"></div>
        <label class="autot"><input type="checkbox" id="autoSearch" class="cb"> <span data-t="auto"></span></label>
        <button class="btn primary sm" id="btnPlat" data-t="search_btn"></button>
      </div>
      <div id="songs" style="padding:0 16px 16px"></div>
    </div>

    <div class="card" id="resCard">
      <div class="reshead">
        <h3 data-t="list_title"></h3>
        <span id="cntFound" class="pill g hidden"></span>
        <span id="cntMiss" class="pill r hidden"></span>
        <div class="sp"></div>
        <button class="ib" id="selAll" data-t="select_all"></button>
        <button class="ib" id="clearRes" data-t="clear_list"></button>
      </div>
      <div id="results"></div>
    </div>
  </section>
</main>

<div class="bar hidden" id="bar">
  <div class="in">
    <span class="small muted" data-t="dest_label"></span>
    <select id="dest"></select>
    <input type="text" id="newName" class="hidden" data-tp="new_ph">
    <label class="check"><input type="checkbox" id="skipDup" class="cb" checked> <span data-t="skip_dup"></span></label>
    <div class="sp"></div>
    <button class="btn primary" id="btnAdd" disabled></button>
  </div>
</div>

<!-- Settings -->
<div class="modal hidden" id="settings">
  <div class="card box">
    <h3 data-t="settings"></h3>

    <div class="field hidden" id="appAccount">
      <label class="lbl" data-t="account"></label>
      <div class="row"><span id="setAppUser" style="flex:1"></span>
        <button class="btn sm hidden" id="btnUsers" data-t="manage_users"></button>
        <button class="btn sm" id="btnAppLogout" data-t="logout"></button></div>
    </div>

    <div class="field">
      <label class="lbl" data-t="sp_account"></label>
      <div class="row"><span id="setUser" class="muted" style="flex:1"></span><button class="btn sm" id="btnLogout"></button></div>
    </div>
    <div class="field">
      <label class="lbl">Spotify Client ID</label>
      <input type="text" id="setCid" dir="ltr" spellcheck="false">
    </div>
    <div class="field">
      <label class="lbl" data-t="bg"></label>
      <button class="btn sm" id="btnBg" data-t="bg_change"></button>
    </div>
    <div class="field">
      <label class="lbl" data-t="language"></label>
      <div class="seg" id="langSeg"><button data-lang="ar">العربية</button><button data-lang="en">English</button></div>
    </div>
    <div class="hr"></div>
    <div class="field" id="aiSection">
      <label class="lbl" data-t="recog_title"></label>
      <div class="provs">
        <button class="prov" data-prov="gemini"><b>Gemini</b><span data-t="prov_gemini_sub"></span><br><em class="tag" data-t="free"></em></button>
        <button class="prov" data-prov="ollama"><b>Ollama</b><span data-t="prov_ollama_sub"></span><br><em class="tag" data-t="free"></em></button>
        <button class="prov" data-prov="claude"><b>Claude</b><span data-t="prov_claude_sub"></span><br><em class="tag paid" data-t="paid"></em></button>
      </div>
      <label class="check" style="margin:0 0 6px"><input type="checkbox" id="setFallback" class="cb"> <span data-t="fallback"></span></label>
      <div class="small muted" style="margin:0 0 14px" data-t="fallback_hint"></div>

      <div class="ppane" id="pp-gemini">
        <ol class="help"><li data-t="g1"></li><li data-t="g2"></li></ol>
        <div class="row">
          <input type="password" id="setGKey" dir="ltr" autocomplete="off">
          <button class="btn sm hidden" id="btnDelGKey" data-t="delete"></button>
        </div>
        <label class="lbl" style="margin-top:12px" data-t="model"></label>
        <select id="setGModel" dir="ltr"></select>
        <div class="small muted" style="margin-top:6px" data-t="g_note"></div>
      </div>

      <div class="ppane" id="pp-ollama">
        <ol class="help"><li data-t="o1"></li><li data-t="o2"></li></ol>
        <label class="lbl" data-t="model"></label>
        <div class="row">
          <input type="text" id="setOModel" dir="ltr" list="ollamaList" spellcheck="false" placeholder="gemma3">
          <datalist id="ollamaList"></datalist>
          <button class="btn sm" id="btnOCheck" data-t="check"></button>
        </div>
        <div id="oStatus" class="okline"></div>
        <div class="small muted" style="margin-top:6px" data-t="o_note"></div>
      </div>

      <div class="ppane" id="pp-claude">
        <p class="help" data-t="c1"></p>
        <div class="row">
          <input type="password" id="setKey" dir="ltr" autocomplete="off">
          <button class="btn sm hidden" id="btnDelKey" data-t="delete"></button>
        </div>
        <label class="lbl" style="margin-top:12px" data-t="model"></label>
        <select id="setModel" dir="ltr"></select>
        <div class="small muted" style="margin-top:6px" data-t="c_note"></div>
      </div>
    </div>
    <div class="row" style="justify-content:flex-end;gap:8px;margin-top:20px">
      <button class="btn ghost" data-action="close" data-t="cancel"></button>
      <button class="btn primary" id="btnSaveSettings" data-t="save"></button>
    </div>
  </div>
</div>

<!-- Admin -->
<div class="modal hidden" id="adminModal">
  <div class="card box wide">
    <div class="row" style="margin-bottom:6px"><h3 style="margin:0;flex:1" data-t="users_title"></h3>
      <button class="btn sm" id="btnUsersRefresh" data-t="refresh"></button>
      <button class="btn sm ghost" data-action="close-admin" data-t="close"></button></div>
    <div class="small muted" data-t="users_sub"></div>
    <div id="userList"></div>
  </div>
</div>

<!-- Background picker -->
<div class="modal hidden" id="bgModal">
  <div class="card box wide">
    <div class="row" style="margin-bottom:10px"><h3 style="margin:0;flex:1" data-t="bg_title"></h3>
      <button class="btn sm ghost" data-action="close-bg" data-t="close"></button></div>
    <div class="bgopts"><label data-t="bg_fit"></label>
      <div class="seg" id="bgFitSeg">
        <button data-fit="fill" data-t="fit_fill"></button><button data-fit="fit" data-t="fit_fit"></button><button data-fit="stretch" data-t="fit_stretch"></button><button data-fit="tile" data-t="fit_tile"></button><button data-fit="center" data-t="fit_center"></button>
      </div></div>
    <div class="small muted" id="bgFitHelp" style="margin:0 0 8px;padding-inline-start:90px"></div>
    <div class="bgopts" id="bgPosRow"><label data-t="bg_pos"></label>
      <div class="seg" id="bgPosSeg"><button data-pos="top" data-t="pos_top"></button><button data-pos="center" data-t="pos_center"></button><button data-pos="bottom" data-t="pos_bottom"></button></div></div>
    <div class="range"><label data-t="bg_dim"></label><input type="range" id="bgDim" min="0" max="90"><span id="bgDimV"></span></div>
    <div class="range"><label data-t="bg_blur"></label><input type="range" id="bgBlur" min="0" max="20"><span id="bgBlurV"></span></div>
    <div class="small muted" style="margin:2px 0 14px" data-t="bg_hint"></div>
    <div class="bgsec" data-t="bg_presets"></div>
    <div class="bggrid" id="bgPresets"></div>
    <div class="bgsec" data-t="bg_mine"></div>
    <div class="bggrid" id="bgMine"></div>
    <input type="file" id="bgFile" accept="image/*" hidden>
  </div>
</div>

<div id="toasts"></div>
<div id="dropover" class="hidden" data-t="drop_here"></div>
<script>
const I18N = {
ar: {
  app_title: "Riffhound",
  settings: "الإعدادات", save: "حفظ", cancel: "إلغاء", delete: "حذف", copy: "نسخ", copied: "انسخ",
  close: "إغلاق", refresh: "تحديث", saved: "انحفظ", add: "إضافة", clear: "مسح", optional: "اختياري",
  language: "اللغة",
  bg: "الخلفية", bg_change: "تغيير الخلفية", bg_title: "الخلفية", bg_presets: "ATGU CHOICES", bg_mine: "صورك",
  bg_none: "بدون", bg_upload: "رفع صورة", bg_dim: "التعتيم", bg_blur: "التمويه", bg_uploading: "أرفع…",
  bg_hint: "التعتيم يخلي الكلام واضح فوق الصورة.", bg_fit: "طريقة العرض", bg_pos: "مكان الصورة",
  fit_fill: "تعبئة", fit_fit: "احتواء", fit_stretch: "تمديد", fit_tile: "تكرار", fit_center: "توسيط",
  pos_top: "فوق", pos_center: "وسط", pos_bottom: "تحت",
  fit_help_fill: "تغطي الشاشة كلها، ممكن ينقص من الأطراف", fit_help_fit: "تبين الصورة كاملة، والفراغ يتعبى بنسخة مموهة منها", fit_help_stretch: "تتمدد على الشاشة حتى لو تشوهت", fit_help_tile: "تتكرر بحجمها الأصلي", fit_help_center: "بحجمها الأصلي في النص", bg_saved: "تغيّرت الخلفية", bg_too_big: "الصورة كبيرة، اختر وحدة أصغر من 25 ميجا",

  auth_title: "سجّل دخولك", auth_sub: "لازم حساب عشان تستخدم البرنامج.",
  auth_tab_login: "دخول", auth_tab_register: "حساب جديد",
  username: "اسم المستخدم", password: "كلمة المرور",
  auth_go_login: "دخول", auth_go_register: "سوّ الحساب",
  auth_user_hint: "من 3 إلى 24 حرف أو رقم، بدون مسافات", auth_pass_hint: "6 أحرف على الأقل",
  auth_fill: "اكتب اسم المستخدم وكلمة المرور",
  welcome: "هلا {u}",
  banned_title: "حسابك محظور", banned_sub: "ما تقدر تستخدم البرنامج من هذا الجهاز أو هذي الشبكة.", banned_retry: "جرّب مرة ثانية",
  account: "حساب البرنامج", logout: "تسجيل خروج", manage_users: "المستخدمين", admin: "أدمن",

  users_title: "المستخدمين", users_sub: "الحظر يطلّع الشخص من البرنامج خلال دقايق، ويمنعه يسوي حساب ثاني من نفس الـ IP أو نفس الجهاز.",
  u_active: "نشط", u_banned: "محظور", u_last_seen: "آخر ظهور", u_created: "انضم", u_devices: "الأجهزة",
  ban: "حظر", unban: "فك الحظر", ban_ip: "حظر الـ IP", ban_device: "حظر الجهاز", ban_confirm: "احظره",
  you: "أنت", never: "ما دخل", delete_user_confirm: "تحذف حساب {u}؟ ما ينرجع.",
  banned_ok: "انحظر {u}", unbanned_ok: "انفك الحظر عن {u}", deleted_ok: "انحذف {u}", no_users: "ما فيه مستخدمين",

  setup_title: "اربط سبوتيفاي", setup_sub: "مرة وحدة بس.",
  guest_note: "<b>ما عندك Premium؟</b> استخدمه بدون ربط. تطلع لك روابط الأغاني، بس ما يضيف لبلاي لستات سبوتيفاي.",
  guest_btn: "بدون ربط", guest_ok: "تمام. تقدر تربط سبوتيفاي بعدين من الإعدادات.",
  st1_title: "سوّ تطبيق في لوحة مطوري سبوتيفاي",
  st1_1: 'افتح <a href="#" data-open="https://developer.spotify.com/dashboard">لوحة المطورين</a> واضغط <b>Create app</b>.',
  st1_2: "في <b>Redirect URIs</b> الصق هذا:", st1_3: "اختر <b>Web API</b> واحفظ.",
  st1_4: "انسخ <b>Client ID</b> والصقه هنا:", cid_ph: "Client ID",
  st1_note: "صاحب تطبيق المطور لازم حسابه Premium.",
  st2_title: "اربط حسابك", st2_sub: "يفتح المتصفح، توافق، وترجع هنا.", st2_btn: "ربط سبوتيفاي",
  st2_wait: "أنتظر موافقتك في المتصفح…", connected_ok: "انربط حسابك",
  st3_title: "التعرف على الصور والكلمات", st3_sub: "Gemini أو Ollama، الاثنين مجانيين.", setup_btn: "إعداد",
  paste_cid_first: "الصق الـ Client ID أول",

  no_spotify: "بدون سبوتيفاي", recog_short: "التعرف:", prov_title: "مين يتعرف على الصور والكلمات",
  needs_key: "(يبي مفتاح)", prov_setup: "إعداد…", prov_switched: "صار التعرف بـ {p}",
  ollama_off: "Ollama مطفي. شغّله.", ollama_nomodel: "ما فيه موديل صور في Ollama. اكتب في التيرمنال: ollama pull gemma3",

  tab_text: "اسم، ألبوم، كلمات", tab_img: "صور", tab_clip: "مقاطع",
  kind_label: "اللي كتبته:", kind_track: "اسم أغنية", kind_album: "اسم ألبوم", kind_lyrics: "كلمات",
  ph_track: "كل أغنية بسطر:\nمحمد عبده - الأماكن\nThe Weeknd Blinding Lights\nhttps://open.spotify.com/track/…",
  ph_album: "كل ألبوم بسطر:\nAbbey Road\nhttps://open.spotify.com/album/…",
  ph_lyrics: "الصق جزء من الكلمات، حتى لو فيه غلط.\nأكثر من أغنية؟ افصل بينهم بسطر فاضي.",
  find_btn: "تعرّف", finding: "أتعرف…", finding_lyrics: "أدوّر من الكلمات…", need_text: "اكتب شي أول",

  ai_notice: "التعرف على الصور يحتاج إعداد.",
  img_drop: "اسحب الصور هنا، أو الصقها بـ Ctrl+V، أو اضغط", img_drop_sub: "غلاف ألبوم، سكرين شوت أغنية، قائمة أسماء",
  img_tip: "خل الصورة واضحة: الاسم أو الغلاف باين ومو مقصوص. مع الـ API المجاني ممكن يغلط إذا الصورة مو واضحة.", clear_imgs: "مسح الصور", recog_btn: "تعرّف على الصور", recog_busy: "أتعرف على {n}…",
  img_none: "ما لقيت موسيقى في الصور. جرّب صورة أوضح", img_empty: "ما لقيت شي في: {list}",
  img_limit: "الحد 20 صورة", img_read_err: "ما قدرت أقرأ الصورة", img_fmt_err: "صيغة الصورة مو مدعومة", remove: "إزالة",

  deps_notice: "المقاطع تحتاج مكتبات إضافية. التثبيت ياخذ دقيقة تقريباً.", deps_btn: "ثبّت",
  deps_busy: "أثبّت… لا تسكّر البرنامج", deps_ok: "تم التثبيت", deps_first: "ثبّت المكتبات أول",
  clip_drop: "اسحب مقاطع فيديو أو صوت هنا، أو اضغط", clip_drop_sub: "يسمع المقطع ويطلع كل الأغاني اللي فيه", clip_tip: "ترا افضل تحط مقطع من الاغنيه افضل من الرابط",
  clip_url_ph: "أو الصق رابط: TikTok، Instagram، YouTube، X", clear_clips: "مسح المقاطع", shazam_btn: "تعرّف على الأغاني",
  clip_wait: "بانتظار", clip_upload: "يرفع {p}%", clip_work: "يسمع…", clip_found: "لقيت {n}", clip_none: "ما تعرفت على أغنية",
  clip_link: "رابط", clip_src: "مقطع: {n}", url_need: "حط رابط يبدأ بـ https://", too_big: "{n} أكبر من 1 جيجا", upload_fail: "فشل الرفع",

  found_title: "الأغاني اللي لقيتها", copy_links: "نسخ الروابط", where: "وين أدور؟", auto: "تلقائي",
  search_btn: "دوّر", searching: "أدوّر…", found_n: "لقيت {n}. أدوّر عليها…", found_n_manual: "لقيت {n}. اختر المنصة واضغط دوّر",
  pick_platform: "اختر منصة وحدة على الأقل", not_it: "مو هي؟", at: "عند {t}", album: "ألبوم", song: "أغنية",
  open: "افتح", sp_open_tip: "افتحها وأضفها بنفسك", in_list: "في القائمة", not_found_on: "ما لقيتها",
  search_yourself: "دوّر بنفسك", copy_link: "نسخ الرابط", no_reply: "ما وصل رد", press_search: "اضغط دوّر",
  sp_added_n: "{n} في قائمة Spotify. اختر البلاي لست واضغط إضافة",

  list_title: "قائمة Spotify", select_all: "تحديد الكل", clear_list: "مسح القائمة",
  empty_list: "الأغاني اللي تنلقى في سبوتيفاي تنزل هنا.", ready_n: "{n} جاهزة", missing_n: "{n} ما لقيتها",
  not_found: "ما لقيتها", listen: "استماع", alts: "بدائل", search: "بحث", alt_ph: "اسم الأغنية والفنان",
  no_alts: "ما فيه بدائل. جرّب اسم ثاني", no_results: "ما لقيت نتائج", confirm_clear: "تمسح القائمة كلها؟",
  n_tracks: "{n} أغنية", n_albums: "{n} ألبوم", and: " و ", add_n: "أضف {x}", adding: "أضيف…",
  added_to: "انضافت {n} لـ «{p}»", nothing_new: "ما فيه جديد لـ «{p}»", skipped: "، وتخطيت {n} موجودة",
  dest_label: "أضف إلى:", liked: "الأغاني المعجبة", new_pl: "بلاي لست جديدة…", my_pls: "بلاي لستاتي",
  new_ph: "اسم البلاي لست", need_name: "اكتب اسم للبلاي لست", skip_dup: "تخطَّ الموجود", tracks_count: "{n} أغنية",

  sp_account: "حساب سبوتيفاي", not_linked: "مو مربوط", link_sp: "ربط سبوتيفاي", unlink: "فصل",
  recog_title: "التعرف على الصور والكلمات",
  prov_gemini_sub: "من Google", prov_ollama_sub: "على جهازك", prov_claude_sub: "الأدق", free: "مجاني", paid: "مدفوع",
  fallback: "إذا المختار ما اشتغل، جرّب الثاني تلقائياً",
  fallback_hint: "تقدر تجهز Gemini و Ollama وتبدّل بينهم من فوق.",
  g1: 'افتح <a href="#" data-open="https://aistudio.google.com/apikey">aistudio.google.com/apikey</a>.',
  g2: "اضغط <b>Create API key</b> والصق المفتاح هنا.", gkey_ph: "مفتاح Gemini",
  key_saved_ph: "محفوظ {h}. اكتب مفتاح جديد لتغييره", model: "الموديل",
  g_note: "إذا الموديل ما اشتغل، ينتقل للي بعده. المجاني له حد يومي.",
  o1: 'ثبّت <a href="#" data-open="https://ollama.com/download">Ollama</a> وخله شغال.',
  o2: "نزّل موديل صور، اكتب في التيرمنال: <code>ollama pull gemma3</code>", check: "فحص", checking: "أفحص…",
  o_off: "Ollama مطفي.", o_nomodel: "ما فيه موديل صور. اكتب في التيرمنال: ollama pull gemma3", o_ok: "شغال. الموديلات: {m}",
  o_note: "خاص ومجاني، بس أبطأ وأضعف مع الأغلفة اللي بدون كتابة.",
  c1: 'مفتاح من <a href="#" data-open="https://console.anthropic.com/settings/keys">console.anthropic.com</a>.',
  c_note: "Sonnet الأفضل للأغلفة، Haiku أرخص، Opus الأقوى.",
  key_deleted: "انحذف المفتاح", saved_need_key: "انحفظ، بس حط المفتاح عشان الصور تشتغل",
  app_stopped: "البرنامج متوقف. شغّله من جديد", bad_reply: "رد غريب ({s})", err: "خطأ", drop_here: "أفلت هنا",
},
en: {
  app_title: "Riffhound",
  settings: "Settings", save: "Save", cancel: "Cancel", delete: "Delete", copy: "Copy", copied: "Copied",
  close: "Close", refresh: "Refresh", saved: "Saved", add: "Add", clear: "Clear", optional: "Optional",
  language: "Language",
  bg: "Background", bg_change: "Change background", bg_title: "Background", bg_presets: "ATGU CHOICES", bg_mine: "Your images",
  bg_none: "None", bg_upload: "Upload image", bg_dim: "Darken", bg_blur: "Blur", bg_uploading: "Uploading…",
  bg_hint: "Darkening keeps text readable over the image.", bg_fit: "Fit", bg_pos: "Position",
  fit_fill: "Fill", fit_fit: "Fit", fit_stretch: "Stretch", fit_tile: "Tile", fit_center: "Center",
  pos_top: "Top", pos_center: "Center", pos_bottom: "Bottom",
  fit_help_fill: "Covers the whole screen, may crop the edges", fit_help_fit: "Shows the whole image, gaps filled with a blurred copy", fit_help_stretch: "Stretches to the screen even if distorted", fit_help_tile: "Repeats at original size", fit_help_center: "Original size in the middle", bg_saved: "Background changed", bg_too_big: "Image is too big, pick one under 25 MB",

  auth_title: "Sign in", auth_sub: "You need an account to use this app.",
  auth_tab_login: "Sign in", auth_tab_register: "New account",
  username: "Username", password: "Password",
  auth_go_login: "Sign in", auth_go_register: "Create account",
  auth_user_hint: "3–24 letters or numbers, no spaces", auth_pass_hint: "At least 6 characters",
  auth_fill: "Enter a username and password",
  welcome: "Hi {u}",
  banned_title: "You're banned", banned_sub: "This app can't be used from this device or network.", banned_retry: "Try again",
  account: "App account", logout: "Sign out", manage_users: "Users", admin: "Admin",

  users_title: "Users", users_sub: "A ban signs the person out within minutes and blocks new accounts from the same IP or device.",
  u_active: "Active", u_banned: "Banned", u_last_seen: "Last seen", u_created: "Joined", u_devices: "Devices",
  ban: "Ban", unban: "Unban", ban_ip: "Ban IP", ban_device: "Ban device", ban_confirm: "Ban them",
  you: "You", never: "Never", delete_user_confirm: "Delete {u}'s account? This can't be undone.",
  banned_ok: "{u} banned", unbanned_ok: "{u} unbanned", deleted_ok: "{u} deleted", no_users: "No users",

  setup_title: "Connect Spotify", setup_sub: "One-time setup.",
  guest_note: "<b>No Premium?</b> Use it without connecting. You still get song links, but it won't add to Spotify playlists.",
  guest_btn: "Skip", guest_ok: "Done. You can connect Spotify later in Settings.",
  st1_title: "Create an app in the Spotify developer dashboard",
  st1_1: 'Open the <a href="#" data-open="https://developer.spotify.com/dashboard">developer dashboard</a> and click <b>Create app</b>.',
  st1_2: "Under <b>Redirect URIs</b>, paste this:", st1_3: "Select <b>Web API</b> and save.",
  st1_4: "Copy the <b>Client ID</b> and paste it here:", cid_ph: "Client ID",
  st1_note: "The developer app owner needs Spotify Premium.",
  st2_title: "Connect your account", st2_sub: "Your browser opens, you approve, and come back here.", st2_btn: "Connect Spotify",
  st2_wait: "Waiting for approval in your browser…", connected_ok: "Account connected",
  st3_title: "Image & lyrics recognition", st3_sub: "Gemini or Ollama, both free.", setup_btn: "Set up",
  paste_cid_first: "Paste the Client ID first",

  no_spotify: "No Spotify", recog_short: "AI:", prov_title: "Who handles images and lyrics",
  needs_key: "(needs key)", prov_setup: "Set up…", prov_switched: "Now using {p}",
  ollama_off: "Ollama isn't running. Start it.", ollama_nomodel: "No vision model in Ollama. Run: ollama pull gemma3",

  tab_text: "Name, album, lyrics", tab_img: "Images", tab_clip: "Clips",
  kind_label: "You typed:", kind_track: "Song name", kind_album: "Album name", kind_lyrics: "Lyrics",
  ph_track: "One song per line:\nThe Weeknd - Blinding Lights\nمحمد عبده الأماكن\nhttps://open.spotify.com/track/…",
  ph_album: "One album per line:\nAbbey Road\nhttps://open.spotify.com/album/…",
  ph_lyrics: "Paste part of the lyrics, typos are fine.\nMore than one song? Separate them with a blank line.",
  find_btn: "Identify", finding: "Identifying…", finding_lyrics: "Searching lyrics…", need_text: "Type something first",

  ai_notice: "Image recognition needs setup.",
  img_drop: "Drop images here, paste with Ctrl+V, or click", img_drop_sub: "Album cover, song screenshot, list of names",
  img_tip: "Use a clear image: the name or cover fully visible and not cropped. A free API can get it wrong with blurry images.", clear_imgs: "Clear images", recog_btn: "Identify images", recog_busy: "Identifying {n}…",
  img_none: "No music found in the images. Try a clearer one", img_empty: "Nothing found in: {list}",
  img_limit: "Max 20 images", img_read_err: "Couldn't read the image", img_fmt_err: "Unsupported image format", remove: "Remove",

  deps_notice: "Clips need extra libraries. Installing takes about a minute.", deps_btn: "Install",
  deps_busy: "Installing… keep the app open", deps_ok: "Installed", deps_first: "Install the libraries first",
  clip_drop: "Drop video or audio clips here, or click", clip_drop_sub: "Listens to the clip and finds every song in it", clip_tip: "Tip: uploading a clip of the song works better than a link",
  clip_url_ph: "Or paste a link: TikTok, Instagram, YouTube, X", clear_clips: "Clear clips", shazam_btn: "Identify songs",
  clip_wait: "Waiting", clip_upload: "Uploading {p}%", clip_work: "Listening…", clip_found: "Found {n}", clip_none: "No song recognized",
  clip_link: "Link", clip_src: "Clip: {n}", url_need: "Use a link starting with https://", too_big: "{n} is over 1 GB", upload_fail: "Upload failed",

  found_title: "Songs found", copy_links: "Copy links", where: "Search on:", auto: "Auto",
  search_btn: "Search", searching: "Searching…", found_n: "Found {n}. Searching…", found_n_manual: "Found {n}. Pick a platform and press Search",
  pick_platform: "Pick at least one platform", not_it: "Not it?", at: "at {t}", album: "Album", song: "Song",
  open: "Open", sp_open_tip: "Open it and add it yourself", in_list: "In list", not_found_on: "Not found",
  search_yourself: "Search manually", copy_link: "Copy link", no_reply: "No response", press_search: "Press Search",
  sp_added_n: "{n} in the Spotify list. Pick a playlist and press Add",

  list_title: "Spotify list", select_all: "Select all", clear_list: "Clear list",
  empty_list: "Songs found on Spotify show up here.", ready_n: "{n} ready", missing_n: "{n} not found",
  not_found: "Not found", listen: "Play", alts: "Alternatives", search: "Search", alt_ph: "Song and artist",
  no_alts: "No alternatives. Try a different name", no_results: "No results", confirm_clear: "Clear the whole list?",
  n_tracks: "{n} songs", n_albums: "{n} albums", and: " and ", add_n: "Add {x}", adding: "Adding…",
  added_to: "Added {n} to \"{p}\"", nothing_new: "Nothing new for \"{p}\"", skipped: ", skipped {n} already there",
  dest_label: "Add to:", liked: "Liked Songs", new_pl: "New playlist…", my_pls: "My playlists",
  new_ph: "Playlist name", need_name: "Name the playlist", skip_dup: "Skip duplicates", tracks_count: "{n} songs",

  sp_account: "Spotify account", not_linked: "Not connected", link_sp: "Connect Spotify", unlink: "Disconnect",
  recog_title: "Image & lyrics recognition",
  prov_gemini_sub: "By Google", prov_ollama_sub: "On your PC", prov_claude_sub: "Most accurate", free: "Free", paid: "Paid",
  fallback: "If the selected one fails, try the other automatically",
  fallback_hint: "Set up both Gemini and Ollama and switch from the top bar.",
  g1: 'Open <a href="#" data-open="https://aistudio.google.com/apikey">aistudio.google.com/apikey</a>.',
  g2: "Click <b>Create API key</b> and paste it here.", gkey_ph: "Gemini key",
  key_saved_ph: "Saved {h}. Type a new key to replace it", model: "Model",
  g_note: "If a model fails it moves to the next. The free tier has a daily limit.",
  o1: 'Install <a href="#" data-open="https://ollama.com/download">Ollama</a> and keep it running.',
  o2: "Pull a vision model in the terminal: <code>ollama pull gemma3</code>", check: "Check", checking: "Checking…",
  o_off: "Ollama isn't running.", o_nomodel: "No vision model. Run: ollama pull gemma3", o_ok: "Running. Models: {m}",
  o_note: "Private and free, but slower and weaker on covers without text.",
  c1: 'Get a key at <a href="#" data-open="https://console.anthropic.com/settings/keys">console.anthropic.com</a>.',
  c_note: "Sonnet is best for covers, Haiku is cheapest, Opus is strongest.",
  key_deleted: "Key deleted", saved_need_key: "Saved. Add the key so images work",
  app_stopped: "The app stopped. Start it again", bad_reply: "Unexpected response ({s})", err: "Error", drop_here: "Drop here",
}};

const TOKEN = "__APP_TOKEN__";
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const ls = {get(k,d){try{const v=localStorage.getItem(k);return v===null?d:JSON.parse(v)}catch{return d}}, set(k,v){try{localStorage.setItem(k,JSON.stringify(v))}catch{}}};

const SV = (p, extra="") => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" ${extra}>${p}</svg>`;
const IC = {
  x: SV('<path d="M6 6l12 12M18 6L6 18"/>'),
  ext: SV('<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>'),
  copy: SV('<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5a1 1 0 0 1 1-1h10"/>'),
  note: SV('<path d="M9 18V5l11-2v13"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="17.5" cy="16" r="2.5"/>'),
  disc: SV('<circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="2.5"/>'),
  play: SV('<path d="M7 5v14l11-7z" fill="currentColor" stroke="none"/>'),
  check: SV('<path d="M5 12l5 5 9-11"/>'),
  swap: SV('<path d="M7 4L3 8l4 4M3 8h14M17 20l4-4-4-4M21 16H7"/>'),
  up: SV('<path d="M6 15l6-6 6 6"/>'),
  film: SV('<rect x="2" y="5" width="15" height="14" rx="2"/><path d="M17 10l5-3v10l-5-3"/>'),
  audio: SV('<path d="M9 18V5l11-2v13"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="17.5" cy="16" r="2.5"/>'),
  link: SV('<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>'),
};
function imgFail(el){ const d=document.createElement("div"); d.className="cover"; d.innerHTML=IC.note; el.replaceWith(d); }

/* ─────────── language ─────────── */
let LANG = ls.get("lang", "ar");
function t(k, vars){
  let s = (I18N[LANG] && I18N[LANG][k]) ?? I18N.ar[k] ?? k;
  if (vars) for (const [a,b] of Object.entries(vars)) s = s.split("{"+a+"}").join(b);
  return s;
}
const PNAME = {gemini:"Gemini", ollama:"Ollama", claude:"Claude"};
const PLAT_NAME = {spotify:"Spotify", ytmusic:"YouTube Music", soundcloud:"SoundCloud"};

function applyLang(){
  document.documentElement.lang = LANG;
  document.documentElement.dir = LANG==="ar" ? "rtl" : "ltr";
  document.title = t("app_title");
  $$("[data-t]").forEach(el => el.innerHTML = t(el.dataset.t));
  $$("[data-tp]").forEach(el => el.placeholder = t(el.dataset.tp));
  $$("[data-tt]").forEach(el => el.title = t(el.dataset.tt));
  $("#btnLang").textContent = LANG==="ar" ? "EN" : "ع";
  $$("#langSeg button").forEach(b => b.classList.toggle("on", b.dataset.lang===LANG));
  $("#txt").placeholder = t("ph_"+kind);
  setAuthMode(authMode);
  renderUser(); renderProvQuick(); renderResults(); renderSongs(); renderClips(); renderThumbs();
  if (!$("#home").classList.contains("hidden") && ST.client_id && ST.logged_in) fillDest();
  if (!$("#setup").classList.contains("hidden")) renderSetup();
}
async function setLang(l){
  if (l===LANG) return;
  LANG = l; ls.set("lang", l); applyLang();
  try { await api("/api/config", {lang: l}); } catch {}
}
$("#btnLang").onclick = () => setLang(LANG==="ar" ? "en" : "ar");
$$("#langSeg button").forEach(b => b.onclick = () => setLang(b.dataset.lang));

/* ─────────── state ─────────── */
let ST = {};
let results = [], images = [], playlists = [], clips = [], songs = [];
let kind = "track", uid = 0;

async function api(path, body){
  const opt = {method: body===undefined ? "GET" : "POST", headers: {"X-App-Token": TOKEN, "X-Lang": LANG}};
  if (body !== undefined){ opt.headers["Content-Type"]="application/json"; opt.body=JSON.stringify(body); }
  let r, j;
  try { r = await fetch(path, opt); } catch { throw new Error(t("app_stopped")); }
  try { j = await r.json(); } catch { j = {error: t("bad_reply", {s: r.status})}; }
  if (j && j.need_auth === true){ ST.auth = {enabled:true, ok:false, banned: !!j.banned}; route(); }
  if (j && j.login){ ST.logged_in = false; route(); }
  if (!r.ok || j.error){ const err = new Error(j.error || t("err")); err.deps = !!j.deps; throw err; }
  return j;
}
function toast(msg, type="", action){
  const el = document.createElement("div");
  el.className = "toast "+type;
  el.innerHTML = `<span>${msg}</span>`;
  if (action){ const a=document.createElement("a"); a.innerHTML=action.label; a.onclick=action.fn; el.appendChild(a); }
  $("#toasts").appendChild(el);
  setTimeout(()=>el.remove(), type==="err" ? 8000 : 5000);
}
function busy(btn, on, label){
  if (on){ btn.dataset.l = btn.innerHTML; btn.disabled = true; btn.innerHTML = `<span class="spin"></span>${label||""}`; }
  else { btn.disabled = false; if (btn.dataset.l) btn.innerHTML = btn.dataset.l; }
}
function openUrl(url){ api("/api/open",{url}).catch(()=>window.open(url,"_blank")); }
function copyText(txt){
  (navigator.clipboard?.writeText(txt) || Promise.reject()).then(()=>toast(t("copied"),"ok")).catch(()=>{
    const ta = document.createElement("textarea"); ta.value = txt; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); toast(t("copied"),"ok"); } catch { toast(t("err"),"err"); }
    ta.remove();
  });
}

/* ─────────── routing ─────────── */
async function init(){
  try { ST = await api("/api/state"); } catch(e){ toast(e.message,"err"); return; }
  if (ST.lang && !localStorage.getItem("lang")) { LANG = ST.lang; }
  applyLang(); applyBg();
  route();
  if (ST.lang !== LANG) api("/api/config", {lang: LANG}).catch(()=>{});
}
function show(id){
  for (const s of ["authView","bannedView","setup","home"]) $("#"+s).classList.toggle("hidden", s!==id);
}
function route(){
  const A = ST.auth || {enabled:false, ok:true};
  const appOk = !A.enabled || A.ok;
  $("#btnSettings").classList.toggle("hidden", !appOk);
  if (!appOk){
    show(A.banned ? "bannedView" : "authView");
    $("#bar").classList.add("hidden");
    closeSettings(); closeAdmin();
    renderUser(); renderProvQuick();
    return;
  }
  const linked = !!(ST.client_id && ST.logged_in);
  const ready = linked || ST.guest;
  show(ready ? "home" : "setup");
  $("#bar").classList.toggle("hidden", !linked);
  $("#resCard").classList.toggle("hidden", !linked);
  renderUser(); renderProvQuick();
  if (ready){ if (linked) loadPlaylists(); renderAiNotice(); }
  else renderSetup();
}
function renderUser(){
  const A = ST.auth || {};
  const c = $("#userchip");
  const appUser = A.enabled && A.ok && A.user;
  const sp = ST.logged_in && ST.user;
  const parts = [];
  if (appUser) parts.push(`<b>${esc(appUser.username)}</b>${appUser.role==="admin" ? ` <span class="badge green">${t("admin")}</span>` : ""}`);
  if (sp) parts.push((sp.image ? `<img src="${esc(sp.image)}">` : "") + `<span>${esc(sp.name)}</span>`);
  else if (ST.guest && (!A.enabled || A.ok)) parts.push(`<span>${t("no_spotify")}</span>`);
  c.innerHTML = parts.join('<span style="opacity:.4">|</span>');
  c.classList.toggle("hidden", !parts.length);
}
// recheck account status every 2 minutes (bans apply without restarting)
setInterval(async () => {
  if (!ST.auth || !ST.auth.enabled) return;
  try { const s = await api("/api/state"); const was = ST.auth.ok; ST = s; if (was !== s.auth.ok) route(); } catch {}
}, 120000);

/* ─────────── app account ─────────── */
let authMode = "login";
function setAuthMode(m){
  authMode = m;
  $$("#authSeg button").forEach(b => b.classList.toggle("on", b.dataset.mode===m));
  $("#btnAuth").textContent = t(m==="register" ? "auth_go_register" : "auth_go_login");
  $("#aUserHint").classList.toggle("hidden", m!=="register");
  $("#aPassHint").classList.toggle("hidden", m!=="register");
  $("#aPass").autocomplete = m==="register" ? "new-password" : "current-password";
}
$$("#authSeg button").forEach(b => b.onclick = () => setAuthMode(b.dataset.mode));
$("#authForm").onsubmit = async e => {
  e.preventDefault();
  const username = $("#aUser").value.trim(), password = $("#aPass").value;
  if (!username || !password) return toast(t("auth_fill"),"err");
  const btn = $("#btnAuth");
  busy(btn, true);
  try {
    ST = await api("/api/auth/login", {mode: authMode, username, password});
    $("#aPass").value = "";
    toast(t("welcome", {u: esc(ST.auth.user?.username || username)}), "ok");
    route();
  } catch(err){
    toast(err.message, "err");
    try { ST = await api("/api/state"); if (ST.auth && ST.auth.banned) route(); } catch {}
  }
  busy(btn, false);
};
$("#btnRetryBan").onclick = async () => {
  try { ST = await api("/api/config", {clear_ban: true}); } catch {}
  if (ST.auth) ST.auth.banned = false;
  route();
};
$("#btnAppLogout").onclick = async () => {
  try { ST = await api("/api/auth/logout", {}); } catch(e){ return toast(e.message,"err"); }
  closeSettings(); route();
};

/* ─────────── admin ─────────── */
const closeAdmin = () => $("#adminModal").classList.add("hidden");
let usersCache = [], banOpen = null;
$("#btnUsers").onclick = () => { closeSettings(); $("#adminModal").classList.remove("hidden"); loadUsers(); };
$("#btnUsersRefresh").onclick = () => loadUsers();
function ago(ts){
  if (!ts) return t("never");
  const d = Math.round(ts - Date.now()/1000);
  const rtf = new Intl.RelativeTimeFormat(LANG, {numeric:"auto"});
  const a = Math.abs(d);
  if (a < 60) return rtf.format(Math.round(d), "second");
  if (a < 3600) return rtf.format(Math.round(d/60), "minute");
  if (a < 86400) return rtf.format(Math.round(d/3600), "hour");
  return rtf.format(Math.round(d/86400), "day");
}
async function loadUsers(){
  $("#userList").innerHTML = `<div class="empty"><span class="spin"></span></div>`;
  try { const r = await api("/api/admin/users", {}); usersCache = r.users; usersCache.me = r.me; renderUsers(); }
  catch(e){ $("#userList").innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
}
function renderUsers(){
  const me = usersCache.me;
  if (!usersCache.length){ $("#userList").innerHTML = `<div class="empty">${t("no_users")}</div>`; return; }
  $("#userList").innerHTML = usersCache.map(u => {
    const self = u.id === me;
    const ips = (u.ips||[]).map(i => `<code style="${i.banned?"color:var(--red)":""}">${esc(i.value)}</code>`).join(" ");
    return `<div class="urow ${u.banned?"isbanned":""}">
      <div class="top">
        <span class="name"><bdi>${esc(u.username)}</bdi></span>
        ${u.role==="admin" ? `<span class="badge green">${t("admin")}</span>` : ""}
        ${self ? `<span class="badge">${t("you")}</span>` : ""}
        <span class="badge ${u.banned?"red":""}">${u.banned ? t("u_banned") : t("u_active")}</span>
        <div style="flex:1"></div>
        ${self ? "" : (u.banned
          ? `<button class="btn sm" data-unban="${u.id}">${t("unban")}</button>`
          : `<button class="btn sm danger" data-banopen="${u.id}">${t("ban")}</button>`)}
        ${self ? "" : `<button class="ib" data-deluser="${u.id}" title="${t("delete")}">${IC.x}</button>`}
      </div>
      <div class="det">
        <span>${t("u_last_seen")}: ${ago(u.last_seen)}</span>
        <span>${t("u_created")}: ${ago(u.created)}</span>
        <span>IP: ${ips || "-"}</span>
        <span>${t("u_devices")}: ${(u.devices||[]).length}</span>
      </div>
      ${banOpen===u.id ? `<div class="banbox">
        <label class="check"><input type="checkbox" class="cb" id="banIp" checked> ${t("ban_ip")}</label>
        <label class="check"><input type="checkbox" class="cb" id="banDev" checked> ${t("ban_device")}</label>
        <div style="flex:1"></div>
        <button class="btn sm ghost" data-bancancel="1">${t("cancel")}</button>
        <button class="btn sm danger" data-banyes="${u.id}">${t("ban_confirm")}</button>
      </div>` : ""}
    </div>`;
  }).join("");
}
$("#userList").addEventListener("click", async e => {
  const b = e.target.closest("[data-banopen],[data-bancancel],[data-banyes],[data-unban],[data-deluser]");
  if (!b) return;
  if (b.dataset.banopen){ banOpen = +b.dataset.banopen; return renderUsers(); }
  if (b.dataset.bancancel){ banOpen = null; return renderUsers(); }
  const id = +(b.dataset.banyes || b.dataset.unban || b.dataset.deluser);
  const u = usersCache.find(x => x.id === id);
  try {
    if (b.dataset.banyes){
      busy(b, true);
      await api("/api/admin/ban", {user_id: id, ip: $("#banIp").checked, device: $("#banDev").checked});
      toast(t("banned_ok", {u: esc(u.username)}), "ok"); banOpen = null;
    } else if (b.dataset.unban){
      busy(b, true);
      await api("/api/admin/unban", {user_id: id});
      toast(t("unbanned_ok", {u: esc(u.username)}), "ok");
    } else {
      if (!confirm(t("delete_user_confirm", {u: u.username}))) return;
      await api("/api/admin/delete", {user_id: id});
      toast(t("deleted_ok", {u: esc(u.username)}), "ok");
    }
  } catch(err){ toast(err.message, "err"); }
  loadUsers();
});

/* ─────────── Spotify setup ─────────── */
let pollTimer = null;
function renderSetup(){
  $("#redir").textContent = ST.redirect_uri || "http://127.0.0.1:8888/callback";
  if (document.activeElement !== $("#cid")) $("#cid").value = ST.client_id || "";
  $("#st1").classList.toggle("done", !!ST.client_id);
  $("#st2").classList.toggle("locked", !ST.client_id);
  $("#st2").classList.toggle("done", !!ST.logged_in);
  $("#st3").classList.toggle("done", !!ST.has_ai);
  $("#aiState").textContent = ST.has_ai ? PNAME[ST.ai_provider] : "";
}
$("#btnGuest").onclick = async () => {
  try { ST = await api("/api/config", {guest: true}); route(); toast(t("guest_ok"),"ok"); }
  catch(e){ toast(e.message,"err"); }
};
$("#saveCid").onclick = async () => {
  const v = $("#cid").value.trim();
  if (!v) return toast(t("paste_cid_first"),"err");
  try { ST = await api("/api/config",{client_id:v}); toast(t("saved"),"ok"); renderSetup(); }
  catch(e){ toast(e.message,"err"); }
};
$("#btnLogin").onclick = async () => {
  try { await api("/api/login",{}); } catch(e){ return toast(e.message,"err"); }
  $("#loginWait").classList.remove("hidden");
  clearInterval(pollTimer);
  const started = Date.now();
  pollTimer = setInterval(async () => {
    try {
      const s = await api("/api/state");
      if (s.logged_in){ clearInterval(pollTimer); ST = s; $("#loginWait").classList.add("hidden"); toast(t("connected_ok"),"ok"); route(); }
    } catch {}
    if (Date.now()-started > 5*60*1000){ clearInterval(pollTimer); $("#loginWait").classList.add("hidden"); }
  }, 1500);
};

/* ─────────── tabs / text ─────────── */
function setTab(tb){
  $$(".tab").forEach(b => b.classList.toggle("on", b.dataset.tab===tb));
  $("#pane-text").classList.toggle("hidden", tb!=="text");
  $("#pane-img").classList.toggle("hidden", tb!=="img");
  $("#pane-clip").classList.toggle("hidden", tb!=="clip");
  if (tb==="clip") checkDeps();
}
$$(".tab").forEach(b => b.onclick = () => setTab(b.dataset.tab));
$$("#kindSeg button").forEach(b => b.onclick = () => {
  kind = b.dataset.kind;
  $$("#kindSeg button").forEach(x => x.classList.toggle("on", x===b));
  $("#txt").placeholder = t("ph_"+kind);
});
function showInfo(r){
  for (const n of r.notes || []) toast(esc(n), "err");
  for (const n of r.info || []) toast(esc(n));
}
async function findText(){
  const text = $("#txt").value;
  if (!text.trim()) return toast(t("need_text"),"err");
  const btn = $("#btnFind");
  busy(btn, true, t(kind==="lyrics" ? "finding_lyrics" : "finding"));
  try {
    const r = await api("/api/identify", {mode: kind==="lyrics" ? "lyrics" : "names", text, type: kind});
    showInfo(r);
    if (r.songs.length){ $("#txt").value = ""; addSongs(r.songs); }
  } catch(e){ toast(e.message,"err"); }
  busy(btn, false);
}
$("#btnFind").onclick = findText;
$("#txt").addEventListener("keydown", e => { if (e.key==="Enter" && (e.ctrlKey||e.metaKey)){ e.preventDefault(); findText(); }});

/* ─────────── AI provider ─────────── */
function renderAiNotice(){ $("#aiNotice").classList.toggle("hidden", !!ST.has_ai); renderProvQuick(); }
function renderProvQuick(){
  const ready = !$("#home").classList.contains("hidden");
  $("#provQuickWrap").classList.toggle("hidden", !ready);
  if (!ready) return;
  const ok = {gemini: !!ST.gemini_key_hint, ollama: true, claude: !!ST.ai_key_hint};
  $("#provQuick").innerHTML = ["gemini","ollama","claude"].filter(p => ok[p] || p===ST.ai_provider)
    .map(p => `<option value="${p}" ${p===ST.ai_provider?"selected":""}>${PNAME[p]}${ok[p]?"":" "+t("needs_key")}</option>`).join("")
    + `<option value="__settings">${t("prov_setup")}</option>`;
}
$("#provQuick").onchange = async e => {
  const v = e.target.value;
  if (v==="__settings"){ renderProvQuick(); return openSettings(true); }
  try {
    ST = await api("/api/config", {ai_provider: v}); renderAiNotice();
    toast(t("prov_switched", {p: PNAME[v]}),"ok");
    if (v==="ollama") quickOllamaCheck();
  } catch(err){ toast(err.message,"err"); renderProvQuick(); }
};
async function quickOllamaCheck(){
  try {
    const r = await api("/api/ollama");
    if (!r.running) toast(t("ollama_off"),"err");
    else if (!r.models.length) toast(t("ollama_nomodel"),"err");
  } catch {}
}

/* ─────────── images ─────────── */
function shrink(file){
  return new Promise((res, rej) => {
    const fr = new FileReader();
    fr.onerror = () => rej(new Error(t("img_read_err")));
    fr.onload = () => {
      const img = new Image();
      img.onerror = () => rej(new Error(t("img_fmt_err")));
      img.onload = () => {
        const max = 1500, s = Math.min(1, max/Math.max(img.width, img.height));
        const c = document.createElement("canvas");
        c.width = Math.round(img.width*s); c.height = Math.round(img.height*s);
        const g = c.getContext("2d"); g.fillStyle="#fff"; g.fillRect(0,0,c.width,c.height);
        g.drawImage(img, 0, 0, c.width, c.height);
        res(c.toDataURL("image/jpeg", 0.88));
      };
      img.src = fr.result;
    };
    fr.readAsDataURL(file);
  });
}
async function addImageFiles(files){
  files = [...files].filter(f => f.type.startsWith("image/"));
  if (!files.length) return;
  setTab("img");
  for (const f of files){
    if (images.length >= 20){ toast(t("img_limit"),"err"); break; }
    try { images.push({id: ++uid, data: await shrink(f)}); } catch(e){ toast(e.message,"err"); }
  }
  renderThumbs();
}
function renderThumbs(){
  $("#thumbs").innerHTML = images.map(i => `<div class="thumb"><img src="${i.data}"><button data-rm="${i.id}" title="${t("remove")}">${IC.x}</button></div>`).join("");
  $("#btnRecog").disabled = !images.length;
  $("#btnClearImgs").classList.toggle("hidden", !images.length);
  const c = $("#imgCount"); c.textContent = images.length; c.classList.toggle("hidden", !images.length);
}
$("#thumbs").onclick = e => { const b = e.target.closest("[data-rm]"); if (b){ images = images.filter(i => i.id != b.dataset.rm); renderThumbs(); } };
$("#btnClearImgs").onclick = () => { images = []; renderThumbs(); };
$("#drop").onclick = () => $("#file").click();
$("#file").onchange = e => { addImageFiles(e.target.files); e.target.value=""; };
for (const id of ["#drop", "#clipDrop"]){
  ["dragenter","dragover"].forEach(ev => $(id).addEventListener(ev, e => { e.preventDefault(); $(id).classList.add("over"); }));
  ["dragleave","drop"].forEach(ev => $(id).addEventListener(ev, () => $(id).classList.remove("over")));
}
let dragDepth = 0;
const homeOpen = () => !$("#home").classList.contains("hidden");
window.addEventListener("dragenter", e => { if (homeOpen() && [...(e.dataTransfer?.types||[])].includes("Files")){ dragDepth++; $("#dropover").classList.remove("hidden"); }});
window.addEventListener("dragleave", () => { if (--dragDepth <= 0){ dragDepth=0; $("#dropover").classList.add("hidden"); }});
window.addEventListener("dragover", e => e.preventDefault());
window.addEventListener("drop", e => {
  e.preventDefault(); dragDepth=0; $("#dropover").classList.add("hidden");
  if (!homeOpen()) return;
  if (e.dataTransfer.files.length){
    const fs = [...e.dataTransfer.files];
    const media = fs.filter(isMedia);
    if (media.length) addClipFiles(media);
    const imgs = fs.filter(f => f.type.startsWith("image/"));
    if (imgs.length) addImageFiles(imgs);
    return;
  }
  const tx = e.dataTransfer.getData("text/plain");
  if (tx){ setTab("text"); const ta=$("#txt"); ta.value = (ta.value.trim() ? ta.value.trim()+"\n" : "") + tx.trim(); }
});
document.addEventListener("paste", e => {
  if (!homeOpen()) return;
  const files = [...(e.clipboardData?.items||[])].filter(i => i.type.startsWith("image/")).map(i => i.getAsFile()).filter(Boolean);
  if (files.length){ e.preventDefault(); addImageFiles(files); }
});
$("#btnRecog").onclick = async () => {
  if (!ST.has_ai) return openSettings(true);
  const btn = $("#btnRecog");
  busy(btn, true, t("recog_busy", {n: images.length}));
  try {
    const r = await api("/api/image",{images: images.map(i=>i.data)});
    if (!r.songs.length) toast(t("img_none"),"err");
    else {
      images = []; renderThumbs();
      addSongs(r.songs);
      if (r.empty_images.length) toast(t("img_empty", {list: r.empty_images.join(", ")}));
    }
    showInfo(r);
  } catch(e){ toast(e.message,"err"); }
  busy(btn, false);
};

/* ─────────── Spotify list ─────────── */
function addResults(list){
  const have = new Set(results.filter(r=>r.match).map(r=>r.match.uri));
  let n = 0;
  for (const r of list){
    if (r.match && have.has(r.match.uri)) continue;
    if (r.match) have.add(r.match.uri);
    r.uid = ++uid; r.selected = r.status==="found"; r.open = r.status!=="found"; r.searchQ = r.query;
    r.searchType = r.match ? r.match.type : (kind==="album" ? "album" : "track");
    results.push(r); n++;
  }
  renderResults();
  return n;
}
function coverHtml(m){
  if (m && m.image) return `<img class="cover${m.type==="album"?" alb":""}" src="${esc(m.image)}" loading="lazy" onerror="imgFail(this)">`;
  return `<div class="cover">${m && m.type==="album" ? IC.disc : IC.note}</div>`;
}
function subLine(m){
  const parts = [m.artists];
  if (m.type==="album"){ if (m.year) parts.push(m.year); if (m.total_tracks) parts.push(t("tracks_count", {n: m.total_tracks})); }
  else if (m.album) parts.push(m.album);
  return parts.filter(Boolean).map(x=>`<bdi>${esc(x)}</bdi>`).join(" · ");
}
function renderResults(){
  const box = $("#results");
  if (!results.length){
    box.innerHTML = `<div class="empty">${t("empty_list")}</div>`;
  } else {
    box.innerHTML = results.map(r => {
      const m = r.match;
      const head = m
        ? `<input type="checkbox" class="cb" data-sel="${r.uid}" ${r.selected?"checked":""}>
           ${coverHtml(m)}
           <div class="meta"><div class="t">${esc(m.name)}</div><div class="a">${subLine(m)}</div>
           <div class="q">${esc(r.source)}: <bdi>${esc(r.query)}</bdi></div></div>
           <span class="badge ${m.type==="album"?"alb":""}">${t(m.type==="album"?"album":"song")}</span>`
        : `<input type="checkbox" class="cb" disabled>
           ${coverHtml(null)}
           <div class="meta"><div class="t">${t("not_found")}</div><div class="a">${esc(r.query)}</div>
           ${r.note?`<div class="q">${esc(r.note)}</div>`:""}</div>`;
      const alts = r.open ? `
        <div class="alts">
          <div class="srch">
            <input type="text" data-q="${r.uid}" value="${esc(r.searchQ)}" placeholder="${t("alt_ph")}">
            <select data-qt="${r.uid}" style="width:auto"><option value="track" ${r.searchType==="track"?"selected":""}>${t("song")}</option><option value="album" ${r.searchType==="album"?"selected":""}>${t("album")}</option></select>
            <button class="btn sm" data-dosearch="${r.uid}">${t("search")}</button>
          </div>
          ${(r.alternatives||[]).map((a,i)=>`
            <div class="alt" data-pick="${r.uid}" data-i="${i}">${coverHtml(a)}
              <div class="meta"><div class="t">${esc(a.name)}</div><div class="a">${subLine(a)}</div></div>
              <span class="badge ${a.type==="album"?"alb":""}">${t(a.type==="album"?"album":"song")}</span></div>`).join("")
          || `<div class="small muted" style="padding:4px 8px">${t("no_alts")}</div>`}
        </div>` : "";
      return `<div class="item ${m?"":"missing"}"><div class="irow">${head}
        <div class="ibtns">
          ${m && m.url ? `<button class="ib" data-play="${esc(m.url)}" title="${t("listen")}">${IC.play}<span>${t("listen")}</span></button>` : ""}
          <button class="ib" data-toggle="${r.uid}">${r.open ? IC.up : IC.swap}<span>${t(m?"alts":"search")}</span></button>
          <button class="ib" data-del="${r.uid}" title="${t("delete")}">${IC.x}</button>
        </div></div>${alts}</div>`;
    }).join("");
  }
  const found = results.filter(r=>r.match).length, miss = results.length - found;
  const sel = results.filter(r=>r.match && r.selected);
  $("#cntFound").textContent = t("ready_n", {n: found}); $("#cntFound").classList.toggle("hidden", !found);
  $("#cntMiss").textContent = t("missing_n", {n: miss}); $("#cntMiss").classList.toggle("hidden", !miss);
  const albums = sel.filter(r=>r.match.type==="album").length, tracks = sel.length - albums;
  const parts = []; if (tracks) parts.push(t("n_tracks", {n: tracks})); if (albums) parts.push(t("n_albums", {n: albums}));
  $("#btnAdd").textContent = sel.length ? t("add_n", {x: parts.join(t("and"))}) : t("add");
  $("#btnAdd").disabled = !sel.length;
}
const byId = id => results.find(r => r.uid == id);
$("#results").addEventListener("click", async e => {
  const tg = e.target.closest("[data-sel],[data-toggle],[data-del],[data-pick],[data-dosearch],[data-play]");
  if (!tg) return;
  if (tg.dataset.sel){ byId(tg.dataset.sel).selected = tg.checked; return renderResults(); }
  if (tg.dataset.play) return openUrl(tg.dataset.play);
  if (tg.dataset.toggle){ const r = byId(tg.dataset.toggle); r.open = !r.open; return renderResults(); }
  if (tg.dataset.del){ results = results.filter(r => r.uid != tg.dataset.del); return renderResults(); }
  if (tg.dataset.pick){
    const r = byId(tg.dataset.pick), i = +tg.dataset.i, alt = r.alternatives[i];
    r.alternatives.splice(i,1);
    if (r.match) r.alternatives.unshift(r.match);
    r.match = alt; r.status = "found"; r.selected = true; r.open = false;
    return renderResults();
  }
  if (tg.dataset.dosearch) return manualSearch(tg.dataset.dosearch, tg);
});
$("#results").addEventListener("keydown", e => {
  if (e.key==="Enter" && e.target.dataset.q){ e.preventDefault(); manualSearch(e.target.dataset.q, e.target.parentElement.querySelector("button")); }
});
$("#results").addEventListener("input", e => { if (e.target.dataset.q) byId(e.target.dataset.q).searchQ = e.target.value; });
$("#results").addEventListener("change", e => { if (e.target.dataset.qt) byId(e.target.dataset.qt).searchType = e.target.value; });
async function manualSearch(id, btn){
  const r = byId(id);
  if (!r.searchQ.trim()) return;
  busy(btn, true);
  try {
    const res = await api("/api/search",{q:r.searchQ, type:r.searchType});
    r.alternatives = res.items.filter(a => !r.match || a.uri !== r.match.uri);
    if (!r.alternatives.length) toast(t("no_results"),"err");
  } catch(e){ toast(e.message,"err"); }
  renderResults();
}
$("#selAll").onclick = () => { const all = results.filter(r=>r.match).every(r=>r.selected); results.forEach(r => { if (r.match) r.selected = !all; }); renderResults(); };
$("#clearRes").onclick = () => { if (results.length < 5 || confirm(t("confirm_clear"))) { results = []; renderResults(); } };

/* ─────────── destination ─────────── */
async function loadPlaylists(selectId){
  try { playlists = (await api("/api/playlists")).playlists; }
  catch(e){ playlists = []; toast(e.message,"err"); }
  fillDest(selectId);
}
function fillDest(selectId){
  const last = selectId || ls.get("dest","liked");
  $("#dest").innerHTML =
    `<option value="liked">${t("liked")}</option><option value="new">${t("new_pl")}</option>` +
    (playlists.length ? `<optgroup label="${t("my_pls")}">${playlists.map(p=>`<option value="${esc(p.id)}">${esc(p.name)}${p.count!=null?" ("+p.count+")":""}</option>`).join("")}</optgroup>` : "");
  $("#dest").value = [...$("#dest").options].some(o=>o.value===last) ? last : "liked";
  onDest();
}
function onDest(){
  const v = $("#dest").value;
  $("#newName").classList.toggle("hidden", v!=="new");
  if (v!=="new") ls.set("dest", v);
}
$("#dest").onchange = onDest;
$("#skipDup").checked = ls.get("skipDup", true);
$("#skipDup").onchange = e => ls.set("skipDup", e.target.checked);
$("#btnAdd").onclick = async () => {
  const sel = results.filter(r => r.match && r.selected);
  if (!sel.length) return;
  const v = $("#dest").value;
  let dest;
  if (v==="liked") dest = {kind:"liked"};
  else if (v==="new"){
    const name = $("#newName").value.trim();
    if (!name){ $("#newName").focus(); return toast(t("need_name"),"err"); }
    dest = {kind:"new", name};
  } else dest = {kind:"playlist", id:v, name: playlists.find(p=>p.id===v)?.name};
  const btn = $("#btnAdd");
  busy(btn, true, t("adding"));
  try {
    const r = await api("/api/add",{dest, items: sel.map(x=>({uri:x.match.uri, type:x.match.type})), skip_dupes: $("#skipDup").checked});
    let msg = r.added ? t("added_to", {n: r.added, p: esc(r.name)}) : t("nothing_new", {p: esc(r.name)});
    if (r.skipped) msg += t("skipped", {n: r.skipped});
    toast(msg, "ok", r.url ? {label: t("open")+" "+IC.ext.replace("<svg", '<svg width="12" height="12"'), fn:()=>openUrl(r.url)} : null);
    const done = new Set(sel.map(x=>x.uid));
    results = results.filter(x => !done.has(x.uid));
    if (r.playlist){ $("#newName").value=""; await loadPlaylists(r.playlist.id); ls.set("dest", r.playlist.id); }
    else if (v!=="liked") loadPlaylists(v);
  } catch(e){ toast(e.message,"err"); }
  busy(btn, false);
  renderResults();
};

/* ─────────── clips ─────────── */
let plats = ls.get("plats", ["spotify"]);
const MEDIA_EXT = /\.(mp4|mov|m4v|mkv|webm|avi|3gp|mp3|m4a|aac|wav|ogg|opus|flac|wma|amr)$/i;
const isMedia = f => f.type.startsWith("video/") || f.type.startsWith("audio/") || MEDIA_EXT.test(f.name);
const fmtSize = b => b > 1048576 ? (b/1048576).toFixed(1)+" MB" : Math.max(1, Math.round(b/1024))+" KB";
let depsOk = null;
async function checkDeps(){
  if (depsOk) return true;
  try { const d = await api("/api/deps"); depsOk = d.shazamio && d.ffmpeg; } catch { depsOk = false; }
  $("#depsNotice").classList.toggle("hidden", !!depsOk);
  return depsOk;
}
$("#btnDeps").onclick = async () => {
  const b = $("#btnDeps");
  busy(b, true, t("deps_busy"));
  try { await api("/api/deps/install", {}); depsOk = true; $("#depsNotice").classList.add("hidden"); toast(t("deps_ok"),"ok"); }
  catch(e){ toast(esc(e.message).replace(/\n/g,"<br>"),"err"); }
  busy(b, false);
};
function addClipFiles(files){
  setTab("clip");
  for (const f of files){
    if (!isMedia(f)) continue;
    if (f.size > 1024*1024*1024){ toast(t("too_big", {n: esc(f.name)}),"err"); continue; }
    clips.push({id:++uid, kind:"file", file:f, name:f.name, size:f.size, status:"wait"});
  }
  renderClips();
}
function addClipUrl(){
  const raw = $("#clipUrl").value.trim();
  if (!raw) return;
  const urls = raw.split(/\s+/).filter(u => /^https?:\/\//i.test(u));
  if (!urls.length) return toast(t("url_need"),"err");
  for (const u of urls) clips.push({id:++uid, kind:"url", url:u, name:u, status:"wait"});
  $("#clipUrl").value = "";
  renderClips();
}
$("#btnAddUrl").onclick = addClipUrl;
$("#clipUrl").addEventListener("keydown", e => { if (e.key==="Enter"){ e.preventDefault(); addClipUrl(); }});
$("#clipDrop").onclick = () => $("#clipFile").click();
$("#clipFile").onchange = e => { addClipFiles([...e.target.files]); e.target.value=""; };
$("#btnClearClips").onclick = () => { clips = clips.filter(c => c.status==="upload" || c.status==="work"); renderClips(); };
function renderClips(){
  $("#clips").innerHTML = clips.map(c => {
    const icon = c.kind==="url" ? IC.link : (c.file && c.file.type.startsWith("audio/") ? IC.audio : IC.film);
    let st;
    if (c.status==="upload") st = t("clip_upload", {p: c.progress||0});
    else if (c.status==="work") st = `<span class="spin" style="width:12px;height:12px"></span>${t("clip_work")}`;
    else if (c.status==="wait") st = t("clip_wait");
    else st = esc(c.msg || "");
    return `<div class="clip">
      <div class="ic">${icon}</div>
      <div class="meta"><div class="t"><bdi>${esc(c.kind==="url" ? (c.title || c.url) : c.name)}</bdi></div>
        <div class="a">${c.kind==="url" ? t("clip_link") : `<bdi>${fmtSize(c.size)}</bdi>`}${c.duration ? ` · <bdi>${c.duration}</bdi>` : ""}</div>
        ${c.status==="upload" ? `<div class="bar-p"><i style="width:${c.progress||0}%"></i></div>` : ""}</div>
      <div class="st ${c.status==="done"?"ok":c.status==="err"?"err":""}">${st}</div>
      ${c.status==="upload"||c.status==="work" ? "" : `<button class="ib" data-rmclip="${c.id}">${IC.x}</button>`}
    </div>`;
  }).join("");
  const pending = clips.filter(c => c.status==="wait" || c.status==="err").length;
  const running = clips.some(c => c.status==="upload" || c.status==="work");
  $("#btnShazam").disabled = !pending || running;
  $("#btnClearClips").classList.toggle("hidden", !clips.length);
  const cc = $("#clipCount"); cc.textContent = clips.length; cc.classList.toggle("hidden", !clips.length);
}
$("#clips").onclick = e => { const b = e.target.closest("[data-rmclip]"); if (b){ clips = clips.filter(c => c.id != b.dataset.rmclip); renderClips(); } };
function uploadFile(clip){
  return new Promise((res, rej) => {
    const x = new XMLHttpRequest();
    x.open("POST", "/api/upload");
    x.setRequestHeader("X-App-Token", TOKEN);
    x.setRequestHeader("X-Lang", LANG);
    x.setRequestHeader("X-File-Name", encodeURIComponent(clip.file.name));
    x.upload.onprogress = e => { if (e.lengthComputable){ clip.progress = Math.round(e.loaded/e.total*100); renderClips(); } };
    x.onload = () => { let j={}; try { j = JSON.parse(x.responseText); } catch {} ;
      if (j.need_auth === true){ ST.auth = {enabled:true, ok:false, banned:!!j.banned}; route(); }
      x.status===200 && j.upload_id ? res(j.upload_id) : rej(new Error(j.error || t("upload_fail"))); };
    x.onerror = () => rej(new Error(t("upload_fail")));
    x.send(clip.file);
  });
}
$("#btnShazam").onclick = async () => {
  if (!(await checkDeps())) return toast(t("deps_first"),"err");
  const todo = clips.filter(c => c.status==="wait" || c.status==="err");
  let newSongs = 0;
  for (const c of todo){
    try {
      let body;
      if (c.kind==="file"){ c.status="upload"; c.progress=0; renderClips(); body = {upload_id: await uploadFile(c)}; }
      else body = {url: c.url};
      c.status = "work"; renderClips();
      const r = await api("/api/recognize", body);
      c.duration = r.duration; if (c.kind==="url") c.title = r.name;
      c.status = r.songs.length ? "done" : "err";
      c.msg = r.songs.length ? t("clip_found", {n: r.songs.length}) : t("clip_none");
      newSongs += addSongs(r.songs.map(x => ({...x, source: t("clip_src", {n: c.kind==="url" ? (r.name || t("clip_link")) : c.name})})), true);
    } catch(e){
      c.status = "err"; c.msg = e.message;
      if (e.deps){ depsOk = false; $("#depsNotice").classList.remove("hidden"); }
    }
    renderClips();
  }
  if (newSongs) afterNewSongs(newSongs);
};

/* ─────────── found songs + platforms ─────────── */
function renderPlats(){ $$(".pchip").forEach(b => b.classList.toggle("on", plats.includes(b.dataset.plat))); }
$$(".pchip").forEach(b => b.onclick = () => {
  const p = b.dataset.plat;
  plats = plats.includes(p) ? plats.filter(x => x!==p) : [...plats, p];
  ls.set("plats", plats); renderPlats();
});
const songKey = s => [s.type||"track", (s.title||"").toLowerCase().trim(), (s.artist||"").toLowerCase().trim()].join("|");
let pendingSearch = [];
function addSongs(list, quiet){
  const have = new Set(songs.map(songKey));
  const fresh = [];
  for (const x of list){
    const k = songKey(x);
    if (!x.title || have.has(k)) continue;
    have.add(k);
    const s = {...x, uid: ++uid, plat: {}};
    songs.push(s); fresh.push(s);
  }
  renderSongs();
  if (!quiet && fresh.length) afterNewSongs(fresh.length);
  if (fresh.length) pendingSearch.push(...fresh);
  if (fresh.length && $("#autoSearch").checked) flushSearch();
  return fresh.length;
}
function afterNewSongs(n){
  toast(t($("#autoSearch").checked ? "found_n" : "found_n_manual", {n}), "ok");
  $("#foundCard").scrollIntoView({behavior:"smooth", block:"start"});
}
let flushTimer = null;
function flushSearch(){ clearTimeout(flushTimer); flushTimer = setTimeout(() => { const tt = pendingSearch; pendingSearch = []; searchSongs(tt); }, 150); }
const ICS = s => s.replace("<svg", '<svg width="12" height="12"');
function pill(s, p){
  const r = s.plat[p];
  if (!r) return "";
  const N = PLAT_NAME[p];
  if (r.loading) return `<span class="pp ${p}"><span class="spin" style="width:11px;height:11px"></span>${N}</span>`;
  if (r.error) return `<span class="pp ${p} err" title="${esc(r.error)}">${N}: ${esc(r.error).slice(0,60)}</span>`;
  const cp = url => `<span class="cp" data-copyu="${esc(url)}" title="${t("copy_link")}">${ICS(IC.copy)}</span>`;
  if (p==="spotify"){
    if (r.status==="link") return `<span class="pp spotify ok" data-openu="${esc(r.url)}" title="${t("sp_open_tip")}"><b>Spotify</b> ${t("open")} ${ICS(IC.ext)}${cp(r.url)}</span>`;
    if (r.status==="found") return `<span class="pp spotify ok" data-tolist="${s.uid}" title="${esc(r.match.name)} - ${esc(r.match.artists)}">${ICS(IC.check)}<b>Spotify</b> <bdi>${esc(r.match.name)}</bdi>${r.added?" · "+t("in_list"):""}</span>`;
    return `<span class="pp spotify" data-openu="https://open.spotify.com/search/${encodeURIComponent(s.query || (s.title+" "+s.artist))}">Spotify: ${t("not_found_on")} ${ICS(IC.ext)}</span>`;
  }
  const m = (r.items||[])[0];
  if (m) return `<span class="pp ${p} ok" data-openu="${esc(m.url)}" title="${esc(m.name)} - ${esc(m.artists)}">${ICS(IC.play)}<b>${N}</b> <bdi>${esc(m.name)}</bdi> ${ICS(IC.ext)}${cp(m.url)}</span>`;
  return `<span class="pp ${p}" data-openu="${esc(r.search_url)}">${N}: ${t("search_yourself")} ${ICS(IC.ext)}</span>`;
}
function renderSongs(){
  $("#foundCard").classList.toggle("hidden", !songs.length);
  $("#songCount").textContent = songs.length;
  $("#songs").innerHTML = songs.map(s => {
    const sp = s.plat.spotify && s.plat.spotify.status==="found" ? s.plat.spotify.match : null;
    const img = s.image || (sp && sp.image) || ((s.plat.ytmusic?.items||[])[0]||{}).image;
    const sub = [s.artist, s.album].filter(Boolean).map(x => `<bdi>${esc(x)}</bdi>`).join(" · ") || (s.type==="album" ? t("album") : "");
    const src = [s.source ? `<bdi>${esc(s.source)}</bdi>` : "", s.at ? esc(t("at", {t: s.at})) : "", s.lyrics ? "«"+esc(s.lyrics.slice(0,50))+"…»" : ""].filter(Boolean).join(" · ");
    return `<div class="song">
      <div class="irow">
        ${img ? `<img class="cover" src="${esc(img)}" onerror="imgFail(this)">` : `<div class="cover">${s.type==="album" ? IC.disc : IC.note}</div>`}
        <div class="meta"><div class="t">${esc(s.title)}</div><div class="a">${sub}</div><div class="q">${src}</div></div>
        ${s.type==="album" ? `<span class="badge alb">${t("album")}</span>` : ""}
        <div class="ibtns">
          ${s.shazam_url ? `<button class="ib" data-openu="${esc(s.shazam_url)}">Shazam ${IC.ext}</button>` : ""}
          <button class="ib" data-rmsong="${s.uid}">${IC.x}</button>
        </div>
      </div>
      ${s.candidates && s.candidates.length ? `<div class="cands">${t("not_it")} ${s.candidates.map((c,i)=>`<button class="cand" data-cand="${s.uid}" data-i="${i}"><bdi>${esc(c.title)}</bdi>${c.artist?" - <bdi>"+esc(c.artist)+"</bdi>":""}</button>`).join("")}</div>` : ""}
      ${Object.keys(s.plat).length ? `<div class="pills">${["spotify","ytmusic","soundcloud"].map(p => pill(s,p)).join("")}</div>` : ""}
    </div>`;
  }).join("");
}
function dropFromList(s){
  if (s.listUid){ results = results.filter(r => r.uid !== s.listUid); s.listUid = null; renderResults(); }
}
$("#songs").addEventListener("click", e => {
  const tg = e.target.closest("[data-copyu],[data-openu],[data-rmsong],[data-cand],[data-tolist]");
  if (!tg) return;
  if (tg.dataset.copyu){ e.stopPropagation(); return copyText(tg.dataset.copyu); }
  if (tg.dataset.openu) return openUrl(tg.dataset.openu);
  if (tg.dataset.tolist) return $("#resCard").scrollIntoView({behavior:"smooth"});
  if (tg.dataset.rmsong){ const s = songs.find(x => x.uid == tg.dataset.rmsong); if (s) dropFromList(s); songs = songs.filter(x => x.uid != tg.dataset.rmsong); return renderSongs(); }
  if (tg.dataset.cand){
    const s = songs.find(x => x.uid == tg.dataset.cand), i = +tg.dataset.i, c = s.candidates[i];
    s.candidates.splice(i, 1, {title: s.title, artist: s.artist});
    s.title = c.title; s.artist = c.artist; s.query = ""; s.image = null;
    dropFromList(s); s.plat = {};
    renderSongs();
    if ($("#autoSearch").checked) searchSongs([s]); else toast(t("press_search"));
  }
});
$("#btnClearSongs").onclick = () => { songs = []; renderSongs(); };
$("#btnCopyLinks").onclick = () => {
  const lines = [];
  for (const s of songs){
    const links = [];
    if (s.plat.spotify?.match?.url) links.push(s.plat.spotify.match.url);
    else if (s.plat.spotify?.url) links.push(s.plat.spotify.url);
    for (const p of ["ytmusic","soundcloud"]) if (s.plat[p]?.items?.[0]) links.push(s.plat[p].items[0].url);
    lines.push((s.artist ? `${s.title} - ${s.artist}` : s.title) + (links.length ? "\n" + links.join("\n") : ""));
  }
  if (lines.length) copyText(lines.join("\n\n"));
};
const payload = s => ({title:s.title, artist:s.artist, type:s.type, source:s.source, query:s.query, spotify_match:s.spotify_match, spotify_url:s.spotify_url});
async function searchSongs(targets){
  targets = (targets || songs).filter(s => songs.includes(s));
  if (!targets.length) return;
  if (!plats.length) return toast(t("pick_platform"),"err");
  const btn = $("#btnPlat");
  busy(btn, true, t("searching"));
  const jobs = plats.map(async p => {
    const need = targets.filter(s => !s.plat[p] || s.plat[p].error);
    if (!need.length) return;
    need.forEach(s => s.plat[p] = {loading:true});
    renderSongs();
    try {
      const r = await api("/api/platforms", {songs: need.map(payload), platforms: [p]});
      r.results.forEach((res, i) => {
        const s = need[i]; s.plat[p] = res[p] || {error: t("no_reply")};
        if (p==="spotify" && s.plat[p].status==="found"){
          const before = results.length;
          addResults([s.plat[p]]);
          if (results.length > before) s.listUid = results[results.length-1].uid;
          s.plat[p].added = true;
        }
      });
    } catch(e){
      need.forEach(s => { if (s.plat[p]?.loading) s.plat[p] = {error: e.message}; });
      toast(`${PLAT_NAME[p]}: ${esc(e.message)}`,"err");
    }
    renderSongs();
  });
  await Promise.all(jobs);
  busy(btn, false);
  const sp = targets.filter(s => s.plat.spotify?.added).length;
  if (plats.includes("spotify") && sp && ST.logged_in) toast(t("sp_added_n", {n: sp}),"ok");
}
$("#btnPlat").onclick = () => searchSongs();
$("#autoSearch").checked = ls.get("autoSearch", true);
$("#autoSearch").onchange = e => ls.set("autoSearch", e.target.checked);
renderPlats();

/* ─────────── background ─────────── */
let bgLists = {presets: [], custom: []};
function bgUrl(id){
  const [kind, name] = (id || "").split(":");
  return kind && name ? `/bg/${kind}/${encodeURIComponent(name)}` : "";
}
function applyBg(){
  const url = bgUrl(ST.bg);
  const fit = ST.bg_fit || "fit", pos = ST.bg_pos || "center", blur = ST.bg_blur ?? 2;
  const L = $("#bgLayer").style, F = $("#bgFit").style;
  document.body.classList.toggle("hasbg", !!url);
  document.body.classList.toggle("fitmode", !!url && fit === "fit");
  L.backgroundImage = F.backgroundImage = url ? `url("${url}")` : "";
  L.backgroundSize = {fill:"cover", fit:"cover", stretch:"100% 100%", tile:"auto", center:"auto"}[fit];
  L.backgroundRepeat = fit === "tile" ? "repeat" : "no-repeat";
  L.backgroundPosition = fit === "tile" ? "40px 40px" : `center ${pos}`;
  L.inset = fit === "tile" || fit === "center" ? "0" : "-40px";
  // في وضع الاحتواء: الخلفية الخلفية مموهة بقوة، والصورة الكاملة فوقها
  L.filter = url ? `blur(${fit === "fit" ? Math.max(24, blur) : blur}px)` : "";
  F.filter = url && fit === "fit" ? `blur(${blur}px)` : "";
  $("#bgShade").style.opacity = url ? String((ST.bg_dim ?? 55) / 100) : "0";
}
function renderBgPicker(){
  const tile = (b, del) => `<button class="bgtile ${ST.bg===b.id?"on":""}" data-bg="${esc(b.id)}" style="background-image:url('${esc(b.url)}')">
      ${b.name ? `<span class="nm">${esc(b.name)}</span>` : ""}${del ? `<span class="del" data-bgdel="${esc(b.id)}" title="${t("delete")}">${IC.x}</span>` : ""}</button>`;
  $("#bgPresets").innerHTML = `<button class="bgtile ${!ST.bg?"on":""}" data-bg="">${t("bg_none")}</button>` + bgLists.presets.map(b => tile(b, false)).join("");
  $("#bgMine").innerHTML = bgLists.custom.map(b => tile(b, true)).join("") +
    `<button class="bgtile" id="bgUp">+ ${t("bg_upload")}</button>`;
  const fit = ST.bg_fit || "fit";
  $$("#bgFitSeg button").forEach(b => b.classList.toggle("on", b.dataset.fit === fit));
  $$("#bgPosSeg button").forEach(b => b.classList.toggle("on", b.dataset.pos === (ST.bg_pos || "center")));
  $("#bgPosRow").classList.toggle("hidden", !["fill","center"].includes(fit));
  $("#bgFitHelp").textContent = t("fit_help_" + fit);
  $("#bgDim").value = ST.bg_dim ?? 55; $("#bgDimV").textContent = ($("#bgDim").value) + "%";
  $("#bgBlur").value = ST.bg_blur ?? 2; $("#bgBlurV").textContent = $("#bgBlur").value + "px";
}
async function openBg(){
  closeSettings();
  $("#bgModal").classList.remove("hidden");
  try { bgLists = await api("/api/bg/list"); } catch(e){ toast(e.message,"err"); }
  renderBgPicker();
}
const closeBg = () => $("#bgModal").classList.add("hidden");
$("#btnBg").onclick = openBg;
$("#bgModal").onclick = e => { if (e.target.id==="bgModal") closeBg(); };
async function saveBg(patch){
  Object.assign(ST, patch); applyBg();
  try { const s = await api("/api/config", patch); for (const k of ["bg","bg_dim","bg_blur","bg_fit","bg_pos"]) ST[k] = s[k]; applyBg(); } catch(e){ toast(e.message,"err"); }
}
$("#bgModal").addEventListener("click", async e => {
  const del = e.target.closest("[data-bgdel]");
  if (del){
    e.stopPropagation();
    try { bgLists = await api("/api/bg/delete", {id: del.dataset.bgdel}); if (ST.bg===del.dataset.bgdel){ ST.bg=""; applyBg(); } } catch(err){ toast(err.message,"err"); }
    return renderBgPicker();
  }
  if (e.target.closest("#bgUp")) return $("#bgFile").click();
  const fb = e.target.closest("[data-fit]");
  if (fb){ await saveBg({bg_fit: fb.dataset.fit}); return renderBgPicker(); }
  const pb = e.target.closest("[data-pos]");
  if (pb){ await saveBg({bg_pos: pb.dataset.pos}); return renderBgPicker(); }
  const tl = e.target.closest("[data-bg]");
  if (tl){ await saveBg({bg: tl.dataset.bg}); renderBgPicker(); }
});
let bgTimer = null;
for (const [id, key, unit] of [["#bgDim","bg_dim","%"],["#bgBlur","bg_blur","px"]]){
  $(id).addEventListener("input", e => {
    ST[key] = +e.target.value; $(id+"V").textContent = e.target.value + unit; applyBg();
    clearTimeout(bgTimer); bgTimer = setTimeout(() => api("/api/config", {[key]: ST[key]}).catch(()=>{}), 300);
  });
}
$("#bgFile").onchange = async e => {
  const f = e.target.files[0]; e.target.value = "";
  if (!f) return;
  if (f.size > 25*1024*1024) return toast(t("bg_too_big"),"err");
  const up = $("#bgUp"); if (up) up.textContent = t("bg_uploading");
  try {
    const data = await new Promise((res, rej) => {
      const fr = new FileReader(); fr.onerror = () => rej(new Error(t("img_read_err")));
      fr.onload = () => { const img = new Image(); img.onerror = () => rej(new Error(t("img_fmt_err")));
        img.onload = () => { const max = 2560, s = Math.min(1, max/Math.max(img.width, img.height));
          const c = document.createElement("canvas"); c.width = Math.round(img.width*s); c.height = Math.round(img.height*s);
          c.getContext("2d").drawImage(img, 0, 0, c.width, c.height); res(c.toDataURL("image/jpeg", 0.9)); };
        img.src = fr.result; };
      fr.readAsDataURL(f);
    });
    const r = await api("/api/bg/upload", {image: data});
    bgLists = r.list; ST.bg = r.id; applyBg(); toast(t("bg_saved"),"ok");
  } catch(err){ toast(err.message,"err"); }
  renderBgPicker();
};

/* ─────────── settings ─────────── */
let provSel = "gemini";
function setProv(p){
  provSel = p;
  $$(".prov").forEach(b => b.classList.toggle("on", b.dataset.prov===p));
  $$(".ppane").forEach(x => x.classList.toggle("hidden", x.id!=="pp-"+p));
  if (p==="ollama") checkOllama();
}
$$(".prov").forEach(b => b.onclick = () => setProv(b.dataset.prov));
async function checkOllama(){
  const st = $("#oStatus");
  st.className = "okline"; st.textContent = t("checking");
  try {
    const r = await api("/api/ollama");
    $("#ollamaList").innerHTML = r.models.map(m=>`<option value="${esc(m)}">`).join("");
    if (!r.running){ st.className="okline bad"; st.textContent = t("o_off"); return; }
    if (!r.models.length){ st.className="okline bad"; st.textContent = t("o_nomodel"); return; }
    const cur = $("#setOModel").value.trim();
    if (!r.models.some(m => m===cur || m===cur+":latest")){
      const same = r.models.find(m => m.split(":")[0]===cur.split(":")[0]);
      $("#setOModel").value = same || r.models[0];
    }
    st.className="okline ok"; st.textContent = t("o_ok", {m: r.models.join(", ")});
  } catch(e){ st.className="okline bad"; st.textContent = e.message; }
}
$("#btnOCheck").onclick = () => checkOllama();
function openSettings(focusAi){
  const A = ST.auth || {};
  $("#appAccount").classList.toggle("hidden", !(A.enabled && A.ok));
  if (A.enabled && A.ok && A.user){
    $("#setAppUser").innerHTML = `<b><bdi>${esc(A.user.username)}</bdi></b>${A.user.role==="admin" ? ` <span class="badge green">${t("admin")}</span>` : ""}`;
    $("#btnUsers").classList.toggle("hidden", A.user.role !== "admin");
  }
  $("#setUser").textContent = ST.logged_in && ST.user ? ST.user.name : t("not_linked");
  $("#btnLogout").textContent = ST.logged_in ? t("unlink") : t("link_sp");
  $("#setCid").value = ST.client_id || "";
  $("#setKey").value = ""; $("#setGKey").value = "";
  $("#setKey").placeholder = ST.ai_key_hint ? t("key_saved_ph", {h: ST.ai_key_hint}) : "sk-ant-…";
  $("#setGKey").placeholder = ST.gemini_key_hint ? t("key_saved_ph", {h: ST.gemini_key_hint}) : t("gkey_ph");
  $("#btnDelKey").classList.toggle("hidden", !ST.ai_key_hint);
  $("#btnDelGKey").classList.toggle("hidden", !ST.gemini_key_hint);
  $("#setModel").innerHTML = (ST.models||[]).map(m=>`<option ${m===ST.model?"selected":""}>${m}</option>`).join("");
  $("#setGModel").innerHTML = (ST.gemini_models||[]).map(m=>`<option ${m===ST.gemini_model?"selected":""}>${m}</option>`).join("");
  $("#setOModel").value = ST.ollama_model || "";
  $("#setFallback").checked = ST.ai_fallback !== false;
  $("#oStatus").textContent = "";
  setProv(ST.ai_provider || "gemini");
  $("#settings").classList.remove("hidden");
  if (focusAi===true) setTimeout(()=>{
    $("#aiSection").scrollIntoView({block:"start"});
    const inp = {gemini:"#setGKey", claude:"#setKey", ollama:"#setOModel"}[provSel];
    if (inp) $(inp).focus();
  }, 60);
}
function closeSettings(){ $("#settings").classList.add("hidden"); }
$("#btnSettings").onclick = () => openSettings();
document.addEventListener("click", e => {
  const a = e.target.closest("[data-action],[data-open],[data-copy]");
  if (!a) return;
  if (a.dataset.action==="settings") openSettings(true);
  if (a.dataset.action==="close") closeSettings();
  if (a.dataset.action==="close-admin") closeAdmin();
  if (a.dataset.action==="close-bg") closeBg();
  if (a.dataset.open){ e.preventDefault(); openUrl(a.dataset.open); }
  if (a.dataset.copy) copyText(document.getElementById(a.dataset.copy).textContent);
});
$("#settings").onclick = e => { if (e.target.id==="settings") closeSettings(); };
$("#adminModal").onclick = e => { if (e.target.id==="adminModal") closeAdmin(); };
document.addEventListener("keydown", e => { if (e.key==="Escape"){ closeSettings(); closeAdmin(); closeBg(); } });
$("#btnSaveSettings").onclick = async () => {
  const body = {model: $("#setModel").value, ai_provider: provSel, gemini_model: $("#setGModel").value, ollama_model: $("#setOModel").value.trim(), ai_fallback: $("#setFallback").checked};
  const cid = $("#setCid").value.trim(); if (cid !== ST.client_id) body.client_id = cid;
  const key = $("#setKey").value.trim(); if (key) body.anthropic_key = key;
  const gkey = $("#setGKey").value.trim(); if (gkey) body.gemini_key = gkey;
  try {
    ST = await api("/api/config", body); closeSettings(); route();
    toast(ST.has_ai || provSel==="ollama" ? t("saved") : t("saved_need_key"), ST.has_ai ? "ok" : "");
  } catch(e){ toast(e.message,"err"); }
};
$("#btnDelGKey").onclick = async () => {
  try { ST = await api("/api/config",{gemini_key:"__clear__"}); openSettings(); renderAiNotice(); toast(t("key_deleted"),"ok"); }
  catch(e){ toast(e.message,"err"); }
};
$("#btnDelKey").onclick = async () => {
  try { ST = await api("/api/config",{anthropic_key:"__clear__"}); openSettings(); renderAiNotice(); toast(t("key_deleted"),"ok"); }
  catch(e){ toast(e.message,"err"); }
};
$("#btnLogout").onclick = async () => {
  try { ST = ST.logged_in ? await api("/api/logout",{}) : await api("/api/config",{guest:false}); }
  catch(e){ return toast(e.message,"err"); }
  closeSettings(); route();
};

applyLang();
init();

</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
