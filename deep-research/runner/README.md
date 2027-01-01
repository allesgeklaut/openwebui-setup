# deep-research runner

Bun + TypeScript [OpenCode SDK](https://opencode.ai) runner that performs ONE
full multi-step web research turn per invocation: keyless websearches, page
opens (`fetch` in Code Mode `execute`), python verification via the shell tool, then `report.json`
(including a `charts` array) written into the run directory. A later service
renders HTML from a hand-designed template — the agent emits report.json ONLY.
This replaces the billed "Deep Researcher" Mistral Studio agent.

## Usage

```sh
bun run run.ts --question "<question>" --run-dir <path> [--deadline <seconds>] [--events-log <path>]
```

- `--question` (required, non-empty): the research question.
- `--run-dir` (required): output directory, created if missing. The agent is
  told the absolute path and writes `report.json` there (no HTML — the agent
  emits report.json only).
- `--deadline` (default `1200`s): overall deadline. A full turn measures
  ~5-11 min warm on the reference host; a cold model boot adds up to ~145 s.
- `--events-log` (optional): append every SDK event as JSONL.

Run it with isolated XDG homes so no host/global OpenCode state leaks in:

```sh
XDG_CONFIG_HOME=$PWD/.state/xdg/config \
XDG_DATA_HOME=$PWD/.state/xdg/data \
XDG_STATE_HOME=$PWD/.state/xdg/state \
XDG_CACHE_HOME=$PWD/.state/xdg/cache \
  bun run run.ts --question "..." --run-dir .state/runs/manual-1
```

## Turn protocol

No early exit: the runner waits for
`session.execution.succeeded/failed/interrupted` — the whole point is the
full turn. After each agent turn it prints ONE JSON summary line on stdout:

```json
{"ok":true,"searches":6,"pages":5,"shell_calls":8,"report_json":"...","session":"ses_...","elapsed_ms":685000}
```

`searches` / `pages` / `shell_calls` are derived from the events stream
(`session.tool.input.started` names `websearch` / `shell`; pages are the
`fetch` calls listed by `execute` in `session.tool.success`),
NOT from the agent's self-reported `stats` in report.json (those undercount).

After the summary line the runner reads stdin: each line
`{"text": "..."}` is a repair message re-prompted to the same in-process
session (sessions are process-bound in the embedded host, so repairs must
happen inside this one invocation). EOF ends the run cleanly. A manual TTY
run exits after the first turn.

Cheap per-turn sanity only: after a turn, `report.json` must exist and parse;
otherwise the runner prints the summary line with `ok:false` and the parse
error and exits 3. The orchestrator owns the full report contract.

## Exit codes

- `0` success
- `2` usage or input error (usage text on stderr)
- `3` turn failure or invalid/missing report
- `4` deadline exceeded

## Agent config (opencode.json)

- Provider `llama-cpp` (the local models); the model, its variants and
  the agent's pin live in this `opencode.json` (the `#variant` suffix is
  required — a slash suffix silently falls back to OpenCode's free tier). The
  provider `baseURL` is `{env:DR_LITELLM_BASE_URL}` — set it to the litellm
  gateway (compose passes `http://${LAN_IP}:4000/v1`) before running the agent.
- `websearch.provider: "random"` (keyless rotating search backends).
- Agent `deep-researcher` (mode `primary`, `steps: 40`) with the proven P0
  research-methodology system prompt: decompose into angles, one websearch
  per angle, open top pages with `fetch` in `execute`, verify every number with python3 stdlib via
  the shell tool, numbered citations, then the `report.json` schema —
  including a `charts` array (one chart per meaningful quantitative series,
  real extracted numbers only, labels/series aligned; may be empty). HTML
  rendering is the service's job, not the agent's.

## Permissions (defense-in-depth, not a security boundary)

The agent config is deny-all plus explicit allows. Order matters: every deny
rule comes AFTER the corresponding allow, because the last matching rule wins.

- `websearch *` allowed.
- `execute *` allowed (Code Mode, the only way to fetch pages).
- `webfetch *` allowed, then deny rules for internal targets: localhost,
  127.0.0.1, 192.168.*, 10.*, 172.16-19.*, 172.2*, 172.30.*, 172.31.*,
  [::1]*, and the compose service names (research-search, searxng,
  open-webui, deep-research, tika, mcpo, litellm — http and https).
- `read **` and `edit **` allowed (`edit` also covers the write tool; the P2
  validator owns contract enforcement). `run.ts` adds `external_directory` for
  the run dir only, since it lies outside the runner's directory.
- `shell *` allowed, then deny rules for `rm`, `rmdir`, `pip`, `pip3`,
  `apt`, `apt-get`, `npm`, `npx`, `bun`, `bunx`, `uv`, `curl`, `wget`, `dd`,
  `mkfs*`, `chmod`, `chown`, `shutdown*`, `reboot*`, `kill`, `pkill`, `ssh`,
  `scp`, `nc`, `nmap*`, `sudo*`.

Note: permission matching is best-effort and structure-aware, NOT a security
boundary. Layer two is a defense-in-depth net only; the real network sandbox
is the boundary added in P3.

## Files

- `run.ts` — the runner (CLI, turn protocol, event-derived counts).
- `opencode.json` — isolated agent/provider/permission config (loaded
  explicitly with `project: false`; no project-config discovery).
- `package.json` / `tsconfig.json` — `@opencode/sdk ^2.7.0`, `typescript ^5`,
  `bun run check` = `tsc --noEmit`.
- `.gitignore` — `.state/`, `node_modules/`.
