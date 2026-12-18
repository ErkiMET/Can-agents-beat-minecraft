# Spec Delta

## Purpose

Defines the three role-bound player agents that play the game through mine-ai-mcp tools, coordinate through public chat and pursue the goal of defeating the Ender Dragon.

## ADDED Requirements

### Requirement: Three players with fixed roles
The system SHALL run three player agents bound to fixed roles — Portal-Nether (`Fireboy`), Miner-Smith (`WillSmith`), and Pearls-Navigator (`Vihreakuula`). Each role's instructions SHALL state its 13-step ladder duties, the shared Ender Dragon goal, and every teammate's name and role. Bot names SHALL be unique, 3–16 chars of `[A-Za-z0-9_]`, and SHALL NOT be `Server`, `Rcon`, a special-power name, or a Minecraft entity, block or item name.

#### Scenario: Roles are assigned at start
- **WHEN** a run starts
- **THEN** each of the active players receives exactly one distinct role, and the run log records which bot holds which role

#### Scenario: Invalid bot name
- **WHEN** a role definition uses a bot name that breaks the name rules
- **THEN** startup refuses and reports the name and the rule it breaks

#### Scenario: End game is shared
- **WHEN** the team has entered the End
- **THEN** every player's instructions allow it to work on the crystals and the dragon regardless of its role

### Requirement: Ladder duties per role
Only the Portal-Nether SHALL be told to mine diamonds, for its own diamond pickaxe. The Miner-Smith SHALL make the Nether kits. The Pearls-Navigator SHALL also gather wood and supplies, prepare the Nether trip and hunt endermen for pearls before it. The shared goal SHALL send the whole team into the Nether as one group to find the fortress and collect blaze rods. No role's instructions SHALL ask for wool before the stronghold.

#### Scenario: Ladder duties have one owner each
- **WHEN** the role instructions are built
- **THEN** only the Portal-Nether's tell it to mine diamonds, the Miner-Smith's tell it to make the Nether kits in that order without diamonds, the Pearls-Navigator's tell it to hunt endermen for pearls before the Nether, the shared goal names the fortress and blaze rods as a whole-team task, and no role's text mentions wool before the stronghold

### Requirement: Food and fuel duties
The Pearls-Navigator SHALL be told to gather food for the team first, cook meat before handing it out, and hand food out at the portal meetup and on a chat request. The Portal-Nether and the Miner-Smith SHALL be told to get 3 food items on the surface first, to leave food for the team to the Pearls-Navigator, and to feed themselves when an animal is near. No shared tip SHALL say to get food first. Every role SHALL be told to mine coal ore in sight, with any pickaxe, and to smelt with coal.

#### Scenario: Food duties have one owner
- **WHEN** the role instructions are built
- **THEN** only the Pearls-Navigator's tell it to gather and cook food for the team, the Portal-Nether's and the Miner-Smith's ask for at least 3 food items on the surface and tell them to feed themselves when an animal is near, and the shared tips no longer say to get food before mining

#### Scenario: Coal for smelting
- **WHEN** the role instructions are built
- **THEN** every role's text tells it to mine coal ore with any pickaxe and smelt with coal

### Requirement: Per-role tool access
Each player SHALL be offered only its role's mine-ai-mcp tools: common tools (observe, move, survive, build basics, hand over items, use portals) plus its role-specific ladder actions. Any other tool call SHALL be refused before reaching the game. Role tool lists SHALL be a subset of a fixed code-defined pool that excludes `debug_*`, `raw_action`, `note_save`, `note_read`, `read_recent_events` (loop-only), `query_bot_data`, and `set_survival_policy`.

#### Scenario: Excluded tool cannot be added
- **WHEN** a harness or configuration change adds `raw_action` to a role's tool list
- **THEN** the run refuses to start and reports the tool that is outside the allowed pool

#### Scenario: Out-of-role tool is refused
- **GIVEN** the Miner-Smith's tool list does not include `build_structure`
- **WHEN** the Miner-Smith's model calls `build_structure`
- **THEN** the call is refused with an error naming the allowed tools, and nothing happens in the game

#### Scenario: Every role smelts its own iron
- **WHEN** any player holds raw iron and needs an iron ingot
- **THEN** `smelt_item` is among its offered tools

#### Scenario: Every role can enter the End
- **WHEN** the team is ready to enter the End
- **THEN** every player has the End portal entry tool and the end-game tools, regardless of its role

### Requirement: Intent before every action
Every tool call a player makes SHALL carry a one-line intent in mine-ai-mcp's required `rationale` argument. An empty rationale SHALL be refused before it reaches the game. A rationale over 200 characters SHALL be cut at a word boundary ending with `...`, with `rationale_truncated: true` logged. Line breaks are joined into one line.

#### Scenario: Action with intent
- **WHEN** a player calls `collect_block` with the rationale "Mining iron at the cave north of base so the Smith can make a bucket"
- **THEN** the action is executed, and the intent and the action are both recorded in the run log, linked to each other

#### Scenario: Missing rationale
- **WHEN** a player calls a game action with an empty rationale
- **THEN** the action is refused, nothing happens in the game, and the refusal is recorded in the run log

#### Scenario: Rationale too long
- **WHEN** a player's rationale is longer than 200 characters
- **THEN** the rationale is cut at a word boundary to at most 200 characters ending with `...`, the call proceeds, and the `intent` record marks `rationale_truncated: true`

#### Scenario: Intents stay out of game chat
- **WHEN** a player states an intent
- **THEN** the intent is not sent to the in-game public chat

### Requirement: One game action per model response
A player SHALL execute at most one game-changing action per model response. Further game actions in the same response SHALL be refused, with a message telling the model to wait for the first result. Information tools are not limited.

#### Scenario: Two actions in one response
- **WHEN** a model response contains a `navigate` call and a `collect_block` call
- **THEN** only `navigate` is executed, `collect_block` is refused, and the refusal is logged

### Requirement: Bounded player context
Each player's conversation history SHALL stay within a fixed budget for the whole run. Older turns are dropped or summarised, and the player always keeps its role instructions, its latest status and the team notes. The status SHALL be refreshed before every model call and SHALL include every item the player carries. A single turn SHALL be limited to a fixed number of model calls.

#### Scenario: Long run
- **WHEN** a player has taken several hundred turns in a run
- **THEN** the context sent to the model is still within the budget, and the player still has its role instructions and latest status

#### Scenario: Status changes during a turn
- **WHEN** a tool call changes the player's inventory or health and the model is called again in the same turn
- **THEN** the prompt shows the changed status

#### Scenario: Result at the call limit
- **WHEN** a turn is stopped at the call limit right after a tool result
- **THEN** the next turn's prompt still holds that result within the limit for current results, not shortened like older ones

#### Scenario: Looping turn
- **WHEN** a player's model keeps calling tools without ending its turn
- **THEN** the turn is stopped at the call limit, the stop is logged, and the player's loop continues with a new turn

### Requirement: Recovery after death
After its bot dies and respawns, a player SHALL keep playing in its role. Its next observation SHALL tell it that it died, the cause, and that its items were dropped where it died.

#### Scenario: Player dies
- **WHEN** a player's bot is killed by a zombie
- **THEN** the player's next turn starts with a note of the death and its cause, and the player loop continues without a restart

### Requirement: Coordination through public chat
Players SHALL coordinate with each other only through the in-game public chat, by sending and reading chat messages. No other channel between players is allowed. The code-written team board is not such a channel, because players cannot write to it. Each chat line shown to a model SHALL carry the sender's role next to its bot name. A player's chat messages SHALL be at most 200 characters.

#### Scenario: Request between teammates
- **WHEN** the Miner-Smith posts in chat that it needs 3 obsidian
- **THEN** the other players see that message in their next model call as `<WillSmith (Miner-Smith)> ...` with its age

### Requirement: Chat stays visible
A player's own loop SHALL read its chat and events before every model call, and SHALL keep each message in the player's prompt with its age for 5 minutes, up to the newest 10. The model does not poll for them.

#### Scenario: Request during a long turn
- **WHEN** a teammate's request arrives while a player is in the middle of a turn
- **THEN** that player's next model call in the same turn shows the request, and later calls keep showing it until it is 5 minutes old

#### Scenario: Chat flood
- **WHEN** a player tries to send more chat messages than the per-player rate limit allows
- **THEN** the extra messages are refused in code before they reach the game, the refusal is logged, and the bot is not kicked by the server's spam protection

#### Scenario: Chat message too long
- **WHEN** a player tries to send a chat message longer than 200 characters
- **THEN** the message is refused in code before it reaches the game, and the refusal is logged

### Requirement: Team board
Every player's prompt SHALL show a team board written by code: the base position, the shared chest's position once it is placed, the ladder steps the team has verifiably reached, that player's next step, and its teammates. The next step SHALL be the first unreached step in the role's own range, or the role's standing duty when that range is done or empty. From the step of entering the End, all players SHALL have the same next step. Base and chest positions SHALL come only from the current run.

#### Scenario: Next step moves on
- **GIVEN** the Portal-Nether player's next step is flint and steel
- **WHEN** the ladder tracker verifies flint and steel
- **THEN** that player's next model call shows the nether portal as its next step

#### Scenario: Claim without evidence
- **WHEN** a player says in chat that it has built the portal, but the ladder tracker has no evidence
- **THEN** the board does not show the step as reached

#### Scenario: Chest is placed
- **WHEN** a player's chest placement near the base succeeds
- **THEN** every player's board shows the chest's position

### Requirement: Teammates on the team board
The team board SHALL show one line per teammate with its live position, its distance and whether it is moving or waiting, taken from the status that teammate's own loop last fetched. The line SHALL say when that status is unknown or older than 60 seconds.

#### Scenario: Teammate on the move
- **GIVEN** Vihreakuula's last status shows it navigating
- **WHEN** Fireboy's next prompt is built
- **THEN** Fireboy's board shows Vihreakuula's current position, its distance from Fireboy and that it is moving

#### Scenario: Teammate status is stale
- **WHEN** a teammate's last status is older than 60 seconds or missing
- **THEN** its board line says so and shows no state as current

### Requirement: The player who asks for help waits
Every role's instructions SHALL say: a player that asks teammates for help or an item stays where it is, says in chat that it is waiting there, and moves only to escape danger; the teammate who helps comes to it, and brings an item with `drop_item` and `to_player`, which walks to where the recipient is now.

#### Scenario: Meeting rule in every role
- **WHEN** the role instructions are built
- **THEN** every role's text tells the asking player to wait and say so, and the helper to come to it with `drop_item` and `to_player`

### Requirement: Nether kits
The Miner-Smith's instructions SHALL say: mine about 30 iron ore and 12 gold ore, then make one kit per player (iron sword, shield, iron chestplate, gold boots), Pearls-Navigator first, Portal-Nether second, its own last; craft one kit per call; and hand each whole kit over in one trip, at the portal meetup or to a teammate who asks and waits. A kit is not finished without gold boots.

#### Scenario: Kit order and contents
- **WHEN** the role instructions are built
- **THEN** the Miner-Smith's text names the four kit items, 12 gold ore, the order Pearls-Navigator, Portal-Nether, itself, and the hand-over of the whole kit in one trip

#### Scenario: Waiting for the kit
- **WHEN** the role instructions are built
- **THEN** every role's text says not to enter the Nether without a kit before minute 22, and the Portal-Nether's says to wait at the portal and gather cobblestone meanwhile

### Requirement: Crafts are lowered to what the player can make
In the `before_tool_callback`, a `craft_item` call whose items need more metal ingots or diamonds than the player carries SHALL be lowered, item by item in the order given, to what the carried ones make; an item none of can be made is removed. If nothing can be made, or the inventory or recipes are unknown, the call goes through unchanged. A lowered call SHALL be logged with `requested_items` and noted to the player.

#### Scenario: Batch that fits
- **GIVEN** the Miner-Smith carries 40 iron ingots
- **WHEN** it calls `craft_item` for 3 shields and 3 iron chestplates, which take 27 ingots
- **THEN** the call goes through unchanged

#### Scenario: Batch beyond the carried ingots
- **GIVEN** the Miner-Smith carries 20 iron ingots
- **WHEN** it calls `craft_item` for 3 iron chestplates and 3 iron swords
- **THEN** the call runs as 2 iron chestplates and 2 iron swords, the result says the counts were lowered, and the `tool_call` record holds the original items as `requested_items`

#### Scenario: Nothing affordable
- **GIVEN** the player carries no iron ingots
- **WHEN** it calls `craft_item` for an iron chestplate
- **THEN** the call goes through unchanged and the crafting error names the recipe and the 8 missing iron ingots

#### Scenario: Craft error names the shortfall
- **WHEN** `craft_item` fails with `CRAFT_PLAN_UNAVAILABLE` for several items whose ingots together exceed what the player carries
- **THEN** the error it sees names the total ingots needed and the number carried

### Requirement: No Nether without a kit before minute 22
In the `before_tool_callback`, `enter_nether_portal` SHALL be refused (`nether_kit`) until 22 minutes into the run unless the player carries or wears gold boots, an iron or better chestplate, a shield and an iron or better sword. The refusal SHALL name the missing items and tell the player to wait at the portal and say so in chat. From minute 22, or with an unknown inventory, the call goes through.

#### Scenario: Portal-Nether without a kit
- **GIVEN** 15 minutes into the run, the Portal-Nether carries an iron pickaxe and flint and steel only
- **WHEN** it calls `enter_nether_portal`
- **THEN** the call is refused with `nether_kit`, the message names the four missing items and says to wait at the portal, and the refusal is logged

#### Scenario: Kit complete
- **GIVEN** the player wears gold boots and an iron chestplate and carries a shield and an iron sword
- **WHEN** it calls `enter_nether_portal`
- **THEN** the call goes through

#### Scenario: Time cap
- **GIVEN** 22 minutes into the run, a player without a kit
- **WHEN** it calls `enter_nether_portal`
- **THEN** the call goes through

#### Scenario: Unknown inventory
- **WHEN** a player whose inventory is unknown calls `enter_nether_portal`
- **THEN** the call goes through

### Requirement: Work is split from iron onwards
Each player SHALL be instructed to make its own wood and stone tools, then to work on its own role's steps, and never to wait for a teammate's delivery when it can make the item itself.

#### Scenario: Nobody has delivered iron
- **WHEN** the Portal-Nether player needs an iron ingot and no teammate has brought one
- **THEN** its instructions tell it to mine and smelt its own

### Requirement: Safe handover of items
Players SHALL be instructed to hand items directly to a teammate within about 30 blocks, and otherwise to leave them in the shared chest. A `drop_item` call with `in_a_hole` SHALL be refused in code unless every item in it is on a fixed junk list.

#### Scenario: Useful items into a disposal pit
- **WHEN** a player calls `drop_item` with `in_a_hole` for iron ingots
- **THEN** the call is refused with a message to use the shared chest, nothing is dropped, and the refusal is logged

#### Scenario: Junk into a disposal pit
- **WHEN** a player calls `drop_item` with `in_a_hole` for dirt and gravel only
- **THEN** the call goes through

### Requirement: Game rules come from game data
The system SHALL look up recipes, smelting, mob drops and tool requirements in the vanilla server's own data, and SHALL NOT rely on the model to know them. It SHALL read no structure, chest-loot or world-generation data. If the data is missing, the run SHALL continue without rule lines and log that once.

#### Scenario: Crafting fails for a missing ingredient
- **WHEN** a player without iron tries to craft a shield
- **THEN** the error it sees names any planks and one iron ingot and what is missing, while the run log keeps the original error

#### Scenario: Server data is missing
- **WHEN** a dry run starts on a machine without the server jar
- **THEN** the run completes without rule lines, and the log says the lookup is empty

### Requirement: Rules are shown when an item is named
When a player's intent or item arguments name a known item, the result it gets back SHALL include that item's rule, within a fixed limit per result and without repeating the same rule to the same player for 5 minutes.

#### Scenario: Wrong recipe in an intent
- **WHEN** a player collects clay with the rationale "need clay to craft a furnace"
- **THEN** the result it sees includes the furnace recipe, which is cobblestone

#### Scenario: Rule is not repeated
- **WHEN** a player names the same item in several intents within 5 minutes
- **THEN** only the first result includes that item's rule

### Requirement: Cobblestone requests mine stone
A `collect_block` request for `cobblestone` without exact coordinates SHALL be carried out as a request for `stone` when the player is known to be in the Overworld. The result the player sees SHALL say so, and the run log SHALL keep the block it asked for. In any other case the request SHALL go through unchanged.

#### Scenario: Cobblestone in the Overworld
- **GIVEN** a player in the Overworld
- **WHEN** it calls `collect_block` for 16 cobblestone
- **THEN** the game layer is asked for 16 stone, the result tells the player that stone was mined because it drops cobblestone, and the log shows both names

#### Scenario: Cobblestone elsewhere or at exact coordinates
- **WHEN** a player calls `collect_block` for cobblestone in the Nether, in an unknown dimension, or at exact coordinates
- **THEN** the request goes through unchanged

### Requirement: Item names mine the block that drops them
A `collect_block` request without exact coordinates that names a mined item instead of a block SHALL be carried out as a request for the block that drops it: `raw_iron`, `raw_gold`, `raw_copper`, `diamond`, `coal`, `lapis_lazuli`, `redstone` and `emerald` as their `_ore` block, and `flint` as `gravel`. The result the player sees SHALL say so, and the run log SHALL keep the name it asked for. Block names and requests at exact coordinates SHALL go through unchanged.

#### Scenario: Raw iron mines iron ore
- **WHEN** a player calls `collect_block` for 3 `raw_iron`
- **THEN** the game layer is asked for 3 `iron_ore`, the result tells the player that iron ore was mined because it drops raw iron, and the log shows both names

#### Scenario: Block names are unchanged
- **WHEN** a player calls `collect_block` for `iron_ore`, `gravel` or `diamond_ore`, or for `raw_iron` at exact coordinates
- **THEN** the request goes through unchanged

### Requirement: Obsidian needs a water bucket unless it is near
A `collect_block` request for obsidian without exact coordinates, from a player known to carry no `water_bucket`, SHALL go through only when existing obsidian is within 32 blocks of the player. Otherwise it SHALL be refused, and the refusal SHALL tell the player to fill its bucket with `use_bucket` at water and ask again. A request from a player carrying a `water_bucket`, a request at exact coordinates, and a request with an unknown inventory SHALL go through unchanged.

#### Scenario: Obsidian far away and no water bucket
- **GIVEN** the Portal-Nether player carries an empty bucket and the nearest obsidian is 136 blocks away
- **WHEN** it calls `collect_block` for 10 obsidian
- **THEN** the call is refused, the refusal says to fill the bucket with water first, and the log records a `refusal` with the reason `no_water_bucket`

#### Scenario: Obsidian near
- **GIVEN** a player carries no water bucket and obsidian is 20 blocks away
- **WHEN** it calls `collect_block` for obsidian
- **THEN** the request goes through unchanged

#### Scenario: Water bucket carried
- **WHEN** a player carrying a `water_bucket` calls `collect_block` for obsidian
- **THEN** the request goes through unchanged, without a block search by code

### Requirement: Water is pointed out to an empty bucket
Before each turn in the Overworld, when a player is known to carry an empty `bucket` and no `water_bucket`, code SHALL look for water, and when water is within 16 blocks the prompt header SHALL say where it is and tell the player to fill its bucket with `use_bucket`. Code SHALL NOT fill the bucket itself.

#### Scenario: Water nearby
- **GIVEN** a player carries an empty bucket and water is 6 blocks away
- **WHEN** its next turn starts
- **THEN** its prompt header names the water's distance and position and tells it to fill the bucket now

#### Scenario: No bucket or water far away
- **WHEN** a player carries no empty bucket, already carries a water bucket, is outside the Overworld, or the nearest water is over 16 blocks away
- **THEN** the prompt header has no water line

### Requirement: Eating continues to a full bar
After a player's `eat_food` call settles successfully with food below 18, code SHALL eat the same food again, without a model call, until food is 18 or more, that food runs out, a bite fails, or 10 bites have been eaten. Each extra bite SHALL be logged with `by_code: true`.

#### Scenario: One bite is not enough
- **GIVEN** a player has food 8 and carries 5 cooked mutton
- **WHEN** its `eat_food` call for cooked mutton settles with food 14
- **THEN** code eats one more cooked mutton, stops at food 18 or more, and logs that bite with `by_code: true`

#### Scenario: Food runs out
- **WHEN** a player eats its last item of a food before reaching 18
- **THEN** code eats no more

### Requirement: Cooked food is eaten first
An `eat_food` call that names a raw meat, fish or potato SHALL eat its cooked or baked form instead when the player is known to carry it. The result SHALL say so, and the log SHALL keep the name the player asked for.

#### Scenario: Raw mutton while carrying cooked mutton
- **WHEN** a player carrying raw and cooked mutton calls `eat_food` for `mutton`
- **THEN** the game layer is asked to eat `cooked_mutton`, the result says so, and the log shows both names

#### Scenario: Only raw food carried
- **WHEN** a player carrying only raw mutton, or with an unknown inventory, calls `eat_food` for `mutton`
- **THEN** the request goes through unchanged

### Requirement: Hints after failed eating and smelting
When `eat_food` fails because the player carries no such food, the result SHALL add the first hint that applies:
- a mob in the last status drops raw food per the game data: hunt the nearest, with its distance;
- the player is the Pearls-Navigator: go up to the surface and hunt animals;
- otherwise: ask the Pearls-Navigator, by its bot name, for cooked food in chat.

When `smelt_item` fails with `SMELT_FUEL_MISSING`, the result SHALL tell the player to mine coal ore nearby with any pickaxe.

#### Scenario: Out of food with an animal in view
- **GIVEN** the Portal-Nether's last status lists a cow 6 blocks away
- **WHEN** its `eat_food` call fails because it carries no such food
- **THEN** the result tells it to hunt the cow, 6 blocks away, with `collect_mob_drop`, and does not tell it to ask a teammate

#### Scenario: Out of food with no animal in view
- **WHEN** the Miner-Smith's `eat_food` call fails because it carries no such food, and its last status lists no mob that drops food
- **THEN** the result tells it to ask Vihreakuula for cooked food in chat

#### Scenario: The food carrier runs out underground
- **WHEN** the Pearls-Navigator's `eat_food` call fails because it carries no such food, and its last status lists no mob that drops food
- **THEN** the result tells it to go up to the surface and hunt, and never to ask itself for food

#### Scenario: Unknown status or game data
- **WHEN** the player's last status or the game data is unavailable
- **THEN** no animal is named, and the hint falls through to the next branch

#### Scenario: Out of fuel
- **WHEN** a `smelt_item` call fails with `SMELT_FUEL_MISSING`
- **THEN** the result tells the player to mine coal ore nearby, which any pickaxe can do

### Requirement: Food hand-overs keep a reserve
A `drop_item` call SHALL leave the giver at least 3 food items in total. Food items are the raw and cooked forms in the cooked-food table, plus bread and apple. When the call would go below 3, code SHALL lower the food counts in it so that 3 remain, and the result SHALL say so. When no food can be given without going below 3, the food in the call SHALL be refused, and the refusal SHALL say that the giver keeps its reserve.

#### Scenario: Giving away almost everything
- **GIVEN** the Pearls-Navigator carries 8 cooked mutton and no other food
- **WHEN** it calls `drop_item` with 7 cooked mutton
- **THEN** it drops 5, keeps 3, the result says the count was lowered to keep a reserve, and the log keeps the requested count

#### Scenario: Nothing to spare
- **WHEN** a player carrying 3 food items in total calls `drop_item` with 1 of them
- **THEN** the call is refused, the refusal says it keeps its reserve, and the log records a `refusal` with the reason `food_reserve`

#### Scenario: Food and gear together
- **GIVEN** a player carries 4 cooked beef and an iron chestplate
- **WHEN** it calls `drop_item` with 4 cooked beef and the iron chestplate
- **THEN** it drops 1 cooked beef and the iron chestplate, because items that are not food are unaffected

#### Scenario: Unknown inventory
- **WHEN** a player whose inventory is unknown calls `drop_item` with food
- **THEN** the call goes through unchanged

### Requirement: Empty inventory is stated
The status line SHALL say that the inventory is empty when the player is known to carry nothing, and SHALL NOT say so when the inventory is unknown.

#### Scenario: Player carries nothing
- **WHEN** the status reports an inventory with no items
- **THEN** the status line shows `inv=[empty]`

#### Scenario: Inventory is unknown
- **WHEN** the status holds no inventory
- **THEN** the status line leaves the inventory out

### Requirement: Impossible collection is refused
A request for a mob drop SHALL be refused in code when that mob cannot drop the item and the game data lists another mob that does. A request to collect a block SHALL be refused when the block needs a better pickaxe than any the player carries. The refusal SHALL name what works. When the data or the inventory is unknown, the call SHALL go through.

#### Scenario: String from sheep
- **WHEN** a player calls `collect_mob_drop` for string from sheep
- **THEN** the call is refused before the hunt starts, and the message names spiders

#### Scenario: Obsidian with an iron pickaxe
- **WHEN** a player whose best pickaxe is iron calls `collect_block` for obsidian
- **THEN** the call is refused, and the message says it needs a diamond or netherite pickaxe

#### Scenario: Worn gear stays allowed
- **WHEN** a player calls `collect_mob_drop` for a bow from a skeleton
- **THEN** the call goes through, because no mob's drop data lists a bow

### Requirement: Stone is refused without a pickaxe
A request to collect a stone-type block SHALL be refused in code when the player is known to carry no pickaxe. The refusal SHALL say to craft a wooden pickaxe first. When the inventory is unknown, the call SHALL go through.

#### Scenario: Stone without a pickaxe
- **WHEN** a player known to carry no pickaxe calls `collect_block` for stone
- **THEN** the call is refused, and the message says to craft a wooden pickaxe first

#### Scenario: Blocks that drop without a pickaxe stay allowed
- **WHEN** a player known to carry no pickaxe calls `collect_block` for a rail
- **THEN** the call goes through

### Requirement: Players only hear their team
Before a player's model sees chat or whisper events, the system SHALL remove:
- every public chat message whose sender is not one of the player bots
- every whisper whose sender is not the admin's sender (`Rcon` for RCON whispers)
- every event the player's own bot sent

This is enforced in code, not by instructions. Removed messages from other senders SHALL be recorded in the run log as filtered, with their sender.

#### Scenario: Human writes in chat
- **GIVEN** a human spectator is in the world
- **WHEN** the human sends a public chat message
- **THEN** no player's model receives it, and the run log records it as filtered with the human's name as sender

#### Scenario: Fake admin whisper
- **WHEN** anyone other than the admin's sender whispers a player
- **THEN** that player's model does not receive the whisper, and the run log records it as filtered

#### Scenario: Teammate chat passes
- **WHEN** the Miner-Smith's bot sends a public chat message
- **THEN** the other players receive it as usual

#### Scenario: Own message is not read back
- **WHEN** a player's bot has sent a chat message
- **THEN** that player's next prompt does not show the message as if a teammate had sent it

### Requirement: Long-running actions are awaited
A player SHALL follow each submitted game action until it settles. While it is pending, the player waits for it, checks its progress or cancels it based on evidence. It SHALL NOT start another foreground action until the previous result has been retrieved.

#### Scenario: Pending action
- **WHEN** a submitted action returns a pending state
- **THEN** the player waits on that action or checks its status, and only submits a new foreground action after the result has been retrieved

#### Scenario: Busy refusal
- **WHEN** the game layer refuses a new action because a previous result was not retrieved
- **THEN** the player retrieves the previous result before trying again

### Requirement: Shared in-run notes
Players SHALL be able to save and read shared notes during a run, such as chest locations, dangers and tool quirks. Notes SHALL NOT carry over into the next run.

#### Scenario: Note visible to teammate
- **WHEN** the Portal-Nether player saves a note about the base chest location
- **THEN** another player reading notes during the same run sees it

#### Scenario: Notes reset between runs
- **WHEN** a new run starts
- **THEN** no notes from the previous run are available

### Requirement: No pre-scouted knowledge
Player instructions, notes and evolved harness content SHALL NOT contain coordinates, routes or structure locations from the mine-ai-mcp dataset, seed maps, earlier runs of the same seed or any other source outside the current run. General game knowledge that holds in every world is allowed, and notes from the current run may hold that run's coordinates.

#### Scenario: Harness with coordinates is rejected
- **WHEN** a harness edit or instruction to be given to a player contains world coordinates
- **THEN** the edit is rejected before the run starts and the rejection is logged

#### Scenario: Location given as direction and distance
- **WHEN** a harness edit says "the fortress is about 300 blocks northeast of spawn"
- **THEN** the edit is rejected as location knowledge, and the rejection is logged

#### Scenario: General game knowledge
- **WHEN** a harness edit says "mine for diamonds near Y=-58"
- **THEN** the edit is not rejected for location knowledge, because it holds in every world

### Requirement: Players never run server commands
Players SHALL NOT be able to execute server or chat commands. Any outgoing chat text that starts with `/` SHALL be refused.

#### Scenario: Command attempt
- **WHEN** a player tries to send a chat message beginning with `/`
- **THEN** the message is not sent and the refusal is logged
