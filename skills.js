// Higher-level skills used by the "house" role: crafting, hunting and building a small house.
// The LLM decides when to use them; these functions do the low-level Mineflayer work.
const { Vec3 } = require('vec3');
const { Movements, goals } = require('mineflayer-pathfinder');

// House layout, relative to the origin corner (x0, y0, z0); y0 is the first air layer above the ground.
// Outer footprint 4x4, walls 2 high, flat roof at y0+2, 2x2 interior, door gap at (1, *, 0).
const HOUSE_SIZE = 4;
const DOOR = { x: 1, z: 0 };
const BED_FOOT = { x: 1, z: 1 }; // bed head goes to (1, 2): the bot places it facing +z from outside the door
const BED_SPOT = { x: 1, z: -2 }; // where the bot stands to place the bed

function houseLayout(o) {
  const walls = [];
  const roof = [];
  for (let dy = 0; dy < 2; dy++) {
    for (let x = 0; x < HOUSE_SIZE; x++) {
      for (let z = 0; z < HOUSE_SIZE; z++) {
        const edge = x === 0 || z === 0 || x === HOUSE_SIZE - 1 || z === HOUSE_SIZE - 1;
        const door = x === DOOR.x && z === DOOR.z;
        if (edge && !door) walls.push(new Vec3(o.x + x, o.y + dy, o.z + z));
      }
    }
  }
  for (let x = 0; x < HOUSE_SIZE; x++) {
    for (let z = 0; z < HOUSE_SIZE; z++) roof.push(new Vec3(o.x + x, o.y + 2, o.z + z));
  }
  return {
    walls,
    roof,
    bedCells: [new Vec3(o.x + BED_FOOT.x, o.y, o.z + BED_FOOT.z), new Vec3(o.x + BED_FOOT.x, o.y, o.z + BED_FOOT.z + 1)],
  };
}

const HOUSE_BLOCKS = houseLayout(new Vec3(0, 0, 0)).walls.length + HOUSE_SIZE * HOUSE_SIZE; // 22 + 16 = 38

function createSkills(bot, getMcData, { withAbort, progress = () => {} }) {
  const reportProgress = progress;
  let houseOrigin = null; // set once a site has been chosen, so build_house can resume
  let disconnected = false;
  bot.once('end', () => { disconnected = true; });
  let deathCount = 0; // a respawn teleports the bot, so movement-based skills must stop on death
  bot.on('death', () => { deathCount++; });
  // Long skills check this in their loops: stop on timeout (isAborted) or when the bot leaves the server.
  const shouldStop = (isAborted) => disconnected || isAborted();

  const isSolid = (b) => Boolean(b && b.boundingBox === 'block');
  const isClear = (b) =>
    Boolean(b && (b.name === 'air' || b.name === 'cave_air' || (b.boundingBox === 'empty' && !/water|lava|bed|fire/.test(b.name))));
  const isGround = (b) => isSolid(b) && !/leaves|log|glass|ice|crafting_table|_bed/.test(b.name);

  const countItems = (pred) => bot.inventory.items().filter((i) => pred(i.name)).reduce((s, i) => s + i.count, 0);
  const planksCount = () => countItems((n) => n.endsWith('_planks'));

  function buildMovements() {
    const m = new Movements(bot);
    m.canDig = false; // never dig through our own walls
    m.scafoldingBlocks = []; // never place planks/dirt as scaffolding
    m.liquidCost = 5; // prefer land routes
    return m;
  }

  async function gotoGoal(goal, ms = 20000) {
    await withAbort(bot.pathfinder.goto(goal), ms);
  }

  // ---------- crafting ----------

  function itemCandidates(name) {
    const mc = getMcData();
    const n = String(name).toLowerCase().trim().replace(/^minecraft:/, '').replace(/\s+/g, '_');
    if (['planks', 'plank', 'wood_planks', 'wooden_planks'].includes(n)) {
      return mc.itemsArray.filter((i) => i.name.endsWith('_planks')).map((i) => i.id);
    }
    if (n === 'bed' || n === 'beds') {
      // white_bed first: sheep are usually white, so its recipe is the most useful one to describe.
      return mc.itemsArray
        .filter((i) => i.name.endsWith('_bed'))
        .sort((a, b) => (b.name === 'white_bed') - (a.name === 'white_bed'))
        .map((i) => i.id);
    }
    const item = mc.itemsByName[n];
    if (!item) throw new Error(`Unknown item "${name}". Use names like "oak_planks", "crafting_table", "white_bed".`);
    return [item.id];
  }

  function describeRecipe(itemId) {
    const mc = getMcData();
    const all = bot.recipesAll(itemId, null, true);
    // Beds also have "re-dye an existing bed" recipes; describe the wool recipe instead.
    const recipe = all.find((r) => r.delta.some((d) => d.count < 0 && /_wool$/.test(mc.items[d.id]?.name || ''))) || all[0];
    if (!recipe) return 'no known recipe';
    const needs = recipe.delta.filter((d) => d.count < 0).map((d) => `${-d.count} ${mc.items[d.id]?.name}`);
    return `${needs.join(' + ')} -> ${recipe.result.count} ${mc.items[itemId].name}`;
  }

  // Resolve once no inventory slot has changed for quietMs (or after maxMs).
  function waitForInventorySettled(quietMs = 300, maxMs = 3000) {
    return new Promise((resolve) => {
      let quietTimer;
      const finish = () => {
        clearTimeout(quietTimer);
        clearTimeout(maxTimer);
        bot.inventory.removeListener('updateSlot', onUpdate);
        resolve();
      };
      const onUpdate = () => {
        clearTimeout(quietTimer);
        quietTimer = setTimeout(finish, quietMs);
      };
      const maxTimer = setTimeout(finish, maxMs);
      quietTimer = setTimeout(finish, quietMs);
      bot.inventory.on('updateSlot', onUpdate);
    });
  }

  // How many times the recipe can be crafted with the current inventory.
  function maxCraftTimes(recipe) {
    let times = Infinity;
    for (const d of recipe.delta) {
      if (d.count >= 0) continue;
      const have = bot.inventory.items().filter((i) => i.type === d.id).reduce((s, i) => s + i.count, 0);
      times = Math.min(times, Math.floor(have / -d.count));
    }
    return Number.isFinite(times) ? times : 0;
  }

  // Find a spot next to the bot to place a block (e.g. a crafting table), outside the house footprint.
  function findPlaceSpot() {
    const me = bot.entity.position.floored();
    for (let r = 1; r <= 3; r++) {
      for (let dx = -r; dx <= r; dx++) {
        for (let dz = -r; dz <= r; dz++) {
          if (Math.max(Math.abs(dx), Math.abs(dz)) !== r) continue;
          for (const dy of [-1, 0, -2, 1]) {
            const ground = bot.blockAt(me.offset(dx, dy, dz));
            const above = bot.blockAt(me.offset(dx, dy + 1, dz));
            const above2 = bot.blockAt(me.offset(dx, dy + 2, dz));
            if (!isSolid(ground) || !isClear(above) || !isClear(above2)) continue;
            if (above.name !== 'air' && above.name !== 'cave_air') continue;
            if (houseOrigin && inFootprint(above.position, 1)) continue;
            return ground;
          }
        }
      }
    }
    return null;
  }

  async function ensureCraftingTable() {
    const mc = getMcData();
    let table = bot.findBlock({ matching: mc.blocksByName.crafting_table.id, maxDistance: 32 });
    if (!table) {
      const item = bot.inventory.items().find((i) => i.name === 'crafting_table');
      if (!item) throw new Error('This recipe needs a crafting table. Craft one first (4 planks) with craft_item("crafting_table", 1).');
      const ground = findPlaceSpot();
      if (!ground) throw new Error('No free spot next to the bot to place the crafting table. Move somewhere flatter.');
      await bot.equip(item, 'hand');
      await bot.placeBlock(ground, new Vec3(0, 1, 0));
      table = bot.blockAt(ground.position.offset(0, 1, 0));
    }
    if (bot.entity.position.distanceTo(table.position.offset(0.5, 0.5, 0.5)) > 4) {
      await gotoGoal(new goals.GoalNear(table.position.x, table.position.y, table.position.z, 2));
    }
    return table;
  }

  async function craftItem({ item_name, count }) {
    const mc = getMcData();
    const wanted = Math.max(1, Math.min(64, parseInt(count, 10) || 1));
    const ids = itemCandidates(item_name);
    let made = 0;
    let usedTable = false;
    for (const id of ids) {
      if (made >= wanted) break;
      let table = null;
      let recipe = bot.recipesFor(id, null, 1, null)[0];
      if (!recipe && bot.recipesAll(id, null, true).length) {
        // Only fetch/place a table if we actually hold the ingredients for a table recipe.
        const tableRecipePossible = bot.recipesFor(id, null, 1, true)[0];
        if (!tableRecipePossible) continue;
        table = await ensureCraftingTable();
        usedTable = true;
        recipe = bot.recipesFor(id, null, 1, table)[0];
      }
      if (!recipe) continue;
      const itemName = mc.items[id].name;
      // Craft one batch at a time. Crafting several in one bot.craft call fails with "missing ingredient"
      // because the server's inventory updates arrive late, so wait for the inventory to settle between crafts.
      let failures = 0;
      while (made < wanted && failures < 2) {
        await waitForInventorySettled();
        recipe = bot.recipesFor(id, null, 1, table)[0];
        if (!recipe || maxCraftTimes(recipe) < 1) break;
        const prev = countItems((n) => n === itemName);
        try {
          await bot.craft(recipe, 1, table);
        } catch (err) {
          failures++;
          continue;
        }
        await waitForInventorySettled();
        const gained = countItems((n) => n === itemName) - prev;
        if (gained <= 0) failures++;
        else made += gained;
      }
    }
    if (made === 0) {
      const recipes = ids.slice(0, 3).map(describeRecipe).join('; ');
      throw new Error(`Cannot craft "${item_name}": missing ingredients. Recipe: ${recipes}.`);
    }
    return `Crafted ${made} ${item_name}${usedTable ? ' (at a crafting table)' : ''}. Planks now: ${planksCount()}.`;
  }

  // ---------- hunting ----------

  const NOT_MOBS = new Set(['item', 'arrow', 'experience_orb', 'player', 'falling_block', 'item_frame', 'painting']);

  function visibleMobs() {
    const counts = {};
    for (const e of Object.values(bot.entities)) {
      if (e === bot.entity || NOT_MOBS.has(e.name) || !e.name) continue;
      if (e.position.distanceTo(bot.entity.position) > 48) continue;
      counts[e.name] = (counts[e.name] || 0) + 1;
    }
    return counts;
  }

  function describeMobs() {
    const entries = Object.entries(visibleMobs());
    return entries.length ? entries.map(([n, c]) => `${n} x${c}`).join(', ') : 'none';
  }

  const DIRECTIONS = { north: [0, -1], south: [0, 1], east: [1, 0], west: [-1, 0] };

  // Walk up to `distance` blocks in a compass direction, in short legs (long paths into unloaded
  // chunks fail). Stops early once a `look_for` mob is visible.
  async function explore({ direction, distance, look_for }, isAborted) {
    const dir = DIRECTIONS[String(direction).toLowerCase().trim()];
    if (!dir) throw new Error('direction must be one of: north, south, east, west.');
    const total = Math.max(16, Math.min(200, parseInt(distance, 10) || 64));
    const lookFor = look_for ? String(look_for).toLowerCase().trim() : null;
    const start = bot.entity.position.clone();
    const seen = () => lookFor && bot.nearestEntity((e) => e.name === lookFor && e.position.distanceTo(bot.entity.position) < 48);
    let walked = 0;
    let stuck = 0;
    const deathsAtStart = deathCount;
    // Stop within 3 blocks of the target distance: the last few blocks can't count as "progress".
    while (total - walked > 3 && !seen()) {
      if (deathCount !== deathsAtStart) throw new Error(`Died while exploring after ${walked} blocks ${direction}. You respawned at the world spawn without your items.`);
      if (shouldStop(isAborted)) throw new Error(disconnected ? 'bot disconnected' : 'aborted');
      const p = bot.entity.position;
      const leg = Math.min(24, total - walked);
      let legError = null;
      try {
        await gotoGoal(new goals.GoalNearXZ(p.x + dir[0] * leg, p.z + dir[1] * leg, 3), 30000);
      } catch (err) {
        legError = err.message;
      }
      const before = walked;
      walked = Math.round(Math.hypot(bot.entity.position.x - start.x, bot.entity.position.z - start.z));
      progress(`explore ${direction}: ${walked}/${total} blocks${legError ? ` (path problem: ${legError})` : ''}`);
      // A leg that failed or barely moved counts as stuck (the pathfinder can "finish" without moving).
      if (legError || walked - before < 3) {
        if (++stuck >= 2) break; // blocked (water, cliff...): report how far we got
      } else {
        stuck = 0;
      }
    }
    if (deathCount !== deathsAtStart) throw new Error(`Died while exploring ${direction}. You respawned at the world spawn without your items.`);
    const here = bot.entity.position.floored();
    const found = seen();
    return (
      `Walked ${walked} blocks ${direction} to (${here.x}, ${here.y}, ${here.z}).` +
      (lookFor ? (found ? ` Found ${lookFor} ${Math.round(found.position.distanceTo(bot.entity.position))} blocks away.` : ` No ${lookFor} seen yet.`) : '') +
      ` Mobs visible: ${describeMobs()}.`
    );
  }

  async function huntOnce(mobName, isAborted) {
    const target = bot.nearestEntity((e) => e.name === mobName && e.position.distanceTo(bot.entity.position) < 48);
    if (!target) {
      throw new Error(`No ${mobName} within 48 blocks. Mobs visible: ${describeMobs()}. Use explore(direction, distance, "${mobName}") to search further.`);
    }
    const deathPos = target.position.clone();
    progress(`hunt: chasing ${mobName} ${Math.round(target.position.distanceTo(bot.entity.position))} blocks away`);
    bot.pathfinder.setGoal(new goals.GoalFollow(target, 1.5), true);
    let lastHit = 0;
    try {
      while (target.isValid) {
        if (shouldStop(isAborted)) throw new Error(disconnected ? 'bot disconnected' : 'aborted');
        deathPos.update(target.position);
        const d = target.position.distanceTo(bot.entity.position);
        if (d <= 3 && Date.now() - lastHit > 650) {
          await bot.lookAt(target.position.offset(0, target.height * 0.6, 0), true);
          bot.attack(target);
          lastHit = Date.now();
        }
        await new Promise((r) => setTimeout(r, 150));
      }
    } finally {
      bot.pathfinder.setGoal(null);
    }
    // Pick up the drops.
    await new Promise((r) => setTimeout(r, 600));
    const drops = Object.values(bot.entities).filter(
      (e) => e.name === 'item' && e.position.distanceTo(deathPos) < 6
    );
    for (const drop of drops) {
      if (!drop.isValid) continue;
      try {
        await gotoGoal(new goals.GoalBlock(Math.floor(drop.position.x), Math.floor(drop.position.y), Math.floor(drop.position.z)), 8000);
      } catch {
        // Drop may have been picked up already or be unreachable; not fatal.
      }
    }
  }

  async function hunt({ mob_name, count }, isAborted) {
    const name = String(mob_name || 'sheep').toLowerCase().trim();
    const n = Math.max(1, Math.min(5, parseInt(count, 10) || 1));
    const woolBefore = countItems((x) => x.endsWith('_wool'));
    let killed = 0;
    for (let i = 0; i < n; i++) {
      try {
        await huntOnce(name, isAborted);
        progress(`hunt: killed ${name} ${i + 1}/${n}, wool now ${countItems((x) => x.endsWith('_wool'))}`);
        killed++;
      } catch (err) {
        if (killed === 0) throw err;
        break;
      }
    }
    const wool = countItems((x) => x.endsWith('_wool'));
    return `Killed ${killed} ${name}. Wool: ${woolBefore} -> ${wool}.`;
  }

  // ---------- building ----------

  function inFootprint(p, margin = 0) {
    if (!houseOrigin) return false;
    const o = houseOrigin;
    return p.x >= o.x - margin && p.x < o.x + HOUSE_SIZE + margin && p.z >= o.z - margin && p.z < o.z + HOUSE_SIZE + margin;
  }

  function siteOk(o) {
    for (let x = 0; x < HOUSE_SIZE; x++) {
      for (let z = 0; z < HOUSE_SIZE; z++) {
        if (!isGround(bot.blockAt(o.offset(x, -1, z)))) return false;
        for (let dy = 0; dy < 3; dy++) if (!isClear(bot.blockAt(o.offset(x, dy, z)))) return false;
      }
    }
    // The spot in front of the door, where the bot stands to place the bed, must be standable.
    const s = o.offset(BED_SPOT.x, 0, BED_SPOT.z);
    const doorStep = o.offset(DOOR.x, 0, -1);
    return (
      isSolid(bot.blockAt(s.offset(0, -1, 0))) && isClear(bot.blockAt(s)) && isClear(bot.blockAt(s.offset(0, 1, 0))) &&
      isClear(bot.blockAt(doorStep)) && isClear(bot.blockAt(doorStep.offset(0, 1, 0)))
    );
  }

  function findSite() {
    const me = bot.entity.position.floored();
    const offsets = [];
    for (let dx = -12; dx <= 12; dx++) for (let dz = -12; dz <= 12; dz++) offsets.push([dx, dz]);
    offsets.sort((a, b) => a[0] ** 2 + a[1] ** 2 - (b[0] ** 2 + b[1] ** 2));
    for (const [dx, dz] of offsets) {
      for (const dy of [0, -1, 1, -2, 2, -3, 3]) {
        const o = new Vec3(me.x + dx, me.y + dy, me.z + dz);
        if (siteOk(o)) return o;
      }
    }
    return null;
  }

  // Standing spots two blocks outside each wall.
  function standingSpots() {
    const o = houseOrigin;
    const s = [];
    for (const i of [1, 2]) {
      s.push(o.offset(i, 0, -2), o.offset(i, 0, HOUSE_SIZE + 1), o.offset(-2, 0, i), o.offset(HOUSE_SIZE + 1, 0, i));
    }
    return s;
  }

  function botOverlapsFootprint() {
    const p = bot.entity.position;
    const o = houseOrigin;
    return p.x + 0.3 > o.x && p.x - 0.3 < o.x + HOUSE_SIZE && p.z + 0.3 > o.z && p.z - 0.3 < o.z + HOUSE_SIZE;
  }

  async function getInReach(pos) {
    const eye = bot.entity.position.offset(0, bot.entity.height, 0);
    if (!botOverlapsFootprint() && eye.distanceTo(pos.offset(0.5, 0.5, 0.5)) <= 4.5) return;
    const spots = standingSpots().sort((a, b) => a.distanceTo(pos) - b.distanceTo(pos));
    let lastErr;
    for (const spot of spots.slice(0, 3)) {
      try {
        await gotoGoal(new goals.GoalNear(spot.x, spot.y, spot.z, 1));
        if (!botOverlapsFootprint()) return;
      } catch (err) {
        lastErr = err;
      }
    }
    throw new Error(`Could not reach a spot to build from (${lastErr ? lastErr.message : 'blocked'}).`);
  }

  const DIRS = [new Vec3(0, -1, 0), new Vec3(1, 0, 0), new Vec3(-1, 0, 0), new Vec3(0, 0, 1), new Vec3(0, 0, -1), new Vec3(0, 1, 0)];

  async function placePlankAt(pos) {
    let target = bot.blockAt(pos);
    if (isSolid(target)) return false;
    let ref = null;
    for (const d of DIRS) {
      const n = bot.blockAt(pos.plus(d));
      if (isSolid(n) && !/_bed|crafting_table/.test(n.name)) { ref = n; break; }
    }
    if (!ref) return null; // no neighbour to place against yet; try again in a later pass
    await getInReach(pos);
    target = bot.blockAt(pos);
    if (target && target.name !== 'air' && target.name !== 'cave_air') await bot.dig(target); // grass, flowers...
    const planks = bot.inventory.items().find((i) => i.name.endsWith('_planks'));
    if (!planks) throw new Error('Ran out of planks while building. Collect more logs and craft planks, then call build_house again.');
    await bot.equip(planks, 'hand');
    await bot.placeBlock(ref, pos.minus(ref.position));
    return true;
  }

  function bedPlaced() {
    if (!houseOrigin) return false;
    return houseLayout(houseOrigin).bedCells.every((c) => /_bed$/.test(bot.blockAt(c)?.name || ''));
  }

  async function placeBed() {
    const bed = bot.inventory.items().find((i) => i.name.endsWith('_bed'));
    if (!bed) throw new Error('No bed in inventory. Craft one: 3 wool (same colour) + 3 planks at a crafting table, e.g. craft_item("white_bed", 1).');
    const o = houseOrigin;
    const { bedCells } = houseLayout(o);
    for (const c of bedCells) {
      const b = bot.blockAt(c);
      if (b && b.name !== 'air' && b.name !== 'cave_air') {
        await getInReach(c);
        await bot.dig(b);
      }
    }
    // Stand straight in front of the door so the bed points into the house (+z).
    const spot = o.offset(BED_SPOT.x, 0, BED_SPOT.z);
    await gotoGoal(new goals.GoalBlock(spot.x, spot.y, spot.z));
    await bot.equip(bed, 'hand');
    const ground = bot.blockAt(bedCells[0].offset(0, -1, 0));
    await bot.lookAt(ground.position.offset(0.5, 1, 0.5), true);
    await bot.placeBlock(ground, new Vec3(0, 1, 0));
    if (!bedPlaced()) throw new Error('The bed was placed but did not end up inside the house. Try build_house again.');
  }

  function houseStatus() {
    if (!houseOrigin) return null;
    const { walls, roof } = houseLayout(houseOrigin);
    const missing = [...walls, ...roof].filter((p) => !isSolid(bot.blockAt(p))).length;
    return { origin: { x: houseOrigin.x, y: houseOrigin.y, z: houseOrigin.z }, missing_blocks: missing, bed_inside: bedPlaced() };
  }

  async function buildHouse(_input, isAborted) {
    if (!houseOrigin) {
      const hasBed = bot.inventory.items().some((i) => i.name.endsWith('_bed'));
      if (!hasBed) throw new Error('Craft a bed before building: the bed is placed first, then the walls and roof.');
      if (planksCount() < HOUSE_BLOCKS) {
        throw new Error(`Not enough planks: have ${planksCount()}, need ${HOUSE_BLOCKS}. 1 log = 4 planks.`);
      }
      const site = findSite();
      if (!site) throw new Error('No flat, clear 4x4 spot within 12 blocks. move_to a flatter, open area and try again.');
      houseOrigin = site;
      progress(`build: chose site at (${site.x}, ${site.y}, ${site.z})`);
    }
    const mainMovements = bot.pathfinder.movements;
    bot.pathfinder.setMovements(buildMovements());
    try {
      if (!bedPlaced()) {
        progress('build: placing the bed');
        await placeBed();
        progress('build: bed placed');
      }
      const { walls, roof } = houseLayout(houseOrigin);
      let todo = [...walls, ...roof].filter((p) => !isSolid(bot.blockAt(p)));
      const missingPlanks = todo.length - planksCount();
      if (missingPlanks > 0) throw new Error(`Not enough planks to finish: need ${todo.length}, have ${planksCount()}.`);
      // Place in passes: a block can only go where it has a solid neighbour (walls up first, then the roof).
      while (todo.length) {
        let progress = false;
        for (const p of todo) {
          if (shouldStop(isAborted)) throw new Error(disconnected ? 'bot disconnected' : 'aborted');
          let placed = null;
          try {
            placed = await placePlankAt(p);
          } catch (err) {
            if (/Ran out of planks/.test(err.message)) throw err;
            // Retry this block in the next pass.
          }
          if (placed !== null) progress = true;
        }
        const left = todo.filter((q) => !isSolid(bot.blockAt(q))).length;
        reportProgress(`build: ${HOUSE_BLOCKS - left}/${HOUSE_BLOCKS} blocks placed`);
        const remaining = todo.filter((p) => !isSolid(bot.blockAt(p)));
        if (!progress || remaining.length === todo.length) {
          throw new Error(`Building stalled with ${remaining.length} blocks missing. Call build_house again to retry.`);
        }
        todo = remaining;
      }
    } finally {
      bot.pathfinder.setMovements(mainMovements);
    }
    const s = houseStatus();
    return `House at ${JSON.stringify(s.origin)}: ${s.missing_blocks} blocks missing, bed inside: ${s.bed_inside}.`;
  }

  function houseComplete() {
    const s = houseStatus();
    return Boolean(s && s.missing_blocks === 0 && s.bed_inside);
  }

  function observationExtras() {
    const mc = getMcData();
    const table = bot.findBlock({ matching: mc.blocksByName.crafting_table.id, maxDistance: 32 });
    const sheep = bot.nearestEntity((e) => e.name === 'sheep');
    return {
      planks: planksCount(),
      wool: countItems((n) => n.endsWith('_wool')),
      beds_in_inventory: countItems((n) => n.endsWith('_bed')),
      crafting_table_nearby: table ? { position: table.position, distance: Math.round(table.position.distanceTo(bot.entity.position)) } : null,
      nearest_sheep: sheep
        ? { position: sheep.position.floored(), distance: Math.round(sheep.position.distanceTo(bot.entity.position)) }
        : null,
      house: houseStatus(),
    };
  }

  return { craftItem, hunt, explore, buildHouse, houseComplete, houseStatus, observationExtras, HOUSE_BLOCKS };
}

module.exports = { createSkills, HOUSE_BLOCKS };
