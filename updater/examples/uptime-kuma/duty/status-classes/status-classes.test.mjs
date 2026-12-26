import assert from "node:assert";
import { test } from "node:test";
import { monitor, withKuma } from "../kit.mjs";

test("a monitor that accepts 4xx is up when the site answers 404", async () => {
    await withKuma(0, async ({ socket, call, until, target }) => {
        const beats = [];
        socket.on("heartbeat", (beat) => beats.push(beat));
        const { monitorID } = await call("add", monitor({ name: "login wall", url: `${target}/404`, accepted_statuscodes: ["4xx"] }));
        const beat = await until("a check", () => beats.find((b) => b.monitorID === monitorID));
        assert.strictEqual(beat.status, 1, beat.msg);
    });
});
