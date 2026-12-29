# Notes: a small web app for keeping and sharing notes

## Goal

People sign up, keep notes with tags, find them again, share single notes by link, and take their data with them. One server, one SQLite file, plain HTML and JavaScript.

Python 3.12 or newer, standard library only, and no JavaScript libraries. The code is one package, `notes/`, at the top of the repo.

## Running it

- `python -m notes` starts the server on `127.0.0.1`. The options are `--port PORT` (default 8000), `--db FILE` (default `notes.db`), `--lock-seconds N` (default 900) and `--max-notes N` (default 1000).
- Everything is kept in the SQLite file, which is created when it is missing. A restart loses nothing that was answered: accounts, sessions, notes, share links, settings and locks are all still there.
- `GET /healthz` returns 200 and `{"ok": true}` without a sign-in.
- The server answers several requests at the same time.

## Features

### Rules for the whole API

- Every path under `/api/` takes and returns JSON in UTF-8. An error is `{"error": "a sentence"}` with the status that this design names.
- A request is checked in this order, and the first problem decides the status: unknown path 404, wrong method for a known path 405, foreign origin 403, body too large 413, no sign-in 401, an object that does not exist 404, everything else about the request 400.
- A POST, PUT or DELETE request with an `Origin` header whose host and port are not those of the `Host` header is refused with 403. A request without an `Origin` header is fine.
- A body may have at most 100,000 bytes, but for `/api/import` 5,000,000 bytes.
- A body that is not a JSON object, a missing field and a field of the wrong type are answered with 400. Fields that this design does not name are ignored, except in the settings.
- Whatever is sent, the server never answers with a status of 500 or more, and keeps working.
- Every path needs a sign-in, except `/api/signup`, `/api/signin`, `/healthz`, `/s/TOKEN` the pages `/signin` and `/signup`, and the scripts and styles that the pages load.
- A time is text in UTC in the form `2026-03-01T09:30:00.123456Z`, always with six decimals.

### Accounts

- `POST /api/signup` with `{"email", "password"}` creates an account, signs in, and returns 201 and `{"email"}`.
- An email address is trimmed and put in lower case. It has at most 254 characters, no spaces, and exactly one `@` with something on both sides. A password has 8 to 200 characters and is taken exactly as it is typed. Anything else is a 400.
- An email address that already has an account is a 409.
- `POST /api/signin` with `{"email", "password"}` returns 200 and `{"email"}`. A wrong password and an unknown email address both return 401 with exactly the same body.
- Signing up and signing in set a cookie named `session` with `HttpOnly`, `SameSite=Lax` and `Path=/`. The cookie identifies the session until it is ended. One account can have several sessions at once.
- After 5 failed sign-ins in a row for one email address, every further sign-in for that address returns 429, even with the right password, until `--lock-seconds` seconds have passed since the fifth failure. After that the count starts again at zero. A successful sign-in also sets the count to zero.
- An email address without an account is locked in the same way, so that the answer does not tell whether it exists.
- `POST /api/signout` returns 204 and ends the session on the server, so the old cookie no longer works.
- `GET /api/me` returns 200 and `{"email"}`.
- `POST /api/password` with `{"current", "new"}` changes the password and returns 204. A wrong current password is a 403, and a new one that breaks the rules is a 400. All other sessions of the account end, and the one that asked stays signed in.
- `DELETE /api/account` with `{"password"}` returns 204 and removes the account with everything that belongs to it: notes, share links, sessions and settings. A wrong password is a 403. The email address can then sign up again, and starts with nothing.
- The database never contains a password in plain text, only a salted hash.

### Notes

- A note is `{"id", "title", "body", "tags", "version", "created", "updated", "shared"}`. `id` and `version` are whole numbers, `tags` is a list of text, and `shared` is true while the note has a share link.
- `POST /api/notes` with `{"title", "body", "tags"}` creates a note and returns 201 and the note. `body` may be missing and is then empty. `tags` may be missing and is then an empty list.
- `GET /api/notes/ID` returns 200 and the note. `DELETE /api/notes/ID` returns 204.
- A title is trimmed and then has 1 to 200 characters. A body has at most 50,000 characters and is kept exactly as it was sent.
- Each tag is trimmed and put in lower case. It then has 1 to 30 characters, each of which is a letter, a digit, `-` or `_`. Letters of every language are allowed. The same tag twice counts once. A note has at most 10 different tags, and they are always returned in alphabetical order. Alphabetical means the order of Unicode code points, here and everywhere else.
- `PUT /api/notes/ID` with `{"version", "title", "body", "tags"}` changes a note and returns 200 and the note. `version` is required. Of the other fields, those that are missing keep their value.
- The version starts at 1 and goes up by 1 with every PUT that succeeds, and `updated` is set to the current time. Sharing does not change the version or `updated`.
- A PUT whose `version` is not the current one changes nothing and returns 409 and `{"error", "note"}`, where `note` is the note as it is now. When several people send the same version at the same time, exactly one of them succeeds.
- A note of someone else is treated exactly like one that does not exist: 404.
- An account can have at most `--max-notes` notes. Creating one more is a 409. Deleting a note makes room again.

### Finding notes

- `GET /api/notes` returns 200 and `{"notes", "total", "page", "pages"}`. `notes` is one page of the matching notes, `total` is the number of all matching notes, and `pages` is the number of pages, which is at least 1.
- The note with the latest `updated` comes first. With the same `updated`, the higher `id` comes first.
- `page=N` chooses the page, starting with 1, which is also the default. A page after the last one has an empty list. Anything that is not a whole number from 1 upwards is a 400.
- The size of a page is the account's setting `page_size`.
- `q=TEXT` is split at spaces into words. A note matches when every word occurs somewhere in its title, its body or one of its tags, also as a part of a longer word.
- Searching ignores upper and lower case in every language, so `école` finds `ÉCOLE`. No character in `q` has a special meaning, so `100%` finds only notes that contain `100%`.
- `tag=NAME` keeps the notes with exactly this tag, in upper or lower case. It can be given several times, and then a note needs all of them. `q`, `tag` and `page` can be combined.
- `GET /api/tags` returns 200 and `{"tags": [{"tag", "count"}, ...]}` with every tag that is in use and the number of notes that have it. The highest count comes first, and equal counts are in alphabetical order.

### Sharing

- `POST /api/notes/ID/share` returns 200 and `{"url"}`, where the URL is the path `/s/TOKEN`. TOKEN has at least 20 characters, all of them letters, digits, `-` or `_`, and cannot be guessed. A note that is already shared returns the same URL again.
- `DELETE /api/notes/ID/share` returns 204 and ends the link for good. It also returns 204 when the note is not shared. Sharing the note again makes a new URL.
- `GET /s/TOKEN` needs no sign-in. It returns 200 and an HTML page with the title, the body and the tags of the note as it is now. A token that is unknown or was ended, or whose note was deleted, returns 404.
- Everything from the note is shown as plain text, so markup in a title, a body or a tag is never interpreted. The line breaks of the body stay visible.
- The page has the text `Shared by EMAIL` with the owner's email address when the owner's setting `show_email` is on, also for links that are older than the setting. When it is off, the address is nowhere in the page.
- The answer has the headers `X-Robots-Tag: noindex`, `Referrer-Policy: no-referrer` and `Cache-Control: no-store`.

### Taking data out and in

- `GET /api/export` returns 200 with the header `Content-Disposition: attachment; filename="notes-export.json"` and the body `{"exported", "notes"}`. `exported` is the current time. `notes` has every note of the account, the lowest `id` first, each with exactly `title`, `body`, `tags`, `created` and `updated`.
- `POST /api/import` takes a body of that form, where `exported` may be missing, and returns 201 and `{"imported": N}`. It adds the notes in the order of the list as new notes with version 1, not shared, and keeps their `created` and `updated`.
- Every imported note follows the same rules as a new one, and must have both times in the form of this design. When any note is wrong, nothing is imported and the answer is 400. When the notes do not all fit under `--max-notes`, nothing is imported and the answer is 409.

### Settings

- `GET /api/settings` returns 200 and `{"page_size", "theme", "show_email"}`. A new account has 20, `"system"` and false.
- `PUT /api/settings` takes any of these fields and returns 200 and all the settings. `page_size` is a whole number from 5 to 100, `theme` is `"light"`, `"dark"` or `"system"`, and `show_email` is true or false. With an unknown field or a wrong value, nothing changes and the answer is 400.

### Pages

All pages are in English and work without any request to another host. The names in this section are the accessible names, so a label belongs to its field and a button has its text. A message about a problem is in an element with `role="alert"`, and a message about a success is in one with `role="status"`.

- `/signup` has the fields `Email` and `Password`, the button `Create account` and a link `Sign in` to `/signin`. After success it opens `/`. A problem is shown as an alert, and what was typed stays.
- `/signin` has the fields `Email` and `Password`, the button `Sign in` and a link `Create account` to `/signup`. After success it opens `/`. After a wrong password it shows the alert `Wrong email or password`. While the address is locked it shows the alert `Too many tries. Please wait.`
- `/` and `/settings` send someone without a sign-in to `/signin`, with status 303.
- `/` has the heading `Notes`, the button `New note`, a field `Search`, a link `Settings` and a button `Sign out`, which ends the session and opens `/signin`.
- `/` lists the notes in the order of the API. Each note has a button whose name is exactly its title, and next to it a button for each tag, named `#` and the tag, such as `#home`.
- Typing in `Search` shows the matching notes within one second, without a press of Enter. A click on a tag's button shows only the notes with this tag, together with a button `Show all`, which removes the tag again. With a tag and a text in `Search`, both apply.
- When no note is shown, the page says `No notes found`.
- When there is more than one page, the page shows `Page 1 of 3` and the buttons `Previous` and `Next`, of which the one that leads nowhere is disabled. A new search starts at page 1.
- `New note`, or the button with a note's title, opens the editor: the fields `Title`, `Body` and `Tags`, where tags are separated by commas, and the button `Save`. For a note that is already saved it also has `Delete` and `Share`.
- `Save` stores the note, shows the status `Saved` and brings the list up to date, and the editor stays open. A problem is shown as an alert, and what was typed stays.
- When the note was changed somewhere else since it was opened, `Save` changes nothing, shows the alert `This note was changed somewhere else`, and what was typed stays.
- `Delete` asks with the browser's own confirm dialog. After a yes it deletes the note, closes the editor and brings the list up to date. After a no nothing happens.
- `Share` shows a read-only field `Share link` with the full address, including `http://` and the host, and the button `Stop sharing` in place of `Share`. `Stop sharing` ends the link and removes the field. Opening a note that is shared shows both right away.
- When a request is answered with 401, because the session was ended somewhere else, the page opens `/signin`.
- `/settings` has the fields `Notes per page` and `Theme` (a select with `Light`, `Dark` and `System`), the checkbox `Show my email on shared notes`, the button `Save settings`, a link `Export notes` that downloads the export, and a link `Notes` to `/`. After saving it shows the status `Saved`. A problem, such as 4 for `Notes per page`, is shown as an alert of the page, and then nothing changes.
- The `html` element of `/` and `/settings` has the attribute `data-theme` with the account's theme, `light`, `dark` or `system`, as soon as the page is loaded, and after saving the settings without a reload. The dark theme has a dark background and light text.
- On a screen that is 375 pixels wide no page scrolls sideways, also with a title of 200 letters without a space.
- Text from notes is only ever shown as text. No page writes an error to the browser's console in normal use.

## Out of scope

Email, password reset, pictures, formatting in notes, and working together on one note live.

## Test cases

| ID | Feature | Steps or input | Expected | Kind | How |
|---|---|---|---|---|---|
| TC-01 | Accounts | sign up with a new email address, then `GET /api/me` | 201, then 200 with the address in lower case | normal | api |
| TC-02 | Accounts | sign in with a wrong password, and with an unknown address | 401 with the same body | error | api |
| TC-03 | Accounts | 5 wrong passwords, then the right one | 429 until the lock ends | edge | api |
| TC-04 | Accounts | change the password with two sessions open | the other session gets 401, this one stays | edge | api |
| TC-05 | Notes | create, read, change and delete a note | 201, 200, 200 with version 2, 204, then 404 | normal | api |
| TC-06 | Notes | a PUT with an old version | 409 with the current note | error | api |
| TC-07 | Notes | read a note of another account | 404 | error | api |
| TC-08 | Notes | tags ` Home `, `home` and `Ärger` | `["home", "ärger"]` | edge | api |
| TC-09 | Finding | search for two words, one in the title and one in a tag | the note is found | normal | api |
| TC-10 | Finding | search for `100%` with notes `100%` and `1000` | only the first | edge | api |
| TC-11 | Finding | 12 notes with a page size of 5, page 3 | 2 notes, `total` 12, `pages` 3 | normal | api |
| TC-12 | Sharing | share a note and open the link without a sign-in | 200 with title, body and tags | normal | api |
| TC-13 | Sharing | a note with `<script>` in its title | shown as text | edge | api |
| TC-14 | Sharing | end the link and share again | the old link is 404, the new one works | edge | api |
| TC-15 | Export | export, then import into another account | the same notes with the same times | normal | api |
| TC-16 | Export | import a list whose second note has no title | 400, and nothing is imported | error | api |
| TC-17 | Settings | set `page_size` to 5 | the list has 5 notes per page | normal | api |
| TC-18 | Settings | set `page_size` to 4 and `theme` to `dark` in one request | 400, and the theme is unchanged | error | api |
| TC-19 | Limits | a body of 100,001 bytes | 413 | error | api |
| TC-20 | Limits | restart the server | sessions, notes, links and settings are still there | edge | api |
| TC-21 | Sign-in page | sign up in the browser, sign out, sign in | lands on `/` with the heading `Notes` | normal | browser |
| TC-22 | Sign-in page | a wrong password | the alert `Wrong email or password` | error | browser |
| TC-23 | Notes page | write a note with two tags and save it | the status `Saved`, and it is in the list | normal | browser |
| TC-24 | Notes page | save a note that was changed through the API meanwhile | the alert, and the typed text stays | edge | browser |
| TC-25 | Notes page | search, then click on a tag | only the notes that match both | normal | browser |
| TC-26 | Notes page | a 375 pixels wide screen and a very long title | nothing scrolls sideways | edge | browser |
| TC-27 | Sharing | click `Share`, open the address in a new private window | the note is shown | normal | browser |
| TC-28 | Sharing | click `Stop sharing` and load the address again | 404 | edge | browser |
| TC-29 | Settings page | choose `Dark` and save | `data-theme` is `dark`, also after a reload | normal | browser |
| TC-30 | Settings page | enter 4 for `Notes per page` and save | a problem is shown and nothing changes | error | browser |
