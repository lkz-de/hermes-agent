import assert from "node:assert";
import { test } from "node:test";
import { monitor, withKuma } from "../kit.mjs";

test("the engineer on call is paged when a site goes down", async () => {
    await withKuma(2, async ({ call, until, requests, target }) => {
        const pager = { name: "On call", type: "AcmePager", acmePagerURL: `${target}/200/page`, acmePagerTeam: "web" };
        const { id } = await call("addNotification", pager, null);
        await call("add", monitor({ name: "shop", url: `${target}/503/shop`, notificationIDList: { [id]: true } }));
        const page = JSON.parse((await until("a page", () => requests.find((r) => r.url === "/200/page"))).body);
        assert.deepStrictEqual([page.team, page.severity, page.service], ["web", "page", "shop"]);
    });
});
