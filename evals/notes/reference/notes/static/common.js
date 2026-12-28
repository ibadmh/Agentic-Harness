"use strict";
const $ = (id) => document.getElementById(id);

async function call(method, path, data) {
  const options = { method };
  if (data !== undefined) {
    options.body = JSON.stringify(data);
    options.headers = { "Content-Type": "application/json" };
  }
  const answer = await fetch(path, options);
  if (answer.status === 401 && !path.endsWith("/signin")) {
    location.href = "/signin";
    return new Promise(() => {}); // the page is on its way out
  }
  const body = answer.status === 204 ? {} : await answer.json();
  return { ok: answer.ok, status: answer.status, body };
}

function say(problem, success = "") {
  $("alert").textContent = problem;
  $("status").textContent = success;
}
