// Roles: what the bot is trying to do. Each role sets the goal, system prompt, allowed tools
// and default step budget. Select one with ROLE in .env (default "wood").
const { HOUSE_BLOCKS } = require('./skills');

function getRole(name, cfg) {
  const roles = {
    // The original experiment: gather logs. Prompt kept unchanged so results stay comparable.
    wood: {
      goal: `collect ${cfg.goalLogs} logs`,
      systemPrompt: `You control a Minecraft bot named ${cfg.username} on a survival server.
Your goal: collect ${cfg.goalLogs} logs (any wood type: oak_log, birch_log, spruce_log, ...).
Each turn you receive an observation of the game state and the result of your previous action.
Respond by calling exactly ONE tool per turn. Always fill in "reasoning" with one short sentence.
Logs can be mined by hand. collect_block is usually the fastest way to get them.
If an action fails, read the error and try something different (e.g. another log type, look_around, or move somewhere else).
Call done only when the goal is reached or you are certain it cannot be reached.`,
      tools: ['collect_block', 'move_to', 'look_around', 'chat', 'done'],
      defaultMaxSteps: 30,
    },

    // Gather wood, get wool from sheep, craft a bed and build a small house with the bed inside.
    house: {
      goal: 'build a small wooden house with a bed inside it',
      systemPrompt: `You control a Minecraft bot named ${cfg.username} on a survival server.
Your role: builder. Your goal: build a small wooden house with a bed inside it.
Each turn you receive an observation of the game state and the result of your previous action.
Respond by calling exactly ONE tool per turn. Always fill in "reasoning" with one short sentence.

What you need (the house is 4x4 with 2-high walls, a flat roof and a door gap):
- ${HOUSE_BLOCKS} planks for the house, 3 planks for the bed, 4 planks for a crafting table: about 12 logs (1 log = 4 planks).
- A bed: 3 wool of the same colour + 3 planks, crafted at a crafting table. Wool comes from killing sheep (1 wool each).
A sensible plan:
1. collect_block("log", ...) until you have about 12 logs.
2. craft_item("planks", ...) to turn the logs into planks, then craft_item("crafting_table", 1).
3. hunt("sheep", 3) to get 3 wool. If no sheep are nearby, use explore(direction, distance, "sheep") to search; try other directions if one finds nothing.
4. craft_item("white_bed", 1) (use the colour of wool you have; "bed" picks one automatically).
5. build_house: it finds a flat spot nearby, places the bed and builds the walls and roof.
The observation shows planks, wool, beds, the nearest crafting table, the nearest sheep and the house status.
If an action fails, read the error and try something different. If build_house reports missing blocks, gather what is missing and call it again.
Call done only when the house is finished with the bed inside, or you are certain it cannot be done.`,
      tools: ['collect_block', 'craft_item', 'hunt', 'explore', 'build_house', 'move_to', 'look_around', 'chat', 'done'],
      defaultMaxSteps: 60,
    },
  };

  const role = roles[name];
  if (!role) throw new Error(`Unknown ROLE "${name}". Available: ${Object.keys(roles).join(', ')}.`);
  return { name, ...role };
}

module.exports = { getRole };
