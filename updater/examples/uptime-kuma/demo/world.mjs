// world.mjs <port> <alerts file>: the sites that the demo installation watches, and the place its alerts go to.
import fs from "node:fs";
import http from "node:http";

const [port, alerts] = process.argv.slice(2);
http.createServer((req, res) => {
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
        if (req.url.startsWith("/alert/")) {
            fs.appendFileSync(alerts, JSON.stringify({ at: new Date().toISOString(), to: req.url, body: JSON.parse(body) }) + "\n");
        }
        res.statusCode = Number(req.url.match(/^\/(\d{3})/)?.[1] ?? 200);
        res.end(req.url.startsWith("/200/docs") ? "<h1>Documentation</h1>" : "ok");
    });
}).listen(Number(port), "127.0.0.1");
