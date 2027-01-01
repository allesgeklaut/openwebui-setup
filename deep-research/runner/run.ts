import { appendFile, mkdir, readFile } from "node:fs/promises";
import { createInterface } from "node:readline/promises";
import * as path from "node:path";
import { fileURLToPath } from "node:url";
import { OpenCode } from "@opencode/sdk";

const RUNNER_DIR = path.dirname(fileURLToPath(import.meta.url));
const AGENT_ID = "deep-researcher";
const REPORT_JSON = "report.json";
const DEFAULT_DEADLINE_SECONDS = 1200;

const USAGE = `Usage:
  bun run run.ts --question "<question>" --run-dir <path> [--deadline <seconds>]
                 [--events-log <path>]
  bun run run.ts --help

Options:
  --question <text>     research question (required, non-empty)
  --run-dir <path>      output directory (required; created if missing; the
                        agent writes report.json there)
  --deadline <seconds>  overall deadline (default: ${DEFAULT_DEADLINE_SECONDS})
  --events-log <path>   append every SDK event as JSONL (diagnostics)
  --help                show this help

One full multi-step research turn per invocation: no early exit; the runner
waits for session.execution.succeeded/failed/interrupted. After each turn it
prints one JSON summary line (ok, searches, pages, shell_calls, report_json,
session, elapsed_ms) and then reads stdin. Each stdin line is a
JSON {"text": "..."} repair message re-prompted to the same session; EOF ends
the run cleanly. A manual TTY run exits after the first turn. Counts derive
from the events stream (session.tool.input.started), not the agent's own
stats. The orchestrator owns the full report contract; this process only
checks that report.json exists and parses.

Exit codes:
  0 success
  2 usage or input error
  3 turn failure or invalid/missing report
  4 deadline exceeded`;

type Cli = {
  readonly question?: string;
  readonly runDir?: string;
  readonly eventsLog?: string;
  readonly deadlineSeconds: number;
  readonly help: boolean;
};

type Finish =
  | { readonly status: "succeeded" }
  | { readonly status: "failed"; readonly message: string }
  | { readonly status: "interrupted" }
  | { readonly status: "error"; readonly message: string };

function describe(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

function fail(code: number, message: string): never {
  process.stderr.write(`${message}\n`);
  process.exit(code);
}

function usageError(message: string): never {
  fail(2, `error: ${message}\n\n${USAGE}`);
}

function parseArgs(argv: string[]): Cli {
  let question: string | undefined;
  let runDir: string | undefined;
  let eventsLog: string | undefined;
  let deadlineSeconds = DEFAULT_DEADLINE_SECONDS;
  let help = false;

  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    switch (arg) {
      case "--question": {
        const value = argv[index + 1];
        if (value === undefined || value.startsWith("--")) usageError("--question requires a non-empty string");
        question = value;
        index += 1;
        break;
      }
      case "--run-dir": {
        const value = argv[index + 1];
        if (value === undefined || value.startsWith("--")) usageError("--run-dir requires a path");
        runDir = value;
        index += 1;
        break;
      }
      case "--deadline": {
        const value = argv[index + 1];
        if (value === undefined || value.startsWith("--")) usageError("--deadline requires seconds");
        deadlineSeconds = Number(value);
        if (!Number.isFinite(deadlineSeconds) || deadlineSeconds <= 0) {
          usageError("--deadline must be a positive number of seconds");
        }
        index += 1;
        break;
      }
      case "--events-log": {
        const value = argv[index + 1];
        if (value === undefined || value.startsWith("--")) usageError("--events-log requires a path");
        eventsLog = value;
        index += 1;
        break;
      }
      case "--help":
        help = true;
        break;
      default:
        usageError(`unknown argument: ${arg}`);
    }
  }

  if (!help) {
    if (question === undefined || question.trim() === "") usageError("--question is required (non-empty)");
    if (runDir === undefined) usageError("--run-dir is required");
  }
  return { question, runDir, eventsLog, deadlineSeconds, help };
}

// Cheap per-turn sanity only: the orchestrator owns the full report contract.
// Returns undefined when report.json exists and parses, else the rejection
// message (which goes into the summary line before exiting 3).
async function reportError(reportPath: string): Promise<string | undefined> {
  let text: string;
  try {
    text = await readFile(reportPath, "utf8");
  } catch {
    return `report.json missing at ${reportPath}`;
  }
  try {
    JSON.parse(text);
    return undefined;
  } catch (error) {
    return `report.json at ${reportPath} is not valid JSON: ${describe(error)}`;
  }
}

async function run(cli: Cli, startedAt: number): Promise<number> {
  const runDir = path.resolve(cli.runDir as string);
  const eventsLogPath = cli.eventsLog === undefined ? undefined : path.resolve(cli.eventsLog);
  const reportJsonPath = path.join(runDir, REPORT_JSON);

  try {
    await mkdir(runDir, { recursive: true });
  } catch (error) {
    fail(2, `error: cannot create run directory ${runDir}: ${describe(error)}`);
  }

  // Absolute path on purpose: the agent writes report.json at exactly this
  // location inside the run directory.
  const prompt = [
    `Research question: ${cli.question as string}`,
    ``,
    `Write report.json to exactly: ${reportJsonPath}`,
    ``,
    `Follow your system contract. When the report file is written, reply only: REPORT DONE`,
  ].join("\n");

  const abort = new AbortController();
  let expired = false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      expired = true;
      abort.abort();
      reject(new Error("deadline"));
    }, cli.deadlineSeconds * 1000);
  });

  try {
    await using opencode = await Promise.race([
      OpenCode.create({
        // Isolation: project-config discovery is off and only the runner's
        // own opencode.json loads explicitly. Discovery would otherwise walk
        // up to the repo root and load the host's /opt/stacks/opencode.json -
        // its MCP servers and plugins then run inside this process. The XDG
        // homes set by the orchestrator keep the global config and all
        // data/state/cache paths private as well.
        config: {
          project: false,
          file: path.join(RUNNER_DIR, "opencode.json"),
        },
      }),
      deadline,
    ]);

    let sessionID: string | undefined;
    // Counts derive from the events stream (session.tool.input.started names),
    // not the agent's self-reported stats in report.json.
    let searches = 0;
    let pages = 0;
    let shellCalls = 0;

    let resolveConnected!: () => void;
    const connected = new Promise<void>((resolve) => {
      resolveConnected = resolve;
    });

    // One completion promise per agent turn: repair rounds await a fresh
    // completion each, so the resolver is re-armed before every prompt.
    let resolveFinished: ((finish: Finish) => void) | undefined;
    const nextFinish = (): Promise<Finish> =>
      new Promise<Finish>((resolve) => {
        resolveFinished = resolve;
      });
    const initialFinish = nextFinish();

    // The event stream has no replay, so connect before prompting; otherwise
    // the first search and execution events could be missed. Unfiltered when
    // logging: the JSONL log is how the port pins real event shapes.
    const eventStream = opencode.events.subscribe(
      eventsLogPath === undefined
        ? {
            types: [
              "session.tool.input.started",
              "session.tool.success",
              "session.execution.succeeded",
              "session.execution.failed",
              "session.execution.interrupted",
            ],
            signal: abort.signal,
          }
        : { signal: abort.signal },
    );

    void (async () => {
      try {
        for await (const event of eventStream) {
          if (eventsLogPath !== undefined) {
            await appendFile(eventsLogPath, `${JSON.stringify(event)}\n`);
          }
          if (event.type === "server.connected") {
            resolveConnected();
            continue;
          }
          if (sessionID === undefined) continue;
          switch (event.type) {
            case "session.tool.input.started":
              if (event.data.sessionID !== sessionID) break;
              if (event.data.name === "websearch") searches += 1;
              else if (event.data.name === "shell") shellCalls += 1;
              break;
            // Pages are fetched inside `execute` scripts, which list their calls.
            case "session.tool.success":
              if (event.data.sessionID !== sessionID) break;
              pages += ((event.data.metadata?.toolCalls ?? []) as { tool?: string }[]).filter((call) => call.tool === "fetch").length;
              break;
            case "session.execution.succeeded":
              if (event.data.sessionID === sessionID) resolveFinished?.({ status: "succeeded" });
              break;
            case "session.execution.failed":
              if (event.data.sessionID === sessionID) {
                resolveFinished?.({ status: "failed", message: event.data.error.message });
              }
              break;
            case "session.execution.interrupted":
              if (event.data.sessionID === sessionID) resolveFinished?.({ status: "interrupted" });
              break;
          }
        }
        resolveFinished?.({ status: "error", message: "event stream ended" });
      } catch (error) {
        if (!abort.signal.aborted) {
          resolveFinished?.({ status: "error", message: describe(error) });
        }
      }
    })();

    const ready = await Promise.race([
      connected.then(() => "connected" as const),
      initialFinish,
      deadline,
    ]);
    if (ready !== "connected") {
      if (expired) fail(4, `deadline exceeded after ${cli.deadlineSeconds}s`);
      const detail =
        ready.status === "failed" || ready.status === "error" ? `: ${ready.message}` : "";
      process.stderr.write(`event stream failed before connecting${detail}\n`);
      return 3;
    }

    const session = await Promise.race([
      opencode.sessions.create({
        agent: AGENT_ID,
        location: { directory: RUNNER_DIR },
        // The run directory lies outside the runner's own directory.
        permissions: [{ action: "external_directory", resource: `${runDir}/*`, effect: "allow" }],
      }),
      deadline,
    ]);
    sessionID = session.id;

    // The prompt returns once the inbox item is admitted; the run continues in
    // the background, so completion comes from the execution event above. No
    // early exit: the whole point is one FULL multi-step turn.
    await Promise.race([
      opencode.sessions.prompt({ sessionID: session.id, text: prompt }, { signal: abort.signal }),
      deadline,
    ]);

    const finish = await Promise.race([initialFinish, deadline]);
    if (expired) fail(4, `deadline exceeded after ${cli.deadlineSeconds}s`);

    const printTurn = (ok: boolean, error?: string) => {
      process.stdout.write(
        `${JSON.stringify({
          ok,
          ...(error === undefined ? {} : { error }),
          searches,
          pages,
          shell_calls: shellCalls,
          report_json: reportJsonPath,
          session: sessionID!,
          elapsed_ms: Date.now() - startedAt,
        })}\n`,
      );
    };

    if (finish.status !== "succeeded") {
      const detail = finish.status === "failed" || finish.status === "error" ? finish.message : finish.status;
      printTurn(false, `agent run did not complete (${detail})`);
      process.stderr.write(`agent run did not complete (${finish.status})${finish.status === "failed" || finish.status === "error" ? `: ${finish.message}` : ""}\n`);
      return 3;
    }

    // Cheap per-turn sanity: report.json must exist and parse.
    const problem = await reportError(reportJsonPath);
    if (problem !== undefined) {
      printTurn(false, problem);
      process.stderr.write(`${problem}\n`);
      return 3;
    }

    printTurn(true);

    // A manual invocation has no orchestrator driving repairs over stdin:
    // exit after the first turn. Piped stdin (the orchestrator) speaks the
    // repair protocol below.
    if (process.stdin.isTTY) return 0;

    // Turn protocol: each stdin line is a JSON repair message re-prompted to
    // the same in-process session; EOF ends the run cleanly. The
    // orchestrator validates between turns and owns repair policy.
    const lines = createInterface({ input: process.stdin });
    try {
      for await (const line of lines) {
        const text = line.trim();
        if (!text) continue;
        let message: unknown;
        try {
          message = (JSON.parse(text) as { text?: unknown }).text;
        } catch {
          message = undefined;
        }
        if (typeof message !== "string" || message === "") continue;
        // Arm the completion resolver before prompting: a turn that ends
        // before the prompt call resolves must still settle this promise.
        const repairedFinish = nextFinish();
        await Promise.race([
          opencode.sessions.prompt({ sessionID: sessionID!, text: message }, { signal: abort.signal }),
          deadline,
        ]);
        const repaired = await Promise.race([repairedFinish, deadline]);
        if (expired) fail(4, `deadline exceeded after ${cli.deadlineSeconds}s`);
        if (repaired.status !== "succeeded") {
          const detail =
            repaired.status === "failed" || repaired.status === "error" ? repaired.message : repaired.status;
          printTurn(false, `agent turn did not complete (${detail})`);
          process.stderr.write(`agent turn did not complete (${repaired.status})${repaired.status === "failed" || repaired.status === "error" ? `: ${repaired.message}` : ""}\n`);
          return 3;
        }
        const repairedProblem = await reportError(reportJsonPath);
        if (repairedProblem !== undefined) {
          printTurn(false, repairedProblem);
          process.stderr.write(`${repairedProblem}\n`);
          return 3;
        }
        printTurn(true);
      }
    } finally {
      lines.close();
    }
    return 0;
  } catch (error) {
    if (expired) fail(4, `deadline exceeded after ${cli.deadlineSeconds}s`);
    process.stderr.write(`agent run failed: ${describe(error)}\n`);
    return 3;
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

const cli = parseArgs(process.argv.slice(2));
if (cli.help) {
  process.stdout.write(`${USAGE}\n`);
  process.exit(0);
}
process.exit(await run(cli, Date.now()));
