// Cross-run memory, structured like Self-Improvement Memory (SIM, Yu et al. 2026, arXiv 2611.18856).
// Lessons are grouped by the recurring problem they address. Every fix attempt keeps its rationale,
// a prediction written before it is tried, and the observed outcome of each later run that used it,
// with provenance (model, role, run). After each run the LLM grades the lessons that were active and
// adds or revises fixes. The next run gets the current fix per problem plus its track record.
// Files: memory/<role>.json (read by the agent) and memory/<role>.md (human-readable journal).
const fs = require('fs');
const path = require('path');

const MEMORY_DIR = path.join(__dirname, 'memory');
const MAX_PROBLEMS = 12; // kept in the file
const MAX_PROMPT_PROBLEMS = 8; // shown to the agent
const MAX_RUNS_KEPT = 50;
const VERDICTS = ['helped', 'no_effect', 'hurt', 'not_applicable'];

function memoryFile(role) {
  return path.join(MEMORY_DIR, `${role}.json`);
}

function emptyMemory() {
  return { version: 2, problems: [], runs: [], lessons: [] };
}

// ---------- problem / attempt helpers ----------

// Latest graded verdict of an attempt, or 'untested'.
function latestVerdict(attempt) {
  const graded = (attempt.checks || []).filter((c) => c.verdict !== 'not_applicable');
  return graded.length ? graded[graded.length - 1].verdict : 'untested';
}

// The fix currently in force: the newest attempt whose latest verdict is not 'hurt'.
function activeAttempt(problem) {
  for (let i = problem.attempts.length - 1; i >= 0; i--) {
    if (latestVerdict(problem.attempts[i]) !== 'hurt') return problem.attempts[i];
  }
  return null;
}

// Last run that touched the problem (new attempt or graded check), for ordering.
function lastActivity(problem) {
  let last = problem.created || '';
  for (const a of problem.attempts) {
    if (a.date > last) last = a.date;
    for (const c of a.checks || []) if (c.date > last) last = c.date;
  }
  return last;
}

function tally(attempt) {
  const counts = {};
  for (const c of attempt.checks || []) counts[c.verdict] = (counts[c.verdict] || 0) + 1;
  return Object.entries(counts).map(([v, n]) => `${v} ${n}x`).join(', ') || 'not tried yet';
}

function normalize(text) {
  return String(text || '').toLowerCase().replace(/[^a-z0-9 ]/g, ' ').replace(/\s+/g, ' ').trim();
}

function nextProblemId(problems) {
  const max = problems.reduce((m, p) => Math.max(m, Number(String(p.id).replace(/^p/, '')) || 0), 0);
  return `p${max + 1}`;
}

// Open problems in the order they are shown to the agent (most recent evidence first).
function promptProblems(mem) {
  return mem.problems
    .filter((p) => p.status !== 'resolved')
    .sort((a, b) => lastActivity(b).localeCompare(lastActivity(a)))
    .slice(0, MAX_PROMPT_PROBLEMS);
}

// Flat list of the fixes in force, for logs and the dashboard.
function activeLessons(mem) {
  return promptProblems(mem)
    .map((p) => activeAttempt(p)?.lesson)
    .filter(Boolean);
}

// ---------- load ----------

function loadMemory(role) {
  let data;
  try {
    data = JSON.parse(fs.readFileSync(memoryFile(role), 'utf8'));
  } catch {
    return emptyMemory();
  }
  const mem = emptyMemory();
  mem.runs = Array.isArray(data.runs) ? data.runs : [];
  if (Array.isArray(data.problems)) {
    mem.problems = data.problems;
  } else if (Array.isArray(data.lessons)) {
    // Version 1 stored a flat lesson list without root causes or outcomes.
    mem.problems = data.lessons.map((lesson, i) => ({
      id: `p${i + 1}`,
      root_cause: `Legacy lesson (root cause not recorded): ${lesson}`,
      status: 'open',
      created: '',
      attempts: [{ lesson, rationale: 'Migrated from the old flat lesson list.', predicted: '', model: '', role, run: '', date: '', checks: [] }],
    }));
  }
  mem.lessons = activeLessons(mem);
  return mem;
}

// ---------- prompt for the agent ----------

// Text appended to the system prompt. Empty when there is nothing to remember yet.
function formatForPrompt(mem) {
  const shown = promptProblems(mem);
  if (!shown.length && !mem.runs.length) return '';
  const recent = mem.runs.slice(-5).map(
    (r) => `- ${r.date}: ${r.success ? 'SUCCESS' : 'FAILED'} in ${r.steps_used} steps (${r.end_reason})${r.deaths ? `, died ${r.deaths}x` : ''}`
  );
  const problems = shown.map((p, i) => {
    const active = activeAttempt(p);
    const failed = p.attempts.filter((a) => latestVerdict(a) === 'hurt');
    return [
      `${i + 1}. PROBLEM: ${p.root_cause}`,
      active ? `   DO: ${active.lesson}` : '   No working fix yet; avoid the failed ones below.',
      active ? `   Track record of this fix: ${tally(active)}${active.model ? ` (written with model ${active.model})` : ''}.` : null,
      ...failed.map((a) => `   FAILED BEFORE, don't repeat: ${a.lesson} (${a.checks[a.checks.length - 1].observed})`),
    ]
      .filter(Boolean)
      .join('\n');
  });
  return [
    '',
    'MEMORY FROM YOUR PREVIOUS ATTEMPTS AT THIS GOAL (written by you after each run):',
    ...(recent.length ? ['Recent results:', ...recent] : []),
    ...(problems.length ? ['Known problems, the fix to use, and how that fix has worked so far:', ...problems] : []),
    'Use these to avoid repeating past mistakes. Fixes marked "helped" are proven; untested ones are your best guess.',
  ].join('\n');
}

// ---------- reflection ----------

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

// The full memory for the reflection prompt: every problem, attempt and check, untruncated.
function describeMemory(mem) {
  if (!mem.problems.length) return '(empty: this is the first run with memory)';
  return mem.problems
    .map((p) => {
      const lines = [`[${p.id}] (${p.status}) ROOT CAUSE: ${p.root_cause}`];
      p.attempts.forEach((a, j) => {
        lines.push(`  attempt ${j + 1}${a === activeAttempt(p) ? ' (ACTIVE)' : ''}: ${a.lesson}`);
        if (a.rationale) lines.push(`    rationale: ${a.rationale}`);
        if (a.predicted) lines.push(`    predicted: ${a.predicted}`);
        lines.push(`    written: ${a.date || '?'} with model ${a.model || '?'}`);
        for (const c of a.checks || []) lines.push(`    observed ${c.date} (${c.model}): ${c.verdict} - ${c.observed}`);
      });
      return lines.join('\n');
    })
    .join('\n');
}

function extractJson(text) {
  const start = text.indexOf('{');
  const end = text.lastIndexOf('}');
  if (start < 0 || end <= start) throw new Error('no JSON object in reflection output');
  return JSON.parse(text.slice(start, end + 1));
}

// Ask the LLM to grade the fixes that were active this run and to add or revise fixes.
// Returns the updated memory problems; the caller saves them.
// provenance: { model, role, run, date }
async function reflect(client, model, { goal, tools, stepRecords, summary, deaths, mem, provenance }) {
  const shownIds = promptProblems(mem).map((p) => p.id);
  const prompt = `You are reviewing a Minecraft bot run so the bot does better next time.
Goal: ${goal}
The bot's only tools: ${(tools || []).join(', ')}.
Outcome: ${summary.success ? 'SUCCESS' : 'FAILED'}. End reason: ${summary.end_reason}. Steps used: ${summary.steps_used}. Deaths: ${deaths.length}${
    deaths.length ? ` (${deaths.map((d) => d.cause).join('; ')})` : ''
  }.

Transcript:
${describeRun(stepRecords) || '(no steps)'}

SELF-IMPROVEMENT MEMORY. Lessons are grouped by the recurring problem they address. Each attempt is one fix, with
why it was written, what it predicted, and what was observed in each run that used it:
${describeMemory(mem)}

The bot saw the ACTIVE fix of these problems in its prompt this run: ${shownIds.join(', ') || '(none)'}.

Do three things:
1. CHECK each problem listed above as seen this run. Compare its active fix's prediction with this transcript and say what was
   observed. verdict is one of: "helped" (the problem was avoided or handled thanks to the fix), "no_effect" (the problem
   still happened although the fix was followed, or the fix was ignored), "hurt" (following the fix made things worse),
   "not_applicable" (the situation never came up this run).
2. ADD fixes for problems this run exposed. Use problem_id to revise an existing problem's fix (for example when it got
   "no_effect" or "hurt"; read its earlier attempts and do not repeat one that failed), or problem_id null with a new
   root_cause for a new problem. Each fix needs:
   - lesson: one short, concrete, actionable sentence naming the tool or situation (what to do or avoid, and when). Only
     things the bot can do with its tools listed above. No generic advice like "be careful".
   - rationale: what in this transcript shows the fix is needed.
   - predicted: a checkable outcome for the next run if the fix works (e.g. "no drowning", "wool collected by step 15").
   Every fix must be backed by something that actually happened. Do not invent advice. Fewer good fixes beat many weak ones.
   Do not add a new attempt for a problem whose active fix just "helped" unless it can clearly be improved.
3. RESOLVE problems that no longer need a reminder (only if the fix has helped repeatedly or the problem cannot recur).

Reply with only JSON:
{"checks": [{"problem_id": "p1", "observed": "one sentence", "verdict": "helped"}],
 "new_attempts": [{"problem_id": null, "root_cause": "...", "lesson": "...", "rationale": "...", "predicted": "..."}],
 "resolved": ["p2"],
 "biggest_mistake": "one sentence"}`;

  const response = await client.chat.completions.create({
    model,
    max_tokens: 6000,
    messages: [{ role: 'user', content: prompt }],
  });
  const text = response.choices?.[0]?.message?.content || '';
  const parsed = extractJson(text);

  const problems = JSON.parse(JSON.stringify(mem.problems));
  const byId = new Map(problems.map((p) => [p.id, p]));
  const changes = { checked: 0, added: 0, new_problems: 0, resolved: 0 };

  // 1. Grade the active fixes.
  for (const c of Array.isArray(parsed.checks) ? parsed.checks : []) {
    const p = byId.get(String(c.problem_id));
    const verdict = String(c.verdict || '').toLowerCase();
    if (!p || !VERDICTS.includes(verdict)) continue;
    const active = activeAttempt(p);
    if (!active) continue;
    active.checks = active.checks || [];
    active.checks.push({ run: provenance.run, date: provenance.date, model: provenance.model, verdict, observed: String(c.observed || '').trim() });
    changes.checked++;
  }

  // 2. Add fixes: revise an existing problem, merge into one with the same root cause, or open a new one.
  for (const a of Array.isArray(parsed.new_attempts) ? parsed.new_attempts : []) {
    const lesson = String(a.lesson || '').trim();
    if (!lesson) continue;
    let p = a.problem_id ? byId.get(String(a.problem_id)) : null;
    if (!p && a.root_cause) p = problems.find((q) => normalize(q.root_cause) === normalize(a.root_cause));
    if (!p) {
      if (!a.root_cause) continue;
      p = { id: nextProblemId(problems), root_cause: String(a.root_cause).trim(), status: 'open', created: provenance.date, attempts: [] };
      problems.push(p);
      byId.set(p.id, p);
      changes.new_problems++;
    }
    p.status = 'open';
    p.attempts.push({
      lesson,
      rationale: String(a.rationale || '').trim(),
      predicted: String(a.predicted || '').trim(),
      model: provenance.model,
      role: provenance.role,
      run: provenance.run,
      date: provenance.date,
      checks: [],
    });
    changes.added++;
  }

  // 3. Resolve.
  for (const id of Array.isArray(parsed.resolved) ? parsed.resolved : []) {
    const p = byId.get(String(id));
    if (p && p.status !== 'resolved' && !p.attempts.some((a) => a.run === provenance.run)) {
      p.status = 'resolved';
      changes.resolved++;
    }
  }

  // Keep the file bounded: drop resolved problems first, then the ones without recent evidence.
  while (problems.length > MAX_PROBLEMS) {
    const pool = problems.some((p) => p.status === 'resolved') ? problems.filter((p) => p.status === 'resolved') : problems;
    const oldest = pool.reduce((o, p) => (lastActivity(p) < lastActivity(o) ? p : o));
    problems.splice(problems.indexOf(oldest), 1);
  }

  const updated = { ...mem, problems };
  return {
    problems,
    lessons: activeLessons(updated),
    biggest_mistake: parsed.biggest_mistake ? String(parsed.biggest_mistake) : null,
    changes,
    usage: response.usage || null,
  };
}

// ---------- save ----------

function saveMemory(role, mem) {
  fs.mkdirSync(MEMORY_DIR, { recursive: true });
  mem.runs = mem.runs.slice(-MAX_RUNS_KEPT);
  mem.lessons = activeLessons(mem);
  fs.writeFileSync(memoryFile(role), JSON.stringify({ version: 2, lessons: mem.lessons, problems: mem.problems, runs: mem.runs }, null, 2));

  // Human-readable journal.
  const problemSections = mem.problems
    .slice()
    .sort((a, b) => (a.status === b.status ? lastActivity(b).localeCompare(lastActivity(a)) : a.status === 'resolved' ? 1 : -1))
    .flatMap((p) => [
      `### ${p.id}: ${p.root_cause}${p.status === 'resolved' ? ' (resolved)' : ''}`,
      '',
      ...p.attempts.flatMap((a, j) => [
        `${j + 1}. ${a === activeAttempt(p) ? '**[active]** ' : ''}${a.lesson}`,
        `   - Why: ${a.rationale || '-'}`,
        `   - Predicted: ${a.predicted || '-'}`,
        `   - Written: ${a.date || '?'}, model ${a.model || '?'}`,
        ...(a.checks || []).map((c) => `   - Observed ${c.date} (${c.model}): **${c.verdict}**, ${c.observed}`),
      ]),
      '',
    ]);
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
    'Written by the agent after each run. The active fix of each open problem is added to its system prompt on the next run,',
    'together with its track record. Delete this file and the .json next to it to make the agent forget.',
    '',
    '## Current lessons (active fixes)',
    '',
    ...(mem.lessons.length ? mem.lessons.map((l, i) => `${i + 1}. ${l}`) : ['(none yet)']),
    '',
    '## Problems and fix attempts',
    '',
    ...(problemSections.length ? problemSections : ['(none yet)', '']),
    '## Run history (newest first)',
    '',
    '| Date | Model | Success | Steps | Deaths | End reason | Biggest mistake (self-reported) |',
    '|---|---|---|---|---|---|---|',
    ...rows,
    '',
  ].join('\n');
  fs.writeFileSync(path.join(MEMORY_DIR, `${role}.md`), md);
}

module.exports = { loadMemory, formatForPrompt, reflect, saveMemory, activeLessons };
