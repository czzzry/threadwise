// Exercise the real page script against a small synthetic DOM and the HTTP contract.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.dataset = {};
    this.classList = {toggle() {}};
    this.events = {};
  }
  append(...children) { this.children.push(...children); }
  prepend(item) { this.children.unshift(item); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, value) { this[name] = value; }
  addEventListener(name, fn) { (this.events[name] ||= []).push(fn); }
  fire(name) { (this.events[name] || []).forEach(fn => fn()); }
  querySelectorAll(selector) {
    const [tag, condition] = selector.split(":");
    return this.children.flatMap(item => [
      ...(item.tag === tag && (!condition || item[condition]) ? [item] : []),
      ...item.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
}

async function test() {
  const page = {};
  const document = {
    createElement: tag => new Element(tag),
    getElementById: id => page[id] ||= new Element("div"),
  };
  const rows = ["receipt", "receipt", "rejection", "closed", "protected"].map((kind, i) => ({
    kind, key: "key" + i, subject: "<img onerror=alert()>", sender: "Automated", date: "Today",
  }));
  const requests = [];
  const fetch = async (url, opts) => {
    assert.equal(url, "/api/proton-job-cleanup");
    assert.equal(opts.method, "POST");
    const request = JSON.parse(opts.body);
    requests.push(request);
    if (request.action === "preview") {
      return {ok: true, json: async () => ({rows, checked: 5, total: 20, token: "p", folder: "Folders/Work"})};
    }
    const result = request.action === "undo" ? {done: 2} : {
      done: 2, undo: {count: 2, token: "u", folder: "Folders/Work"},
      results: request.keys.map(key => ({key, status: "filed"})),
    };
    return {ok: true, json: async () => result};
  };
  const script = fs.readFileSync(path.join(__dirname, "../src/proton_job_cleanup.js"), "utf8");
  vm.runInNewContext(script, {document, fetch, window: {scrollTo() {}}});
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(requests, [{action: "preview"}]);
  const inputs = page.groups.querySelectorAll("input");
  assert.deepEqual(inputs.map(box => box.checked), [true, true, false, false]);
  assert.equal(page.groups.querySelectorAll("article").length, 5);
  assert.equal(page.groups.querySelectorAll("img").length, 0);
  const clear = page.groups.querySelector("button");
  clear.fire("click");
  assert.equal(page.approve.disabled, true);
  clear.fire("click");
  inputs[0].checked = false;
  inputs[2].checked = true;
  inputs[2].fire("change");
  assert.equal(page.count.textContent, "2 selected");
  await Promise.all([page.approve.onclick(), page.approve.onclick()]);
  assert.equal(requests.length, 2);
  assert.deepEqual(requests[1], {action: "apply", keys: ["key1", "key2"], recorded: ["key2"], token: "p"});
  assert.equal(page.undo.hidden, false);
  assert.equal(page.actions.hidden, true);
  await page.undo.onclick();
  assert.deepEqual(requests[2], {action: "undo", token: "u"});
  assert.equal(page.undo.hidden, true);
  assert.equal(page.status.textContent, "2 restored to Inbox.");
  console.log("Proton job review interaction test passed.");
}
test().catch(error => { console.error(error); process.exitCode = 1; });
