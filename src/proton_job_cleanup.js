"use strict";

const byId = id => document.getElementById(id);
const categories = [
  ["receipt", "Application receipts", "Only clear automated receipts start selected. Uncheck any you want to keep."],
  ["rejection", "Rejections", "Check a decision only after logging it. Threadwise does not read or update your tracker."],
  ["closed", "Closed vacancies", "Record these separately from rejections. Check each recorded closure to include it."],
  ["protected", "Staying in Inbox", "These may need your attention. They cannot be selected here."],
];
let preview = null;
let undo = null;
let busy = false;

function el(tag, text) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  return node;
}

function status(message, error = false) {
  byId("status").classList.toggle("error", error);
  byId("status").textContent = message;
}

function selected() {
  const keys = [], recorded = [];
  for (const box of byId("groups").querySelectorAll("input:checked")) {
    keys.push(box.value);
    if (box.dataset.kind !== "receipt") recorded.push(box.value);
  }
  return {keys, recorded};
}

function updateControls() {
  const count = selected().keys.length;
  byId("count").textContent = count + " selected";
  byId("approve").textContent = count ? "Move " + count + " and mark read" : "Move and mark read";
  byId("approve").disabled = busy || !preview || !count;
  byId("actions").hidden = !preview || !preview.rows.some(row => row.kind !== "protected");
  byId("refresh").disabled = busy;
  byId("undo").disabled = busy;
  byId("undo").hidden = !undo;
  if (undo) byId("undo").textContent = "Undo last batch · " + undo.count + " from " + undo.folder.replace(/^Folders\//, "");
  for (const box of byId("groups").querySelectorAll("input")) box.disabled = busy || !preview;
}

function showRow(row) {
  const article = el("article");
  const detail = el("div");
  detail.className = "details";
  detail.append(el("strong", row.subject || "(No subject)"), el("small", row.sender + " · " + row.date),
    el("small", row.reason + (row.seen ? " · Read" : " · Unread")));
  article.append(detail);
  if (row.kind !== "protected") {
    const box = el("input");
    box.type = "checkbox";
    box.checked = row.kind === "receipt";
    box.value = row.key;
    box.dataset.kind = row.kind;
    const label = el("label", box.checked ? "Include" : "Recorded · include");
    box.setAttribute("aria-label", label.textContent + " — " + row.subject);
    label.prepend(box);
    box.addEventListener("change", updateControls);
    article.append(label);
  }
  return article;
}

function render(plan) {
  preview = plan;
  byId("coverage").textContent = plan.account + " · Checked the latest " + plan.checked + " of " +
    plan.total + " Inbox messages. Preview expires in 10 minutes.";
  byId("destination").textContent = "Inbox → " + plan.folder.replace(/^Folders\//, "") + " · Undo restores read status";
  const groups = byId("groups");
  groups.replaceChildren();
  if (!plan.rows.length) groups.append(el("p", "No job messages identified in this preview."));
  for (const [kind, title, explanation] of categories) {
    const rows = plan.rows.filter(row => row.kind === kind);
    if (!rows.length) continue;
    const section = el("section");
    const line = el("div");
    line.className = "line";
    line.append(el("h2", title + " · " + rows.length));
    const card = el("div");
    card.className = "card";
    for (const row of rows) card.append(showRow(row));
    if (kind === "receipt") {
      const clear = el("button", "Clear receipts");
      clear.addEventListener("click", () => {
        if (busy || !preview) return;
        const boxes = Array.from(card.querySelectorAll("input"));
        const check = !boxes.some(box => box.checked);
        boxes.forEach(box => { box.checked = check; });
        updateControls();
      });
      line.append(clear);
      const sync = () => { clear.textContent = card.querySelector("input:checked") ? "Clear receipts" : "Select receipts"; };
      card.addEventListener("change", sync);
      clear.addEventListener("click", sync);
    }
    section.append(line, el("p", explanation), card);
    groups.append(section);
  }
}

function showResult(action, result, selection) {
  const groups = byId("groups");
  groups.replaceChildren();
  const verb = action === "undo" ? " restored to Inbox" : " moved and marked read";
  const note = result.failed ? ". " + result.failed + " unverified or skipped. Review in Proton before retrying." : ".";
  status(result.done + verb + note, Boolean(result.failed));
  byId("coverage").textContent = "Refresh for a new preview.";
  if (action === "apply") {
    const results = new Map(result.results.map(item => [item.key, item.status]));
    for (const row of preview.rows.filter(row => selection.keys.includes(row.key))) {
      const state = results.get(row.key);
      const label = state === "filed" ? "Filed" : state === "verify" ? "Check in Proton" : "Skipped";
      groups.append(el("p", label + " · " + row.subject));
    }
  }
  preview = null;
  window.scrollTo(0, 0);
}

async function run(action) {
  if (busy) return;
  const payload = {action};
  if (action === "apply") Object.assign(payload, selected(), {token: preview.token});
  if (action === "undo") payload.token = undo.token;
  busy = true;
  updateControls();
  status(action === "preview" ? "Reading the latest messages…" : "Checking each message with Bridge…");
  try {
    const response = await fetch("/api/proton-job-cleanup", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(payload), cache: "no-store", redirect: "error",
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    undo = data.undo;
    if (action === "preview") {
      render(data);
      status("");
    } else {
      showResult(action, data, payload);
    }
  } catch (error) {
    preview = undo = null;
    byId("groups").replaceChildren();
    byId("coverage").textContent = "Refresh to check Inbox and any recoverable batch.";
    status(error.message || "Connection interrupted. Refresh before retrying.", true);
  } finally {
    busy = false;
    updateControls();
  }
}

byId("refresh").onclick = () => run("preview");
byId("approve").onclick = () => run("apply");
byId("undo").onclick = () => run("undo");
run("preview");
