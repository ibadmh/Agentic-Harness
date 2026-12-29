# The evaluation set

Three designs with hidden tests, to compare ways of building the same thing:

| Design | What it is | Hidden checks | Use |
|---|---|---|---|
| `tally` | a small Python library and command line tool | 31 | a quick check |
| `ledger` | a service that imports bank entries, with rounding and time zone rules | 33 | rules that are easy to get slightly wrong |
| `notes` | a small web app with sign-in, search, sharing and a browser interface | 37, of which 11 in a real browser | the main benchmark |

And three ways of building them: `v0.2` is this checkout, `v0.1` is the released commit `f77a482`, and `claude` is one Claude Code session with the same design.

## Run a comparison

You need Linux or WSL2, Docker, uv, the sandbox image (`agentic-harness build-image`) and a Claude sign-in. **Building uses your plan or costs money. Nothing else here does.**

```bash
python evals/run.py build notes --with v0.2 --workers 3 --out ~/evals/notes-v02-1
python evals/run.py build notes --with v0.1 --out ~/evals/notes-v01-1
python evals/run.py build notes --with claude --out ~/evals/notes-claude-1
for run in ~/evals/notes-*; do python evals/run.py score "$run"; done
python evals/run.py compare ~/evals/notes-*
```

- Do one build at a time, start each one early in a 5-hour window, and use the account for nothing else meanwhile. Otherwise the share of the window counts your other work too.
- Take turns: v0.2, v0.1, claude, then again in another order. Three runs of each way are the least that shows how much runs differ.
- A build stops at `--cap` dollars (default 25) or when `--stop-at` of the 5-hour window is used (default 0.8), and writes the reason to `build.json`. What it had finished is still scored. It does not continue later, so a stopped run counts as it is.
- `claude` uses the model of the harness's strongest role. Another one: `--model claude-sonnet-5-6`.

## Score something else

`score` takes any git repo or plain folder, whatever built it. For a session that you ran by hand, `prepare` makes the repo to start from:

```bash
python evals/run.py prepare notes ~/try/notes
cd ~/try/notes && claude -p "Build everything in design.md, and test it." --output-format json > ../answer.json
python evals/run.py score ~/try/notes --name notes --way "claude by hand" --run ~/try/answer.json --out ~/try/result
```

`--run` takes the time, cost and tokens from that JSON, or from a harness run folder such as `~/.agentic-harness/runs/<id>`, of 0.1 or 0.2. `--branch` picks a branch or commit. In a git repo only commits are scored; a session by hand has to commit, or you score a copy without `.git`.

## What keeps it fair

- A builder gets `design.md` and the files in `start/`, in a fresh repo outside this one. It never sees `hidden/`, `reference/` or this folder.
- Scoring works on a copy, in a container without a network and without a sign-in. The hidden tests are added only after the project's own tests have run.
- Each hidden test quotes the sentences of the design that it follows from, and uses only commands, routes and labels that the design names.
- A correct build must not fail. If a hidden test turns out to ask for something that the design does not say, correct the test and score every build again, whichever way it favours.
- A check that could not run, such as a browser check without a browser, is "not run". It never counts as passed.
- `reference/` has a correct solution that passes everything, and `broken.toml` lists mistakes with the exact tests that catch each one. `EVALS=1 uv run pytest -m slow -n 4` proves both.

## What is not equal

- **Plan and tests.** The harness plans, writes tests first, checks each task and reviews the result with separate sessions. The single session does all of that itself, or does not. This is what is being compared.
- **Models.** The harness uses a strong model to plan and review and a cheaper one to build. The single session uses the strong one for everything.
- **0.1 is not quite as released.** It runs in the image of 0.2, so that every way has the same packages and browser. It has no test case check and reads the table as plain text, and it does not start the app for browser tests: `tests/with_app.sh` does that for all three.
- **Network.** Sessions of 0.2 and the single session may open any public site and search the web. 0.1 reaches only Claude and the package registries, as it was released. The final checks have no network in any of them.
- **The local model** answers search questions for both harness versions when Ollama runs, and never for the single session.
- **Interruptions.** After a network failure the harness repeats one task. The single session starts again on top of the files it had.
- **Hand-holding.** Nobody answers questions, and plans are approved unread.

## What it costs

One run of each way on `tally` on 28 December 2026, at API prices as estimated by Claude Code:

| Way | Hidden checks passed | Time | Cost | Sessions |
|---|---|---|---|---|
| plain Claude Code (Opus 5.6) | 31 of 31 | 5 minutes | $1.18 | 1 |
| 0.2, one worker | 31 of 31 | 16 minutes | $3.17 | 20 |
| 0.1 | 31 of 31 | 20 minutes | $4.12 | 28 |

On a project this small the harness gave the same result for about three times the time and money. `tally` is too easy to tell the ways apart by quality: use `ledger` or `notes` for that. There is no measurement of those yet.

The 0.2 build was first scored 30 of 31. The failed test asked for something that the design does not say, so it was corrected before the other two were built.

For larger work there is one measurement, of 0.1: a private project with 85 tasks cost $102, or $1.20 per task.

## Limits

- A few runs find breakage and large differences in cost. They cannot show that one way is a little better: runs of the same way differ too, and `compare` says so under each table.
- Three small designs say little about large projects, which is where a harness should help most.
- The designs are precise so that they can be tested. Real ones leave more open, and coping with that is not measured. Neither is how readable the code is.
- Once a prompt has been tuned against these results, they no longer show how it does on new work.
- The hidden tests run in one container with the code they test. That is fine for honest mistakes, but not for code that tries to cheat.
- The cost of a session that was cut off is estimated from its transcript and comes out low. 0.1 also overwrites the transcript of a session that it repeats.
