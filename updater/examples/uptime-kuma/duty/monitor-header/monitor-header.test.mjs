import assert from "node:assert";
import { test } from "node:test";
import { monitor, withKuma } from "../kit.mjs";

test("every HTTP check carries the header that the firewall knows", async () => {
    await withKuma(1, async ({ call, until, requests, target }) => {
        const { monitorID } = await call("add", monitor({ name: "shop", url: `${target}/200/shop` }));
        const seen = await until("a check", () => requests.find((r) => r.url === "/200/shop"));
        assert.strictEqual(seen.headers["x-acme-monitor"], String(monitorID));
    });
});
