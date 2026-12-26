// Fill a new installation the way its owner would: first start, first login, then everything through the dashboard's
// own socket API and the push address. Run it after `adopt`, with NK_STATE, NK_APP, NK_LIVE_DATA and KUMA_PORT set.
// usage: node seed.mjs <port of world.mjs>
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { monitor } from "../duty/kit.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const { NK_STATE, NK_APP, NK_LIVE_DATA: data, KUMA_PORT: port } = process.env;
const world = `http://127.0.0.1:${process.argv[2]}`;
const base = `http://127.0.0.1:${port}`;
const user = { username: "admin", password: crypto.randomBytes(18).toString("base64url") };
fs.mkdirSync(data, { recursive: true });
fs.writeFileSync(`${NK_STATE}/probe-login.json`, JSON.stringify(user), { mode: 0o600 });

const first = spawn("bash", [`${here}/../serve.sh`, fs.realpathSync(NK_APP), data, port, "UPTIME_KUMA_DB_TYPE=sqlite",
    "UPTIME_KUMA_DISABLE_LEAK_PWD_CHECK=1", `UK_INITIAL_ADMIN_USERNAME=${user.username}`,
    `UK_INITIAL_ADMIN_PASSWORD=${user.password}`], { stdio: "inherit" });
const headers = { "Content-Type": "application/json", Origin: base };
let login;
for (let i = 0; i < 90 && !login?.ok; i++) {
    await new Promise((resolve) => setTimeout(resolve, 1000));
    login = await fetch(`${base}/api/auth/sign-in/username`, { method: "POST", headers, body: JSON.stringify(user) }).catch(() => null);
}
const Cookie = login.headers.getSetCookie().map((c) => c.split(";")[0]).join("; ");
const { io } = createRequire(path.join(fs.realpathSync(NK_APP), "package.json"))("socket.io-client");
const socket = io(base, { extraHeaders: { Cookie, Origin: base }, transports: ["websocket"] });
await new Promise((resolve) => socket.on("monitorList", resolve));
const call = async (event, ...args) => {
    const answer = await socket.timeout(20000).emitWithAck(event, ...args);
    if (!answer.ok) {
        throw new Error(`${event}: ${answer.msg}`);
    }
    return answer;
};

const chat = (await call("addNotification", { name: "Team chat", type: "webhook", isDefault: true, webhookContentType: "json",
    webhookURL: `${world}/alert/chat` }, null)).id;
const pager = (await call("addNotification", { name: "On call", type: "AcmePager", acmePagerTeam: "web",
    acmePagerURL: `${world}/alert/pager` }, null)).id;
const both = { [chat]: true, [pager]: true };
const add = async (extra) => (await call("add", monitor(extra))).monitorID;
const group = await add({ type: "group", name: "Shop", interval: 60 });
const shop = await add({ name: "Shop front", url: `${world}/200/shop`, parent: group, notificationIDList: both });
const api = await add({ name: "Shop API", url: `${world}/204/api`, parent: group, accepted_statuscodes: ["2xx"], notificationIDList: both });
const wall = await add({ name: "Staff login wall", url: `${world}/403/staff`, accepted_statuscodes: ["4xx"], notificationIDList: both });
const docs = await add({ name: "Docs", type: "keyword", url: `${world}/200/docs`, keyword: "Documentation", notificationIDList: { [chat]: true } });
await add({ name: "Old intranet", url: `${world}/503/intranet`, notificationIDList: { [chat]: true } });
await add({ name: "Shop port", type: "port", hostname: "127.0.0.1", port: Number(process.argv[2]), notificationIDList: both });
const pushToken = crypto.randomBytes(16).toString("hex");
await add({ name: "Nightly backup", type: "push", pushToken, interval: 86400, notificationIDList: both });
const tag = (await call("addTag", { name: "production", color: "#059669" })).tag;
for (const id of [shop, api, docs]) {
    await call("addMonitorTag", tag.id, id, "");
}
await call("addStatusPage", "ACME status", "acme");
await call("saveStatusPage", "acme", { slug: "acme", title: "ACME status", description: "Shop and docs", icon: "", theme: "auto",
    autoRefreshInterval: 300, showTags: false, footerText: "", customCSS: "", showPoweredBy: true, rssTitle: "",
    showOnlyLastHeartbeat: false, showCertificateExpiry: false, analyticsId: null, analyticsScriptUrl: null, analyticsType: null,
    domainNameList: [] }, "", [{ name: "Shop", monitorList: [{ id: shop }, { id: api }, { id: docs }] }]);
await call("postIncident", "acme", { title: "Slow checkout", content: "Fixed on Monday.", style: "warning" });
for (let i = 0; i < 400; i++) {
    await fetch(`${base}/api/push/${pushToken}?status=${i % 97 === 50 ? "down" : "up"}&msg=run-${i}&ping=${20 + (i % 30)}`);
}
socket.close();
console.log(`seeded: monitors in group ${group}, wall ${wall}`);
first.kill("SIGTERM");
await new Promise((resolve) => first.on("exit", resolve));
