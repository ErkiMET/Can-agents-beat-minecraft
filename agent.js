// Minimal single-agent Minecraft test: the LLM decides, Mineflayer executes.
require('dotenv').config({ quiet: true });

const fs = require('fs');
const path = require('path');
const mineflayer = require('mineflayer');
const { pathfinder, Movements, goals } = require('mineflayer-pathfinder');
const collectBlock = require('mineflayer-collectblock').plugin;
const Anthropic = require('@anthropic-ai/sdk');

const CONFIG = {
  host: process.env.MC_HOST || 'localhost',
  port: parseInt(process.env.MC_PORT || '25565', 10),
  version: process.env.MC_VERSION || '1.20.4',
  username: process.env.MC_USERNAME || 'Agent1',
  model: process.env.MODEL || 'claude-haiku-5-5',
  maxSteps: parseInt(process.env.MAX_STEPS || '30', 10),
  actionTimeoutMs: parseInt(process.env.ACTION_TIMEOUT_MS || '60000', 10),
  goalLogs: parseInt(process.env.GOAL_LOGS || '5', 10),
};

const GOAL = `collect ${CONFIG.goalLogs} logs`;

const SYSTEM_PROMPT = `You control a Minecraft bot named ${CONFIG.username} on a survival server.
Your goal: ${GOAL} (any wood type: oak_log, birch_log, spruce_log, ...).
Each turn you receive an observation of the game state and the result of your previous action.
Respond by calling exactly ONE tool per turn. Always fill in "reasoning" with one short sentence.
Logs can be mined by hand. collect_block is usually the fastest way to get them.
If an action fails, read the error and try something different (e.g. another log type, look_around, or move somewhere else).
Call done only when the goal is reached or you are certain it cannot be reached.`;

const reasoningProp = {
  reasoning: { type: 'string', description: 'One short sentence: why this action.' },
};

const TOOLS = [
  {
    name: 'collect_block',
    description:
      'Pathfind to and mine the nearest blocks of the given type, picking up the drops. ' +
      'Use an exact block name like "oak_log"; "log" matches any log type.',
    input_schema: {
      type: 'object',
      properties: {
        block_name: { type: 'string', description: 'Block name, e.g. "oak_log", or "log" for any log.' },
        count: { type: 'integer', minimum: 1, maximum: 16, description: 'How many blocks to mine.' },
        ...reasoningProp,
      },
      required: ['block_name', 'count', 'reasoning'],
    },
  },
  {
    name: 'move_to',
    description: 'Walk to the given coordinates using the pathfinder.',
    input_schema: {
      type: 'object',
      properties: {
        x: { type: 'number' },
        y: { type: 'number' },
        z: { type: 'number' },
        ...reasoningProp,
      },
      required: ['x', 'y', 'z', 'reasoning'],
    },
  },
  {
    name: 'look_around',
    description: 'Return a fuller list of block types within 16 blocks, with counts and nearest positions.',
    input_schema: { type: 'object', properties: { ...reasoningProp }, required: ['reasoning'] },
  },
  {
    name: 'chat',
    description: 'Send a message in the in-game chat.',
    input_schema: {
      type: 'object',
      properties: { message: { type: 'string' }, ...reasoningProp },
      required: ['message', 'reasoning'],
    },
  },
  {
    name: 'done',
    description: 'Stop the run. Use when the goal is reached or impossible.',
    input_schema: {
      type: 'object',
      properties: { reason: { type: 'string' }, ...reasoningProp },
      required: ['reason', 'reasoning'],
    },
  },
];

// ---------- logging ----------

const runTimestamp = new Date().toISOString().replace(/[:.]/g, '-');
const LOG_DIR = path.join(__dirname, 'logs');
const LOG_FILE = path.join(LOG_DIR, `run_${runTimestamp}.jsonl`);
fs.mkdirSync(LOG_DIR, { recursive: true });

function logLine(obj) {
  fs.appendFileSync(LOG_FILE, JSON.stringify(obj) + '\n');
}

// ---------- bot setup ----------

let mcData;
let disconnected = null; // set to a reason string when the bot leaves the server

const bot = mineflayer.createBot({
  host: CONFIG.host,
  port: CONFIG.port,
  version: CONFIG.version,
  username: CONFIG.username,
  auth: 'offline',
  hideErrors: true, // we print our own messages in the 'error'/'kicked' handlers
});
bot.loadPlugin(pathfinder);
bot.loadPlugin(collectBlock);

bot.on('kicked', (reason) => {
  const text = typeof reason === 'string' ? reason : JSON.stringify(reason);
  console.error(`[bot] Kicked from server: ${text}`);
  disconnected = `kicked: ${text}`;
});

bot.on('error', (err) => {
  if (err.code === 'ECONNREFUSED') {
    console.error(
      `[bot] Connection refused at ${CONFIG.host}:${CONFIG.port}. Is the Minecraft server running?`
    );
  } else {
    console.error(`[bot] Error: ${err.message}`);
  }
  disconnected = disconnected || `error: ${err.message}`;
});

bot.on('end', (reason) => {
  console.error(`[bot] Disconnected (${reason}).`);
  disconnected = disconnected || `disconnected: ${reason}`;
  // If we never spawned there is no agent loop to finish up, so exit here.
  if (!bot.entity) process.exit(1);
});

bot.once('spawn', async () => {
  mcData = require('minecraft-data')(bot.version);
  const movements = new Movements(bot);
  movements.canDig = true;
  bot.pathfinder.setMovements(movements);

  console.log(`[bot] Spawned as ${bot.username} on ${CONFIG.host}:${CONFIG.port} (MC ${bot.version}).`);
  safeChat(`${CONFIG.username} online`);

  try {
    await bot.waitForChunksToLoad();
  } catch {
    // Not critical: findBlocks just sees fewer blocks.
  }

  let exitCode = 0;
  try {
    await runAgent();
  } catch (err) {
    console.error('[agent] Fatal error:', err);
    exitCode = 1;
  }
  bot.quit();
  setTimeout(() => process.exit(exitCode), 500);
});

// ---------- helpers ----------

function safeChat(message) {
  // Keep chat within the server limit and never let the LLM run slash commands.
  const text = String(message).replace(/^\/+/, '').replace(/\s+/g, ' ').slice(0, 250);
  if (text && !disconnected) bot.chat(text);
}

function logBlockIds() {
  return mcData.blocksArray.filter((b) => b.name.endsWith('_log')).map((b) => b.id);
}

function countLogs() {
  return bot.inventory
    .items()
    .filter((i) => i.name.endsWith('_log'))
    .reduce((sum, i) => sum + i.count, 0);
}

function round(n) {
  return Math.round(n * 10) / 10;
}

function posObj(p) {
  return { x: round(p.x), y: round(p.y), z: round(p.z) };
}

function buildObservation() {
  const me = bot.entity.position;
  const nearestLogs = bot
    .findBlocks({ matching: logBlockIds(), maxDistance: 64, count: 5 })
    .map((p) => ({ type: bot.blockAt(p)?.name, position: posObj(p), distance: round(p.distanceTo(me)) }))
    .sort((a, b) => a.distance - b.distance);

  return {
    position: posObj(me),
    health: bot.health,
    food: bot.food,
    inventory: bot.inventory.items().map((i) => ({ name: i.name, count: i.count })),
    logs_in_inventory: countLogs(),
    nearest_logs: nearestLogs,
    time_of_day: bot.time.timeOfDay, // 0 = sunrise, 6000 = noon, 12000 = sunset, 18000 = midnight
    is_day: bot.time.isDay,
  };
}

// Resolve what the LLM asked for to a list of block ids. "log"/"wood" means any log.
function resolveBlockIds(name) {
  const n = String(name).toLowerCase().trim().replace(/^minecraft:/, '').replace(/\s+/g, '_');
  if (['log', 'logs', 'wood', 'tree', 'trees', 'any_log'].includes(n)) return logBlockIds();
  const block = mcData.blocksByName[n];
  if (!block) throw new Error(`Unknown block name "${name}". Use names like "oak_log".`);
  return [block.id];
}

function withTimeout(promise, ms, onTimeout) {
  let timer;
  promise.catch(() => {}); // avoid unhandled rejection if it fails after the timeout
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => {
        onTimeout();
        reject(new Error(`Action timed out after ${ms / 1000}s`));
      }, ms);
    }),
  ]).finally(() => clearTimeout(timer));
}

function stopMovement() {
  bot.pathfinder.stop();
  bot.collectBlock.cancelTask().catch(() => {});
}

// ---------- actions ----------

async function collectBlockAction({ block_name, count }) {
  const ids = resolveBlockIds(block_name);
  const n = Math.max(1, Math.min(16, parseInt(count, 10) || 1));
  const positions = bot.findBlocks({ matching: ids, maxDistance: 64, count: n });
  if (positions.length === 0) throw new Error(`No "${block_name}" blocks found within 64 blocks.`);

  const before = countLogs();
  const targets = positions.map((p) => bot.blockAt(p)).filter(Boolean);
  await bot.collectBlock.collect(targets, { ignoreNoPath: true });
  return `Collected from ${targets.length} "${block_name}" block(s). Logs in inventory: ${before} -> ${countLogs()}.`;
}

async function moveToAction({ x, y, z }) {
  if (![x, y, z].every(Number.isFinite)) throw new Error('x, y and z must be numbers.');
  await bot.pathfinder.goto(new goals.GoalNear(x, y, z, 1));
  return `Arrived near (${x}, ${y}, ${z}). Now at ${JSON.stringify(posObj(bot.entity.position))}.`;
}

function lookAroundAction() {
  const me = bot.entity.position;
  const positions = bot.findBlocks({
    matching: (b) => b.name !== 'air' && b.name !== 'cave_air',
    maxDistance: 16,
    count: 4000,
  });
  const byType = {};
  for (const p of positions) {
    const name = bot.blockAt(p)?.name;
    if (!name) continue;
    const d = p.distanceTo(me);
    const entry = (byType[name] ||= { count: 0, nearest: null, distance: Infinity });
    entry.count++;
    if (d < entry.distance) Object.assign(entry, { nearest: posObj(p), distance: round(d) });
  }
  const summary = Object.entries(byType)
    .map(([name, e]) => ({ name, ...e }))
    .sort((a, b) => a.distance - b.distance)
    .slice(0, 40);
  return JSON.stringify({ blocks_within_16: summary });
}

async function executeAction(name, input) {
  switch (name) {
    case 'collect_block':
      return withTimeout(collectBlockAction(input), CONFIG.actionTimeoutMs, stopMovement);
    case 'move_to':
      return withTimeout(moveToAction(input), CONFIG.actionTimeoutMs, stopMovement);
    case 'look_around':
      return lookAroundAction();
    case 'chat':
      safeChat(input.message);
      return 'Message sent.';
    case 'done':
      return `Run ended by agent: ${input.reason}`;
    default:
      throw new Error(`Unknown tool "${name}".`);
  }
}

// ---------- agent loop ----------

async function runAgent() {
  const client = new Anthropic(); // reads ANTHROPIC_API_KEY
  const runStart = Date.now();
  const totals = { input_tokens: 0, output_tokens: 0 };
  let stepsUsed = 0;
  let endReason = 'step limit reached';

  logLine({ type: 'run_start', timestamp: new Date().toISOString(), config: CONFIG, goal: GOAL, system: SYSTEM_PROMPT, tools: TOOLS });
  console.log(`[agent] Goal: ${GOAL}. Model: ${CONFIG.model}. Log: ${LOG_FILE}`);

  const messages = [];
  let observation = buildObservation();
  messages.push({
    role: 'user',
    content: `Goal: ${GOAL}\n\nObservation:\n${JSON.stringify(observation, null, 2)}`,
  });

  for (let step = 1; step <= CONFIG.maxSteps; step++) {
    if (disconnected) { endReason = `bot ${disconnected}`; break; }
    if (countLogs() >= CONFIG.goalLogs) { endReason = 'goal reached'; break; }
    stepsUsed = step;

    const request = {
      model: CONFIG.model,
      max_tokens: 16000, // thinking is on by default and counts toward this
      system: SYSTEM_PROMPT,
      tools: TOOLS,
      tool_choice: { type: 'auto', disable_parallel_tool_use: true },
      messages,
    };
    const promptSnapshot = JSON.parse(JSON.stringify({ system: SYSTEM_PROMPT, messages }));

    const llmStart = Date.now();
    let response;
    try {
      response = await client.messages.create(request);
    } catch (err) {
      const msg = err instanceof Anthropic.APIError ? `${err.status} ${err.message}` : err.message;
      console.error(`[agent] LLM call failed: ${msg}`);
      logLine({ type: 'step', step, timestamp: new Date().toISOString(), observation, prompt: promptSnapshot, llm_error: msg, logs_in_inventory: countLogs() });
      endReason = `LLM error: ${msg}`;
      break;
    }
    const llmLatencyMs = Date.now() - llmStart;
    totals.input_tokens += response.usage.input_tokens;
    totals.output_tokens += response.usage.output_tokens;

    messages.push({ role: 'assistant', content: response.content });
    const toolUse = response.content.find((b) => b.type === 'tool_use');

    let action = null;
    let result = null;
    let error = null;
    let actionDurationMs = 0;
    let stop = false;

    if (response.stop_reason === 'refusal') {
      error = 'Model refused the request.';
      endReason = 'model refusal';
      stop = true;
    } else if (!toolUse) {
      error = response.stop_reason === 'max_tokens'
        ? 'Response hit max_tokens before a tool call. Think less and call exactly one tool.'
        : 'No tool call in response. You must call exactly one tool.';
      messages.push({
        role: 'user',
        content: `${error}\n\nObservation:\n${JSON.stringify(buildObservation(), null, 2)}`,
      });
    } else {
      const { reasoning, ...args } = toolUse.input || {};
      action = { tool: toolUse.name, input: args, reasoning };
      console.log(`[step ${step}] ${toolUse.name} ${JSON.stringify(args)} — ${reasoning || ''}`);
      safeChat(`[${step}] ${toolUse.name} ${JSON.stringify(args)} - ${reasoning || ''}`);

      const actionStart = Date.now();
      try {
        result = await executeAction(toolUse.name, toolUse.input || {});
      } catch (err) {
        error = err.message || String(err);
      }
      actionDurationMs = Date.now() - actionStart;
      if (error) console.log(`[step ${step}]   error: ${error}`);
      else console.log(`[step ${step}]   result: ${String(result).slice(0, 200)}`);

      if (toolUse.name === 'done') {
        endReason = `agent called done: ${toolUse.input?.reason}`;
        stop = true;
      }

      const next = disconnected ? null : buildObservation();
      messages.push({
        role: 'user',
        content: [
          {
            type: 'tool_result',
            tool_use_id: toolUse.id,
            is_error: Boolean(error),
            content: `${error ? `ERROR: ${error}` : result}\n\nObservation:\n${JSON.stringify(next, null, 2)}`,
          },
        ],
      });
    }

    logLine({
      type: 'step',
      step,
      timestamp: new Date().toISOString(),
      observation,
      prompt: promptSnapshot,
      llm_response: response,
      action,
      action_result: result,
      action_error: error,
      input_tokens: response.usage.input_tokens,
      output_tokens: response.usage.output_tokens,
      llm_latency_ms: llmLatencyMs,
      action_duration_ms: actionDurationMs,
      logs_in_inventory: disconnected ? null : countLogs(),
    });

    if (stop) break;
    if (!disconnected) observation = buildObservation();
  }

  if (!disconnected && countLogs() >= CONFIG.goalLogs) endReason = 'goal reached';

  const logs = disconnected ? null : countLogs();
  const summary = {
    success: logs !== null && logs >= CONFIG.goalLogs,
    end_reason: endReason,
    steps_used: stepsUsed,
    logs_in_inventory: logs,
    input_tokens: totals.input_tokens,
    output_tokens: totals.output_tokens,
    total_tokens: totals.input_tokens + totals.output_tokens,
    total_time_s: round((Date.now() - runStart) / 1000),
    log_file: LOG_FILE,
  };
  logLine({ type: 'summary', timestamp: new Date().toISOString(), ...summary });

  console.log('\n===== RUN SUMMARY =====');
  for (const [k, v] of Object.entries(summary)) console.log(`${k.padEnd(18)} ${v}`);
  safeChat(summary.success ? `Done! I have ${logs} logs.` : `Stopping: ${endReason}`);
  await new Promise((r) => setTimeout(r, 300)); // let the last chat message flush
}
