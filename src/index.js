// Plan Tracker — OpenClaw plugin entry point
// Provides a privacy-safe CLI subcommand for notification delivery.

const PLUGIN = {
  id: "plan-tracker",
  name: "Plan Tracker",
  description:
    "MCP server for long-term plan tracking with milestones, check-ins, and scheduled reminders.",
};

const MAX_STDIN_BYTES = 65536;
const VERSION = require("../openclaw.plugin.json").version;

function validatePayload(data) {
  if (!data || typeof data !== "object")
    throw new Error("payload must be a JSON object");
  if (!data.channel || typeof data.channel !== "string")
    throw new Error("payload.channel is required (string)");
  if (!data.target || typeof data.target !== "string")
    throw new Error("payload.target is required (string)");
  if (!data.message || typeof data.message !== "string")
    throw new Error("payload.message is required (string)");
  if (data.channel.length > 64 || data.target.length > 1024)
    throw new Error("payload channel or target is too long");
  if (/[\u0000-\u001f\u007f]/u.test(data.channel + data.target))
    throw new Error("payload channel or target contains control characters");
  if (
    data.agentId !== undefined &&
    (typeof data.agentId !== "string" ||
      !data.agentId.trim() ||
      !/^[a-z0-9][a-z0-9_-]{0,63}$/iu.test(data.agentId.trim()))
  )
    throw new Error("payload.agentId must be a valid OpenClaw agent ID");
  if (Buffer.byteLength(data.message, "utf8") > 32768)
    throw new Error("payload.message too long (max 32 KiB)");
  if (
    data.idempotencyKey !== undefined &&
    (typeof data.idempotencyKey !== "string" || data.idempotencyKey.length > 128)
  )
    throw new Error("payload.idempotencyKey must be a string up to 128 characters");
}

function readStdin() {
  return new Promise((resolve, reject) => {
    const chunks = [];
    let total = 0;
    let settled = false;
    process.stdin.setEncoding("utf8");
    process.stdin.on("data", (chunk) => {
      if (settled) return;
      total += Buffer.byteLength(chunk, "utf8");
      if (total > MAX_STDIN_BYTES) {
        settled = true;
        process.stdin.pause();
        reject(new Error("stdin payload exceeds 64 KiB limit"));
        return;
      }
      chunks.push(chunk);
    });
    process.stdin.on("end", () => {
      if (!settled) {
        settled = true;
        resolve(chunks.join(""));
      }
    });
    process.stdin.on("error", (error) => {
      if (!settled) {
        settled = true;
        reject(error);
      }
    });
  });
}

function sendParams(payload) {
  return {
    channel: payload.channel,
    to: payload.target,
    message: payload.message,
    agentId: payload.agentId?.trim().toLowerCase() || "main",
    idempotencyKey: payload.idempotencyKey || undefined,
  };
}

async function requestOnce(gateway, params) {
  return gateway.callGatewayFromCli(
    "send", { json: true, timeout: "15000" }, params,
    { progress: false, scopes: ["operator.write"] },
  );
}

async function createGatewayTransport(gateway, config, onReady) {
  const settings = config?.gateway;
  if (!gateway.GatewayClient || !settings || settings.mode === "remote" || settings.tls?.enabled) {
    return { send: (params) => requestOnce(gateway, params), close() {} };
  }

  const auth = gateway.resolveGatewayAuth({ authConfig: settings.auth });
  const field = auth.mode === "password" ? "password" : "token";
  let credential = auth[field];
  if (!credential && settings.auth?.[field] && typeof settings.auth[field] === "object") {
    const secrets = await import("openclaw/plugin-sdk/secret-ref-runtime");
    const values = await secrets.resolveSecretRefValues([settings.auth[field]], { config });
    credential = values.values().next().value;
  }
  if (auth.mode !== "none" && (typeof credential !== "string" || !credential)) {
    return { send: (params) => requestOnce(gateway, params), close() {} };
  }

  const port = Number(process.env.OPENCLAW_GATEWAY_PORT || settings.port || 18789);
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("invalid gateway port");
  let ready = false;
  const waiters = new Set();
  const client = new gateway.GatewayClient({
    url: `ws://127.0.0.1:${port}`,
    [field]: credential,
    role: "operator",
    scopes: ["operator.write"],
    clientName: "cli",
    clientDisplayName: "Plan Tracker",
    mode: "cli",
    sharedStateMode: "read-only",
    onHelloOk() {
      ready = true;
      onReady(true);
      for (const wake of waiters) wake();
    },
    onClose() {
      ready = false;
      onReady(false);
    },
  });
  client.start();

  return {
    async send(params) {
      if (!ready) {
        await new Promise((resolve, reject) => {
          const wake = () => {
            clearTimeout(timer);
            waiters.delete(wake);
            resolve();
          };
          const timer = setTimeout(() => {
            waiters.delete(wake);
            reject(new Error("gateway not ready"));
          }, 8000);
          waiters.add(wake);
        }).catch(() => {});
      }
      // Only use the legacy transport when no request has been submitted on the reused connection.
      if (!ready) return requestOnce(gateway, params);
      return client.request("send", params, { timeoutMs: 15000 });
    },
    async close() {
      if (client.stopAndWait) await client.stopAndWait({ timeoutMs: 1000 });
      else client.stop();
    },
  };
}

function deliveryError(error) {
  const raw = error?.code ?? error?.gatewayCode;
  const allowed = new Set(["INVALID_REQUEST", "FORBIDDEN", "UNAVAILABLE", "NOT_FOUND"]);
  return allowed.has(raw) ? raw : "delivery_failed";
}

async function* readFrames(input) {
  let chunks = [];
  let size = 0;
  let discard = false;
  for await (const raw of input) {
    const chunk = Buffer.isBuffer(raw) ? raw : Buffer.from(raw);
    for (let offset = 0; offset < chunk.length;) {
      const newline = chunk.indexOf(10, offset);
      const end = newline === -1 ? chunk.length : newline;
      if (!discard) {
        size += end - offset;
        if (size <= MAX_STDIN_BYTES) chunks.push(chunk.subarray(offset, end));
        else {
          chunks = [];
          discard = true;
        }
      }
      if (newline === -1) break;
      offset = newline + 1;
      if (!discard) yield Buffer.concat(chunks, size).toString("utf8");
      chunks = [];
      size = 0;
      discard = false;
    }
  }
  if (size && !discard) yield Buffer.concat(chunks, size).toString("utf8");
}

async function deliveryStream(config, gatewayLoader = () => import("openclaw/plugin-sdk/gateway-runtime")) {
  const reply = (record) => process.stdout.write(JSON.stringify(record) + "\n");
  reply({ protocol: "plan-tracker-delivery/1", version: VERSION, pluginPath: __filename });
  const transport = Promise.resolve().then(gatewayLoader).then(
    (gateway) => createGatewayTransport(gateway, config, (gatewayReady) => reply({ gatewayReady })),
  );
  // A configuration failure is surfaced on each request without exposing credentials.
  transport.catch(() => {});

  const pending = new Set();
  try {
    for await (const line of readFrames(process.stdin)) {
      let id;
      try {
        const request = JSON.parse(line);
        id = request.id;
        if (typeof id !== "string" || !/^[a-f0-9]{32}$/u.test(id))
          throw new Error("invalid request ID");
        validatePayload(request.payload);
        if (!request.payload.idempotencyKey) throw new Error("idempotency key required");
        if (pending.size >= 4) {
          reply({ id, ok: false, code: "UNAVAILABLE" });
          continue;
        }
        const task = transport.then((channel) => channel.send(sendParams(request.payload)))
          .then(() => reply({ id, ok: true }),
                (error) => reply({ id, ok: false, code: deliveryError(error) }));
        pending.add(task);
        task.finally(() => pending.delete(task));
      } catch {
        if (typeof id === "string" && /^[a-f0-9]{32}$/u.test(id))
          reply({ id, ok: false, code: "INVALID_REQUEST" });
      }
    }
  } finally {
    await Promise.allSettled(pending);
    const channel = await transport.catch(() => null);
    await channel?.close();
  }
}

async function deliverNotification() {
  let raw;
  try { raw = await readStdin(); } catch {
    console.error(JSON.stringify({ ok: false, error: "could not read delivery payload" }));
    process.exitCode = 1;
    return;
  }
  let payload;
  try {
    payload = JSON.parse(raw);
    validatePayload(payload);
  } catch {
    console.error(JSON.stringify({ ok: false, error: "invalid delivery payload" }));
    process.exitCode = 1;
    return;
  }

  try {
    const gw = await import("openclaw/plugin-sdk/gateway-runtime");
    await requestOnce(gw, sendParams(payload));
    console.log(JSON.stringify({ ok: true }));
  } catch (e) {
    console.error(JSON.stringify({ ok: false, error: "delivery failed" }));
    process.exitCode = 1;
  }
}

// OpenClaw plugin contract
module.exports = {
  ...PLUGIN,
  deliveryStream,

  register(api) {
    api.registerCli(
      // Registrar function — receives Commander context
      (ctx) => {
        const command = ctx.program
          .command("plan-tracker-deliver")
          .description("Deliver a plan-tracker notification via stdin (privacy-safe)");
        command.option("--stream", "Serve bounded JSON requests over stdin");
        command.action(async (options) => {
          if (options?.stream) await deliveryStream(api.config);
          else await deliverNotification();
        });
      },
      // Metadata for lazy/eager CLI registration
      {
        commands: ["plan-tracker-deliver"],
        descriptors: [
          {
            name: "plan-tracker-deliver",
            description:
              "Deliver a plan-tracker notification via stdin (privacy-safe)",
          },
        ],
      },
    );

    return PLUGIN;
  },

  activate() {
    return PLUGIN;
  },
};
