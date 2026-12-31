# The evaluation set

Three designs with hidden tests, to compare ways of building the same thing:

| Design | What it is | Hidden checks | Use |
|---|---|---|---|
| `tally` | a small Python library and command line tool | 31 | a quick check |
| `ledger` | a service that imports bank entries, with rounding and time zone rules | 33 | rules that are easy to get slightly wrong |
| `notes` | a small web app with sign-in, search, sharing and a browser interface | 37, of which 11 in a real browser | the main benchmark |

And these ways of building them:

| Way | What it is |
|---|---|
| `v0.4` | this checkout: a lead with writers, checks that send work back, and a review |
| `lead` | the same without the review |
| `claude` | one plain session: no writers, no review, and nothing is sent back |
| `v0.1`, `v0.2`, `v0.3` | older versions, which split the design into tasks |

## Run a comparison

You need Linux or WSL2, Docker, uv, the sandbox image (`agentic-harness build-image`) and a Claude sign-in. **Building uses your plan or costs money. Nothing else here does.**

```bash
python evals/run.py build notes --with v0.4 --out ~/evals/notes-v04-1
python evals/run.py build notes --with v0.3 --workers 3 --out ~/evals/notes-v03-1
python evals/run.py build notes --with claude --out ~/evals/notes-claude-1
for run in ~/evals/notes-*; do python evals/run.py score "$run"; done
python evals/run.py compare ~/evals/notes-*
```

- Do one build at a time, start each one early in a 5-hour window, and use the account for nothing else meanwhile. Otherwise the share of the window counts your other work too.
- Take turns: v0.4, lead, claude, then again in another order. Three runs of each way are the least that shows how much runs differ.
- A build stops at `--cap` dollars (default 25) or when `--stop-at` of the 5-hour window is used (default 0.8), and writes the reason to `build.json`. What it had finished is still scored. It does not continue later, so a stopped run counts as it is.
- The strong model is the same for every way but v0.1 and v0.2. Another one: `--model claude-sonnet-5-6`.

## Score something else

`score` takes any git repo or plain folder, whatever built it. For a session that you ran by hand, `prepare` makes the repo to start from:

```bash
python evals/run.py prepare notes ~/try/notes
cd ~/try/notes && claude -p "Build everything in design.md, and test it." --output-format json > ../answer.json
python evals/run.py score ~/try/notes --name notes --way "claude by hand" --run ~/try/answer.json --out ~/try/result
```

`--run` takes the time and cost from that JSON, or from a harness run folder such as `~/.agentic-harness/builds/<id>`, of any version. `--branch` picks a branch or commit. In a git repo only commits are scored; a session by hand has to commit, or you score a copy without `.git`.

## What keeps it fair

- A builder gets `design.md` and the files in `start/`, in a fresh repo outside this one. It never sees `hidden/`, `reference/` or this folder.
- Scoring works on a copy, in a container without a network and without a sign-in. The hidden tests are added only after the project's own tests have run.
- Each hidden test quotes the sentences of the design that it follows from, and uses only commands, routes and labels that the design names.
- A correct build must not fail. If a hidden test turns out to ask for something that the design does not say, correct the test and score every build again, whichever way it favours.
- A check that could not run, such as a browser check without a browser, is "not run". It never counts as passed.
- `reference/` has a correct solution that passes everything, and `broken.toml` lists mistakes with the exact tests that catch each one. `EVALS=1 uv run pytest -m slow -n 4` proves both.

## What is not equal

- **How the work is split.** That is what is being compared.
- **Models.** v0.1 and v0.2 plan with a strong model and build with a cheaper one. The others lead with the strong one.
- **0.1 is not quite as released.** It runs in the image of 0.2, so that every way has the same packages and browser, and `tests/with_app.sh` starts the app for its browser tests. It reaches only Claude and the package registries, while the others can open any public site.
- **Hand-holding.** Nobody answers questions, and the older versions' plans are approved unread.

## Results

`notes`, one run of each way, 28 to 31 December 2026. Costs are estimates at API prices:

| Way | Hidden checks passed | Time | Cost | Sessions |
|---|---|---|---|---|
| `claude`: one Opus session | 37 of 37 | 12.5 minutes | $2.73 | 1 |
| `lead`: Opus with Haiku writers | 37 of 37 | 15 minutes | $2.16 | 1 |
| `v0.4`: the same, then a review | 37 of 37 | 19.5 minutes | $3.70 | 2 |
| `v0.3`, three workers | 37 of 37 | 54 minutes | $5.29 | 5 |
| `v0.2`, three workers | 37 of 37 | 1 hour 48 minutes | $10.00 | 37 |

- On an app of this size, every way got everything right, and splitting the work into tasks only cost time and money. That is why 0.4 does not.
- The harness adds no quality here that these tests can see. Of the $3.70, $1.12 was the review. It found one minor problem and nothing blocking.
- `tally` says the same: 31 of 31 each time, for $1.18 with one session, $3.17 with 0.2 and $4.12 with 0.1.

One larger measurement is not in this folder, because the project is private. Its design has 16 parts, a server and a web app. One Opus session with 81 Haiku writers built it in 5.5 hours for $38. Version 0.3 had finished 13 of 16 tasks after 13 hours and $97. Nothing has yet compared the quality of the two with hidden tests.

## Limits

- A few runs find breakage and large differences in cost. They cannot show that one way is a little better: runs of the same way differ too, and `compare` says so under each table.
- Three small designs say little about large projects, which is where a harness should help most.
- The designs are precise so that they can be tested. Real ones leave more open, and coping with that is not measured. Neither is how readable the code is.
- Once a prompt has been tuned against these results, they no longer show how it does on new work.
- The hidden tests run in one container with the code they test. That is fine for honest mistakes, but not for code that tries to cheat.
- For 0.1 to 0.3, the cost of a session that was cut off comes out low.
