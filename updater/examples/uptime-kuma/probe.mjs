// Does this Uptime Kuma really do its job? Exit 0 only if it does.
//   probe.mjs live <data> <port>       a check result written since the start and in the last 45 s, login, dashboard
//   probe.mjs rehearsal <data> <port>  also: every monitor is checked again with the same result as before, and an
//                                      outage reported through the push address reaches every alert channel
import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { DatabaseSync } from "node:sqlite";

const [mode, data, port] = process.argv.slice(2);
const base = `http://127.0.0.1:${port}`;
const release = process.env.NK_RELEASE ?? fs.realpathSync(process.env.NK_APP);
const stamp = (ms) => new Date(ms).toISOString().replace("T", " ").replace("Z", "");

function fail(text) {
    console.log("PROBE FAILED:", text);
    process.exit(1);
}

async function get(url, options = {}) {
    try {
        const r = await fetch(url, { signal: AbortSignal.timeout(10000), ...options });
        return r.ok ? r : fail(`${new URL(url).pathname}: HTTP ${r.status} ${(await r.text()).slice(0, 300)}`);
    } catch (e) {
        fail(`${new URL(url).pathname}: ${e.cause?.message ?? e.message}`);
    }
}

await (await get(`${base}/api/entry-page`)).json();

const db = new DatabaseSync(path.join(data, "kuma.db"), { readOnly: true });
const started = fs.readFileSync(mode === "live" ? `${process.env.NK_STATE}/live.started` : `${data}.started`, "utf8").trim();
const since = [started, stamp(Date.now() - 45000)].sort().at(-1);
if (mode === "live") {
    if (!db.prepare("SELECT 1 FROM heartbeat WHERE time > ? LIMIT 1").get(since)) {
        fail(`no check result has been written since ${since}`);
    }
} else {
    const quick = db.prepare(`SELECT id, name, "type" FROM monitor WHERE active = 1 AND "interval" <= 30
                              AND "type" NOT IN ('push', 'group')`).all();
    const last = db.prepare("SELECT status, msg FROM heartbeat WHERE monitor_id = ? AND time <= ? ORDER BY time DESC LIMIT 1");
    const next = db.prepare("SELECT status, msg FROM heartbeat WHERE monitor_id = ? AND time > ? ORDER BY time DESC LIMIT 1");
    for (const m of quick) {
        const [old, now] = [last.get(m.id, started), next.get(m.id, started)];
        if (!now) {
            fail(`monitor '${m.name}' has not been checked since the start`);
        }
        if (old && old.status !== now.status) {
            fail(`monitor '${m.name}' was ${old.status} (${old.msg}) and is now ${now.status} (${now.msg})`);
        }
    }
    const push = db.prepare("SELECT id, name, push_token FROM monitor WHERE active = 1 AND \"type\" = 'push' LIMIT 1").get();
    if (push) {
        const seen = async () => (await get(`http://127.0.0.1:${Number(port) + 1}/__seen`)).json();
        const code = `nightkeep-${Date.now()}`;
        await get(`${base}/api/push/${push.push_token}?status=up`);
        await get(`${base}/api/push/${push.push_token}?status=down&msg=${code}`);
        if (!db.prepare("SELECT 1 FROM heartbeat WHERE monitor_id = ? AND msg = ?").get(push.id, code)) {
            fail("a pushed result was not stored");
        }
        const urls = db.prepare(`SELECT n.config FROM notification n JOIN monitor_notification m ON m.notification_id = n.id
                                 WHERE m.monitor_id = ?`).all(push.id).map((r) => JSON.parse(r.config))
            .map((c) => c.webhookURL ?? c.acmePagerURL);
        const got = (await seen()).filter((s) => s.body.includes(code)).map((s) => s.url);
        const missing = urls.filter((u) => !got.includes(u));
        if (missing.length) {
            fail(`the outage alert did not arrive at ${missing}`);
        }
        await get(`${base}/api/push/${push.push_token}?status=up`);
    }
}

// The login comes last and once: Kuma allows ten a minute
const login = JSON.parse(fs.readFileSync(process.env.KUMA_PROBE_LOGIN || `${process.env.NK_STATE}/probe-login.json`, "utf8"));
const headers = { "Content-Type": "application/json", Origin: base };
const r = await get(`${base}/api/auth/sign-in/username`, { method: "POST", headers, body: JSON.stringify(login) });
const Cookie = r.headers.getSetCookie().map((c) => c.split(";")[0]).join("; ");
const { io } = createRequire(path.join(release, "package.json"))("socket.io-client");
const socket = io(base, { extraHeaders: { Cookie, Origin: base }, reconnection: false, transports: ["websocket"] });
const list = await new Promise((resolve) => {
    socket.on("monitorList", resolve);
    socket.on("loginRequired", () => fail("the login does not open the dashboard"));
    socket.on("connect_error", (e) => fail(`socket: ${e.message}`));
    setTimeout(() => fail("the dashboard gets no monitor list"), 10000).unref();
});
const count = db.prepare("SELECT count(*) n FROM monitor").get().n;
if (Object.keys(list).length !== count) {
    fail(`the dashboard shows ${Object.keys(list).length} of ${count} monitors`);
}
socket.close();
await get(`${base}/api/auth/sign-out`, { method: "POST", headers: { ...headers, Cookie }, body: "{}" });
console.log("ok");
process.exit(0);
