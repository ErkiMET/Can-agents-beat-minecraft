// Cross-run memory: after each run the LLM reflects on what happened and keeps a short list of
// lessons per role. The next run gets those lessons in its system prompt.
// Files: memory/<role>.json (read by the agent) and memory/<role>.md (human-readable journal).
const fs = require('fs');
const path = require('path');

const MEMORY_DIR = path.join(__dirname, 'memory');
const MAX_LESSONS = 10;
const MAX_RUNS_KEPT = 50;

function memoryFile(role) {
  return path.join(MEMORY_DIR, `${role}.json`);
}

function loadMemory(role) {
  try {
    const data = JSON.parse(fs.readFileSync(memoryFile(role), 'utf8'));
    return { lessons: Array.isArray(data.lessons) ? data.lessons : [], runs: Array.isArray(data.runs) ? data.runs : [] };
  } catch {
    return { lessons: [], runs: [] };
  }
}

// Text appended to the system prompt. Empty when there is nothing to remember yet.
function formatForPrompt(mem) {
  if (!mem.lessons.length && !mem.runs.length) return '';
  const recent = mem.runs.slice(-5).map(
    (r) => `- ${r.date}: ${r.success ? 'SUCCESS' : 'FAILED'} in ${r.steps_used} steps (${r.end_reason})${r.deaths ? `, died ${r.deaths}x` : ''}`
  );
  return [
    '',
    'MEMORY FROM YOUR PREVIOUS ATTEMPTS AT THIS GOAL (written by you after each run):',
    ...(recent.length ? ['Recent results:', ...recent] : []),
    ...(mem.lessons.length ? ['Lessons learned:', ...mem.lessons.map((l, i) => `${i + 1}. ${l}`)] : []),
    'Use these lessons to avoid repeating past mistakes.',
  ].join('\n');
}

// Compact transcript of the run for the reflection prompt.
function describeRun(stepRecords) {
  return stepRecords
    .map((s) => {
      const what = s.tool ? `${s.tool} ${JSON.stringify(s.args || {})}` : '(no tool call)';
      const outcome = s.error ? `ERROR: ${s.error}` : `ok: ${s.result ?? ''}`;
      const extra = s.events?.length ? ` [events: ${s.events.join('; ')}]` : '';
      return `Step ${s.step}: ${what} -> ${String(outcome).slice(0, 240)}${extra}`;
    })
    .join('\n');
}

function extractJson(text) {
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  if (start < 0 || end <= start) throw new Error('no JSON object in reflection output');
  return JSON.parse(text.slice(start, end + 1));
}

// Ask the LLM to review the run and return an updated lesson list (max MAX_LESSONS).
async function reflect(client, model, { goal, tools, stepRecords, summary, deaths, lessons }) {
  const prompt = `You are reviewing a Minecraft bot run so the bot does better next time.
Goal: ${goal}
The bot's only tools: ${(tools || []).join(', ')}.
Outcome: ${summary.success ? 'SUCCESS' : 'FAILED'}. End reason: ${summary.end_reason}. Steps used: ${summary.steps_used}. Deaths: ${deaths.length}${
    deaths.length ? ` (${deaths.map((d) => d.cause).join('; ')})` : ''
  }.

Transcript:
${describeRun(stepRecords) || '(no steps)'}

Current lessons from earlier runs:
${lessons.length ? lessons.map((l, i) => `${i + 1}. ${l}`).join('\n') : '(none yet)'}

Write the updated list of lessons for the next attempt:
- Keep lessons that still look right, fix or drop ones this run proved wrong, add new ones from mistakes or wasted steps in this run.
- Every lesson must be backed by something that actually happened in a transcript (this one or an earlier one). Do not invent advice.
- Each lesson is one short, concrete, actionable sentence that names the tool or situation (what to do or avoid, and when).
- Only suggest things the bot can do with its tools listed above. No generic advice like "be careful".
- Fewer good lessons beat many weak ones: 2-5 is normal, at most ${MAX_LESSONS}, most important first.
Reply with only JSON: {"lessons": ["...", "..."], "biggest_mistake": "one sentence"}`;

  const response = await client.chat.completions.create({
    model,
    max_tokens: 4000,
    messages: [{ role: 'user', content: prompt }],
  });
  const text = response.choices?.[0]?.message?.content || '';
  const parsed = extractJson(text);
  const newLessons = (parsed.lessons || []).map((l) => String(l).trim()).filter(Boolean).slice(0, MAX_LESSONS);
  if (!newLessons.length) throw new Error('reflection returned no lessons');
  return {
    lessons: newLessons,
    biggest_mistake: parsed.biggest_mistake ? String(parsed.biggest_mistake) : null,
    usage: response.usage || null,
  };
}

function saveMemory(role, mem) {
  fs.mkdirSync(MEMORY_DIR, { recursive: true });
  mem.runs = mem.runs.slice(-MAX_RUNS_KEPT);
  fs.writeFileSync(memoryFile(role), JSON.stringify(mem, null, 2));

  // Human-readable journal.
  const rows = mem.runs
    .slice()
    .reverse()
    .map(
      (r) =>
        `| ${r.date} | ${r.model} | ${r.success ? 'yes' : 'no'} | ${r.steps_used} | ${r.deaths || 0} | ${String(r.end_reason).replace(/\|/g, '/')} | ${(r.biggest_mistake || '').replace(/\|/g, '/')} |`
    );
  const md = [
    `# Agent memory: ${role}`,
    '',
    'Written by the agent after each run. The lessons below are added to its system prompt on the next run.',
    'Delete this file and the .json next to it to make the agent forget.',
    '',
    '## Current lessons',
    '',
    ...(mem.lessons.length ? mem.lessons.map((l, i) => `${i + 1}. ${l}`) : ['(none yet)']),
    '',
    '## Run history (newest first)',
    '',
    '| Date | Model | Success | Steps | Deaths | End reason | Biggest mistake (self-reported) |',
    '|---|---|---|---|---|---|---|',
    ...rows,
    '',
  ].join('\n');
  fs.writeFileSync(path.join(MEMORY_DIR, `${role}.md`), md);
}

module.exports = { loadMemory, formatForPrompt, reflect, saveMemory };
