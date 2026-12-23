import { createServer } from "node:http";
import { randomUUID, timingSafeEqual } from "node:crypto";
import { open, readFile } from "node:fs/promises";
import { pipeline } from "node:stream/promises";
import { WebSocket, WebSocketServer } from "ws";

const dashboard = new URL("../../../dashboard/", import.meta.url);
const files = new Map(
  Object.entries({
    "index.html": "text/html; charset=utf-8",
    "qwen-peer.js": "text/javascript",
    "app.js": "text/javascript",
    "views.js": "text/javascript",
    "personal.js": "text/javascript",
    "personal.css": "text/css",
    "markets.js": "text/javascript",
    "style.css": "text/css",
    "community.html": "text/html; charset=utf-8",
    "community.js": "text/javascript",
    "mi-cuenta.html": "text/html; charset=utf-8",
    "mi-cuenta.js": "text/javascript",
    "aportacion.html": "text/html; charset=utf-8",
    "aportacion.js": "text/javascript",
    "compute-center.html": "text/html; charset=utf-8",
    "compute-center.js": "text/javascript",
    "community.css": "text/css",
    "instrument.woff2": "font/woff2",
    "plex.woff2": "font/woff2",
    "qunbit-logo.svg": "image/svg+xml",
    "qunbit-logo-inverse.svg": "image/svg+xml",
    "qunbit-symbol.svg": "image/svg+xml",
    "qunbit-icon.png": "image/png",
  }),
);
const reads = new Set([
  "codex-cycle", "qwen", "personal-finance",
  "config",
  "me",
  "state",
  "stats",
  "orders",
  "agents",
  "news",
  "watch",
  "learning/evidence",
  "committee/opportunities",
  "hybrid/capabilities",
  "quantum/orchestration",
  "markets",
  "community/me",
  "community/finance",
  "community/feed",
  "community/ranking",
  "community/paper-chart",
]);
const writes = new Set([
  "codex-cycle", "qwen", "personal-finance",
  "export/json",
  "login",
  "logout",
  "control",
  "paper-fund",
  "watch",
  "watch/refresh",
  "market-order/preview",
  "market-order/execute",
  "community/register",
  "community/login",
  "community/logout",
  "community/like",
  "community/post",
  "community/allocation",
  "community/capital",
  "community/finance",
]);
const contributionEnroll = "/api/contributions/enroll";
const contributionWork = new Set(["/api/contributions/claim", "/api/contributions/complete", "/api/contributions/revoke", "/api/contributions/stats", "/api/cluster/enroll", "/api/cluster/claim", "/api/cluster/complete"]);
reads.add("cluster/status");
writes.add("cluster/pair");
writes.add("cluster/control");
reads.add("contributions/report");
reads.add("contributions/totals");
writes.add("contributions/report");
for (const path of [contributionEnroll, ...contributionWork]) writes.add(path.slice(5));
const photo = /^\/api\/(news|community)\/photo\/[a-f0-9]{64}$/;
const memberFeed = /^\/api\/community\/feed\?nickname=[a-z0-9][a-z0-9_]{2,31}$/;
const financeMonth = /^\/api\/(?:personal-finance|community\/finance)\?month=[0-9]{4}-(?:0[1-9]|1[0-2])$/;
const marketPage = /^\/api\/markets\?page=[1-9][0-9]{0,3}&q=(?:[a-f0-9]{2}){0,96}&category=[a-z_]{1,32}&status=[a-z_]{1,32}(?:&view=(?:assets|products))?$/;
const tokenFormat = /^[\w-]{43}$/;
const publicAccount = new Set(["/api/community/email/verify", "/api/community/password/request", "/api/community/password/reset"]);
reads.add("community/email/status");
writes.add("community/email/request");
for (const path of publicAccount) writes.add(path.slice(5));
const opensSession = new Set(["/api/login", "/api/community/login", "/api/community/register"]);
const closesSession = new Set(["/api/logout", "/api/community/logout"]);
const postUpload = "/api/community/post";
const postLimit = 360 * 1024;
function sessionCookie(path) {
  return path.startsWith("/api/community/") ? "__Host-qunbit-community" : "__Host-qunbit-session";
}
const security = {
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "Content-Security-Policy":
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
  "Strict-Transport-Security": "max-age=31536000",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
};

function respond(
  res,
  status,
  value,
  type = "application/json; charset=utf-8",
  extra = {},
) {
  if (res.destroyed || res.writableEnded) return;
  const body = Buffer.isBuffer(value)
    ? value
    : Buffer.from(JSON.stringify(value));
  res.writeHead(status, {
    ...security,
    "Content-Type": type,
    "Content-Length": body.length,
    ...extra,
  });
  res.end(body);
}
function fail(res, status, error) {
  respond(res, status, { error });
}
function session(req, cookie) {
  const tokens = (req.headers.cookie || "")
    .split(";")
    .map((s) => s.trim())
    .filter((s) => s.startsWith(cookie + "="));
  const candidate =
    tokens.length === 1 ? tokens[0].slice(cookie.length + 1) : "";
  return tokenFormat.test(candidate) ? candidate : "";
}
function allowed(method, path) {
  return (
    path.startsWith("/api/") &&
    (method === "GET"
      ? reads.has(path.slice(5)) || photo.test(path) || memberFeed.test(path) || marketPage.test(path) || financeMonth.test(path)
      : method === "POST" && writes.has(path.slice(5)))
  );
}
async function postBody(req, limit) {
  if (!/^application\/json(?:\s*;|$)/i.test(req.headers["content-type"] || ""))
    return null;
  const chunks = [];
  let total = 0;
  for await (const chunk of req) {
    total += chunk.length;
    if (total > limit) throw new RangeError();
    chunks.push(chunk);
  }
  const obj = JSON.parse(Buffer.concat(chunks).toString("utf8"));
  return obj && typeof obj === "object" && !Array.isArray(obj) ? obj : null;
}

const releases = new URL("./android/", import.meta.url);
const apkType = "application/vnd.android.package-archive";
async function androidDownload(req, res, directory) {
  const filename = req.url.slice("/android/".length);
  if (!["GET", "HEAD"].includes(req.method) ||
      !/^(?:latest\.json|qunbit(?:-[1-9][0-9]{0,9})?\.apk)$/.test(filename)) {
    return fail(res, 404, "Recurso desconocido");
  }
  try {
    if (filename === "qunbit.apk") {
      const { versionCode } = JSON.parse(await readFile(new URL("latest.json", directory), "utf8"));
      if (!Number.isSafeInteger(versionCode) || versionCode < 1 || versionCode > 2100000000)
        throw new Error("Versión Android inválida");
      res.writeHead(307, { ...security, Location: "/android/qunbit-" + versionCode + ".apk" });
      return res.end();
    }
    const handle = await open(new URL(filename, directory));
    try {
      const info = await handle.stat();
      if (!info.isFile()) return fail(res, 404, "Versión no disponible");
      const isApk = filename.endsWith(".apk");
      res.writeHead(200, {
        ...security,
        "Content-Length": info.size,
        "Content-Type": isApk ? apkType : "application/json; charset=utf-8",
        ...(isApk && {
          "Cache-Control": "public, max-age=31536000, immutable",
          "Content-Disposition": 'attachment; filename="' + filename + '"',
        }),
      });
      if (req.method === "HEAD") return res.end();
      await pipeline(handle.createReadStream(), res);
    } finally {
      await handle.close();
    }
  } catch (error) {
    if (res.headersSent || res.destroyed) return;
    if (error.code === "ENOENT") return fail(res, 404, "Versión no disponible");
    throw error;
  }
}

export function gateway(origin, token, androidDirectory = releases) {
  if (!/^[\w-]{43,128}$/.test(token || ""))
    throw new Error("Falta la credencial privada del conector");
  const host = new URL(origin).host;
  const secret = Buffer.from("Bearer " + token);
  const sockets = new WebSocketServer({
    noServer: true,
    maxPayload: 3 * 1024 * 1024,
    perMessageDeflate: false,
  });
  const requests = new Map();
  const waiters = new Set();
  // Bounded global budgets complement the HP's per-member limits.
  const windows = new Map();
  let reading = 0;
  function admit(key, limit) {
    const now = Date.now();
    const recent = (windows.get(key) || []).filter(t => t > now - 60_000);
    if (recent.length >= limit) return false;
    recent.push(now);
    windows.set(key, recent);
    return true;
  }
  let peer;

  function awaitConnection() {
    if (peer?.readyState === WebSocket.OPEN) return Promise.resolve(peer);
    if (waiters.size >= 16) return Promise.resolve(null);
    return new Promise((resolve) => {
      function finish(connection) {
        clearTimeout(timer);
        waiters.delete(finish);
        resolve(connection);
      }
      const timer = setTimeout(() => finish(null), 8000);
      waiters.add(finish);
    });
  }
  sockets.on("connection", (connection) => {
    peer = connection;
    for (const ready of waiters) ready(connection);
    connection.on("message", (bytes, binary) => {
      try {
        if (binary) throw Error();
        const reply = JSON.parse(bytes.toString("utf8"));
        if (typeof reply.id !== "string") throw Error();
        const request = requests.get(reply.id);
        if (request?.connection === connection) request.done(reply);
      } catch {
        connection.close(1008, "Mensaje incorrecto");
      }
    });
    connection.on("error", () => {});
    connection.on("close", () => {
      if (peer === connection) peer = undefined;
      for (const request of requests.values()) {
        if (request.connection === connection) request.done(null);
      }
    });
  });
  const server = createServer(
    { requestTimeout: 12000, headersTimeout: 10000, maxHeaderSize: 8192 },
    async (req, res) => {
      const path = req.url;
      try {
        if (req.method === "GET" && path === "/healthz")
          return respond(res, 200, { status: "ok" });
        if (
          req.headers.host !== host ||
          (req.headers.origin && req.headers.origin !== origin)
        )
          return fail(res, 403, "Origen no permitido");
        if (req.method === "GET" && path === "/robots.txt")
          return respond(
            res,
            200,
            Buffer.from("User-agent: *\nDisallow: /\n"),
            "text/plain",
            { "X-Qunbit-Gateway": "1" },
          );
        if (path.startsWith("/android/"))
          return await androidDownload(req, res, androidDirectory);
        const bankReturn = path.startsWith("/index.html?") && path.length <= 2048 &&
          new URL(path,origin).searchParams.has("state");
        const file = path === "/" || bankReturn ? "index.html" : path.slice(1);
        if (req.method === "GET" && files.has(file))
          return respond(
            res,
            200,
            await readFile(new URL(file, dashboard)),
            files.get(file),
          );
        if (path === "/api/register")
          return fail(
            res,
            403,
            "La cuenta se crea desde el HP del propietario.",
          );
        if (!allowed(req.method, path))
          return fail(res, 404, "Recurso desconocido");
        const memberEnroll = (path === contributionEnroll || path === "/api/contributions/totals") && Boolean(session(req, "__Host-qunbit-community"));
        const cookie = memberEnroll ? "__Host-qunbit-community" : sessionCookie(path);
        const credentials = contributionWork.has(path) || publicAccount.has(path) ? "" : session(req, cookie);
        function publicConfig(owner, connected, releaseVersion = null, engineVersion = null) {
          const validRelease = typeof releaseVersion === "string" && releaseVersion.trim() === releaseVersion &&
            /^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:-(?:alpha|beta|rc)\.[0-9]{1,5})?$/.test(releaseVersion);
          return {
            version: "1.1.0-beta.1",
            release_version: connected && validRelease ? releaseVersion : null,
            ai_engine_version: connected && typeof engineVersion === "string" &&
              /^[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{1,5}$/.test(engineVersion) && engineVersion.trim() === engineVersion ? engineVersion : null,
            origin,
            mode: "paper",
            registration_available: false,
            google_available: false,
            owner_exists: owner,
            service_pending: false,
            registration_reason:
              "La cuenta se crea desde el HP del propietario.",
            engine_connected: connected,
          };
        }
        if (req.method === "POST" && req.headers.origin !== origin)
          return fail(res, 403, "Origen no permitido");
        if (path !== "/api/config" && !opensSession.has(path) && !contributionWork.has(path) && !publicAccount.has(path) && !credentials)
          return fail(res, 401, "Inicia sesión con tu correo y contraseña");
        let payload = null;
        if (req.method === "POST") {
          if (contributionWork.has(path) && !admit("volunteer-work", 600))
            return fail(res, 429, "Reintenta en un minuto.");
          if (publicAccount.has(path) && !admit(path, 30)) return fail(res, 429, "Reintenta en un minuto.");
          if (opensSession.has(path) && !admit(path, path.endsWith("/register") ? 12 : 30))
            return fail(res, 429, "Demasiados intentos. Reintenta en un minuto.");
          if (path === postUpload && !admit(path, 45))
            return fail(res, 429, "Reintenta la publicación en un minuto.");
          const limit = path === postUpload ? postLimit : 8192;
          if (Number(req.headers["content-length"]) > limit)
            return fail(res, 413, "Petición demasiado grande");
          if (reading >= 16) return fail(res, 429, "Hay solicitudes pendientes");
          reading++;
          try {
            payload = await postBody(req, limit);
          } catch (error) {
            if (error instanceof RangeError) return fail(res, 413, "Petición demasiado grande");
          } finally {
            reading--;
          }
          if (!payload)
            return fail(
              res,
              400,
              "Se requiere un objeto JSON válido",
            );
        }
        const active = await awaitConnection();
        if (!active || active.readyState !== WebSocket.OPEN) {
          if (path === "/api/config") return respond(res, 200, publicConfig(null, false));
          return fail(
            res,
            503,
            "El HP está desconectado. Reintenta en unos segundos.",
          );
        }
        if (res.destroyed) return;
        if (requests.size >= 16)
          return fail(
            res,
            429,
            "Hay solicitudes pendientes. Reintenta en unos segundos.",
          );
        const id = randomUUID();
        const reply = await new Promise((resolve) => {
          function done(result) {
            clearTimeout(timer);
            requests.delete(id);
            resolve(result);
          }
          const timer = setTimeout(() => {
            done(null);
            // Only a real unanswered request can invalidate this transport.
            if (path === "/api/config" && peer === active) active.terminate();
          }, 9000);
          requests.set(id, { connection: active, done });
          active.send(
            JSON.stringify({
              id,
              method: req.method,
              path,
              session: credentials,
              ...(memberEnroll ? {member_enroll: true} : {}),
              payload,
            }),
            (error) => {
              if (error) done(null);
            },
          );
        });
        if (!reply) {
          if (path === "/api/config") return respond(res, 200, publicConfig(null, false));
          return fail(
            res,
            503,
            "Se perdió la respuesta del HP. Actualiza el estado antes de reintentar.",
          );
        }
        if (
          !Number.isInteger(reply.status) ||
          reply.status < 200 ||
          reply.status > 599 ||
          typeof reply.body !== "string"
        )
          return fail(res, 502, "Respuesta del motor inválida");
        const body = Buffer.from(reply.body, "base64");
        if (path === "/api/config") {
          if (
            reply.status !== 200 ||
            reply.type !== "application/json" ||
            body.length > 8192
          )
            return respond(res, 200, publicConfig(null, false));
          const local = JSON.parse(body);
          if (
            !["0.2.0","1.0.0-beta.1","1.1.0-beta.1"].includes(local.version) ||
            local.mode !== "paper" ||
            typeof local.owner_exists !== "boolean"
          )
            return fail(res, 502, "Configuración incompatible del motor");
          return respond(res, 200, publicConfig(local.owner_exists, true, local.release_version, local.ai_engine_version));
        }
        const isPhoto = photo.test(path) && reply.status === 200;
        const headers = {};
        if (isPhoto) {
          if (
            !["image/jpeg", "image/png", "image/webp"].includes(reply.type) ||
            !body.length ||
            body.length > (path.startsWith("/api/community/") ? 256 * 1024 : 512000) ||
            (path.startsWith("/api/community/") && reply.type !== "image/jpeg")
          )
            return fail(res, 502, "Foto inválida");
          headers["Cache-Control"] = "private, max-age=900";
          headers.Vary = "Cookie";
        } else if (reply.type !== "application/json" || body.length > 2097152)
          return fail(res, 502, "Respuesta del motor inválida");
        if (opensSession.has(path) && reply.status === 200) {
          if (!tokenFormat.test(reply.session || ""))
            return fail(res, 502, "Sesión del motor inválida");
          const age = Object.hasOwn(reply, "sessionAge") ? reply.sessionAge
            : (payload.remember === false ? null : 43200);
          if (![null, 43200, 2592000].includes(age) || (age === 2592000 && payload.remember !== true))
            return fail(res, 502, "Duración de sesión inválida");
          headers["Set-Cookie"] =
            cookie +
            "=" +
            reply.session +
            "; Path=/" + (age === null || payload.remember === false ? "" : "; Max-Age=" + age)
            + "; Secure; HttpOnly; SameSite=Lax";
        }
        if (closesSession.has(path) && reply.status === 200)
          headers["Set-Cookie"] =
            cookie + "=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax";
        respond(
          res,
          reply.status,
          body,
          isPhoto ? reply.type : "application/json; charset=utf-8",
          headers,
        );
      } catch {
        fail(res, 502, "No se pudo completar la solicitud");
      }
    },
  );
  server.maxConnections = 256;
  server.on("upgrade", (req, socket, head) => {
    const given = Buffer.from(req.headers.authorization || "");
    if (
      req.url !== "/connector" ||
      req.headers.host !== host ||
      req.headers.origin ||
      given.length !== secret.length ||
      !timingSafeEqual(secret, given)
    ) {
      socket.end("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n");
      return;
    }
    // The local singleton holds the only device credential. After resume it can
    // replace its old authenticated transport. Mutations are never replayed.
    if (peer) peer.terminate();
    sockets.handleUpgrade(req, socket, head, (ws) =>
      sockets.emit("connection", ws),
    );
  });
  return server;
}

if (
  process.argv[1] &&
  import.meta.url ===
    (await import("node:url")).pathToFileURL(process.argv[1]).href
) {
  const origin = process.env.RENDER_EXTERNAL_URL || "";
  const url = new URL(origin);
  if (
    url.protocol !== "https:" ||
    url.origin !== origin ||
    !url.hostname.endsWith(".onrender.com")
  )
    throw new Error("Se requiere el origen HTTPS asignado por Render");
  const token = process.env.QUNBIT_CONNECTOR_TOKEN ||
    (await readFile("/etc/secrets/QUNBIT_CONNECTOR_TOKEN", "utf8")).trim();
  gateway(origin, token).listen(
    Number(process.env.PORT || 10000),
    "0.0.0.0",
  );
}
