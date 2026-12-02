// Exercise context indicators while the open room polls for status and events.
const assert = require("node:assert/strict");
const path = require("node:path");
const {chromium} = require("playwright");

async function exercise(browser, width) {
  const context = await browser.newContext({viewport: {width, height: 760}});
  try {
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    const at = "2026-11-27T19:00:00Z";
    const rows = Array.from({length: 24}, (_, i) => ({id: i + 1, role: "lantern", at, text: `Message ${i + 1}`}));
    const markers = [0, 2, 3].map((anchor, i) => ({after_event_id: anchor || null, at,
      ref: "annotation:" + (i + 1), role: "annotation", text: "Reconstructed checkpoint " + (i + 1)}));
    let compacting = false, connected = true;
    const turns = [{turn: 3, event_id: 2}, {turn: 4, event_id: 23}];
    const afterTurns = [];
    let boundary = {event_id: 2, turn: 3, record: 1};
    await context.route("http://127.0.0.1:18765/**", async route => {
      const url = new URL(route.request().url());
      if (url.pathname === "/api/room") {
        if (!connected) return route.fulfill({status: 503, json: {error: "Fixture disconnected"}});
        const after = url.searchParams.get("after"), before = url.searchParams.get("before");
        const events = after !== null ? rows.filter(row => row.id > Number(after))
          : before !== null ? rows.filter(row => row.id < Number(before)) : rows.slice(2);
        const annotations = after !== null ? [] : before !== null ? markers.slice(0, 2) : markers.slice(2);
        const sinceTurn = url.searchParams.get("after_turn");
        if (after !== null) afterTurns.push(sinceTurn);
        const starts = turns.filter(start => events.some(row => row.id === start.event_id)
          || (sinceTurn !== null && start.turn >= Number(sinceTurn)));
        return route.fulfill({json: {events, annotations, more: after === null && before === null,
          turn_starts: starts, turn_cursor: turns.at(-1).turn, turns_more: false,
          status: {online: true, working: true, compacting, queued: 0, context_boundary: boundary}}});
      }
      if (url.pathname.startsWith("/api/")) {
        return route.fulfill({json: {questions: [], concerns: [], requests: [], grants: []}});
      }
      const name = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
      return route.fulfill({path: path.join(__dirname, "../lantern/web_assets", name)});
    });
    await page.goto("http://127.0.0.1:18765/#key=fixture-key");
    await page.getByText("Message 24", {exact: true}).waitFor();
    await page.reload();
    await page.getByText("Reconstructed checkpoint 3", {exact: true}).waitFor();
    const turnLine = turn => page.getByRole("separator", {name: "Begin turn #" + turn, exact: true});
    assert.equal(await turnLine(3).count(), 0);
    assert.equal(await turnLine(4).evaluate(node => node.nextElementSibling.id), "room-event-23");
    const line = page.locator("#history").getByRole("separator", {name: /Lantern’s context/});
    assert.equal(await line.count(), 0); // The first retained turn is on an older page.
    await page.locator("#older").click();
    await page.getByText("Reconstructed checkpoint 1", {exact: true}).waitFor();
    assert.equal(await line.textContent(), "Lantern’s context begins at turn 3");
    assert.equal(await line.evaluate(node => node.nextElementSibling.id), "room-turn-3");
    assert.equal(await turnLine(3).evaluate(node => node.nextElementSibling.id), "room-event-2");
    assert.deepEqual((await page.locator("#events .body").allTextContents()).slice(0, 7),
      ["Reconstructed checkpoint 1", "Message 1", "Message 2", "Reconstructed checkpoint 2",
        "Message 3", "Reconstructed checkpoint 3", "Message 4"]);
    assert.equal(await page.locator(".annotation .speaker").first().textContent(), "Historical annotation");
    assert.equal(await page.evaluate(() => sessionStorage.getItem("lantern.room.cursor")), "24");
    const reading = page.locator("#room-event-12");
    await reading.evaluate(node => node.scrollIntoView({block: "start"}));
    await page.locator("#jump").waitFor();
    const originalTop = (await reading.boundingBox()).y;
    turns[1] = {turn: 4, event_id: 25, deferred: true}; // Its receipt hasn't reached the browser yet.
    turns.push({turn: 5, event_id: 23}); // The already-visible input has since been claimed again.
    boundary = {event_id: 20, turn: 9, record: 7};
    await page.getByRole("separator", {name: "Lantern’s context begins in turn 9 at record 7"}).waitFor();
    assert.equal(await turnLine(4).count(), 0);
    assert.equal(await turnLine(5).evaluate(node => node.nextElementSibling.id), "room-event-23");
    assert.equal(await line.count(), 1);
    assert.equal(await line.evaluate(node => node.nextElementSibling.id), "room-event-20");
    assert.ok(Math.abs((await reading.boundingBox()).y - originalTop) <= 1);
    await page.locator("#history").evaluate(h => h.scrollTop = h.scrollHeight);
    const label = page.locator("#compaction-status"), composer = page.locator("#composer");
    assert.equal(await label.textContent(), "");
    await page.getByLabel("Message Lantern").fill("Keep my draft.");
    compacting = true;
    await page.getByText("Lantern’s agent harness is compacting the context…", {exact: true}).waitFor();
    assert.ok(afterTurns.includes("4"));
    assert.ok(afterTurns.includes("5"));
    assert.equal(await label.getAttribute("role"), "status");
    const indicator = await label.boundingBox(), input = await composer.boundingBox();
    assert.ok(indicator.height > 0 && indicator.y + indicator.height <= input.y + 1);
    assert.equal(await page.locator("#events article").count(), 27);
    await page.waitForFunction(() => {
      const h = document.querySelector("#history");
      return h.scrollHeight - h.clientHeight - h.scrollTop < 2;
    });
    await page.locator("#history").evaluate(h => h.scrollTop = 0);
    await page.locator("#jump").waitFor();
    connected = false;
    await page.getByText("Reconnecting", {exact: true}).waitFor();
    assert.equal(await label.textContent(), "");
    connected = true;
    boundary = null;
    await page.evaluate(() => window.dispatchEvent(new Event("online")));
    await page.getByText("Lantern’s agent harness is compacting the context…", {exact: true}).waitFor();
    assert.equal(await line.count(), 0);
    rows.push({id: 25, role: "system", at, text: "Context compaction completed."});
    compacting = false;
    await page.locator(".message.system").getByText("Context compaction completed.").waitFor();
    const deferred = page.getByRole("separator", {name: "Turn #4 deferred", exact: true});
    assert.equal(await deferred.evaluate(node => node.nextElementSibling.id), "room-event-25");
    assert.deepEqual(await page.locator(".turn-start").allTextContents(), ["Begin turn #3", "Begin turn #5", "Turn #4 deferred"]);
    // A page fetched before the budget pause can arrive after its receipt.
    await page.evaluate(() => positionTimelineLabels([{turn: 4, event_id: 23}]));
    assert.equal(await deferred.evaluate(node => node.nextElementSibling.id), "room-event-25");
    assert.equal(await turnLine(4).count(), 0);
    assert.equal(await label.textContent(), "");
    assert.equal(await page.locator(".message.system .speaker").textContent(), "Service");
    assert.equal(await page.locator("#history").evaluate(h => h.scrollTop), 0);
    assert.equal(await page.getByLabel("Message Lantern").inputValue(), "Keep my draft.");
    // With both events loaded, update the existing separator in place.
    const original = await turnLine(5).elementHandle();
    rows.push({id: 26, role: "system", at, text: "Turn 5 is waiting for the daily budget reset."});
    turns[2] = {turn: 5, event_id: 26, deferred: true};
    await page.getByRole("separator", {name: "Turn #5 deferred", exact: true}).waitFor();
    assert.deepEqual(await original.evaluate(node => [node.textContent, node.nextElementSibling.id]),
      ["Turn #5 deferred", "room-event-26"]);
    assert.deepEqual(errors, []);
  } finally {
    await context.close();
  }
}

(async () => {
  const browser = await chromium.launch({executablePath: process.env.LANTERN_CHROME, headless: true});
  try {
    await Promise.all([exercise(browser, 1280), exercise(browser, 390)]);
    console.log("Desktop and mobile turn labels, context boundary, compaction status and reconnect passed.");
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
