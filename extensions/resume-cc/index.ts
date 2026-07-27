import { execFile } from "node:child_process";
import { closeSync, existsSync, openSync, readSync, readdirSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { basename, dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import type { ExtensionAPI } from "@oh-my-pi/pi-coding-agent";

const execFileAsync = promisify(execFile);
const CLAUDE_SESSION_RE = /^[0-9a-f]{8}-[0-9a-f-]{27}\.jsonl$/i;
const MAX_PICKER_SESSIONS = 30;
const SESSION_PREVIEW_BYTES = 256 * 1024;
const CONVERTER_PATH = resolve(dirname(fileURLToPath(import.meta.url)), "../../lib/claude2omp.py");

interface ClaudeSession {
  path: string;
  id: string;
  cwd: string;
  title: string;
  mtimeMs: number;
}

interface ImportResult {
  path: string;
  session_id: string;
  records: number;
  cwd: string;
  reused: boolean;
}

interface ImportParams {
  session: string;
  cwd?: string;
  model?: string;
  title?: string;
}


function walkJsonl(root: string, out: string[]): void {
  if (!existsSync(root)) return;
  for (const entry of readdirSync(root, { withFileTypes: true })) {
    const path = join(root, entry.name);
    if (entry.isDirectory()) {
      walkJsonl(path, out);
    } else if (entry.isFile() && CLAUDE_SESSION_RE.test(entry.name)) {
      out.push(path);
    }
  }
}

function textFromContent(content: unknown): string {
  if (typeof content === "string") return content;
  if (!Array.isArray(content)) return "";
  return content
    .filter((part): part is Record<string, unknown> => Boolean(part) && typeof part === "object")
    .filter((part) => part.type === "text" && typeof part.text === "string")
    .map((part) => part.text as string)
    .join("\n");
}

/** Compact a cwd for display: replace $HOME with ~ and drop intermediate path
 *  segments, keeping only the first and last components. Mirrors omp's own
 *  session picker path shortening. */
function shortenCwd(cwd: string): string {
  const home = homedir();
  const rel = cwd.startsWith(home) ? `~${cwd.slice(home.length)}` : cwd;
  const parts = rel.split("/").filter(Boolean);
  if (parts.length <= 3) return rel;
  return `${parts[0]}/…/${parts[parts.length - 1]}`;
}

/** Format a timestamp as YYYY/MM/DD HH:mm in 24-hour local time. The compact
 *  form keeps the picker label short while staying unambiguous and sortable. */
function formatTime(ms: number): string {
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}/${pad(d.getMonth() + 1)}/${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function inspectClaudeSession(path: string): ClaudeSession {
  let cwd = "";
  let title = "";
  try {
    const fd = openSync(path, "r");
    const preview = Buffer.allocUnsafe(Math.min(statSync(path).size, SESSION_PREVIEW_BYTES));
    const bytesRead = readSync(fd, preview, 0, preview.length, 0);
    closeSync(fd);
    for (const line of preview.subarray(0, bytesRead).toString("utf8").split("\n")) {
      if (!line.trim()) continue;
      const row = JSON.parse(line) as Record<string, unknown>;
      if (!cwd && typeof row.cwd === "string") cwd = row.cwd;
      if (typeof row.customTitle === "string" && row.customTitle.trim()) {
        title = row.customTitle.trim();
      }
      if (!title && row.type === "user" && row.message && typeof row.message === "object") {
        const message = row.message as Record<string, unknown>;
        const text = textFromContent(message.content).trim();
        if (text) title = text.replace(/\s+/g, " ").slice(0, 80);
      }
    }
  } catch {
    // Keep fallback metadata; the converter will return the actionable parse error.
  }
  return {
    path,
    id: basename(path, ".jsonl"),
    cwd: cwd || "(unknown cwd)",
    title: title || "Untitled Claude Code session",
    mtimeMs: statSync(path).mtimeMs,
  };
}


function resolveSessionCandidates(spec: string): ClaudeSession[] {
  const trimmed = spec.trim();
  if (trimmed) {
    const direct = isAbsolute(trimmed) ? trimmed : resolve(trimmed);
    if (existsSync(direct) && statSync(direct).isFile()) {
      return [inspectClaudeSession(direct)];
    }
  }
  const paths: string[] = [];
  walkJsonl(join(homedir(), ".claude", "projects"), paths);
  const sessions = paths
    .filter((path) => {
      if (!trimmed || trimmed.toLowerCase() === "cc") return true;
      const needle = trimmed.toLowerCase().replace(/\.jsonl$/, "");
      return basename(path, ".jsonl").toLowerCase().startsWith(needle) || path.toLowerCase().includes(needle);
    })
    .map(inspectClaudeSession)
    .sort((a, b) => b.mtimeMs - a.mtimeMs);
  return sessions;
}


function parseImportParams(value: unknown): ImportParams {
  if (!value || typeof value !== "object") throw new Error("invalid import parameters");
  const input = value as Record<string, unknown>;
  if (typeof input.session !== "string") throw new Error("session must be a string");
  for (const key of ["cwd", "model", "title"] as const) {
    if (input[key] !== undefined && typeof input[key] !== "string") {
      throw new Error(`${key} must be a string`);
    }
  }
  return {
    session: input.session,
    cwd: input.cwd as string | undefined,
    model: input.model as string | undefined,
    title: input.title as string | undefined,
  };
}

async function runConverter(
  sessionPath: string,
  options: { cwd?: string; model?: string; title?: string },
): Promise<ImportResult> {
  const args = [CONVERTER_PATH, sessionPath, "--install", "--json"];
  if (options.cwd) args.push("--cwd", options.cwd);
  if (options.model) args.push("--model", options.model);
  if (options.title) args.push("--title", options.title);

  const { stdout, stderr } = await execFileAsync(process.env.PYTHON || "python3", args, {
    maxBuffer: 16 * 1024 * 1024,
  });
  const line = stdout
    .split("\n")
    .map((value) => value.trim())
    .filter(Boolean)
    .at(-1);
  if (!line) throw new Error(stderr.trim() || "converter produced no result");
  return JSON.parse(line) as ImportResult;
}

export default function resumeFromClaude(pi: ExtensionAPI): void {
  const { Type } = pi.typebox;


  pi.registerTool({
    name: "import_claude_session",
    label: "Import Claude Code Session",
    description:
      "Convert a Claude Code JSONL session into omp's native JSONL format and install it into the matching omp session directory.",
    approval: "write",
    parameters: Type.Object({
      session: Type.String({ description: "Claude session UUID prefix or absolute JSONL path" }),
      cwd: Type.Optional(Type.String({ description: "Override the imported session cwd" })),
      model: Type.Optional(Type.String({ description: "omp model ref recorded in imported assistant messages" })),
      title: Type.Optional(Type.String({ description: "Override the imported session title" })),
    }),
    async execute(_toolCallId, params, _signal, _onUpdate, ctx) {
      const input = parseImportParams(params);
      const candidates = resolveSessionCandidates(input.session);
      if (candidates.length !== 1) {
        const reason = candidates.length === 0 ? "No matching Claude session" : "Ambiguous Claude session prefix";
        return {
          content: [{ type: "text", text: `${reason}: ${input.session}` }],
          details: { matches: candidates.slice(0, 10) },
          isError: true,
        };
      }
      try {
        const currentModel = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : undefined;
        const result = await runConverter(candidates[0].path, {
          cwd: input.cwd,
          model: input.model || currentModel,
          title: input.title,
        });
        return {
          content: [
            {
              type: "text",
              text: `${result.reused ? "Reused" : "Imported"} Claude session ${candidates[0].id} at ${result.path}. Resume with /resume ${result.session_id.slice(0, 8)}.`,
            },
          ],
          details: result,
        };
      } catch (error) {
        return {
          content: [{ type: "text", text: error instanceof Error ? error.message : String(error) }],
          details: {},
          isError: true,
        };
      }
    },
  });

  pi.registerCommand("resume-cc", {
    description: "Import a Claude Code session and prepare omp's native /resume command",
    handler: async (args, ctx) => {
      let candidates = resolveSessionCandidates(args);
      if (candidates.length === 0) {
        ctx.ui.notify(`No Claude Code session matches: ${args.trim() || "(none found)"}`, "error");
        return;
      }

      let selected: ClaudeSession;
      if (candidates.length === 1) {
        selected = candidates[0];
      } else {
        candidates = candidates.slice(0, MAX_PICKER_SESSIONS);
        const labels = candidates.map((session) => {
          const title = session.title || session.id.slice(0, 8);
          return `${title} · ${shortenCwd(session.cwd)} · ${session.id.slice(0, 8)} · ${formatTime(session.mtimeMs)}`;
        });
        const picked = await ctx.ui.select("Resume Claude Code session", labels);
        if (picked === undefined) return;
        selected = candidates[labels.indexOf(picked)];
      }

      ctx.ui.notify(`Looking up Claude Code session ${selected.id.slice(0, 8)}…`, "info");
      try {
        const model = ctx.model ? `${ctx.model.provider}/${ctx.model.id}` : undefined;
        const result = await runConverter(selected.path, { model });
        ctx.ui.setEditorText(`/resume ${result.session_id}`);
        ctx.ui.notify(
          result.reused
            ? `Reusing existing import ${result.session_id.slice(0, 8)}. Press Enter to resume natively.`
            : `Imported ${result.records} records. Press Enter to resume natively.`,
          "info",
        );
      } catch (error) {
        ctx.ui.notify(error instanceof Error ? error.message : String(error), "error");
      }
    },
  });

}
