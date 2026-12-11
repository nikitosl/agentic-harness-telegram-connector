// Subscription limits of Claude Code, Codex and OpenCode, copied from the Agentic Harness UI
// (src/utils/subscription-limits.ts, SUBSCRIPTION_LIMITS_SCRIPT). It prints only percentages, reset
// times and error codes; credentials stay inside it and are never refreshed.
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import { homedir } from "node:os";

class LimitError extends Error {}
const TIMEOUT_MS = 10000;

function objectAfterKey(text, key) {
  const start = text.indexOf("{", text.indexOf('"' + key + '"'));
  let depth = 0;
  let inString = false;
  for (let i = start; start >= 0 && i < text.length; i += 1) {
    const c = text[i];
    if (inString) {
      if (c === "\\") i += 1;
      else if (c === '"') inString = false;
    } else if (c === '"') inString = true;
    else if (c === "{") depth += 1;
    else if (c === "}" && (depth -= 1) === 0) return JSON.parse(text.slice(start, i + 1));
  }
  throw new LimitError("not_signed_in");
}

function claudeCredentials() {
  const file = homedir() + "/.claude/.credentials.json";
  let text;
  try {
    text = existsSync(file)
      ? readFileSync(file, "utf8")
      : execFileSync("security", ["find-generic-password", "-s", "Claude Code-credentials", "-w"], {
          encoding: "utf8",
          stdio: ["ignore", "pipe", "ignore"],
        }).trim();
  } catch {
    throw new LimitError("not_signed_in");
  }
  // The macOS Keychain may return the value hex-encoded, with a control byte
  // in place of the opening brace, so only the OAuth object is parsed.
  if (/^[0-9a-f]+$/i.test(text)) text = Buffer.from(text, "hex").toString("utf8");
  return objectAfterKey(text, "claudeAiOauth");
}

async function getJson(url, headers) {
  let response;
  try {
    response = await fetch(url, { headers, signal: AbortSignal.timeout(TIMEOUT_MS) });
  } catch {
    throw new LimitError("network");
  }
  if (response.status === 401 || response.status === 403) throw new LimitError("expired");
  if (response.status === 429) throw new LimitError("rate_limited");
  if (!response.ok) throw new LimitError("http_error");
  return response.json();
}

async function claude() {
  const creds = claudeCredentials();
  if (!creds.accessToken) throw new LimitError("not_signed_in");
  if (creds.expiresAt && creds.expiresAt < Date.now()) throw new LimitError("expired");
  const usage = await getJson("https://api.anthropic.com/api/oauth/usage", {
    Authorization: "Bearer " + creds.accessToken,
    "anthropic-beta": "oauth-2025-04-20",
  });
  const windows = [
    ["five_hour", usage.five_hour],
    ["weekly_all_models", usage.seven_day],
  ]
    .filter(([, w]) => w && typeof w.utilization === "number")
    .map(([kind, w]) => ({ kind, usedPercent: w.utilization, resetsAt: Date.parse(w.resets_at) }));
  return { id: "claude", plan: creds.subscriptionType ?? null, windows };
}

async function codex() {
  let tokens;
  try {
    tokens = JSON.parse(readFileSync(homedir() + "/.codex/auth.json", "utf8")).tokens;
  } catch {
    throw new LimitError("not_signed_in");
  }
  if (!tokens?.access_token) throw new LimitError("not_signed_in");
  const usage = await getJson("https://chatgpt.com/backend-api/wham/usage", {
    Authorization: "Bearer " + tokens.access_token,
    "ChatGPT-Account-Id": tokens.account_id ?? "",
    "User-Agent": "codex-cli",
  });
  const kinds = { 18000: "five_hour", 604800: "weekly" };
  const windows = [usage.rate_limit?.primary_window, usage.rate_limit?.secondary_window]
    .filter((w) => w && kinds[w.limit_window_seconds] && typeof w.used_percent === "number")
    .map((w) => ({ kind: kinds[w.limit_window_seconds], usedPercent: w.used_percent, resetsAt: w.reset_at * 1000 }));
  return { id: "codex", plan: usage.plan_type ?? null, windows };
}

// Strings are matched first and kept, so comment markers and commas inside
// them survive. Comments go before trailing commas: "a, // x\n}".
const keepStrings = (pattern) => (text) =>
  text.replace(new RegExp('("(?:\\\\.|[^"\\\\])*")|' + pattern, "g"), (match, string) => string ?? "");

function readJsonc(file) {
  const withoutComments = keepStrings("//[^\\n]*|/\\*[\\s\\S]*?\\*/");
  const withoutTrailingCommas = keepStrings(",(?=\\s*[}\\]])");
  return JSON.parse(withoutTrailingCommas(withoutComments(readFileSync(file, "utf8"))));
}

function opencodeConfig() {
  const dir = homedir() + "/.config/opencode/";
  for (const name of ["opencode.jsonc", "opencode.json"]) {
    if (existsSync(dir + name)) {
      try {
        return readJsonc(dir + name);
      } catch {
        throw new LimitError("unavailable");
      }
    }
  }
  throw new LimitError("no_key");
}

// Bifrost reset durations; a month is 30 days.
const DURATION_SECONDS = { s: 1, m: 60, h: 3600, d: 86400, w: 604800, M: 2592000, Q: 7776000, Y: 31536000 };

function bifrostWindows(limit, now) {
  return ["request", "token"].flatMap((unit) => {
    const max = limit?.[unit + "_max_limit"];
    const duration = /^(\d+)([smhdwMQY])$/.exec(limit?.[unit + "_reset_duration"] ?? "");
    if (!max || !duration) return [];
    const period = Number(duration[1]) * DURATION_SECONDS[duration[2]];
    const resetsAt = Date.parse(limit[unit + "_last_reset"]) + period * 1000;
    // Bifrost resets a counter on the first request after its window ends.
    const ended = !(resetsAt > now);
    return [{
      kind: unit + "s",
      period,
      usedPercent: ended ? 0 : (100 * (limit[unit + "_current_usage"] ?? 0)) / max,
      resetsAt: ended ? now + period * 1000 : resetsAt,
    }];
  });
}

async function opencode() {
  const config = opencodeConfig();
  // "<opencode provider>/<bifrost provider>/<model>"
  const [providerId, upstream, ...model] = String(config.model ?? "").split("/");
  const options = config.provider?.[providerId]?.options ?? {};
  const env = /^\{env:(\w+)\}$/.exec(options.apiKey ?? "");
  const key = env ? process.env[env[1]] : options.apiKey;
  if (!key || !options.baseURL) throw new LimitError("no_key");
  const quota = await getJson(
    options.baseURL.replace(/\/v1\/?$/, "") + "/api/governance/virtual-keys/quota",
    { "x-bf-vk": key },
  );
  const modelName = model.join("/");
  const now = Date.now();
  const windows = [
    quota.rate_limit,
    quota.model_configs?.find((c) => c.model_name === modelName && (!c.provider || c.provider === upstream))?.rate_limit,
    quota.provider_configs?.find((c) => c.provider === upstream)?.rate_limit,
  ].flatMap((limit) => bifrostWindows(limit, now));
  return { id: "opencode", plan: "bifrost", windows };
}

const settle = (id, load) =>
  load().catch((error) => ({ id, error: error instanceof LimitError ? error.message : "unavailable" }));

const providers = await Promise.all([
  settle("claude", claude),
  settle("codex", codex),
  settle("opencode", opencode),
]);
console.log(JSON.stringify({ providers }));
