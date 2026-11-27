// Minimal single-agent Minecraft test: the LLM decides, Mineflayer executes.
require('dotenv').config({ quiet: true });

const fs = require('fs');
const path = require('path');
const mineflayer = require('mineflayer');
const { pathfinder, Movements, goals } = require('mineflayer-pathfinder');
const collectBlock = require('mineflayer-collectblock').plugin;
const { mineflayer: mineflayerViewer } = require('prismarine-viewer');
const OpenAI = require('openai');
const { getRole } = require('./roles');
const { createSkills } = require('./skills');

const CONFIG = {
  host: process.env.MC_HOST || 'localhost',
  port: parseInt(process.env.MC_PORT || '25565', 10),
  version: process.env.MC_VERSION || '1.20.4',
  username: process.env.MC_USERNAME || 'Agent1',
  // Lehmus AI (University of Oulu) OpenAI-compatible gateway. MODEL is a Lehmus Public Model ID.
  baseURL: process.env.LEHMUS_BASE_URL || 'https://api.lehmus-ai.oulu.fi/v1',
  model: process.env.MODEL || 'azsydsttjnlbfjbgqnwd', // GPT OSS 120B
  maxTokens: parseInt(process.env.MAX_TOKENS || '8000', 10),
  maxSteps: null, // set below: MAX_STEPS, or the role's default
  actionTimeoutMs: parseInt(process.env.ACTION_TIMEOUT_MS || '60000', 10),
  goalLogs: parseInt(process.env.GOAL_LOGS || '5', 10),
  viewerPort: parseInt(process.env.VIEWER_PORT ?? '3007', 10), // 0 disables the browser viewer
  viewerDelayS: parseInt(process.env.VIEWER_START_DELAY_S ?? '10', 10), // pause before the agent starts
  viewerFirstPerson: (process.env.VIEWER_FIRST_PERSON ?? 'true').toLowerCase() !== 'false', // false = third-person orbit camera
  role: (process.env.ROLE || 'wood').toLowerCase().trim(), // see roles.js
  buildTimeoutMs: parseInt(process.env.BUILD_TIMEOUT_MS || '600000', 10), // build_house can take minutes
};

const ROLE = getRole(CONFIG.role, CONFIG);
CONFIG.maxSteps = parseInt(process.env.MAX_STEPS || String(ROLE.defaultMaxSteps), 10);

const GOAL = ROLE.goal;
const SYSTEM_PROMPT = ROLE.systemPrompt;

const reasoningProp = {
  reasoning: { type: 'string', description: 'One short sentence: why this action.' },
};

// Tool definitions (name/description/input_schema), converted to OpenAI function-tool format below.
const TOOL_DEFS = [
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
    name: 'craft_item',
    description:
      'Craft an item from the inventory. Uses a nearby crafting table (or places one from the inventory) when the recipe needs it. ' +
      '"planks" crafts planks from whatever logs you have; "bed" crafts a bed from whatever wool colour you have.',
    input_schema: {
      type: 'object',
      properties: {
        item_name: { type: 'string', description: 'Item name, e.g. "oak_planks", "planks", "crafting_table", "white_bed".' },
        count: { type: 'integer', minimum: 1, maximum: 64, description: 'How many items you want in total.' },
        ...reasoningProp,
      },
      required: ['item_name', 'count', 'reasoning'],
    },
  },
  {
    name: 'hunt',
    description: 'Chase and kill the nearest mobs of the given type (within 48 blocks) and pick up the drops. Sheep drop 1 wool each.',
    input_schema: {
      type: 'object',
      properties: {
        mob_name: { type: 'string', description: 'Mob type, e.g. "sheep".' },
        count: { type: 'integer', minimum: 1, maximum: 5, description: 'How many to kill.' },
        ...reasoningProp,
      },
      required: ['mob_name', 'count', 'reasoning'],
    },
  },
  {
    name: 'explore',
    description:
      'Walk up to `distance` blocks in a compass direction to find new areas. Stops early when a `look_for` mob comes into view. ' +
      'Reports where you ended up and which mobs are visible.',
    input_schema: {
      type: 'object',
      properties: {
        direction: { type: 'string', enum: ['north', 'south', 'east', 'west'] },
        distance: { type: 'integer', minimum: 16, maximum: 200, description: 'How far to walk.' },
        look_for: { type: 'string', description: 'Optional mob to look for, e.g. "sheep".' },
        ...reasoningProp,
      },
      required: ['direction', 'distance', 'reasoning'],
    },
  },
  {
    name: 'build_house',
    description:
      'Build a 4x4 wooden house (2-high walls, flat roof, door gap) on the nearest flat clear spot, with the bed placed inside. ' +
      'Needs a bed and enough planks in the inventory. If it stops part-way, call it again to continue the same house.',
    input_schema: { type: 'object', properties: { ...reasoningProp }, required: ['reasoning'] },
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

const TOOLS = TOOL_DEFS.filter((t) => ROLE.tools.includes(t.name)).map((t) => ({
  type: 'function',
  function: { name: t.name, description: t.description, parameters: t.input_schema },
}));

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

const skills = createSkills(bot, () => mcData, {
  withAbort: (promise, ms) => withTimeout(promise, ms, stopMovement),
});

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

  if (CONFIG.viewerPort > 0) {
    try {
      // 3D view of the world around the bot, in the browser (no Minecraft client needed).
      mineflayerViewer(bot, { port: CONFIG.viewerPort, firstPerson: CONFIG.viewerFirstPerson });
      console.log(`[viewer] Watch the bot at http://localhost:${CONFIG.viewerPort}`);
      if (CONFIG.viewerDelayS > 0) {
        console.log(`[viewer] Starting the agent in ${CONFIG.viewerDelayS}s so you can open the page...`);
        await new Promise((r) => setTimeout(r, CONFIG.viewerDelayS * 1000));
      }
    } catch (err) {
      console.error(`[viewer] Could not start: ${err.message}`);
    }
  }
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
    ...(ROLE.name === 'house' ? skills.observationExtras() : {}),
  };
}

function goalReached() {
  if (ROLE.name === 'house') return skills.houseComplete();
  return countLogs() >= CONFIG.goalLogs;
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

// Run a long skill with a timeout. On timeout the skill sees isAborted() === true and stops at its next check.
function runAbortable(fn, input, ms) {
  const token = { aborted: false };
  return withTimeout(fn(input, () => token.aborted), ms, () => {
    token.aborted = true;
    stopMovement();
  });
}

async function executeAction(name, input) {
  if (!ROLE.tools.includes(name)) throw new Error(`Tool "${name}" is not available in this role.`);
  switch (name) {
    case 'craft_item':
      return withTimeout(skills.craftItem(input), CONFIG.actionTimeoutMs, stopMovement);
    case 'hunt':
      return runAbortable(skills.hunt, input, CONFIG.actionTimeoutMs * 2);
    case 'explore':
      return runAbortable(skills.explore, input, CONFIG.actionTimeoutMs * 3);
    case 'build_house':
      return runAbortable(skills.buildHouse, input, CONFIG.buildTimeoutMs);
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
  if (!process.env.LEHMUS_API_KEY) throw new Error('LEHMUS_API_KEY is not set. Put your Lehmus AI key in .env.');
  const client = new OpenAI({ apiKey: process.env.LEHMUS_API_KEY, baseURL: CONFIG.baseURL });
  const runStart = Date.now();
  const totals = { input_tokens: 0, output_tokens: 0 };
  let stepsUsed = 0;
  let endReason = 'step limit reached';

  logLine({ type: 'run_start', timestamp: new Date().toISOString(), config: CONFIG, goal: GOAL, system: SYSTEM_PROMPT, tools: TOOLS });
  console.log(`[agent] Role: ${ROLE.name}. Goal: ${GOAL}. Model: ${CONFIG.model}. Log: ${LOG_FILE}`);

  const messages = [];
  let observation = buildObservation();
  messages.push({
    role: 'user',
    content: `Goal: ${GOAL}\n\nObservation:\n${JSON.stringify(observation, null, 2)}`,
  });

  for (let step = 1; step <= CONFIG.maxSteps; step++) {
    if (disconnected) { endReason = `bot ${disconnected}`; break; }
    if (goalReached()) { endReason = 'goal reached'; break; }
    stepsUsed = step;

    // parallel_tool_calls is not sent: the Lehmus gateway only supports a subset of OpenAI params.
    // If the model returns several tool calls anyway, only the first is executed (see below).
    const request = {
      model: CONFIG.model,
      max_tokens: CONFIG.maxTokens, // reasoning tokens count toward this
      tools: TOOLS,
      tool_choice: 'auto',
      messages: [{ role: 'system', content: SYSTEM_PROMPT }, ...messages],
    };
    const promptSnapshot = JSON.parse(JSON.stringify({ system: SYSTEM_PROMPT, messages }));

    const llmStart = Date.now();
    let response;
    try {
      response = await client.chat.completions.create(request);
    } catch (err) {
      const msg = err instanceof OpenAI.APIError ? `${err.status} ${err.message}` : err.message;
      console.error(`[agent] LLM call failed: ${msg}`);
      logLine({ type: 'step', step, timestamp: new Date().toISOString(), observation, prompt: promptSnapshot, llm_error: msg, logs_in_inventory: countLogs() });
      endReason = `LLM error: ${msg}`;
      break;
    }
    const llmLatencyMs = Date.now() - llmStart;
    const inputTokens = response.usage?.prompt_tokens ?? 0;
    const outputTokens = response.usage?.completion_tokens ?? 0;
    totals.input_tokens += inputTokens;
    totals.output_tokens += outputTokens;

    const choice = response.choices?.[0] || {};
    const message = choice.message || {};
    const toolCalls = message.tool_calls || [];
    // Keep only the fields OpenAI-compatible servers accept back in history (reasoning fields are dropped).
    messages.push({
      role: 'assistant',
      content: message.content ?? null,
      ...(toolCalls.length ? { tool_calls: toolCalls } : {}),
    });
    const toolCall = toolCalls[0];

    let action = null;
    let result = null;
    let error = null;
    let actionDurationMs = 0;
    let stop = false;

    if (choice.finish_reason === 'content_filter') {
      error = 'Model refused the request.';
      endReason = 'model refusal';
      stop = true;
    } else if (!toolCall) {
      error = choice.finish_reason === 'length'
        ? 'Response hit max_tokens before a tool call. Think less and call exactly one tool.'
        : 'No tool call in response. You must call exactly one tool.';
      messages.push({
        role: 'user',
        content: `${error}\n\nObservation:\n${JSON.stringify(buildObservation(), null, 2)}`,
      });
    } else {
      const toolName = toolCall.function?.name;
      let input = {};
      try {
        input = JSON.parse(toolCall.function?.arguments || '{}') || {};
      } catch {
        error = `Tool arguments were not valid JSON: ${toolCall.function?.arguments}`;
      }
      const { reasoning, ...args } = input;
      action = { tool: toolName, input: args, reasoning };

      if (!error) {
        console.log(`[step ${step}] ${toolName} ${JSON.stringify(args)} — ${reasoning || ''}`);
        safeChat(`[${step}] ${toolName} ${JSON.stringify(args)} - ${reasoning || ''}`);

        const actionStart = Date.now();
        try {
          result = await executeAction(toolName, input);
        } catch (err) {
          error = err.message || String(err);
        }
        actionDurationMs = Date.now() - actionStart;
      }
      if (error) console.log(`[step ${step}]   error: ${error}`);
      else console.log(`[step ${step}]   result: ${String(result).slice(0, 200)}`);

      if (toolName === 'done' && !error) {
        endReason = `agent called done: ${input.reason}`;
        stop = true;
      }

      const next = disconnected ? null : buildObservation();
      messages.push({
        role: 'tool',
        tool_call_id: toolCall.id,
        content: `${error ? `ERROR: ${error}` : result}\n\nObservation:\n${JSON.stringify(next, null, 2)}`,
      });
      // Every tool call needs a reply; extra parallel calls are not executed.
      for (const extra of toolCalls.slice(1)) {
        messages.push({
          role: 'tool',
          tool_call_id: extra.id,
          content: 'ERROR: Not executed. Call exactly one tool per turn.',
        });
      }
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
      input_tokens: inputTokens,
      output_tokens: outputTokens,
      llm_latency_ms: llmLatencyMs,
      action_duration_ms: actionDurationMs,
      logs_in_inventory: disconnected ? null : countLogs(),
    });

    if (stop) break;
    if (!disconnected) observation = buildObservation();
  }

  const reached = !disconnected && goalReached();
  if (reached) endReason = 'goal reached';

  const logs = disconnected ? null : countLogs();
  const summary = {
    success: reached,
    end_reason: endReason,
    steps_used: stepsUsed,
    logs_in_inventory: logs,
    input_tokens: totals.input_tokens,
    output_tokens: totals.output_tokens,
    total_tokens: totals.input_tokens + totals.output_tokens,
    total_time_s: round((Date.now() - runStart) / 1000),
    log_file: LOG_FILE,
    role: ROLE.name,
    ...(ROLE.name === 'house' ? { house: disconnected ? null : skills.houseStatus() } : {}),
  };
  logLine({ type: 'summary', timestamp: new Date().toISOString(), ...summary });

  console.log('\n===== RUN SUMMARY =====');
  for (const [k, v] of Object.entries(summary)) console.log(`${k.padEnd(18)} ${v && typeof v === 'object' ? JSON.stringify(v) : v}`);
  safeChat(summary.success ? (ROLE.name === 'house' ? 'Done! The house is built with a bed inside.' : `Done! I have ${logs} logs.`) : `Stopping: ${endReason}`);
  await new Promise((r) => setTimeout(r, 300)); // let the last chat message flush
}
