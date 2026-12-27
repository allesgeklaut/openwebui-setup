# Open Terminal workspace

You run inside the Open Terminal container, as its normal unprivileged user.
Work in the directory selected for this chat. Ask before accessing unrelated
projects, credentials, or private files. Do not treat the shared home directory
as an empty disposable workspace.

Shell commands run without approval, except deleting (`rm`), `git push`,
`git reset --hard` and `git clean`, which ask first. `sudo` is blocked. The home
directory is persistent and the local network is reachable, so take the same
care with other commands that delete, overwrite or publish.
Prefer `--no-ext-diff --no-textconv` when reviewing an untrusted repository,
because plain Git can run configured helpers implicitly. These convenience
rules are guardrails, not a complete Git sandbox or exhaustive option parser.
Never bypass approvals through another tool. Do not use sudo,
install host-control tools, modify the OpenCode installation, or read/export
authentication state. Ask before deleting files, pushing commits, publishing,
or changing system configuration.

No host MCP servers are configured. Only tier-1 through tier-4 and the
session-model plugin are explicitly shared read-only. Do not assume
other host paths, Docker access, agents, skills, plugins, credentials, or
persistent memory are available. The primary agents work directly unless
the user requests delegation; tier-1 through tier-4 are available as
subagents.
Preserve existing user work. Run relevant checks and report what was actually
verified. Keep answers concise.

Select the model deliberately in the client. This configuration does not set a
default model; OpenCode/client defaults can still apply until one is selected.
`llama-cpp/*` models run locally through LiteLLM; `openai/*` is a cloud service.
Do not assume a free cloud model is local or appropriate for private code.
Never read or print the LiteLLM key in `/run/secrets`.

The managed opencode.json, AGENTS.md, agents directory, and shared plugin are
read-only. The enclosing configuration directory is writable for OpenCode's
own runtime metadata such as service.json, isolated in the terminal home.
Only `openai/*` needs a sign-in: a human can use `opencode auth login` (choose OpenAI, then ChatGPT);
`--standalone` is optional. Authentication is a human task; never read/export
credentials or attempt interactive sign-in autonomously.
