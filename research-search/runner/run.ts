// web-scout runner: performs exactly ONE websearch or ONE page fetch per
// invocation through the OpenCode SDK embedded host, harvests the tool
// result from the SDK event stream, and prints a single JSON line on stdout.
// Replaces the billed "Web Scout" Mistral Studio agent as the upstream for
// the research-search HTTP service.
import { appendFile } from "node:fs/promises";
import * as dns from "node:dns/promises";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { OpenCode } from "@opencode/sdk";

const RUNNER_DIR = path.dirname(fileURLToPath(import.meta.url));
const AGENT_ID = "web-scout";
const DEFAULT_DEADLINE_SECONDS = 20;
const NO_RESULTS_MARKER = "No search results found. Please try a different query.";

const USAGE = `Usage:
  bun run run.ts --mode search --query "<query>" [--count N] [--deadline seconds] [--events-log <path>]
  bun run run.ts --mode fetch --url <https://...> [--deadline seconds] [--events-log <path>]
  bun run run.ts --help

Options:
  --mode search|fetch   operation mode (required)
  --query <text>        search query (required for search mode)
  --url <url>           URL to fetch (required for fetch mode; SSRF pre-validated)
  --count N             cap search results at N entries (default: all)
  --deadline seconds    overall deadline (default: ${DEFAULT_DEADLINE_SECONDS}; keep under
                        SearXNG's 25s engine timeout — manual tests may pass larger)
  --events-log <path>   append every SDK event as JSONL (diagnostics)
  --help                show this help

Output: exactly one JSON line on stdout; diagnostics go to stderr.

Exit codes:
  0 success
  2 usage or input validation error (incl. SSRF rejection)
  3 tool/agent failure (incl. no_results)
  4 deadline exceeded`;

type Mode = "search" | "fetch";

type Cli = {
  readonly mode?: Mode;
  readonly query?: string;
  readonly url?: string;
  readonly count?: number;
  readonly deadlineSeconds: number;
  readonly eventsLog?: string;
  readonly help: boolean;
};

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function usageError(message: string): never {
  process.stderr.write(`error: ${message}\n\n${USAGE}\n`);
  process.exit(2);
}

function parseArgs(argv: string[]): Cli {
  let mode: Mode | undefined;
  let query: string | undefined;
  let url: string | undefined;
  let count: number | undefined;
  let deadlineSeconds = DEFAULT_DEADLINE_SECONDS;
  let eventsLog: string | undefined;
  let help = false;

  const takeValue = (index: number, flag: string): string => {
    const value = argv[index + 1];
    if (value === undefined || value.startsWith("--")) usageError(`${flag} requires a value`);
    return value;
  };

  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    switch (arg) {
      case "--mode": {
        const value = takeValue(index, "--mode");
        if (value !== "search" && value !== "fetch") usageError(`--mode must be search or fetch, got: ${value}`);
        mode = value;
        index += 1;
        break;
      }
      case "--query":
        query = takeValue(index, "--query");
        index += 1;
        break;
      case "--url":
        url = takeValue(index, "--url");
        index += 1;
        break;
      case "--count": {
        const value = takeValue(index, "--count");
        count = Number(value);
        if (!Number.isInteger(count) || count <= 0) usageError("--count must be a positive integer");
        index += 1;
        break;
      }
      case "--deadline": {
        const value = takeValue(index, "--deadline");
        deadlineSeconds = Number(value);
        if (!Number.isFinite(deadlineSeconds) || deadlineSeconds <= 0) {
          usageError("--deadline must be a positive number of seconds");
        }
        index += 1;
        break;
      }
      case "--events-log":
        eventsLog = takeValue(index, "--events-log");
        index += 1;
        break;
      case "--help":
        help = true;
        break;
      default:
        usageError(`unknown argument: ${arg}`);
    }
  }

  if (help) return { mode, query, url, count, deadlineSeconds, eventsLog, help };
  if (mode === undefined) usageError("--mode is required (search or fetch)");
  if (mode === "search" && (query === undefined || query.trim() === "")) {
    usageError("--mode search requires a non-empty --query");
  }
  if (mode === "fetch" && (url === undefined || url.trim() === "")) {
    usageError("--mode fetch requires --url");
  }
  return { mode, query, url, count, deadlineSeconds, eventsLog, help };
}

// ---------------------------------------------------------------------------
// SSRF pre-validation (fetch mode only, before any session is created).
// Fail closed: unresolvable hostnames are rejected too.
// ---------------------------------------------------------------------------

const BLOCKED_HOSTNAMES = new Set([
  "research-search",
  "searxng",
  "open-webui",
  "open-terminal",
  "tika",
  "mcpo",
  "litellm",
  "runpod-bridge",
  "comfyui-mcp",
  "audiobookshelf-mcp",
  "searxng-valkey",
  "cloudflared",
]);

const BLOCKED_HOSTNAME_SUFFIXES = [".local", ".internal", ".lan", ".home"];

function ipv4ToLong(ip: string): number {
  const parts = ip.split(".");
  if (parts.length !== 4) return -1;
  let value = 0;
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part)) return -1;
    const octet = Number(part);
    if (octet > 255) return -1;
    value = value * 256 + octet;
  }
  return value >>> 0;
}

function isBlockedIPv4(ip: string): boolean {
  const value = ipv4ToLong(ip);
  if (value < 0) return true;
  const inRange = (base: number, bits: number): boolean => {
    const mask = bits === 0 ? 0 : (0xffffffff << (32 - bits)) >>> 0;
    return (value & mask) === (base & mask);
  };
  // 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16,
  // 172.16.0.0/12, 192.168.0.0/16
  return (
    inRange(0x00000000, 8) ||
    inRange(0x0a000000, 8) ||
    inRange(0x64400000, 10) ||
    inRange(0x7f000000, 8) ||
    inRange(0xa9fe0000, 16) ||
    inRange(0xac100000, 12) ||
    inRange(0xc0a80000, 16)
  );
}

function isBlockedIPv6(ip: string): boolean {
  const normalized = ip.toLowerCase();
  if (normalized === "::1" || normalized === "0:0:0:0:0:0:0:1") return true; // loopback
  // IPv4-mapped IPv6 (::ffff:a.b.c.d): check the embedded IPv4 address.
  const v4Mapped = /^::ffff:(\d{1,3}(?:\.\d{1,3}){3})$/.exec(normalized);
  if (v4Mapped) return isBlockedIPv4(v4Mapped[1]);
  const firstHextet = Number.parseInt((normalized.split(":")[0] || "0").slice(0, 4).padEnd(4, "0"), 16);
  if (Number.isNaN(firstHextet)) return true;
  // Unique-local fc00::/7 and link-local fe80::/10.
  return (firstHextet & 0xfe00) === 0xfc00 || (firstHextet & 0xffc0) === 0xfe80;
}

async function validateFetchUrl(rawUrl: string): Promise<void> {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    process.stdout.write(`${JSON.stringify({ ok: false, mode: "fetch", error: "url_forbidden", reason: "unparseable URL" })}\n`);
    process.exit(2);
  }
  function reject(reason: string): never {
    process.stdout.write(
      `${JSON.stringify({ ok: false, mode: "fetch", error: "url_forbidden", reason, target: rawUrl })}\n`,
    );
    process.exit(2);
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    reject(`scheme must be http or https, got: ${parsed.protocol}`);
  }
  if (parsed.username !== "" || parsed.password !== "") {
    reject("URL must not contain credentials");
  }
  const hostname = parsed.hostname.toLowerCase().replace(/\.$/, "");
  if (!hostname.includes(".")) reject(`bare hostname not allowed: ${hostname}`);
  for (const suffix of BLOCKED_HOSTNAME_SUFFIXES) {
    if (hostname.endsWith(suffix)) reject(`hostname suffix not allowed: ${hostname}`);
  }
  if (BLOCKED_HOSTNAMES.has(hostname)) reject(`compose-internal service name not allowed: ${hostname}`);

  const addresses = await dns.lookup(hostname, { all: true }).catch(() => undefined);
  if (addresses === undefined) {
    // The sandboxed container cannot resolve public names itself. The egress
    // proxy resolves them and refuses non-public addresses.
    if (process.env.HTTPS_PROXY) return;
    reject(`hostname does not resolve (fail closed): ${hostname}`);
  }
  for (const address of addresses) {
    if (address.family === 4) {
      if (isBlockedIPv4(address.address)) reject(`hostname resolves to a private/reserved IPv4: ${address.address}`);
    } else if (isBlockedIPv6(address.address)) {
      reject(`hostname resolves to a private/reserved IPv6: ${address.address}`);
    }
  }
}

// ---------------------------------------------------------------------------
// Result harvesting
// ---------------------------------------------------------------------------

type SearchResult = {
  url: string;
  title: string;
  content: string;
  published?: string;
};

function contentToText(content: unknown): string {
  if (typeof content === "string") return content;
  if (Array.isArray(content)) {
    return content
      .map((part) => {
        if (typeof part === "string") return part;
        if (typeof part === "object" && part !== null && "text" in part && typeof (part as { text: unknown }).text === "string") {
          return (part as { text: string }).text;
        }
        return "";
      })
      .join("\n");
  }
  return "";
}

// Parse websearch markdown: blocks separated by "## [title](url)" headings,
// an optional "Published: <ISO8601>" line, then the content paragraph.
function parseSearchResults(markdown: string): SearchResult[] {
  const results: SearchResult[] = [];
  const seen = new Set<string>();
  // Greedy URL capture: result URLs can contain parentheses (e.g. Wikipedia
  // "Foo_(bar)" article links), so match to the LAST ")" before line end.
  const headingRe = /^## \[([^\]]*)\]\((.*)\)\s*$/;
  const lines = markdown.split("\n");
  let current: SearchResult | undefined;
  let contentLines: string[] = [];

  const flush = (): void => {
    if (current === undefined) return;
    if (!seen.has(current.url)) {
      seen.add(current.url);
      current.content = contentLines.join("\n").trim();
      results.push(current);
    }
    current = undefined;
    contentLines = [];
  };

  for (const line of lines) {
    const match = headingRe.exec(line.trim());
    if (match) {
      flush();
      current = { url: match[2], title: match[1], content: "" };
      continue;
    }
    if (current === undefined) continue;
    const published = /^Published:\s*(.+)$/.exec(line.trim());
    if (published && current.published === undefined) {
      current.published = published[1].trim();
      continue;
    }
    contentLines.push(line);
  }
  flush();
  return results;
}

// Remove markdown image tags whose URL is a data: URI (including multiline
// base64 payloads); keep everything else verbatim.
function stripDataUris(markdown: string): string {
  return markdown.replace(/!\[[^\]]*\]\(\s*data:[^)\s]*(?:\s[^)]*)?\)/gs, "");
}

// True when the script ran to its end and did fetch something.
function scriptFetched(metadata: unknown): boolean {
  const meta = (metadata ?? {}) as { error?: boolean; toolCalls?: { tool?: string; status?: string }[] };
  return meta.error !== true && (meta.toolCalls ?? []).some((call) => call.tool === "fetch" && call.status === "completed");
}

// ---------------------------------------------------------------------------
// Run
// ---------------------------------------------------------------------------

async function main(): Promise<void> {
  const cli = parseArgs(process.argv.slice(2));
  if (cli.help) {
    process.stdout.write(`${USAGE}\n`);
    process.exit(0);
  }
  const mode = cli.mode as Mode;
  const startedAt = Date.now();

  if (mode === "fetch") {
    await validateFetchUrl(cli.url as string);
  }

  const abort = new AbortController();
  let expired = false;
  let bootMs = 0;
  let toolMs = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      expired = true;
      abort.abort();
      reject(new Error("deadline"));
    }, cli.deadlineSeconds * 1000);
  });

  function emitError(error: string, extra?: Record<string, unknown>, code = 3): never {
    process.stderr.write(`error: ${error}\n`);
    process.stdout.write(
      `${JSON.stringify({ ok: false, mode, error, ...(mode === "search" ? { target: cli.query } : { target: cli.url }), ...extra })}\n`,
    );
    process.exit(code);
  }

  try {
    const tBoot = Date.now();
    // Isolation: project-config discovery is off and only the runner's own
    // opencode.json loads explicitly; the XDG_* homes set by the parent keep
    // global config and all data/state/cache paths under runner/.state/xdg/.
    await using opencode = await Promise.race([
      OpenCode.create({
        config: {
          project: false,
          file: path.join(RUNNER_DIR, "opencode.json"),
        },
      }),
      deadline,
    ]);
    bootMs = Date.now() - tBoot;

    // OpenCode has no fetch tool: the agent fetches with `execute` (Code Mode).
    const targetTool = mode === "search" ? "websearch" : "execute";
    let sessionID: string | undefined;
    // Tool success events carry no tool name, so match the call id against
    // the name from the input-start event.
    const toolNames = new Map<string, string>();

    type Outcome =
      | { readonly kind: "tool"; readonly content: unknown; readonly metadata: unknown; readonly at: number }
      | { readonly kind: "failed"; readonly error: string; readonly detail?: string };
    let resolveDone!: (outcome: Outcome) => void;
    const done = new Promise<Outcome>((resolve) => {
      resolveDone = resolve;
    });

    const eventsLogPath = cli.eventsLog === undefined ? undefined : path.resolve(cli.eventsLog);
    const eventStream = opencode.events.subscribe({ signal: abort.signal });
    void (async () => {
      try {
        for await (const event of eventStream) {
          if (eventsLogPath !== undefined) {
            await appendFile(eventsLogPath, `${JSON.stringify(event)}\n`);
          }
          if (sessionID === undefined) continue;
          const data = (event as { data?: Record<string, unknown> }).data ?? {};
          if (data.sessionID !== sessionID) continue;
          switch (event.type) {
            case "session.tool.input.started":
              toolNames.set(data.id as string, data.name as string);
              break;
            case "session.tool.success":
              // EARLY EXIT: resolve as soon as the target tool succeeds; do
              // not wait for the model's final text turn.
              if (toolNames.get(data.id as string) === targetTool) {
                // A script that threw still counts as a successful call.
                if (mode === "fetch" && !scriptFetched(data.metadata)) {
                  process.stderr.write(`warning: fetch script failed: ${describe(contentToText(data.content))}\n`);
                  break;
                }
                resolveDone({ kind: "tool", content: data.content, metadata: data.metadata, at: Date.now() });
              }
              break;
            case "session.tool.failed":
              // A failed attempt does not end the run: the agent may retry
              // within the deadline. Diagnostics only.
              process.stderr.write(`warning: ${toolNames.get(data.id as string) ?? "tool"} call failed\n`);
              break;
            case "session.execution.succeeded":
              // The turn completed without a successful target tool call
              // (e.g. every attempt failed and the model wrapped up): no
              // retry is coming — fail fast instead of waiting for the
              // deadline.
              resolveDone({ kind: "failed", error: "agent_failed", detail: "turn ended without a successful target tool call" });
              break;
            case "session.execution.failed":
              resolveDone({ kind: "failed", error: "tool_failed", detail: `execution failed: ${describe((data.error as { message?: unknown } | undefined)?.message ?? data.error)}` });
              break;
            case "session.execution.interrupted":
              resolveDone({ kind: "failed", error: "agent_failed", detail: "execution interrupted" });
              break;
          }
        }
        resolveDone({ kind: "failed", error: "event_stream_ended" });
      } catch (error) {
        if (!abort.signal.aborted) {
          resolveDone({ kind: "failed", error: "agent_failed", detail: describe(error) });
        }
      }
    })();

    const session = await Promise.race([
      opencode.sessions.create({ agent: AGENT_ID, location: { directory: RUNNER_DIR } }),
      deadline,
    ]);
    sessionID = session.id;

    const prompt = mode === "search" ? `SEARCH: ${cli.query}` : `FETCH: ${cli.url}`;
    const tTool = Date.now();
    await Promise.race([
      opencode.sessions.prompt({ sessionID: session.id, text: prompt }, { signal: abort.signal }),
      deadline,
    ]);

    const outcome = await Promise.race([done, deadline]);
    if (expired) emitError("deadline", { boot_ms: bootMs, total_ms: Date.now() - startedAt }, 4);

    if (outcome.kind === "failed") {
      emitError(outcome.error, { detail: outcome.detail, boot_ms: bootMs, total_ms: Date.now() - startedAt });
    }

    toolMs = outcome.at - tTool;
    const totalMs = Date.now() - startedAt;
    const metadata = (outcome.metadata ?? {}) as Record<string, unknown>;
    const contentText = contentToText(outcome.content);

    if (mode === "search") {
      const results = parseSearchResults(contentText);
      const capped = cli.count === undefined ? results : results.slice(0, cli.count);
      if (contentText.trim() === NO_RESULTS_MARKER || capped.length === 0) {
        emitError("no_results", { boot_ms: bootMs, tool_ms: toolMs, total_ms: totalMs });
      }
      process.stdout.write(
        `${JSON.stringify({
          ok: true,
          mode,
          target: cli.query,
          provider: metadata.provider,
          results: capped,
          boot_ms: bootMs,
          tool_ms: toolMs,
          total_ms: totalMs,
        })}\n`,
      );
      process.exit(0);
    }

    const stripped = stripDataUris(contentText);
    process.stdout.write(
      `${JSON.stringify({
        ok: true,
        mode,
        target: cli.url,
        content: stripped,
        content_type: metadata.contentType,
        truncated: metadata.truncated === true,
        bytes: stripped.length,
        boot_ms: bootMs,
        tool_ms: toolMs,
        total_ms: totalMs,
      })}\n`,
    );
    process.exit(0);
  } catch (error) {
    if (expired) emitError("deadline", { boot_ms: bootMs, total_ms: Date.now() - startedAt }, 4);
    emitError("agent_failed", { detail: describe(error), boot_ms: bootMs, total_ms: Date.now() - startedAt });
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

await main();
