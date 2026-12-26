// Make a copy of the data folder safe to start: monitors keep checking, but no alert reaches a person.
// usage: node sanitize.mjs <copy>     Running it twice gives the same result, whatever the port.
import fs from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";

const data = process.argv[2];
const config = JSON.parse(fs.readFileSync(path.join(data, "db-config.json"), "utf8"));
if (config.type !== "sqlite") {
    console.error(`This profile only knows SQLite, not ${config.type}.`);
    process.exit(1);
}
const db = new DatabaseSync(path.join(data, "kuma.db"));
const DEAD_END = "http://alerts.invalid/"; // reaches sink.mjs through http_proxy, and nothing without it
const KEEP = { webhook: "webhookURL", AcmePager: "acmePagerURL" }; // providers whose address we can redirect

for (const row of db.prepare("SELECT id, config FROM notification").all()) {
    let c = JSON.parse(row.config);
    const field = KEEP[c.type];
    if (field) {
        c[field] = DEAD_END + c.type;
        delete c.webhookAdditionalHeaders;
    } else {
        // Most providers have the address of a real service in their code. Send through a webhook instead
        c = { name: c.name, type: "webhook", isDefault: c.isDefault, webhookURL: DEAD_END + "other", webhookContentType: "json" };
    }
    db.prepare("UPDATE notification SET config = ? WHERE id = ?").run(JSON.stringify(c), row.id);
}
// No tunnel to the internet, no question to the update server, no lookup of domain owners
db.exec(`DELETE FROM setting WHERE key = 'cloudflaredTunnelToken';
         UPDATE setting SET value = 'false' WHERE key = 'checkUpdate';`);
if (db.prepare("SELECT 1 FROM pragma_table_info('monitor') WHERE name = 'domain_expiry_notification'").get()) {
    db.exec("UPDATE monitor SET domain_expiry_notification = 0");
}
db.close();
