// Starts this release with an empty database and talks to it like the dashboard does.
import http from "node:http";
import path from "node:path";
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const USER = { username: "duty", password: "duty-Test-0b5cf1d9c1a2" };

export const monitor = (extra) => ({
    type: "http", method: "GET", interval: 20, retryInterval: 20, resendInterval: 0, maxretries: 0, timeout: 5,
    notificationIDList: {}, domainExpiryNotification: false, maxredirects: 10, accepted_statuscodes: ["200-299"],
    kafkaProducerBrokers: [], kafkaProducerSaslOptions: { mechanism: "None" }, rabbitmqNodes: [], conditions: [], ...extra,
});

/** Run `body` against a fresh Uptime Kuma. `slot` keeps the ports of the duty tests apart. */
export async function withKuma(slot, body) {
    const { io } = createRequire(path.join(process.cwd(), "package.json"))("socket.io-client");
    const port = Number(process.env.KUMA_DUTY_PORT) + slot * 2;
    const base = `http://127.0.0.1:${port}`;
    const data = mkdtempSync(path.join(process.env.HOME || tmpdir(), "duty-"));
    const requests = [];
    const target = http.createServer((req, res) => {
        let text = "";
        req.on("data", (chunk) => (text += chunk));
        req.on("end", () => {
            requests.push({ url: req.url, headers: req.headers, body: text });
            res.statusCode = Number(req.url.match(/^\/(\d{3})/)?.[1] ?? 200);
            res.end("ok");
        });
    });
    await new Promise((resolve) => target.listen(port + 1, "127.0.0.1", resolve));
    let log = "";
    const server = spawn("node", ["--import=tsx", "server/server.js", `--data-dir=${data}/`, "--host=127.0.0.1", `--port=${port}`], {
        env: { ...process.env, UPTIME_KUMA_DB_TYPE: "sqlite", UPTIME_KUMA_DISABLE_LEAK_PWD_CHECK: "1",
            UK_INITIAL_ADMIN_USERNAME: USER.username, UK_INITIAL_ADMIN_PASSWORD: USER.password },
    });
    server.stdout.on("data", (chunk) => (log += chunk));
    server.stderr.on("data", (chunk) => (log += chunk));
    let socket;
    try {
        const headers = { "Content-Type": "application/json", Origin: base };
        let login;
        for (let i = 0; i < 120 && !login?.ok; i++) {
            await sleep(500);
            login = await fetch(`${base}/api/auth/sign-in/username`, { method: "POST", headers, body: JSON.stringify(USER) }).catch(() => null);
        }
        if (!login?.ok) {
            throw new Error("Uptime Kuma does not start:\n" + log.slice(-3000));
        }
        const Cookie = login.headers.getSetCookie().map((c) => c.split(";")[0]).join("; ");
        socket = io(base, { extraHeaders: { Cookie, Origin: base }, transports: ["websocket"] });
        await new Promise((resolve) => socket.on("monitorList", resolve));
        const call = async (event, ...args) => {
            const answer = await socket.timeout(15000).emitWithAck(event, ...args);
            if (!answer.ok) {
                throw new Error(`${event}: ${answer.msg}`);
            }
            return answer;
        };
        const until = async (what, look, seconds = 30) => {
            for (let i = 0; i < seconds * 4; i++) {
                const found = look();
                if (found) {
                    return found;
                }
                await sleep(250);
            }
            throw new Error(`${what} did not happen. Requests: ${JSON.stringify(requests).slice(0, 1500)}\n${log.slice(-2000)}`);
        };
        await body({ base, socket, call, until, requests, target: `http://127.0.0.1:${port + 1}` });
    } finally {
        socket?.close();
        server.kill("SIGKILL");
        target.close();
        target.closeAllConnections();
        await sleep(200);
        rmSync(data, { recursive: true, force: true });
    }
}
