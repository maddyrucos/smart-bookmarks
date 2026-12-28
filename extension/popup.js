"use strict";

function backendConfig(value) {
  const url = new URL(value.trim());
  if (url.username || url.password || url.search || url.hash || url.pathname !== "/" ||
      (url.protocol !== "https:" &&
       !(url.protocol === "http:" && ["localhost", "127.0.0.1"].includes(url.hostname)))) {
    throw new Error("Use a bare HTTPS backend origin, or local HTTP on localhost/127.0.0.1.");
  }
  return {origin: url.origin, permission: `${url.protocol}//${url.hostname}/*`};
}

function flattenBookmarks(nodes) {
  const results = [];
  let skipped = 0;
  const stack = [...nodes].reverse();
  while (stack.length) {
    const node = stack.pop();
    if (node.url) {
      try {
        const url = new URL(node.url);
        if (!["http:", "https:"].includes(url.protocol) || url.username || url.password || node.url.length > 2048) {
          throw new Error("unsupported");
        }
        results.push({url: node.url, title: (node.title || "").slice(0, 300)});
      } catch {
        skipped++;
      }
    }
    if (node.children) stack.push(...[...node.children].reverse());
  }
  return {results, skipped};
}

function escapeHtml(text) {
  return text.replace(/[&<>"']/g, c => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
}

function batchExports(items) {
  const batches = [];
  // 100 links per request keeps even fully escaped non-ASCII URLs comfortably under 2MiB.
  for (let i=0; i<items.length; i+=100) {
    batches.push("<!DOCTYPE NETSCAPE-Bookmark-file-1><DL>" +
      items.slice(i, i+100).map(item =>
        `<DT><A HREF="${escapeHtml(item.url)}">${escapeHtml(item.title)}</A>`).join("") + "</DL>");
  }
  return batches;
}

if (typeof module !== "undefined") module.exports = {backendConfig, flattenBookmarks, batchExports};
if (typeof chrome !== "undefined" && typeof document !== "undefined") {
  const $ = id => document.getElementById(id);
  const controls = ["preview", "all", "none", "send", "backend", "token"];
  let choices = [];
  let busy = false;
  function refresh() {
    $("send").disabled = busy || !choices.some(choice => choice.input.checked);
    $("all").disabled = busy || !choices.length;
    $("none").disabled = busy || !choices.length;
  }
  function status(text) {$("status").textContent = text;}
  $("preview").addEventListener("click", async () => {
    try {
      const {results, skipped} = flattenBookmarks(await chrome.bookmarks.getTree());
      $("list").replaceChildren();
      choices = [];
      for (const item of results) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox"; // Explicit selection; nothing selected by default.
        input.addEventListener("change", refresh);
        label.append(input, document.createTextNode(item.title || item.url));
        const small = document.createElement("small");
        small.textContent = item.url;
        label.append(small);
        $("list").append(label);
        choices.push({input, item});
      }
      status(`${results.length} web bookmarks found; ${skipped} unsupported skipped. Select what to import.`);
      refresh();
    } catch {status("Could not read the bookmark tree.");}
  });
  for (const [id, checked] of [["all", true], ["none", false]]) {
    $(id).addEventListener("click", () => {for (const choice of choices) choice.input.checked = checked; refresh();});
  }
  $("send").addEventListener("click", async () => {
    if (busy) return;
    let completed = 0, created = 0, existing = 0, invalid = 0;
    let selected = [];
    let permission;
    try {
      const config = backendConfig($("backend").value);
      const token = $("token").value.trim();
      selected = choices.filter(choice => choice.input.checked).map(choice => choice.item);
      if (!token || !selected.length) throw new Error("Enter your account token and select bookmarks.");
      busy = true;
      for (const id of controls) $(id).disabled = true;
      for (const choice of choices) choice.input.disabled = true;
      permission = {origins: [config.permission]};
      if (!await chrome.permissions.request(permission)) throw new Error("Backend access not granted.");
      for (const html of batchExports(selected)) {
        const response = await fetch(config.origin + "/api/import", {
          method: "POST", headers: {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
          body: JSON.stringify({html}), redirect: "error", credentials: "omit", cache: "no-store"
        });
        if (!response.ok) throw new Error(`Backend returned HTTP ${response.status}.`);
        const result = await response.json();
        if (![result.created, result.existing, result.invalid].every(n => Number.isSafeInteger(n) && n >= 0)) {
          throw new Error("Unexpected backend response.");
        }
        completed = Math.min(completed+100, selected.length);
        created += result.created; existing += result.existing; invalid += result.invalid;
        status(`${completed}/${selected.length} selected processed: ${created} added, ${existing} existing, ${invalid} rejected.`);
      }
    } catch (error) {
      status(`${error instanceof Error ? error.message : "Import failed."} ${completed}/${selected.length} processed. Retrying is safe (duplicates skipped).`);
    } finally {
      if (permission) {try {await chrome.permissions.remove(permission);} catch {/* Browser may already have revoked it. */}}
      $("token").value = "";
      busy = false;
      for (const id of controls) $(id).disabled = false;
      for (const choice of choices) choice.input.disabled = false;
      refresh();
    }
  });
}
