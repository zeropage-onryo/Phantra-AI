---
name: verify
description: Run and check Phantra for real - tests, a live local API with a signed-in user, the studio in a browser - on a throwaway database with no provider keys, so nothing spends. Use before opening or updating any PR, when asked to verify, test or reproduce something, and in every scheduled maintenance run.
---

# Verify

"Verify by running it" (CLAUDE.md). These scripts do it on a clean Linux machine, with a throwaway
Postgres and no provider keys. They refuse to start if a `.env` is in this folder or any parent,
because that file holds the live database and live keys. On Mike's Mac, use the commands in
CLAUDE.md instead.

## 1. Set up once

```bash
bash .claude/skills/verify/scripts/setup.sh
```

Everything lands in `/tmp/phantra-verify`. Run it again if the database has stopped.

## 2. Tests

```bash
bash .claude/skills/verify/scripts/test.sh                       # ruff + the whole suite, in parallel
bash .claude/skills/verify/scripts/test.sh tests/test_fal.py     # one file while working
cd web && npm ci && node --test tests/*.test.mjs && npm run typecheck && npm run build
```

The whole Python suite took about seven minutes on two cores, so give it a ten-minute timeout.
If the web build cannot fetch Google Fonts behind a proxy, say so and let CI's `web` job decide.

A failure is real until shown otherwise: run that test alone, then on `origin/main`. Never skip,
loosen or delete a test to get to green.

## 3. Drive the change

Tests are not enough. Start the API and exercise what changed:

```bash
bash .claude/skills/verify/scripts/serve.sh
curl -s -b "phantra_session=$(cat /tmp/phantra-verify/cookie)" localhost:8000/api/projects
```

- **A route:** call it signed in, signed out (expect 401), and with bad input (expect a 4xx in plain
  words, never a 500). Then read `/tmp/phantra-verify/api.log` for tracebacks.
- **A studio page:** `cd web && API_UPSTREAM=http://localhost:8000 npm run dev`, set the same cookie on
  `localhost:3000` in headless Chromium, screenshot at 1280 and 390 wide, and look at both. Wait for
  `domcontentloaded`, never `networkidle`: the job stream stays open.
- **Speed:** time it before and after, and put both numbers in the PR.

Without keys, anything that calls a provider answers "not set up". That is expected: say which part
could not be checked. Never add a key, approve a render or point this at the live site to get past it.

Stop what you started: `kill "$(cat /tmp/phantra-verify/api.pid)"`. `npm run dev` rewrites `web/next-env.d.ts`;
put it back (`git checkout web/next-env.d.ts`) before committing.

## 4. Report

In the PR body: what was run, what was clicked or called, the numbers, and what was not checked.
