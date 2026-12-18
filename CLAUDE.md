# CLAUDE.md

A Claude Code plugin of 11 day-trading skills. Each `trader-*/` folder is one
skill: a `SKILL.md` (the method) plus a standard-library Python tool that reads
free public data (Yahoo Finance charts, Nasdaq Trader, SEC EDGAR, House Clerk).

## Build, run, test

- No build, no dependencies, nothing to pip install. Python 3.8+.
- Run the app: `python3 app/app.py` (opens http://127.0.0.1:8765).
- Run a tool: `python3 trader-exit/exit.py plan --help` (each tool's docstring
  lists its commands, flags and exit codes).
- Test: `python3 -m unittest discover -s tests -v`. Offline, on fixtures in
  `tests/fixtures/<skill>/`. Single file: `python3 -m unittest discover -s tests -p test_exit.py`.
- Tools write their state to `trader/` in the current directory
  (`entry.json`, `plan.json`, `orders.json`, `config.json`). Don't commit it.
- SEC tools need `SEC_USER_AGENT` or `sec_user_agent` in `trader/config.json`.

## Layout

```
trader-<name>/SKILL.md     frontmatter name: trader-<name>, long description with trigger phrases
trader-<name>/<tool>.py    one stdlib script per skill; usage in the module docstring
trader-<name>/*.example.json
app/app.py, index.html     local browser app over the tools (demo on fixtures, live)
app/projection.py          P&L projection (bootstrap of daily moves) for the app's Projection screen
tests/test_<name>.py       loads scripts via tests/_load.py (folder names have hyphens)
tests/test_repo.py         repo-shape rules (see below)
.claude-plugin/            plugin.json + marketplace.json; "skills": "./"
```

The pipeline for one trade: scanner -> news -> entry -> exit -> timemachine ->
budget -> risk -> broker, then alerts. Each skill reads what the last one wrote in `trader/`.

## Conventions (most are enforced by `tests/test_repo.py`)

- Standard library only, and nothing newer than 3.8: no `zoneinfo`,
  `removeprefix`, `match`, or `list[...]`/`dict[...]` generics.
- The top level is a fixed list. Adding a file or folder there means updating
  `test_root_matches_the_reel`.
- Never use em dashes (outside fixtures). Write plain, short sentences.
- Skills on the order path keep their "not financial advice" text and the rule
  that nothing goes through without the user's yes. Paper trading, no shorting,
  no margin and no options stay the defaults in `trader-budget/config.example.json`.
- No tool places an order. Only `trader-broker` leads to one, after
  `trader-risk` passes it and the user says yes.
- Prices are `Decimal`: a long's stop rounds down to the cent, a target rounds half up.
- Tools that fetch data take `--offline FILE`, so tests never touch the
  network. Follow the existing Yahoo pattern: `query2`/`query1` host fallback,
  back off on HTTP 429, and report failure as one plain line on stderr.
- New behavior gets a test on a fixture cut from real data. Keep the README's
  worked TSLA example and the numbers in the tests in sync.
- Keep `plugin.json`'s description identical to `ABOUT` in `test_repo.py`.
