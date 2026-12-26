import { spawn, spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import net from "node:net";
import path from "node:path";
import { fileURLToPath } from "node:url";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const model = process.env.OLLAMA_MODEL || "qwen3.5:9b";
const ollamaUrl = (process.env.OLLAMA_BASE_URL || "http://127.0.0.1:11434").replace(/\/$/, "");
const aiHost = process.env.AI_SERVICE_HOST || "127.0.0.1";
const aiPort = Number(process.env.AI_SERVICE_PORT || 8000);
const expressPort = Number(process.env.PORT || 3001);
const connectHost = aiHost === "0.0.0.0" ? "127.0.0.1" : aiHost;
const aiUrl = `http://${connectHost}:${aiPort}`;
const apiUrl = `http://127.0.0.1:${expressPort}`;
const children = [];
let shuttingDown = false;
let startupComplete = false;
let shutdownPromise;

function log(message) {
  console.log(`[PersonaAI] ${message}`);
}

async function getJson(url, timeoutMs = 1500) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(url, { signal: controller.signal });
    const text = await response.text();
    let data;
    try {
      data = JSON.parse(text);
    } catch {
      data = undefined;
    }
    return { response, data, text };
  } finally {
    clearTimeout(timeout);
  }
}

function isPortOpen(host, port) {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host, port });
    const finish = (open) => {
      socket.destroy();
      resolve(open);
    };
    socket.setTimeout(500, () => finish(false));
    socket.once("connect", () => finish(true));
    socket.once("error", () => finish(false));
  });
}

function modelIsPresent(data) {
  return Array.isArray(data?.models) && data.models.some(
    (item) => item === model || item?.name === model || item?.model === model,
  );
}

function isHealthyAiService(data) {
  return data?.service === "ai-service"
    && data?.ok === true
    && (data?.status === "healthy" || data?.status === "degraded");
}

async function checkOllama() {
  log(`Checking Ollama at ${ollamaUrl}...`);
  let result;
  try {
    result = await getJson(`${ollamaUrl}/api/tags`, 3000);
  } catch {
    log(
      `WARNING: Ollama is not reachable at ${ollamaUrl}. Launching PersonaAI in degraded/setup mode; open Settings → Model Manager once Ollama is running.`,
    );
    return { available: false, models: [] };
  }

  if (!result.response.ok || !Array.isArray(result.data?.models)) {
    log(`WARNING: Ollama responded at ${ollamaUrl}, but its model list could not be read. Continuing in degraded mode.`);
    return { available: false, models: [] };
  }

  const installedNames = result.data.models
    .map((item) => (typeof item === "string" ? item : item?.name || item?.model))
    .filter(Boolean);

  if (installedNames.length === 0) {
    log("WARNING: Ollama is running, but no models are installed yet. Open Settings → Model Manager to choose and download one.");
    return { available: true, models: [] };
  }

  if (!modelIsPresent(result.data)) {
    log(
      `Ollama is running with ${installedNames.length} installed model(s): ${installedNames.join(", ")}. Default model "${model}" is not installed — PersonaAI will keep any saved selection and let you choose in Settings → Model Manager.`,
    );
  } else {
    log(`Ollama is ready; default model "${model}" is available (${installedNames.length} installed).`);
  }
  return { available: true, models: installedNames };
}

async function probeFastApi() {
  try {
    const result = await getJson(`${aiUrl}/api/health`);
    if (result.response.ok && result.data?.service === "ai-service") {
      return { kind: "service", ready: isHealthyAiService(result.data), result };
    }
    return { kind: "occupied", result };
  } catch {
    return await isPortOpen(connectHost, aiPort)
      ? { kind: "occupied" }
      : { kind: "absent" };
  }
}

async function probeExpress() {
  try {
    const rootResult = await getJson(apiUrl);
    if (!rootResult.response.ok || rootResult.text !== "Hii I am Root route") {
      return { kind: "occupied", result: rootResult };
    }
    const health = await getJson(`${apiUrl}/api/health`);
    return {
      kind: "service",
      ready: health.response.ok && isHealthyAiService(health.data),
      result: health,
    };
  } catch {
    return await isPortOpen("127.0.0.1", expressPort)
      ? { kind: "occupied" }
      : { kind: "absent" };
  }
}

function trackChild(child, label) {
  const record = {
    child,
    label,
    exited: false,
    exitCode: undefined,
    spawnError: undefined,
    closed: new Promise((resolve) => child.once("close", resolve)),
  };
  children.push(record);
  child.once("error", (error) => {
    record.spawnError = error;
    console.error(`[PersonaAI] Could not start ${label}: ${error.message}`);
  });
  child.once("exit", (code, signal) => {
    record.exited = true;
    record.exitCode = code;
    if (shuttingDown) return;
    if (startupComplete && label === "Vite/Electron") {
      log("Renderer workflow exited; shutting down launcher-owned services.");
      process.exitCode = 0;
      void shutdown();
      return;
    }
    console.error(`[PersonaAI] ${label} exited unexpectedly (code ${code ?? "none"}, signal ${signal ?? "none"}).`);
    process.exitCode = code || 1;
    void shutdown();
  });
  return record;
}

function runNpm(args, cwd, label, env) {
  const npmExecPath = process.env.npm_execpath;
  const command = npmExecPath ? process.execPath : (process.platform === "win32" ? "npm.cmd" : "npm");
  const commandArgs = npmExecPath ? [npmExecPath, ...args] : args;
  const child = spawn(command, commandArgs, {
    cwd,
    env,
    stdio: "inherit",
    windowsHide: true,
    shell: !npmExecPath && process.platform === "win32",
    detached: process.platform !== "win32",
  });
  return trackChild(child, label);
}

function runPython(env) {
  const projectPython = path.join(
    root,
    ".venv",
    process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
  );
  const servicePython = path.join(
    root,
    "ai-service",
    ".venv",
    process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
  );
  const command = process.env.PYTHON || (existsSync(projectPython)
    ? projectPython
    : existsSync(servicePython)
      ? servicePython
      : (process.platform === "win32" ? "python" : "python3"));
  const child = spawn(command, ["-m", "app.main"], {
    cwd: path.join(root, "ai-service"),
    env,
    stdio: "inherit",
    windowsHide: true,
    detached: process.platform !== "win32",
  });
  return trackChild(child, "FastAPI");
}

async function waitForReady(record, label, probe, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  let lastError;

  while (Date.now() < deadline) {
    if (record.spawnError) {
      throw new Error(`Could not start ${label}: ${record.spawnError.message}`);
    }
    if (record.exited) {
      throw new Error(`${label} exited before becoming ready (code ${record.exitCode ?? "none"}).`);
    }

    const result = await probe();
    if (result.kind === "occupied") {
      throw new Error(`${label} port is occupied by a service that is not a ready PersonaAI instance.`);
    }
    if (result.kind === "service") {
      if (result.ready) {
        log(`${label} is ready.`);
        return;
      }
      throw new Error(`${label} is responding but its configured Ollama model is not ready.`);
    }
    lastError = result.result?.data?.detail || result.result?.data?.error || result.result?.text;
    await new Promise((resolve) => setTimeout(resolve, 500));
  }

  throw new Error(`${label} did not become ready within ${timeoutMs / 1000}s.${lastError ? ` Last response: ${lastError}` : ""}`);
}

async function stopChild(record) {
  if (record.exited || !record.child.pid) return;

  if (process.platform === "win32") {
    const result = spawnSync("taskkill", ["/PID", String(record.child.pid), "/T", "/F"], {
      encoding: "utf8",
      windowsHide: true,
    });
    if (result.error || result.status !== 0) {
      record.child.kill();
    }
    await Promise.race([
      record.closed,
      new Promise((resolve) => setTimeout(resolve, 1500)),
    ]);
    return;
  }

  try {
    process.kill(-record.child.pid, "SIGTERM");
  } catch {
    record.child.kill("SIGTERM");
  }
  await Promise.race([
    record.closed,
    new Promise((resolve) => setTimeout(resolve, 3000)),
  ]);
  if (!record.exited) {
    try {
      process.kill(-record.child.pid, "SIGKILL");
    } catch {
      record.child.kill("SIGKILL");
    }
  }
}

function shutdown() {
  if (shutdownPromise) return shutdownPromise;
  shuttingDown = true;
  shutdownPromise = (async () => {
    log("Stopping processes started by dev:all...");
    for (const record of [...children].reverse()) {
      await stopChild(record);
    }
    log("Launcher shutdown complete. Ollama was left running.");
  })();
  return shutdownPromise;
}

function installShutdownHandlers() {
  const handleSignal = (signal) => {
    log(`Received ${signal}.`);
    void shutdown();
  };
  process.once("SIGINT", () => handleSignal("Ctrl+C"));
  process.once("SIGTERM", () => handleSignal("SIGTERM"));
  if (process.platform === "win32") {
    process.once("SIGBREAK", () => handleSignal("Ctrl+Break"));
  }
}

async function main() {
  installShutdownHandlers();
  const childEnv = {
    ...process.env,
    AI_SERVICE_HOST: aiHost,
    AI_SERVICE_PORT: String(aiPort),
    AI_SERVICE_URL: aiUrl,
    OLLAMA_BASE_URL: ollamaUrl,
    OLLAMA_MODEL: model,
    PORT: String(expressPort),
    PERSONA_API_URL: apiUrl,
    VITE_API_URL: apiUrl,
  };

  await checkOllama();

  log("Checking FastAPI...");
  const existingAi = await probeFastApi();
  if (existingAi.kind === "service") {
    if (!existingAi.ready) {
      throw new Error("FastAPI is running but not reporting a healthy or degraded ai-service status.");
    }
    log("Using the already-running FastAPI instance.");
  } else if (existingAi.kind === "occupied") {
    throw new Error(`Port ${aiPort} is occupied by an unrecognized service; it was left untouched.`);
  } else {
    log("Starting FastAPI...");
    const aiProcess = runPython(childEnv);
    await waitForReady(aiProcess, "FastAPI", probeFastApi);
  }

  log("Checking Express...");
  const existingExpress = await probeExpress();
  if (existingExpress.kind === "service") {
    if (!existingExpress.ready) {
      throw new Error("Express is running but its FastAPI/Ollama readiness checks are not ready.");
    }
    log("Using the already-running Express instance.");
  } else if (existingExpress.kind === "occupied") {
    throw new Error(`Port ${expressPort} is occupied by an unrecognized service; it was left untouched.`);
  } else {
    log("Starting Express...");
    const expressProcess = runNpm(
      ["--prefix", path.join(root, "server"), "run", "dev"],
      root,
      "Express",
      childEnv,
    );
    await waitForReady(expressProcess, "Express", probeExpress);
  }

  if (await isPortOpen("127.0.0.1", 5173)) {
    throw new Error("Port 5173 is already occupied. Close the existing process before starting the renderer.");
  }

  log("Starting Vite and Electron...");
  const rendererProcess = runNpm(
    ["--prefix", path.join(root, "desktop", "renderer"), "run", "dev"],
    root,
    "Vite/Electron",
    childEnv,
  );
  await waitForReady(rendererProcess, "Vite", async () => {
    try {
      const result = await getJson("http://localhost:5173");
      return { kind: result.response.ok ? "service" : "waiting", ready: result.response.ok };
    } catch {
      return { kind: "waiting" };
    }
  });

  startupComplete = true;
  log("PersonaAI development stack is running. Close the Electron window or press Ctrl+C to stop owned processes.");
  await rendererProcess.closed;
  if (shutdownPromise) await shutdownPromise;
}

main().catch(async (error) => {
  console.error(`[PersonaAI] Startup failed: ${error instanceof Error ? error.message : error}`);
  process.exitCode = 1;
  await shutdown();
});