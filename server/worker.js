// Riffhound — accounts server (Cloudflare Worker + D1)
// Bindings: DB (D1 database).  The first account created becomes the admin.

const SCHEMA = [
  `CREATE TABLE IF NOT EXISTS users (
     id INTEGER PRIMARY KEY AUTOINCREMENT,
     username TEXT NOT NULL UNIQUE COLLATE NOCASE,
     pass TEXT NOT NULL, salt TEXT NOT NULL,
     role TEXT NOT NULL DEFAULT 'user',
     banned INTEGER NOT NULL DEFAULT 0,
     created INTEGER NOT NULL, last_seen INTEGER,
     last_ip TEXT, last_device TEXT)`,
  `CREATE TABLE IF NOT EXISTS sessions (
     token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
     created INTEGER NOT NULL, last_seen INTEGER NOT NULL)`,
  `CREATE TABLE IF NOT EXISTS seen (
     user_id INTEGER NOT NULL, ip TEXT NOT NULL, device TEXT NOT NULL, last INTEGER NOT NULL,
     PRIMARY KEY (user_id, ip, device))`,
  `CREATE TABLE IF NOT EXISTS bans (
     kind TEXT NOT NULL, value TEXT NOT NULL, user_id INTEGER, created INTEGER NOT NULL,
     PRIMARY KEY (kind, value))`,
  `CREATE TABLE IF NOT EXISTS attempts (ip TEXT NOT NULL, ts INTEGER NOT NULL)`,
  `CREATE INDEX IF NOT EXISTS attempts_ip ON attempts (ip, ts)`,
];

let schemaReady = false;
async function ensureSchema(db) {
  if (schemaReady) return;
  await db.batch(SCHEMA.map((s) => db.prepare(s)));
  schemaReady = true;
}

const now = () => Math.floor(Date.now() / 1000);
const enc = new TextEncoder();
const hex = (buf) => [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
const randHex = (n) => hex(crypto.getRandomValues(new Uint8Array(n)));
const sha256 = async (s) => hex(await crypto.subtle.digest("SHA-256", enc.encode(s)));

async function hashPassword(password, saltHex) {
  const key = await crypto.subtle.importKey("raw", enc.encode(password), "PBKDF2", false, ["deriveBits"]);
  const salt = new Uint8Array(saltHex.match(/../g).map((h) => parseInt(h, 16)));
  const bits = await crypto.subtle.deriveBits({ name: "PBKDF2", hash: "SHA-256", salt, iterations: 100000 }, key, 256);
  return hex(bits);
}

function safeEqual(a, b) {
  if (a.length !== b.length) return false;
  let r = 0;
  for (let i = 0; i < a.length; i++) r |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return r === 0;
}

// IPv6 home connections rotate inside a /64, so we ban the /64 prefix.
function ipKey(ip) {
  if (!ip) return "unknown";
  if (ip.includes(":")) {
    const full = ip.split("::");
    const head = full[0] ? full[0].split(":") : [];
    const tail = full.length > 1 && full[1] ? full[1].split(":") : [];
    const parts = full.length > 1 ? [...head, ...Array(8 - head.length - tail.length).fill("0"), ...tail] : head;
    return parts.slice(0, 4).map((p) => p.toLowerCase().replace(/^0+(?=.)/, "")).join(":") + "::/64";
  }
  return ip;
}

const json = (data, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });
const fail = (code, status = 400) => json({ error: code }, status);

function cleanDevice(d) {
  return typeof d === "string" && /^[a-f0-9]{16,64}$/.test(d) ? d : "unknown";
}

async function isBanned(db, ip, device) {
  const r = await db
    .prepare("SELECT kind FROM bans WHERE (kind='ip' AND value=?1) OR (kind='device' AND value=?2) LIMIT 1")
    .bind(ip, device)
    .first();
  return !!r;
}

async function tooManyAttempts(db, ip) {
  const r = await db.prepare("SELECT COUNT(*) AS n FROM attempts WHERE ip=?1 AND ts>?2").bind(ip, now() - 900).first();
  return (r?.n || 0) >= 15;
}

async function newSession(db, userId) {
  const token = randHex(32);
  await db
    .prepare("INSERT INTO sessions (token_hash, user_id, created, last_seen) VALUES (?1, ?2, ?3, ?3)")
    .bind(await sha256(token), userId, now())
    .run();
  return token;
}

async function touch(db, user, ip, device) {
  const t = now();
  await db.batch([
    db.prepare("UPDATE users SET last_seen=?1, last_ip=?2, last_device=?3 WHERE id=?4").bind(t, ip, device, user.id),
    db
      .prepare("INSERT INTO seen (user_id, ip, device, last) VALUES (?1, ?2, ?3, ?4) ON CONFLICT(user_id, ip, device) DO UPDATE SET last=?4")
      .bind(user.id, ip, device, t),
  ]);
}

const publicUser = (u) => ({ id: u.id, username: u.username, role: u.role });

async function userFromToken(db, req) {
  const auth = req.headers.get("Authorization") || "";
  const token = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
  if (!/^[a-f0-9]{64}$/.test(token)) return null;
  const th = await sha256(token);
  const u = await db
    .prepare("SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash=?1")
    .bind(th)
    .first();
  if (u) await db.prepare("UPDATE sessions SET last_seen=?1 WHERE token_hash=?2").bind(now(), th).run();
  return u ? { ...u, _th: th } : null;
}

async function handle(req, env) {
  const db = env.DB;
  if (!db) return fail("server_not_configured", 500);
  await ensureSchema(db);

  const url = new URL(req.url);
  const path = url.pathname.replace(/\/+$/, "") || "/";
  const ip = ipKey(req.headers.get("CF-Connecting-IP") || "");

  if (req.method === "GET" && path === "/") return json({ ok: true, service: "spotify-quick-add-auth" });
  if (req.method !== "POST") return fail("not_found", 404);

  let body = {};
  try { body = await req.json(); } catch { body = {}; }
  const device = cleanDevice(body.device);

  // ── register / login ──
  if (path === "/register" || path === "/login") {
    if (await isBanned(db, ip, device)) return fail("banned", 403);
    if (await tooManyAttempts(db, ip)) return fail("too_many_attempts", 429);
    const username = String(body.username || "").trim();
    const password = String(body.password || "");

    if (path === "/register") {
      if (!/^[\p{L}\p{N}_.]{3,24}$/u.test(username)) return fail("bad_username");
      if (password.length < 6 || password.length > 128) return fail("bad_password");
      const exists = await db.prepare("SELECT id FROM users WHERE username=?1").bind(username).first();
      if (exists) return fail("username_taken", 409);
      const count = (await db.prepare("SELECT COUNT(*) AS n FROM users").first())?.n || 0;
      const salt = randHex(16);
      const role = count === 0 ? "admin" : "user";
      const res = await db
        .prepare("INSERT INTO users (username, pass, salt, role, created) VALUES (?1, ?2, ?3, ?4, ?5)")
        .bind(username, await hashPassword(password, salt), salt, role, now())
        .run();
      const user = { id: res.meta.last_row_id, username, role };
      await touch(db, user, ip, device);
      return json({ token: await newSession(db, user.id), user: publicUser(user) });
    }

    const u = await db.prepare("SELECT * FROM users WHERE username=?1").bind(username).first();
    const ok = u && safeEqual(await hashPassword(password, u.salt), u.pass);
    if (!ok) {
      await db.prepare("INSERT INTO attempts (ip, ts) VALUES (?1, ?2)").bind(ip, now()).run();
      await db.prepare("DELETE FROM attempts WHERE ts<?1").bind(now() - 86400).run();
      return fail("wrong_login", 401);
    }
    if (u.banned) return fail("banned", 403);
    await touch(db, u, ip, device);
    return json({ token: await newSession(db, u.id), user: publicUser(u) });
  }

  // ── everything below needs a session ──
  const me = await userFromToken(db, req);
  if (!me) return fail("no_session", 401);

  if (path === "/me") {
    if (me.banned || (await isBanned(db, ip, device))) {
      await db.prepare("DELETE FROM sessions WHERE user_id=?1").bind(me.id).run();
      return fail("banned", 403);
    }
    await touch(db, me, ip, device);
    return json({ user: publicUser(me) });
  }

  if (path === "/logout") {
    await db.prepare("DELETE FROM sessions WHERE token_hash=?1").bind(me._th).run();
    return json({ ok: true });
  }

  // ── admin ──
  if (!path.startsWith("/admin/")) return fail("not_found", 404);
  if (me.role !== "admin" || me.banned) return fail("forbidden", 403);

  if (path === "/admin/users") {
    const { results: users } = await db
      .prepare("SELECT id, username, role, banned, created, last_seen, last_ip, last_device FROM users ORDER BY created DESC")
      .all();
    const { results: seen } = await db.prepare("SELECT user_id, ip, device, last FROM seen ORDER BY last DESC").all();
    const { results: bans } = await db.prepare("SELECT kind, value, user_id FROM bans").all();
    const banned = new Set(bans.map((b) => b.kind + ":" + b.value));
    for (const u of users) {
      const mine = seen.filter((s) => s.user_id === u.id);
      u.ips = [...new Set(mine.map((s) => s.ip))].map((v) => ({ value: v, banned: banned.has("ip:" + v) }));
      u.devices = [...new Set(mine.map((s) => s.device))].map((v) => ({ value: v, banned: banned.has("device:" + v) }));
    }
    return json({ users, me: me.id });
  }

  const target = Number(body.user_id);
  const tu = target ? await db.prepare("SELECT * FROM users WHERE id=?1").bind(target).first() : null;
  if (!tu) return fail("no_user", 404);
  if (tu.id === me.id) return fail("cant_ban_self");

  if (path === "/admin/ban") {
    const { results: mine } = await db.prepare("SELECT DISTINCT ip, device FROM seen WHERE user_id=?1").bind(tu.id).all();
    const stmts = [
      db.prepare("UPDATE users SET banned=1 WHERE id=?1").bind(tu.id),
      db.prepare("DELETE FROM sessions WHERE user_id=?1").bind(tu.id),
    ];
    const t = now();
    if (body.ip !== false)
      for (const v of new Set(mine.map((m) => m.ip)))
        if (v && v !== "unknown" && v !== ip)
          stmts.push(db.prepare("INSERT OR IGNORE INTO bans (kind, value, user_id, created) VALUES ('ip', ?1, ?2, ?3)").bind(v, tu.id, t));
    if (body.device !== false)
      for (const v of new Set(mine.map((m) => m.device)))
        if (v && v !== "unknown" && v !== device)
          stmts.push(db.prepare("INSERT OR IGNORE INTO bans (kind, value, user_id, created) VALUES ('device', ?1, ?2, ?3)").bind(v, tu.id, t));
    await db.batch(stmts);
    return json({ ok: true });
  }

  if (path === "/admin/unban") {
    await db.batch([
      db.prepare("UPDATE users SET banned=0 WHERE id=?1").bind(tu.id),
      db.prepare("DELETE FROM bans WHERE user_id=?1").bind(tu.id),
    ]);
    return json({ ok: true });
  }

  if (path === "/admin/delete") {
    await db.batch([
      db.prepare("DELETE FROM sessions WHERE user_id=?1").bind(tu.id),
      db.prepare("DELETE FROM seen WHERE user_id=?1").bind(tu.id),
      db.prepare("DELETE FROM users WHERE id=?1").bind(tu.id),
    ]);
    return json({ ok: true });
  }

  return fail("not_found", 404);
}

export default {
  async fetch(req, env) {
    try {
      return await handle(req, env);
    } catch (e) {
      return json({ error: "server_error", detail: String(e && e.message || e).slice(0, 200) }, 500);
    }
  },
};
