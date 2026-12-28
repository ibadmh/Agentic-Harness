"use strict";
function show(settings) {
  $("page_size").value = settings.page_size;
  $("theme").value = settings.theme;
  $("show_email").checked = settings.show_email;
  document.documentElement.dataset.theme = settings.theme;
}

$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  say("");
  const answer = await call("PUT", "/api/settings", {
    page_size: Number($("page_size").value),
    theme: $("theme").value,
    show_email: $("show_email").checked,
  });
  if (!answer.ok) return say(answer.body.error);
  show(answer.body);
  say("", "Saved");
});
call("GET", "/api/settings").then((answer) => show(answer.body));
