// Browser-only find in a paged room. Only numeric cursors may leave the tab.
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require("playwright");

async function exercise(browser, width, cookieRoom) {
  const context = await browser.newContext({viewport: {width, height: 740}});
  try {
    const page = await context.newPage();
    const errors = [], bulk = [];
    let pauseBulk, failBulk = false;
    page.on("pageerror", error => errors.push(error.message));
    const origin = cookieRoom ? "https://fixture.test" : "http://127.0.0.1:18765";
    const at = "2026-12-30T22:18:00Z";
    const rows = Array.from({length: 48}, (_, i) => ({id: i + 1, role: "lantern", at, text: "Item " + (i + 1)}));
    rows[1].text = "Oldest cobalt trail";
    rows[6].text = "Another cobalt trail";
    rows[9].text = "A **Cobalt** [trail](https://example.org/hidden-link) and a second `cobalt trail`.";
    rows[30] = {id: 31, role: "operator", at, text: "COBALT TRAIL and literal [a+b]."};
    rows[43] = {id: 44, role: "system", at, text: "Review complete."};
    const marker = {at, role: "annotation", ref: "annotation:1", after_event_id: 3, text: "Past checkpoint"};
    await context.route("**/*", async route => {
      const request = route.request(), url = new URL(request.url());
      assert.equal(url.origin, origin);
      assert.equal(request.method(), "GET");
      if (url.pathname.startsWith("/api/")) {
        const headers = await request.allHeaders();
        assert.equal(headers.authorization, cookieRoom ? undefined : "Bearer fixture-key");
        for (const [key, value] of url.searchParams) {
          assert.ok(["after", "after_turn", "before", "bulk"].includes(key));
          assert.match(value, /^\d+$/);
        }
      }
      if (url.pathname === "/api/room") {
        const before = Number(url.searchParams.get("before"));
        const after = Number(url.searchParams.get("after"));
        if (before) {
          assert.equal(url.searchParams.get("bulk"), "1");
          if (pauseBulk) {
            await pauseBulk;
            return route.fulfill({json: {events: rows.slice(0, 8), more: false}});
          }
          if (failBulk) return route.fulfill({status: 503, json: {error: "Try again"}});
          bulk.push(before);
        }
        const events = before ? rows.slice(Math.max(0, before - 5), before - 1)
          : after ? rows.slice(after) : rows.slice(8);
        const turn_starts = events.filter(row => [2, 10].includes(row.id))
          .map(row => ({turn: row.id, event_id: row.id}));
        return route.fulfill({json: {events, turn_starts, turn_cursor: 10,
          annotations: before === 5 ? [marker] : [], more: !after && before !== 5,
          status: {online: true, context_boundary: {event_id: 2, turn: 2, record: 1}}}});
      }
      if (url.pathname.startsWith("/api/")) {
        assert.ok(["/api/review-questions", "/api/concerns", "/api/file-imports", "/api/repository-clones"].includes(url.pathname));
        return route.fulfill({json: {questions: [], concerns: [], requests: [], grants: []}});
      }
      const name = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
      return route.fulfill({path: path.join(__dirname, "../lantern/web_assets", name)});
    });

    await page.goto(origin + (cookieRoom ? "/" : "/#key=fixture-key"));
    await page.locator("#room-event-48").waitFor();
    const draft = page.locator("#draft"), search = page.locator("#find-text");
    await draft.fill("Keep this unsent draft.");
    if (width < 600) {
      assert.ok(await search.isHidden());
      await page.locator("#find-toggle").click();
    }
    const hit = page.locator(".room-hit"), count = page.locator("#find-count");
    async function find(term) {
      await search.fill(term);
      await search.press("Enter");
    }
    async function check(expected, id, text) {
      assert.equal(await count.textContent(), expected);
      assert.equal((await hit.allTextContents()).join(""), text);
      assert.equal(await hit.first().evaluate(node => node.closest("article").id), "room-event-" + id);
      const area = await page.locator("#history").boundingBox(), match = await hit.first().boundingBox();
      assert.ok(match.y >= area.y - 1 && match.y + match.height <= area.y + area.height + 1);
    }

    await find("cobalt trail");
    await check("1 of 3", 10, "Cobalt trail");
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    assert.ok(await search.evaluate(el => el === document.activeElement));
    await search.press("Enter");
    await check("2 of 3", 10, "cobalt trail");
    await search.press("Enter");
    await check("3 of 3", 31, "COBALT TRAIL");
    await search.press("Enter");
    await check("1 of 3", 10, "Cobalt trail");
    await search.press("Shift+Enter");
    await check("3 of 3", 31, "COBALT TRAIL");
    await page.locator("#find-prev").click();
    await check("2 of 3", 10, "cobalt trail");
    await page.locator("#find-next").click();
    await check("3 of 3", 31, "COBALT TRAIL");
    assert.deepEqual(bulk, []);

    rows.push({id: 49, role: "lantern", at, text: "A new arrival."});
    await page.evaluate(() => window.dispatchEvent(new Event("online")));
    await page.locator("#room-event-49").waitFor();
    await check("3 of 3", 31, "COBALT TRAIL");
    if (width === 1280) {
      // A stale response must not replace a revised lookup or leave paging locked.
      let release;
      pauseBulk = new Promise(resolve => { release = resolve; });
      const pending = page.waitForRequest(request => request.url().includes("bulk=1"));
      await page.locator("#find-all").click();
      await pending;
      await find("Review complete");
      await check("1 of 1", 44, "Review complete");
      failBulk = true;
      release();
      pauseBulk = null;
      await find("cobalt trail");
      await page.locator("#find-all").click();
      await page.locator("#find-count").getByText(/failed/i).waitFor();
      assert.equal(await page.locator("#events article").count(), 41);
      failBulk = false;
    }
    await page.locator("#find-all").click();
    await page.locator("#room-event-2 .room-hit").waitFor();
    await check("1 of 5", 2, "cobalt trail");
    assert.deepEqual(bulk, [9, 5]);
    assert.equal(await page.locator("#events article").count(), 50);
    assert.equal(await page.locator("#room-turn-2").evaluate(el => el.nextElementSibling.id), "room-event-2");
    assert.equal(await page.locator(".context-boundary").evaluate(el => el.nextElementSibling.id), "room-turn-2");
    assert.equal(await page.evaluate(() => sessionStorage.getItem("lantern.room.cursor")), "49");
    await find("past checkpoint");
    assert.equal(await page.locator(".annotation .room-hit").textContent(), "Past checkpoint");
    await find("review complete");
    await check("1 of 1", 44, "Review complete");
    for (const term of ["hidden-link", "Begin turn #10", "Keep this unsent draft."]) {
      await find(term);
      assert.equal(await count.textContent(), "No matches");
      assert.equal(await hit.count(), 0);
    }
    await find("[a+b].");
    await check("1 of 1", 31, "[a+b].");
    await search.press("Escape");
    assert.equal(await search.inputValue(), "");
    assert.equal(await hit.count(), 0);
    assert.equal(await draft.inputValue(), "Keep this unsent draft.");
    assert.equal(await page.locator("#room-event-10 a").textContent(), "trail");
    assert.equal(await page.locator("#room-event-10 strong").textContent(), "Cobalt");
    assert.equal(await page.locator("#room-event-10 code").textContent(), "cobalt trail");
    assert.doesNotMatch(await page.evaluate(() => JSON.stringify([location.href, sessionStorage, localStorage])), /cobalt/i);
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.LANTERN_CHROME, headless: true});
  try {
    await Promise.all([exercise(browser, 1280, true), exercise(browser, 390, true), exercise(browser, 320, false)]);
    console.log("Desktop and mobile room search, navigation, private paging, and live updates passed.");
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
