// A dead end for the alerts of a rehearsal: works as an HTTP proxy, answers 200 to everything, and shows what
// arrived at /__seen. HTTPS (CONNECT) is refused, so nothing encrypted leaves either.
import http from "node:http";

const seen = [];
const server = http.createServer((req, res) => {
    if (req.url === "/__seen") {
        return res.end(JSON.stringify(seen));
    }
    let body = "";
    req.on("data", (chunk) => (body += chunk));
    req.on("end", () => {
        seen.push({ url: req.url, body });
        res.end("ok");
    });
});
server.on("connect", (_req, socket) => socket.end("HTTP/1.1 403 Rehearsal\r\n\r\n"));
server.listen(Number(process.argv[2]), "127.0.0.1");
