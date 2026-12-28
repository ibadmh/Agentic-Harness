"use strict";
let open = null; // the note in the editor, as it was when it was opened or saved
let tag = "";
let page = 1;
let turn = 0; // only the answer to the latest search is shown
let timer = 0;

function button(name, act) {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = name;
  b.addEventListener("click", act);
  return b;
}

async function list() {
  const mine = ++turn;
  const query = new URLSearchParams({ q: $("search").value, page });
  if (tag) query.append("tag", tag);
  const { body } = await call("GET", `/api/notes?${query}`);
  if (mine !== turn) return;
  if (page > body.pages) {
    page = body.pages;
    return list();
  }
  $("list").replaceChildren(
    ...body.notes.map((n) => {
      const row = document.createElement("li");
      row.className = "row";
      row.append(button(n.title, () => load(n.id)));
      row.append(...n.tags.map((t) => button(`#${t}`, () => choose(t))));
      return row;
    }),
  );
  $("none").hidden = body.notes.length > 0;
  $("all").hidden = !tag;
  $("pager").hidden = body.pages < 2;
  $("where").textContent = `Page ${page} of ${body.pages}`;
  $("previous").disabled = page <= 1;
  $("next").disabled = page >= body.pages;
}

function choose(name) {
  tag = name;
  page = 1;
  return list();
}

function turnTo(step) {
  page += step;
  return list();
}

async function load(id) {
  const answer = await call("GET", `/api/notes/${id}`);
  if (!answer.ok) return say(answer.body.error);
  await edit(answer.body);
}

async function edit(note) {
  open = note;
  say("");
  $("title").value = note ? note.title : "";
  $("body").value = note ? note.body : "";
  $("tags").value = note ? note.tags.join(", ") : "";
  await showSharing();
  $("editor").hidden = false;
}

async function showSharing() {
  const shared = Boolean(open && open.shared);
  if (shared) {
    const { body } = await call("POST", `/api/notes/${open.id}/share`);
    $("link").value = location.origin + body.url;
  }
  $("delete").hidden = !open;
  $("share").hidden = !open || shared;
  $("unshare").hidden = $("linkbox").hidden = !shared;
}

$("editor").addEventListener("submit", async (event) => {
  event.preventDefault();
  const data = {
    title: $("title").value,
    body: $("body").value,
    tags: $("tags").value.split(",").filter((t) => t.trim()),
  };
  if (open) data.version = open.version;
  const answer = open
    ? await call("PUT", `/api/notes/${open.id}`, data)
    : await call("POST", "/api/notes", data);
  if (open && answer.status === 409) return say("This note was changed somewhere else");
  if (!answer.ok) return say(answer.body.error);
  open = answer.body;
  await showSharing();
  await list();
  say("", "Saved");
});

$("delete").addEventListener("click", async () => {
  if (!confirm("Delete this note?")) return;
  await call("DELETE", `/api/notes/${open.id}`);
  open = null;
  $("editor").hidden = true;
  say("");
  await list();
});

$("share").addEventListener("click", async () => {
  open.shared = true;
  await showSharing();
});

$("unshare").addEventListener("click", async () => {
  await call("DELETE", `/api/notes/${open.id}/share`);
  open.shared = false;
  await showSharing();
});

$("search").addEventListener("input", () => {
  clearTimeout(timer);
  page = 1;
  timer = setTimeout(list, 150);
});
$("new").addEventListener("click", () => edit(null));
$("all").addEventListener("click", () => choose(""));
$("previous").addEventListener("click", () => turnTo(-1));
$("next").addEventListener("click", () => turnTo(1));
$("signout").addEventListener("click", async () => {
  await call("POST", "/api/signout");
  location.href = "/signin";
});
list();
