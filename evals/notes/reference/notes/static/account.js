"use strict";
$("form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const kind = location.pathname.slice(1);
  const answer = await call("POST", `/api/${kind}`, {
    email: $("email").value,
    password: $("password").value,
  });
  if (answer.ok) location.href = "/";
  else if (answer.status === 401) say("Wrong email or password");
  else if (answer.status === 429) say("Too many tries. Please wait.");
  else say(answer.body.error);
});
