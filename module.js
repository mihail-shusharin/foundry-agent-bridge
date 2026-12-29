/* ------------------------------------------------------------------------- *
 * Foundry Agent Bridge — runs inside the Gamemaster's game client.
 *
 * How it works
 *   The agent's CLI (tools/fvtt.py) starts a throwaway HTTP server on
 *   127.0.0.1, writes {v, nonce, port, ts} into bridge/beacon.json and waits.
 *   This module polls that file (Foundry serves it at
 *   /modules/foundry-agent-bridge/bridge/beacon.json), sees a fresh beacon,
 *   connects back to the CLI, executes the commands it is handed and posts the
 *   results. Nothing listens and nothing is written while the agent is idle,
 *   and world data never touches the file system.
 *
 * Security model
 *   Only GM clients run this code. Only a process that can write files inside
 *   the Foundry data directory can publish a beacon, and such a process could
 *   already edit the world directly. The bridge only ever talks to 127.0.0.1.
 * ------------------------------------------------------------------------- */

const MODULE_ID = "foundry-agent-bridge";
const PROTOCOL = 1;
const BEACON_PATH = `modules/${MODULE_ID}/bridge/beacon.json`;
const BEACON_MAX_AGE = 90_000;        // ignore beacons older than this (their CLI died)
const JSON_TEXT_LIMIT = 20_000;       // longest string kept inside a result
const LOG = `${MODULE_ID} |`;

const state = {
  timer: null,
  watcher: null,                       // the worker that watches the beacon file
  checking: false,
  session: null,                      // {base, nonce} while a command session is open
  lastSession: null,                  // the newest session, kept for the farewell after the session loop ends
  ignoredNonce: null,                 // beacon we already tried and could not reach
  missing: 0,                         // consecutive polls without a beacon file
  seq: 0,                             // event sequence counter
  events: [],                         // ring buffer of world events
  targets: new Map(),                 // token id -> {x, y} the token is at or moving to
  lastEventKey: "",
  lastEventAt: 0,
  lastEvent: null,
  stats: {commands: 0, errors: 0, sessions: 0}
};

const CODE_OPS = new Set(["eval", "call", "runMacro"]);

/* ------------------------------------------------------------------------- *
 * Core compatibility — one module for Foundry 11 and for 12 and later.
 * Each difference is a feature check: the newer call when the running core
 * has it, otherwise the call v11 uses. Nothing compares version numbers.
 * ------------------------------------------------------------------------- */

/**
 * v13 replaced the numeric chat message "type" with a "style" plus a whisper list.
 * The same release retired the roll and pause signatures v11 uses, so this one
 * check stands for "the newer core" wherever only the signature changed.
 */
const MODERN = !!CONST.CHAT_MESSAGE_STYLES;

/** Message kinds as the running core stores them: v11's type numbers, later styles. */
const CHAT_KINDS = MODERN ? constNames(CONST.CHAT_MESSAGE_STYLES) : constNames(CONST.CHAT_MESSAGE_TYPES);

function constNames(table) {
  return Object.fromEntries(Object.entries(table).map(([key, value]) => [value, key.toLowerCase()]));
}

/** The message modes of later cores, by the names v11 (and this module's callers) use. */
const MESSAGE_MODES = {publicroll: "public", gmroll: "gm", blindroll: "blind", selfroll: "self"};

/** The letters v11 publishes as CONST.DRAWING_TYPES; later cores kept the letters but not the table. */
const SHAPES = {
  RECTANGLE: CONST.DRAWING_TYPES?.RECTANGLE ?? "r",
  ELLIPSE: CONST.DRAWING_TYPES?.ELLIPSE ?? "e",
  POLYGON: CONST.DRAWING_TYPES?.POLYGON ?? "p"
};

/** v12+ loads a compendium's index on request; v11 has every index ready at start. */
async function packIndex(pack) {
  if ( typeof pack.getIndex === "function" && !pack.index.size ) await pack.getIndex();
  return pack.index;
}

/* ------------------------------------------------------------------------- *
 * Settings
 * ------------------------------------------------------------------------- */

function setting(key) {
  return game.settings.get(MODULE_ID, key);
}

function registerSettings() {
  game.settings.register(MODULE_ID, "enabled", {
    name: "Bridge enabled",
    hint: "Let a local agent connect to this world. Only has an effect for Gamemasters.",
    scope: "world", config: true, type: Boolean, default: true
  });
  game.settings.register(MODULE_ID, "allowCode", {
    name: "Allow code execution",
    hint: "Allow the agent to use the eval, call and runMacro operations. Turn off to limit it to the built-in operations.",
    scope: "world", config: true, type: Boolean, default: true
  });
  game.settings.register(MODULE_ID, "notify", {
    name: "Show connection notices",
    hint: "Show a small notification when an agent connects or disconnects.",
    scope: "world", config: true, type: Boolean, default: false
  });
  game.settings.register(MODULE_ID, "pollInterval", {
    name: "Poll interval (ms)",
    hint: "How often to look for a waiting agent. Lower is more responsive.",
    scope: "world", config: true, type: Number, default: 250, range: (100, 2000, 50)
  });
  game.settings.register(MODULE_ID, "maxResultBytes", {
    name: "Result size limit (bytes)",
    hint: "Larger results are replaced by a truncated preview.",
    scope: "world", config: true, type: Number, default: 524288, range: (16384, 8388608, 16384)
  });
  game.settings.register(MODULE_ID, "eventBufferSize", {
    name: "Event buffer size",
    hint: "How many recent world events are kept for the agent.",
    scope: "world", config: true, type: Number, default: 1000, range: (100, 10000, 100)
  });
}

/* ------------------------------------------------------------------------- *
 * Beacon polling and the command session
 * ------------------------------------------------------------------------- */

/* Waiting without depending on the page's own timers, which the browser slows down in a page it is
 * not showing. The watcher worker keeps time; a page timer is left only as a safety net. */
let wakeSerial = 0;
const wakers = new Map();

function sleep(ms) {
  if ( !state.watcher ) return new Promise(resolve => setTimeout(resolve, ms));
  return new Promise(resolve => {
    const id = ++wakeSerial;
    let safety;
    const done = () => {
      clearTimeout(safety);
      wakers.delete(id);
      resolve();
    };
    safety = setTimeout(done, ms + 5000);
    wakers.set(id, done);
    state.watcher.postMessage({wake: id, ms});
  });
}

function postJSON(url, body, timeout = 30_000, extra = {}) {
  return fetch(url, {
    method: "POST",
    body: JSON.stringify(body),
    // text/plain keeps this a "simple" CORS request, so no preflight is needed
    headers: {"Content-Type": "text/plain"},
    signal: AbortSignal.timeout(timeout),
    ...extra
  });
}

function version() {
  return game.modules.get(MODULE_ID)?.version;
}

function helloInfo() {
  return {
    module: MODULE_ID,
    version: version(),
    world: game.world.id,
    title: game.world.title,
    user: {id: game.user.id, name: game.user.name},
    core: game.version,
    system: game.system.id,
    watcher: !!state.watcher,
    lastSeq: state.seq
  };
}

function schedule(ms) {
  clearTimeout(state.timer);
  state.timer = setTimeout(poll, ms);
}

async function poll() {
  if ( !game.user?.isGM ) return;
  if ( !state.session && !state.checking && setting("enabled") ) {
    try {
      await checkBeacon();
    }
    catch ( err ) {
      console.warn(`${LOG} ${err.message}`);
    }
  }
  // The watcher does the fast looking when it runs; the page itself only needs to look now and then
  schedule(state.session || state.watcher ? 5000 : (state.missing > 3 ? 5000 : setting("pollInterval")));
}

/* A worker watches the beacon file. The browser slows the timers of a page it is not showing (hidden
 * tab, covered window) down to one wake-up a minute, while a worker keeps its own clock. The page
 * falls back to looking itself if the worker cannot be started. */
function startWatcher() {
  if ( state.watcher || typeof Worker !== "function" ) return;
  let worker;
  try {
    worker = new Worker(new URL("watcher.js", import.meta.url));
  }
  catch ( err ) {
    console.warn(`${LOG} no beacon watcher (${err.message}); the page polls instead.`);
    return;
  }
  worker.onmessage = ({data}) => {
    if ( data?.wake ) {
      wakers.get(data.wake)?.();
      return;
    }
    if ( data?.beacon && !state.session && !state.checking && setting("enabled") ) void handleBeacon(data.beacon);
  };
  worker.onerror = event => {
    console.warn(`${LOG} beacon watcher stopped (${event.message}); the page polls instead.`);
    worker.terminate();
    state.watcher = null;
    schedule(setting("pollInterval"));
  };
  state.watcher = worker;
  worker.postMessage(setting("pollInterval"));
}

async function checkBeacon() {
  state.checking = true;
  try {
    let beacon;
    try {
      const route = foundry.utils.getRoute(BEACON_PATH);
      const res = await fetch(`${route}?t=${Date.now()}`, {cache: "no-store"});
      if ( !res.ok ) {
        state.missing++;                                  // no beacon file: poll gently
        return;
      }
      state.missing = 0;
      beacon = await res.json();
    }
    catch ( err ) {
      state.missing++;
      return;
    }
    await handleBeacon(beacon);
  }
  finally {
    state.checking = false;
  }
}

/** Connect to the bridge a beacon announces, unless it is stale or has been written off. */
async function handleBeacon(beacon) {
  if ( beacon?.v !== PROTOCOL ) return;
  if ( typeof beacon.nonce !== "string" || !Number.isInteger(beacon.port) ) return;
  if ( beacon.nonce === state.ignoredNonce ) return;
  if ( Date.now() - (beacon.ts ?? 0) > BEACON_MAX_AGE ) return;
  if ( state.session || state.checking ) return;
  state.checking = true;
  try {
    await openSession(beacon);
  }
  catch ( err ) {
    state.ignoredNonce = beacon.nonce;                  // never retry a dead beacon
    console.warn(`${LOG} could not reach the agent on port ${beacon.port}: ${err.message}`);
  }
  finally {
    state.checking = false;
  }
}

async function openSession(beacon) {
  const session = {base: `http://127.0.0.1:${beacon.port}`, nonce: beacon.nonce};
  const res = await postJSON(`${session.base}/hello`, {session: session.nonce, info: helloInfo()}, 10_000);
  if ( res.status === 403 ) throw new Error("the agent already has a connection");
  if ( !res.ok ) throw new Error(`the agent answered ${res.status}`);

  state.session = session;
  state.lastSession = session;
  state.stats.sessions++;
  console.log(`${LOG} agent connected on port ${beacon.port}`);
  if ( setting("notify") ) ui.notifications.info("Agent Bridge: agent connected.");
  Hooks.callAll("agentBridgeConnected", session);

  runSession(session).then(() => {
    if ( state.session !== session ) return;
    state.session = null;
    console.log(`${LOG} agent disconnected`);
    if ( setting("notify") ) ui.notifications.info("Agent Bridge: agent disconnected.");
    Hooks.callAll("agentBridgeDisconnected", session);
    schedule(50);                       // back to the fast poll at once, ready for the next command
  });
}

/* Tell the bridge at once when this page goes away (world reload, browser closed), so that it can
 * invite the next page in instead of waiting for the long-poll to time out.
 * The browser aborts the long-poll before "pagehide" fires, which ends the session first: so this
 * is registered once per page and remembers the last session. It is sent twice on purpose, as a
 * beacon and as a keep-alive request, because either can get lost on the way out. */
let farewellSent = false;

function sayGoodbye() {
  if ( farewellSent ) return;
  const session = state.session ?? state.lastSession;
  if ( !session ) return;
  farewellSent = true;
  const url = `${session.base}/bye`;
  try { navigator.sendBeacon?.(url, JSON.stringify({session: session.nonce})); }
  catch ( err ) { /* the fetch below is the fallback */ }
  try { void postJSON(url, {session: session.nonce}, 5000, {keepalive: true}); }
  catch ( err ) { /* the page is on its way out */ }
}

async function runSession(session) {
  try {
    while ( state.session === session && setting("enabled") ) {
      const url = `${session.base}/next?session=${encodeURIComponent(session.nonce)}`;
      const res = await fetch(url, {signal: AbortSignal.timeout(60_000)});
      if ( !res.ok ) {
        if ( [403, 404, 410].includes(res.status) ) break;   // the agent ended the session
        await sleep(500);
        continue;
      }
      const command = await res.json();
      if ( command?.op && command.op !== "ping" ) await execute(session, command);
    }
  }
  catch ( err ) {
    // A network error here means the agent process is gone; fall back to polling.
  }
}

async function execute(session, command) {
  const started = performance.now();
  let result;
  try {
    const data = await dispatch(command.op, command.args ?? {});
    result = {id: command.id, ok: true, data};
  }
  catch ( err ) {
    state.stats.errors++;
    console.error(`${LOG} ${command.op} failed`, err);
    result = {
      id: command.id, ok: false,
      error: {
        message: err?.message ?? String(err),
        name: err?.name,
        stack: String(err?.stack ?? "").slice(0, 2000)
      }
    };
  }
  result.op = command.op;
  result.seq = state.seq;              // events recorded after this number happened after the command
  result.ms = Math.round(performance.now() - started);
  result.data = command.op === "screenshot" ? result.data : limitResult(result.data);

  try {
    await postJSON(`${session.base}/result`, result, 60_000);
  }
  catch ( err ) {
    console.error(`${LOG} could not return the result of ${command.op}: ${err.message}`);
  }
}

function limitResult(data) {
  const limit = Number(setting("maxResultBytes")) || 524288;
  const json = jsonify(data);
  const text = JSON.stringify(json);
  if ( text.length <= limit ) return json;
  return {
    truncated: true,
    bytes: text.length,
    limit,
    hint: "Result too large. Ask for less: fields/omit/embeds with get, limit with find and getScene, or narrower eval code.",
    preview: text.slice(0, Math.floor(limit / 2))
  };
}

async function dispatch(op, args) {
  const entry = OPS.get(op);
  if ( !entry ) throw new Error(`Unknown operation "${op}". Call "help" to get the list.`);
  if ( CODE_OPS.has(op) && !setting("allowCode") ) {
    throw new Error(`"${op}" is disabled by the "Allow code execution" module setting.`);
  }
  state.stats.commands++;
  return entry.fn(args ?? {});
}

/* ------------------------------------------------------------------------- *
 * JSON-safe conversion of anything Foundry returns
 * ------------------------------------------------------------------------- */

function isRoll(v) {
  return v instanceof Roll || (Array.isArray(v?.terms) && typeof v.evaluate === "function");
}

function rollSummary(roll) {
  if ( !roll ) return null;
  const out = {
    formula: roll.formula ?? roll._formula,
    result: roll.result ?? roll.terms?.map(t => t.result).join(" "),
    total: roll.total ?? roll.results?.[0] ?? null
  };
  const dice = roll.dice ?? [];
  if ( dice.length ) {
    out.dice = dice.map(d => ({
      faces: d.faces,
      results: (d.results ?? []).map(r => r.result)
    }));
  }
  if ( typeof roll.isCritical === "boolean" ) out.critical = roll.isCritical;
  if ( typeof roll.isFumble === "boolean" ) out.fumble = roll.isFumble;
  return out;
}

const OPAQUE_CLASSES = new Set(["Container", "Sprite", "Graphics", "Text", "Mesh", "ParticleContainer",
  "Token", "Tile", "Wall", "AmbientLight", "AmbientSound", "Note", "Drawing", "MeasuredTemplate", "Canvas", "Application"]);

function jsonify(value, depth = 0, seen = new Set(), budget = {left: 60_000}) {
  if ( value === null || value === undefined ) return null;
  const type = typeof value;
  if ( type === "string" ) {
    return value.length > JSON_TEXT_LIMIT ? `${value.slice(0, JSON_TEXT_LIMIT)}…[+${value.length - JSON_TEXT_LIMIT} chars]` : value;
  }
  if ( type === "number" ) return Number.isFinite(value) ? value : String(value);
  if ( type === "boolean" ) return value;
  if ( type === "bigint" ) return Number(value);
  if ( type === "function" || type === "symbol" ) return undefined;
  if ( type !== "object" ) return String(value);

  const className = Object.getPrototypeOf(value)?.constructor?.name ?? "";
  if ( value instanceof Error ) return {name: value.name, message: value.message, stack: String(value.stack ?? "").slice(0, 2000)};
  if ( value instanceof Date ) return value.toISOString();
  if ( isRoll(value) ) return rollSummary(value);
  if ( typeof globalThis.Node === "function" && value instanceof Node ) return `[${className || "Node"}]`;
  if ( OPAQUE_CLASSES.has(className) ) return `[object ${className}]`;

  // Documents become plain data
  if ( typeof value.toObject === "function" && value.documentName && !Array.isArray(value) ) {
    if ( seen.has(value) ) return value.uuid ?? value.id;
    seen.add(value);
    if ( depth > 4 ) return {uuid: value.uuid, id: value.id, name: value.name};
    return jsonify(value.toObject(), depth + 1, seen, budget);
  }

  if ( seen.has(value) ) return "[Circular]";
  seen.add(value);
  if ( depth > 12 || budget.left <= 0 ) return "[Truncated]";

  if ( value instanceof Set ) return jsonify([...value].slice(0, 500), depth + 1, seen, budget);
  if ( value instanceof Map ) return jsonify([...value.values()].slice(0, 500), depth + 1, seen, budget);
  if ( Array.isArray(value) ) {
    return value.slice(0, 500).map(v => {
      budget.left--;
      return jsonify(v, depth + 1, seen, budget);
    });
  }

  const out = {};
  for ( const [key, v] of Object.entries(value).slice(0, 200) ) {
    budget.left--;
    const converted = jsonify(v, depth + 1, seen, budget);
    if ( converted !== undefined ) out[key] = converted;
  }
  return out;
}

/* ------------------------------------------------------------------------- *
 * Document lookup
 * ------------------------------------------------------------------------- */

const TOP_LEVEL = {
  actor: "actors", item: "items", scene: "scenes", journalentry: "journal", macro: "macros",
  rolltable: "tables", playlist: "playlists", cards: "cards", combat: "combats", user: "users",
  folder: "folders", chatmessage: "messages", compendium: "packs"
};

const ALIASES = {
  actor: "actor", actors: "actor",
  item: "item", items: "item",
  scene: "scene", scenes: "scene",
  journal: "journalentry", journals: "journalentry", journalentry: "journalentry", journalentries: "journalentry",
  page: "journalentrypage", pages: "journalentrypage", journalentrypage: "journalentrypage", journalentrypages: "journalentrypage",
  macro: "macro", macros: "macro",
  rolltable: "rolltable", rolltables: "rolltable", table: "rolltable", tables: "rolltable",
  result: "tableresult", results: "tableresult", tableresult: "tableresult", tableresults: "tableresult",
  playlist: "playlist", playlists: "playlist",
  playlistsound: "playlistsound", playlistsounds: "playlistsound", track: "playlistsound", tracks: "playlistsound",
  card: "card", cards: "cards",
  combat: "combat", combats: "combat", encounter: "combat", encounters: "combat",
  combatant: "combatant", combatants: "combatant",
  user: "user", users: "user",
  folder: "folder", folders: "folder",
  chatmessage: "chatmessage", message: "chatmessage", messages: "chatmessage", chat: "chatmessage",
  token: "token", tokens: "token",
  wall: "wall", walls: "wall",
  ambientlight: "ambientlight", light: "ambientlight", lights: "ambientlight",
  ambientsound: "ambientsound", sound: "ambientsound", sounds: "ambientsound",
  note: "note", notes: "note",
  region: "region", regions: "region",              // Foundry 12 and later
  drawing: "drawing", drawings: "drawing",
  tile: "tile", tiles: "tile",
  measuredtemplate: "measuredtemplate", template: "measuredtemplate", templates: "measuredtemplate",
  activeeffect: "activeeffect", effect: "activeeffect", effects: "activeeffect", status: "activeeffect", statuses: "activeeffect",
  setting: "setting", settings: "setting",
  compendium: "compendium", compendiums: "compendium", pack: "compendium", packs: "compendium"
};

function docName(collection) {
  const key = String(collection ?? "").toLowerCase().replace(/[^a-z]/g, "");
  const name = ALIASES[key];
  if ( !name ) {
    throw new Error(`Unknown collection "${collection}". World documents: ${Object.keys(TOP_LEVEL).join(", ")}. `
      + "Embedded documents: token, wall, light, sound, note, drawing, tile, template, effect, page, combatant, result, track, card.");
  }
  return name;
}

/** The Foundry document class behind each collection name. */
const DOCUMENT_CLASSES = {
  actor: "Actor", item: "Item", scene: "Scene", journalentry: "JournalEntry", journalentrypage: "JournalEntryPage",
  macro: "Macro", rolltable: "RollTable", tableresult: "TableResult", playlist: "Playlist", playlistsound: "PlaylistSound",
  cards: "Cards", card: "Card", combat: "Combat", combatant: "Combatant", user: "User", folder: "Folder",
  chatmessage: "ChatMessage", token: "Token", wall: "Wall", ambientlight: "AmbientLight", ambientsound: "AmbientSound",
  note: "Note", drawing: "Drawing", tile: "Tile", measuredtemplate: "MeasuredTemplate", activeeffect: "ActiveEffect",
  region: "Region",
  setting: "Setting"
};

function className(name) {
  return DOCUMENT_CLASSES[name] ?? name;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch]);
}

function refArgs(collection, ref) {
  return typeof ref === "object" && ref !== null ? {collection, ...ref} : {collection, id: ref, name: ref};
}

/** Find one entry by name: exact, then case-insensitive, then a unique substring. Drawings are matched by their text. */
function matchName(docs, name, label = d => d.name ?? d.text) {
  const list = [...docs];
  const needle = String(name);
  const exact = list.filter(d => label(d) === needle);
  if ( exact.length === 1 ) return exact[0];
  const ci = needle.toLowerCase();
  const same = list.filter(d => String(label(d)).toLowerCase() === ci);
  if ( same.length === 1 ) return same[0];
  const sub = list.filter(d => String(label(d)).toLowerCase().includes(ci));
  if ( sub.length === 1 ) return sub[0];
  if ( sub.length > 1 ) {
    throw new Error(`"${name}" is ambiguous (${sub.length} matches): ${sub.slice(0, 15).map(label).join(", ")}`);
  }
  return null;
}

function findPack(ref) {
  const packs = [...game.packs.values()];
  const needle = String(ref).toLowerCase();
  const byId = packs.find(p => p.collection.toLowerCase() === needle || p.collection.toLowerCase().endsWith(`.${needle}`));
  if ( byId ) return byId;
  const label = p => p.metadata?.label ?? p.collection;
  const found = matchName(packs, ref, label);
  if ( found ) return found;
  throw new Error(`No compendium pack "${ref}". Use find {"collection":"compendium"} to list them.`);
}

/** The embedded collection of a parent document that holds a document type, in any spelling. */
function embeddedCollection(parent, name) {
  const collections = Object.entries(parent?.collections ?? {});
  const byType = collections.find(([, collection]) => collection?.documentClass?.documentName?.toLowerCase() === name);
  if ( byType ) return byType[1];
  const byKey = collections.find(([key]) => key.toLowerCase() === name || key.toLowerCase() === `${name}s`);
  return byKey ? byKey[1] : null;
}

/** Find a document in a collection by id first, then by name; a name given as the id counts too. */
function findByIdOrName(collection, args) {
  if ( !collection ) return null;
  const byId = args.id != null && args.id !== "" ? collection.get(args.id, {strict: false}) : null;
  if ( byId ) return byId;
  const needle = args.name ?? args.id;
  return needle == null || needle === "" ? null : matchName(collection, needle);
}

/**
 * Resolve a document from {uuid} or {collection, id | name, parent, compendium}.
 * An id that matches nothing is tried again as a name.
 * @returns {Promise<documents.Document>}
 */
async function resolveDocument(args = {}) {
  if ( args.uuid ) {
    const doc = await fromUuid(String(args.uuid));            // a global on every core (foundry.utils has it only since v12)
    if ( !doc ) throw new Error(`No document with uuid ${args.uuid}`);
    return doc;
  }

  // Inside a compendium pack the pack itself says what kind of document it holds
  if ( args.compendium ) {
    const pack = findPack(args.compendium);
    const entry = findByIdOrName(await packIndex(pack), args);
    if ( !entry ) throw new Error(`Not found in ${pack.collection}: ${args.id ?? args.name}`);
    return pack.getDocument(entry._id ?? entry.id);
  }

  if ( !args.collection ) throw new Error("Pass a uuid, a collection, or a compendium with an id or name.");

  const name = docName(args.collection);
  if ( name === "compendium" ) return (args.id || args.name) ? findPack(args.id ?? args.name) : [...game.packs.values()];

  if ( args.parent ) {
    const parent = await resolveDocument(typeof args.parent === "string" ? {uuid: args.parent} : args.parent);
    const collection = embeddedCollection(parent, name);
    if ( !collection ) {
      throw new Error(`${parent.documentName} has no embedded collection "${name}" (has: ${Object.keys(parent.collections ?? {}).join(", ")}).`);
    }
    const doc = findByIdOrName(collection, args);
    if ( !doc ) throw new Error(`${className(name)} not found in ${parent.name}: ${args.id ?? args.name}`);
    return doc;
  }

  const collection = game[TOP_LEVEL[name]];
  if ( !collection ) throw new Error(`"${args.collection}" only exists inside a parent document; pass parent too.`);
  const doc = findByIdOrName(collection, args);
  if ( !doc ) throw new Error(`${className(name)} not found: ${args.id ?? args.name ?? "(no id or name given)"}`);
  return doc;
}

/** Synchronous lookup inside one collection by id or name. */
function resolveSync(collection, ref) {
  if ( ref == null || ref === "" || !collection ) return null;
  if ( typeof ref === "object" ) return collection.get(ref.id ?? ref._id, {strict: false});
  return collection.get(ref, {strict: false}) ?? matchName(collection, ref);
}

/**
 * Update a document and resolve once this client has actually applied it.
 * Foundry acknowledges the request before it broadcasts the change back, so reading
 * the document right after `update()` can still return the old state.
 */
async function settledUpdate(doc, changes, options) {
  const simple = Object.entries(changes ?? {}).filter(([key, value]) => !key.includes("-=") && (value === null || typeof value !== "object"));
  const applied = () => simple.every(([key, value]) => {
    const current = doc.documentName === "Token" && ["x", "y", "elevation"].includes(key)
      ? tokenPosition(doc)[key]
      : foundry.utils.getProperty(doc, key);
    if ( typeof value === "number" ) return Number(current) === value;
    return current === value || (typeof current === "string" && current.toLowerCase() === String(value).toLowerCase());
  });
  const result = await doc.update(changes, options);
  if ( simple.length && !applied() ) {
    // Resolved by the hook that fires once this client applies the change: no polling, because the
    // page's timers are slowed down while the window is hidden or covered.
    const hook = `update${doc.documentName}`;
    let listener;
    const changed = new Promise(resolve => {
      listener = updated => { if ( updated.id === doc.id && applied() ) resolve(); };
      Hooks.on(hook, listener);
    });
    await Promise.race([changed, sleep(1500)]);
    Hooks.off(hook, listener);
  }
  return result;
}

function findEmbedded(parent, documentName, ref) {
  const doc = ref?.documentName ? ref : resolveSync(embeddedCollection(parent, documentName.toLowerCase()), ref);
  if ( !doc ) throw new Error(`${documentName} not found in ${parent.name}: ${ref}`);
  return doc;
}

/** Find a token on a scene by token id, token name, or the name or id of its actor. */
function findToken(scene, ref) {
  if ( !scene ) throw new Error("No scene is open and no scene id was given.");
  if ( ref?.documentName === "Token" ) return ref;
  const token = softMatch(scene.tokens, ref);
  if ( token ) return token;
  const actor = typeof ref === "string" ? softMatch(game.actors, ref) : null;
  const owned = actor ? scene.tokens.filter(t => t.actorId === actor.id) : [];
  if ( owned.length === 1 ) return owned[0];
  if ( owned.length > 1 ) throw new Error(`"${ref}" has ${owned.length} tokens on ${scene.name}; name the token instead.`);
  throw new Error(`Token not found in ${scene.name}: ${ref}`);
}

async function sceneArg(ref) {
  if ( ref == null || ref === "" ) return canvas?.scene ?? game.scenes.active ?? null;
  if ( typeof ref === "object" && ref.documentName === "Scene" ) return ref;
  return resolveDocument(refArgs("Scene", ref));
}

/** Look something up by id or name without throwing when nothing matches. */
function softMatch(collection, ref) {
  try {
    return resolveSync(collection, ref);
  }
  catch ( err ) {
    return null;
  }
}

/** Build a chat speaker from {actor|token|alias}. A name may be an actor or a token on the open scene. */
async function speakerFor(voice) {
  voice = voice ?? {};
  let actor = null;
  let token = null;
  const ref = voice.actor ?? voice.token;
  if ( voice.actor && typeof voice.actor === "object" ) actor = await resolveDocument({collection: "Actor", ...voice.actor});
  else if ( typeof ref === "string" ) actor = game.actors.get(ref, {strict: false}) ?? softMatch(game.actors, ref);
  if ( !actor && typeof ref === "string" ) {
    const scene = await sceneArg(voice.scene);
    token = scene ? softMatch(scene.tokens, ref) : null;
  }
  if ( token || actor ) return ChatMessage.getSpeaker({actor, token, alias: voice.alias});
  return {alias: voice.alias ?? (typeof ref === "string" ? ref : game.user.name)};
}

/* ------------------------------------------------------------------------- *
 * Grid helpers — grid positions are {x: column, y: row}, both 0-based
 * ------------------------------------------------------------------------- */

const SQUARE_LIKE = [CONST.GRID_TYPES.SQUARE, CONST.GRID_TYPES.GRIDLESS];

function gridOf(scene) {
  const size = scene.grid.size || 100;
  return {
    type: scene.grid.type,
    typeName: Object.keys(CONST.GRID_TYPES).find(k => CONST.GRID_TYPES[k] === scene.grid.type)?.toLowerCase() ?? String(scene.grid.type),
    size,
    cols: Math.max(1, Math.floor(scene.width / size)),
    rows: Math.max(1, Math.floor(scene.height / size)),
    distance: scene.grid.distance,
    units: scene.grid.units
  };
}

function isViewed(scene) {
  return !!scene && !!canvas?.ready && canvas.scene?.id === scene.id;
}

/** Fail with a way forward when the GM's canvas cannot be used, e.g. right after the open scene was deleted. */
function requireCanvas() {
  if ( canvas?.ready && canvas.scene ) return;
  const reason = canvas?.scene || game.user?.viewedScene
    ? "The canvas is still loading the scene; try again in a moment."
    : "No scene is open on the GM's canvas. Call activateScene with a scene id or name first.";
  throw new Error(`Canvas is not ready. ${reason}`);
}

function defaultUnits(scene) {
  return scene.grid.type === CONST.GRID_TYPES.GRIDLESS ? "pixels" : "grid";
}

/** Hexagonal grids: their cells do not tile a rectangle, which is what keeps them apart below. */
function isHex(scene) {
  return !!scene && !SQUARE_LIKE.includes(scene.grid.type);
}

/**
 * The cell of a pixel point. A thing covering w × h cells (a token) is given by its top-left corner;
 * its cell is then read from its centre, because the corner of a hex cell lies in a neighbouring cell.
 */
function toGrid(px, py, scene, span = {w: 0, h: 0}) {
  const half = isHex(scene) ? (scene.grid.size || 100) / 2 : 0;
  px += (span.w ?? 0) * half;
  py += (span.h ?? 0) * half;
  // v12+: every scene carries its own grid, open on the canvas or not. Its offsets are {i: row, j: column}.
  if ( typeof scene?.grid?.getOffset === "function" ) {
    const {i, j} = scene.grid.getOffset({x: px, y: py});
    return {x: j, y: i};
  }
  if ( isViewed(scene) ) {
    const [row, col] = canvas.grid.grid.getGridPositionFromPixels(px, py);
    return {x: col, y: row};
  }
  const size = scene.grid.size || 100;
  return {x: Math.floor(px / size), y: Math.floor(py / size)};
}

/** The top-left pixel corner of a grid cell. */
function toPixels(x, y, scene) {
  if ( typeof scene?.grid?.getTopLeftPoint === "function" ) {
    const {x: px, y: py} = scene.grid.getTopLeftPoint({i: y, j: x});
    return {x: px, y: py};
  }
  if ( isViewed(scene) ) {
    const [px, py] = canvas.grid.grid.getPixelsFromGridPosition(y, x);
    return {x: px, y: py};
  }
  if ( isHex(scene) ) {
    throw new Error("Grid positions on hex scenes need the scene to be open on the GM's canvas. Pass units: 'pixels' instead.");
  }
  const size = scene.grid.size || 100;
  return {x: x * size, y: y * size};
}

/**
 * Where something w × h cells in size has to sit for its centre to be the centre of cell {x, y}:
 * the cell's own corner on square and gridless scenes, the exact centre on hex scenes (v12+, which
 * can find it without the canvas; v11 places hex tokens by their cell's corner as before).
 */
function cellAnchor(x, y, scene, w = 1, h = 1) {
  if ( isHex(scene) && typeof scene.grid?.getCenterPoint === "function" ) {
    const size = scene.grid.size || 100;
    const {x: cx, y: cy} = scene.grid.getCenterPoint({i: y, j: x});
    return {x: cx - size * w / 2, y: cy - size * h / 2};
  }
  return toPixels(x, y, scene);
}

/**
 * Convert {x, y, dx, dy, units} to pixel coordinates, optionally relative to a current position.
 * With `span` ({w, h} in cells) the result places a thing of that size centred on the target cell.
 */
function positionOf(args, scene, current, span = null) {
  const units = args.units ?? defaultUnits(scene);
  if ( units === "grid" || units === "cells" || units === "squares" ) {
    const cur = current ? toGrid(current.x, current.y, scene, {w: current.width ?? 0, h: current.height ?? 0}) : {x: 0, y: 0};
    let x = args.dx != null ? cur.x + Number(args.dx) : (args.x != null ? Number(args.x) : cur.x);
    let y = args.dy != null ? cur.y + Number(args.dy) : (args.y != null ? Number(args.y) : cur.y);
    if ( SQUARE_LIKE.includes(scene.grid.type) ) {
      const grid = gridOf(scene);
      const clamp = (v, max) => Math.max(0, Math.min(v, Math.max(0, max)));
      x = clamp(x, grid.cols - (current?.width ?? 1));
      y = clamp(y, grid.rows - (current?.height ?? 1));
    }
    return span ? cellAnchor(x, y, scene, span.w ?? 1, span.h ?? 1) : toPixels(x, y, scene);
  }
  const base = current ?? {x: 0, y: 0};
  return {
    x: args.x != null ? Number(args.x) : (args.dx != null ? base.x + Number(args.dx) : base.x),
    y: args.y != null ? Number(args.y) : (args.dy != null ? base.y + Number(args.dy) : base.y)
  };
}

/* ------------------------------------------------------------------------- *
 * Summaries
 * ------------------------------------------------------------------------- */

const DISPOSITIONS = {[-2]: "secret", [-1]: "hostile", 0: "neutral", 1: "friendly"};
const DISPOSITION_NAMES = {secret: -2, hostile: -1, enemy: -1, neutral: 0, friendly: 1, ally: 1};
const ROLL_MODES = {
  public: "publicroll", publicroll: "publicroll", roll: "publicroll",
  gm: "gmroll", gmroll: "gmroll", private: "gmroll",
  blind: "blindroll", blindroll: "blindroll", self: "selfroll", selfroll: "selfroll"
};

function rollModeOf(value) {
  if ( !value ) return null;
  return ROLL_MODES[String(value).toLowerCase()] ?? value;
}

function vitals(actor) {
  const s = actor?.system;
  if ( !s ) return {};
  const out = {};
  const hp = s.attributes?.hp ?? s.hp;
  if ( hp && typeof hp === "object" && "value" in hp ) {
    out.hp = {value: hp.value, max: hp.max, temp: hp.temp ?? hp.temporary ?? 0};
  }
  const ac = s.attributes?.ac?.value ?? s.attributes?.ac?.total ?? s.attributes?.defense?.total;
  if ( ac != null ) out.ac = ac;
  return out;
}

/**
 * Where a token is, or is moving to, in pixels.
 * While Foundry animates a move it tweens the token document's own x and y (and, since v12, its
 * elevation) through intermediate values, so those are only trustworthy once the animation has ended.
 */
function tokenPosition(token) {
  return state.targets.get(token.id) ?? {x: token.x, y: token.y, elevation: token.elevation};
}

function rememberTokenTarget(token, change) {
  const known = state.targets.get(token.id);
  const pick = key => change && key in change ? Number(change[key]) : known?.[key];
  const x = pick("x");
  const y = pick("y");
  if ( x === undefined || y === undefined ) return;
  const target = {x, y};
  if ( pick("elevation") !== undefined ) target.elevation = pick("elevation");
  state.targets.set(token.id, target);
  if ( state.targets.size > 5000 ) state.targets.delete(state.targets.keys().next().value);
}

function summary(doc) {
  const out = {id: doc.id, name: doc.name, uuid: doc.uuid};
  if ( doc.documentName === "Scene" ) return {...out, ...sceneSummary(doc)};
  if ( doc.type ) out.type = doc.type;
  if ( doc.img ) out.img = doc.img;
  if ( doc.folder ) out.folder = game.folders.get(doc.folder)?.name ?? doc.folder;
  if ( doc.documentName === "Actor" ) Object.assign(out, vitals(doc));
  return out;
}

function sceneSummary(scene) {
  return {
    active: !!scene.active,
    viewed: isViewed(scene),
    navigation: scene.navigation,
    width: scene.width,
    height: scene.height,
    grid: gridOf(scene),
    background: scene.background?.src ?? null,
    thumb: scene.thumb,
    darkness: scene.darkness,
    counts: {
      tokens: scene.tokens.size, walls: scene.walls.size, lights: scene.lights.size, sounds: scene.sounds.size,
      notes: scene.notes.size, drawings: scene.drawings.size, tiles: scene.tiles.size, templates: scene.templates.size
    }
  };
}

function tokenSummary(token, scene = token.parent) {
  const target = tokenPosition(token);
  const pos = toGrid(target.x, target.y, scene, {w: token.width ?? 0, h: token.height ?? 0});
  const actor = token.actor;
  const effects = actor?.effects?.filter(e => !e.disabled).map(e => e.label).slice(0, 15);
  const out = {
    id: token.id,
    name: token.name,
    uuid: token.uuid,
    actorId: token.actorId || null,
    x: pos.x,
    y: pos.y,
    elevation: target.elevation,
    w: token.width,
    h: token.height,
    disposition: DISPOSITIONS[token.disposition] ?? token.disposition,
    hidden: !!token.hidden
  };
  if ( token.actorLink && actor ) out.actor = actor.name;
  if ( effects?.length ) out.effects = effects;
  return {...out, ...vitals(actor)};
}

function textContent(html, max = 2000) {
  if ( html == null ) return "";
  const el = document.createElement("div");
  el.innerHTML = String(html).replace(/<br\s*\/?>/gi, "\n").replace(/<\/(p|div|li|tr)>/gi, "\n");
  const text = (el.textContent ?? "").replace(/\n{3,}/g, "\n\n").trim();
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/** other, ooc, ic, emote, whisper or roll — the kind of message a player sees. */
function chatKind(message) {
  if ( message.whisper?.length ) return "whisper";
  if ( MODERN && message.rolls?.length && message.style === CONST.CHAT_MESSAGE_STYLES.OTHER ) return "roll";
  return CHAT_KINDS[MODERN ? message.style : message.type] ?? String(MODERN ? message.style : message.type);
}

function chatSummary(message) {
  let rolls = message.rolls ?? [];
  if ( typeof rolls === "string" ) {
    try { rolls = JSON.parse(rolls); } catch { rolls = []; }
  }
  const out = {
    id: message.id,
    t: message.timestamp,
    type: chatKind(message),
    alias: message.speaker?.alias ?? null,
    actor: message.speaker?.actor ?? null,
    token: message.speaker?.token ?? null,
    content: textContent(message.content),
    rolls: rolls.map(rollSummary).filter(Boolean)
  };
  if ( message.whisper?.length ) out.whisper = message.whisper.map(id => game.users.get(id)?.name ?? id);
  if ( message.blind ) out.blind = true;
  if ( message.flavor ) out.flavor = textContent(message.flavor, 500);
  return out;
}

function combatSummary(combat, highlightId) {
  if ( !combat ) return {combat: null, hint: "No combat is active. Use op 'create', then 'add'."};
  const order = combat.turns?.length ? combat.turns : combat.combatants.contents;
  return {
    id: combat.id,
    active: !!combat.active,
    started: !!combat.started,
    round: combat.round,
    turn: combat.turn,
    current: combat.combatant?.name ?? null,
    scene: combat.scene?.name ?? combat._source?.scene ?? null,
    highlight: highlightId ?? null,
    combatants: order.map(c => ({
      id: c.id,
      name: c.name,
      tokenId: c.tokenId || null,
      actorId: c.actorId || null,
      initiative: c.initiative,
      hidden: !!c.hidden,
      defeated: !!c.defeated,
      disposition: DISPOSITIONS[c.token?.disposition] ?? undefined,
      ...vitals(c.actor)
    }))
  };
}

/* ------------------------------------------------------------------------- *
 * Operations. Each one is reachable as: fvtt.py call <name> '{json arguments}'
 * ------------------------------------------------------------------------- */

const OPS = new Map();

function op(name, summaryText, params, fn) {
  OPS.set(name, {summary: summaryText, params, fn});
}

op("help", "List every operation with its parameters.", {},
  () => [...OPS].map(([name, entry]) => ({op: name, summary: entry.summary, params: entry.params})));

op("status", "Describe the live world, the signed-in users and the bridge.", {}, () => ({
  module: MODULE_ID,
  version: version(),
  core: game.version,
  world: {id: game.world.id, title: game.world.title, system: game.system.id, systemTitle: game.system.title, systemVersion: game.system.version},
  paused: !!(game.paused ?? game.data?.paused),
  worldTime: game.time.worldTime,
  user: {id: game.user.id, name: game.user.name, role: "gamemaster"},
  users: game.users.map(u => ({
    id: u.id, name: u.name,
    role: Object.keys(CONST.USER_ROLES).find(k => CONST.USER_ROLES[k] === u.role)?.toLowerCase() ?? u.role,
    active: !!u.active,
    character: u.character?.name ?? null,
    scene: game.scenes.get(u.viewedScene)?.name ?? null
  })),
  scene: canvas?.scene ? {id: canvas.scene.id, name: canvas.scene.name} : null,
  canvasReady: !!canvas?.ready && !!canvas.scene,
  activeScene: game.scenes.active ? {id: game.scenes.active.id, name: game.scenes.active.name} : null,
  combat: game.combat ? {id: game.combat.id, round: game.combat.round, turn: game.combat.turn} : null,
  counts: {
    scenes: game.scenes.size, actors: game.actors.size, items: game.items.size, journal: game.journal.size,
    macros: game.macros.size, tables: game.tables.size, packs: game.packs.size, combats: game.combats.size, chat: game.messages.size
  },
  events: {lastSeq: state.seq, buffered: state.events.length},
  settings: {enabled: setting("enabled"), allowCode: setting("allowCode"), pollInterval: setting("pollInterval"), maxResultBytes: setting("maxResultBytes"), watcher: !!state.watcher},
  stats: {...state.stats}
}));

function regexFor(name) {
  if ( name == null || name === "" ) return null;
  const text = String(name);
  if ( text.length > 2 && text.startsWith("/") && text.lastIndexOf("/") > 0 ) {
    const end = text.lastIndexOf("/");
    try { return new RegExp(text.slice(1, end), text.slice(end + 1).includes("i") ? "i" : ""); } catch { /* not a regex: match literally */ }
  }
  return new RegExp(text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "i");
}

op("find", "Search a world collection or a compendium pack and return summaries.",
  {collection: "e.g. actors, items, scenes, journal, macros, compendium", compendium: "optional pack, e.g. dnd5e.spells", name: "text or /regex/", type: "document type filter", folder: "folder name or id", limit: "default 25", sort: "'name' to sort by name"},
  async ({collection, compendium, name, type, folder, limit = 25, sort}) => {
    limit = Math.max(1, Math.min(Number(limit) || 25, 500));
    const test = regexFor(name);
    const folderName = id => game.folders.get(id)?.name;
    const matches = d => (!test || test.test(d.name ?? "")) && (!type || d.type === type)
      && (!folder || d.folder === folder || folderName(d.folder) === folder);

    if ( compendium ) {                     // inside a pack any collection spelling is fine
      const pack = findPack(compendium);
      const index = await packIndex(pack);
      const hits = [...index.values()].filter(matches);
      return {
        pack: pack.collection, total: index.size, matches: hits.length,
        results: hits.slice(0, limit).map(d => ({id: d._id ?? d.id, name: d.name, type: d.type, uuid: d.uuid ?? `Compendium.${pack.collection}.${d._id ?? d.id}`}))
      };
    }
    const nameOf = docName(collection);

    if ( nameOf === "compendium" ) {
      const packs = [];
      for ( const p of game.packs.values() ) {
        packs.push({
          id: p.collection, label: p.metadata?.label ?? p.collection, type: p.documentName,
          count: (await packIndex(p)).size, locked: !!p.locked, package: p.metadata?.package ?? p.metadata?.packageName ?? null
        });
      }
      const shown = packs.filter(p => !test || test.test(p.label) || test.test(p.id));
      return {total: shown.length, packs: shown.slice(0, limit)};
    }
    const col = game[TOP_LEVEL[nameOf]];
    if ( !col ) throw new Error(`"${collection}" only exists inside a parent document. Use getScene, getCombat or get with a parent.`);
    const hits = col.filter(matches);
    if ( sort === "name" ) hits.sort((a, b) => a.name.localeCompare(b.name));
    return {collection: nameOf, total: col.size, matches: hits.length, results: hits.slice(0, limit).map(summary)};
  });

/** Copy only the given dot paths out of an object. A path segment of * means every key. */
function pickPaths(source, paths) {
  const out = {};
  const walk = (node, segments, trail) => {
    const [head, ...rest] = segments;
    for ( const key of head === "*" ? Object.keys(node ?? {}) : [head] ) {
      const value = node?.[key];
      if ( value === undefined ) continue;
      if ( !rest.length ) foundry.utils.setProperty(out, [...trail, key].join("."), foundry.utils.duplicate(value));
      else walk(value, rest, [...trail, key]);
    }
  };
  for ( const path of paths ) walk(source, String(path).split("."), []);
  return out;
}

op("get", "Return the full data of one document.",
  {collection: "e.g. actors", id: "document id or name", name: "instead of id", uuid: "or uuid", parent: "{collection, id|name} for embedded documents", compendium: "optional pack", fields: "optional array of dot paths to keep (supports *)", omit: "optional array of dot paths to drop", embeds: "false to drop embedded documents"},
  async args => {
    const doc = await resolveDocument(args);
    if ( !doc.documentName ) {                          // a compendium pack rather than a document
      return {id: doc.collection, label: doc.metadata?.label, type: doc.documentName, count: (await packIndex(doc)).size, locked: !!doc.locked};
    }
    let data = foundry.utils.duplicate(doc.toObject());
    if ( args.embeds === false ) for ( const embedded of Object.values(doc.collections ?? {}) ) delete data[embedded.property];
    if ( Array.isArray(args.fields) && args.fields.length ) data = pickPaths(data, args.fields);
    if ( Array.isArray(args.omit) ) {
      for ( const path of args.omit ) {
        const parts = String(path).split(".");
        const leaf = parts.pop();
        const holder = parts.length ? foundry.utils.getProperty(data, parts.join(".")) : data;
        if ( holder && typeof holder === "object" ) delete holder[leaf];
      }
    }
    return data;
  });

op("create", "Create one or more documents in a collection, inside a parent document, or in a compendium pack.",
  {collection: "e.g. actors, journal, token", data: "object or array of objects", parent: "{collection, id|name} for embedded documents", compendium: "optional pack", options: "optional create options"},
  async ({collection, data, parent, compendium, options}) => {
    const name = docName(collection);
    const docs = Array.isArray(data) ? data : [data];
    if ( !docs.length || typeof docs[0] !== "object" ) throw new Error("data must be an object or an array of objects.");
    const cls = getDocumentClass(className(name));
    let created;
    if ( parent ) {
      const holder = await resolveDocument(typeof parent === "string" ? {uuid: parent} : parent);
      created = await holder.createEmbeddedDocuments(className(name), docs, options ?? {});
    }
    else if ( compendium ) created = await cls.createDocuments(docs, {pack: findPack(compendium).collection, ...(options ?? {})});
    else if ( !(name in TOP_LEVEL) ) throw new Error(`"${collection}" only exists inside a parent document; pass parent too.`);
    else created = await cls.createDocuments(docs, options ?? {});
    return created.map(summary);
  });

op("update", "Change one document. Dotted paths are allowed in changes.",
  {collection: "e.g. actors", id: "document id", name: "or name", uuid: "or uuid", parent: "for embedded documents", compendium: "optional pack", changes: "object of changes", options: "optional update options"},
  async args => {
    const doc = await resolveDocument(args);
    if ( !args.changes || typeof args.changes !== "object" ) throw new Error("changes must be an object.");
    await settledUpdate(doc, args.changes, args.options ?? {});
    return summary(doc);
  });

op("delete", "Delete one document.",
  {collection: "e.g. actors", id: "document id", name: "or name", uuid: "or uuid", parent: "for embedded documents", compendium: "optional pack"},
  async args => {
    const doc = await resolveDocument(args);
    const ref = {deleted: true, id: doc.id, name: doc.name, uuid: doc.uuid};
    await doc.delete();
    return ref;
  });

op("getScene", "Describe a scene: grid, tokens and other placeables. Defaults to the scene open on the GM's canvas.",
  {id: "scene id or name", tokens: "true (default)", walls: "false (default)", lights: "true (default)", sounds: "false", notes: "true (default)", drawings: "true (default)", tiles: "true (default)", maxTokens: "default 500"},
  async args => {
    const scene = await sceneArg(args.id ?? args.scene);
    if ( !scene ) throw new Error("No scene is open and no scene id was given.");
    const out = {id: scene.id, name: scene.name, uuid: scene.uuid, ...sceneSummary(scene)};
    const flag = (key, fallback) => args[key] === undefined ? fallback : Boolean(args[key]);
    const position = doc => ({...toGrid(doc.x, doc.y, scene), elevation: doc.elevation});
    if ( flag("tokens", true) ) out.tokens = scene.tokens.map(t => tokenSummary(t, scene)).slice(0, Math.max(1, Number(args.maxTokens) || 500));
    if ( flag("walls", false) ) out.walls = scene.walls.map(w => ({id: w.id, c: w.c, door: w.door, ds: w.ds, move: w.move, sight: w.sight, light: w.light, sound: w.sound}));
    if ( flag("lights", true) ) out.lights = scene.lights.map(l => ({id: l.id, ...position(l), hidden: !!l.hidden, config: foundry.utils.duplicate(l.config)}));
    if ( flag("sounds", false) ) out.sounds = scene.sounds.map(s => ({id: s.id, ...position(s), hidden: !!s.hidden, path: s.path}));
    if ( flag("notes", true) ) out.notes = scene.notes.map(n => ({id: n.id, ...position(n), text: n.text, entryId: n.entryId, pageId: n.pageId, global: !!n.global}));
    if ( flag("drawings", true) ) out.drawings = scene.drawings.map(d => ({id: d.id, type: d.shape.type, closed: d.fillType !== CONST.DRAWING_FILL_TYPES.NONE, x: d.x, y: d.y, w: d.shape.width, h: d.shape.height, text: d.text || undefined, hidden: !!d.hidden}));
    if ( flag("tiles", true) ) out.tiles = scene.tiles.map(t => ({id: t.id, x: t.x, y: t.y, w: t.width, h: t.height, elevation: t.elevation, src: t.texture.src, overhead: !!t.overhead, hidden: !!t.hidden}));
    return out;
  });

op("getChatLog", "Return recent chat messages, oldest first.",
  {limit: "default 30", after: "only messages newer than this message id"},
  ({limit = 30, after} = {}) => {
    let messages = [...game.messages.values()];
    if ( after ) {
      const index = messages.findIndex(m => m.id === after);
      if ( index >= 0 ) messages = messages.slice(index + 1);
    }
    return messages.slice(-Math.max(1, Math.min(Number(limit) || 30, 500))).map(chatSummary);
  });

op("getCombat", "Describe the active combat with its turn order.", {id: "optional combat id or name"},
  async ({id, name} = {}) => (id || name)
    ? combatSummary(await resolveDocument({collection: "Combat", id, name}))
    : combatSummary(game.combat ?? game.combats.find(c => c.active) ?? null));

op("getEvents", "Return recorded world events with seq greater than since.",
  {since: "return events after this seq (default: all buffered)", limit: "default 200", kinds: "optional array, e.g. [\"chatmessage\", \"token\"]"},
  ({since = -1, limit = 200, kinds} = {}) => {
    const wanted = kinds?.length ? new Set(kinds.map(k => String(k).toLowerCase())) : null;
    const events = state.events.filter(e => e.seq > Number(since) && (!wanted || wanted.has(e.kind)));
    return {
      lastSeq: state.seq,
      buffered: state.events.length,
      oldestSeq: state.events[0]?.seq ?? null,
      events: events.slice(-Math.max(1, Math.min(Number(limit) || 200, 2000)))
    };
  });

op("sendChat", "Post a message to the chat log. Plain text unless html is true.",
  {content: "the message", speaker: "{actor|token|alias}", type: "ic (default), ooc, emote or whisper", whisper: "array of user names or ids, or [\"gm\"]", flavor: "optional", rollMode: "publicroll, gmroll, blindroll or selfroll", html: "send content as HTML"},
  async ({content, speaker, type = "ic", whisper, flavor, rollMode, html} = {}) => {
    if ( content == null || content === "" ) throw new Error("content is required.");
    const kind = String(type).toLowerCase();
    const data = {
      content: html ? String(content) : escapeHtml(content).replace(/\r?\n/g, "<br>"),
      flavor,
      speaker: await speakerFor(speaker)
    };
    const recipients = (whisper ?? []).flatMap(w => {
      const text = String(w);
      if ( text.toLowerCase() === "gm" || text.toLowerCase() === "gms" ) return game.users.filter(u => u.isGM).map(u => u.id);
      return [game.users.find(u => u.id === w || u.name.toLowerCase() === text.toLowerCase())?.id ?? w];
    });
    // v11 numbers the kinds, a whisper being one of them; later cores keep a style and whisper through a user list
    if ( MODERN ) {
      if ( kind !== "whisper" ) data.style = CONST.CHAT_MESSAGE_STYLES[kind.toUpperCase()] ?? CONST.CHAT_MESSAGE_STYLES.IC;
    }
    else data.type = CONST.CHAT_MESSAGE_TYPES[kind.toUpperCase()] ?? CONST.CHAT_MESSAGE_TYPES.OTHER;
    const mode = rollModeOf(rollMode);
    if ( mode ) {
      if ( MODERN ) ChatMessage.applyMode(data, MESSAGE_MODES[mode] ?? mode);
      else ChatMessage.applyRollMode(data, mode);
    }
    else if ( recipients.length ) data.whisper = recipients;
    if ( kind === "whisper" && !data.whisper?.length ) data.whisper = game.users.filter(u => u.isGM).map(u => u.id);
    const created = await ChatMessage.create(data, {});
    return chatSummary(Array.isArray(created) ? created[0] : created);
  });

op("roll", "Roll a dice formula and (by default) post it to the chat log.",
  {formula: "e.g. 1d20+5, 2d6kh+3, 4d6dl1", flavor: "label shown in chat", speaker: "{actor|token|alias}", mode: "adv or dis (rewrites a leading 1d20)", sendToChat: "true (default)", rollMode: "publicroll, gmroll, blindroll or selfroll", data: "optional roll data"},
  async ({formula, flavor, speaker, mode, sendToChat = true, rollMode, data} = {}) => {
    if ( !formula || typeof formula !== "string" ) throw new Error("formula is required.");
    let text = formula.trim();
    const leading = /^1d20(?![0-9])/.exec(text);
    if ( leading && (mode === "adv" || mode === "advantage") ) text = text.replace(leading[0], "2d20kh");
    if ( leading && (mode === "dis" || mode === "disadvantage") ) text = text.replace(leading[0], "2d20kl");
    const roll = Roll.create(text, data ?? {}, {});
    await roll.evaluate(MODERN ? {} : {async: true});      // v11 only rolls off the main thread on request; the option is retired since
    const result = rollSummary(roll);
    if ( !sendToChat ) return result;
    const options = {};
    const modeOfRoll = rollModeOf(rollMode);
    if ( modeOfRoll ) options[MODERN ? "messageMode" : "rollMode"] = MODERN ? (MESSAGE_MODES[modeOfRoll] ?? modeOfRoll) : modeOfRoll;
    const message = await roll.toMessage({flavor, speaker: await speakerFor(speaker)}, options);
    return {...result, messageId: message?.id ?? null};
  });

op("moveToken", "Move a token. x/y are grid cells (x = column, y = row, 0-based); dx/dy move by a number of cells.",
  {token: "token id or name", scene: "optional scene id or name", x: "target column", y: "target row", dx: "cells to the right", dy: "cells down", units: "grid (default) or pixels", elevation: "optional", rotation: "optional", hidden: "optional", options: "optional update options"},
  async args => {
    const scene = await sceneArg(args.scene);
    if ( !scene ) throw new Error("No scene is open and no scene id was given.");
    const token = findToken(scene, args.token ?? args.id ?? args.name);
    const changes = {};
    if ( args.x != null || args.y != null || args.dx != null || args.dy != null ) {
      const size = {w: token.width ?? 1, h: token.height ?? 1};
      const current = {...tokenPosition(token), width: size.w, height: size.h};
      Object.assign(changes, positionOf(args, scene, current, size));
    }
    for ( const key of ["elevation", "rotation"] ) if ( args[key] != null ) changes[key] = Number(args[key]);
    if ( args.hidden != null ) changes.hidden = Boolean(args.hidden);
    if ( !Object.keys(changes).length ) throw new Error("Nothing to change: pass x/y, dx/dy, elevation, rotation or hidden.");
    await settledUpdate(token, changes, args.options ?? {});
    return tokenSummary(token, scene);
  });

op("createToken", "Place a token for an actor on a scene.",
  {actor: "actor id, name or uuid", scene: "optional scene id or name", x: "column (default 0)", y: "row (default 0)", units: "grid (default) or pixels", name: "optional token name", hidden: "optional", disposition: "secret, hostile, neutral or friendly", elevation: "optional", data: "extra token data merged on top"},
  async ({actor, scene, x, y, units, name, hidden, disposition, elevation, data} = {}) => {
    if ( actor == null || actor === "" ) throw new Error("actor is required.");
    const holder = await sceneArg(scene);
    if ( !holder ) throw new Error("No scene is open and no scene id was given.");
    const owner = await resolveDocument(refArgs("Actor", actor));
    const size = {w: owner.prototypeToken?.width ?? 1, h: owner.prototypeToken?.height ?? 1};   // in cells, to centre the token on its cell
    const overrides = {...positionOf({x, y, units}, holder, null, size), actorId: owner.id};
    if ( name != null ) overrides.name = String(name);
    if ( hidden != null ) overrides.hidden = Boolean(hidden);
    if ( elevation != null ) overrides.elevation = Number(elevation);
    if ( disposition != null ) {
      const numeric = DISPOSITION_NAMES[String(disposition).toLowerCase()];
      if ( numeric === undefined ) throw new Error(`Unknown disposition "${disposition}".`);
      overrides.disposition = numeric;
    }
    const tokenData = foundry.utils.mergeObject(
      foundry.utils.duplicate(owner.prototypeToken?.toObject() ?? {name: owner.name}),
      foundry.utils.mergeObject(overrides, data ?? {}, {inplace: false}),
      {inplace: false}
    );
    const [token] = await holder.createEmbeddedDocuments("Token", [tokenData], {});
    return tokenSummary(token, holder);
  });

op("draw", "Draw a rectangle, ellipse, polygon, line or text label on a scene. Sizes are in grid cells by default.",
  {shape: "rect, ellipse, polygon, line or text", scene: "optional scene id or name", x: "left column", y: "top row", w: "width in cells", h: "height in cells", points: "for polygon/line: [[x, y], ...]", text: "for text", stroke: "hex colour", strokeWidth: "pixels, default 4", fill: "hex colour", fillAlpha: "0 to 1", color: "hex colour for stroke or text", fontSize: "default 48", alpha: "text opacity", hidden: "optional"},
  async args => {
    const scene = await sceneArg(args.scene);
    if ( !scene ) throw new Error("No scene is open and no scene id was given.");
    const units = args.units ?? defaultUnits(scene);
    const px = (x, y) => units === "grid" ? toPixels(x, y, scene) : {x: Number(x), y: Number(y)};
    const shape = String(args.shape ?? (args.text != null ? "text" : "rect")).toLowerCase();
    const x = Number(args.x ?? 0);
    const y = Number(args.y ?? 0);
    const origin = px(x, y);
    let firstPoint = null;                        // set by polygon and line
    const stroke = args.stroke ?? args.color ?? game.user.color;
    const drawing = {
      x: origin.x, y: origin.y,
      shape: {},
      strokeColor: stroke, strokeAlpha: args.strokeAlpha ?? 1, strokeWidth: Number(args.strokeWidth ?? 4),
      fillColor: args.fill ?? stroke, fillAlpha: 0, fillType: CONST.DRAWING_FILL_TYPES.NONE,
      hidden: Boolean(args.hidden)
    };
    const fill = alpha => {
      drawing.fillAlpha = alpha;
      drawing.fillType = alpha > 0 ? CONST.DRAWING_FILL_TYPES.SOLID : CONST.DRAWING_FILL_TYPES.NONE;
    };
    const w = Number(args.w ?? args.width ?? 1);
    const h = Number(args.h ?? args.height ?? 1);

    if ( shape === "rect" || shape === "rectangle" || shape === "box" ) {
      drawing.shape = {type: SHAPES.RECTANGLE, width: px(x + w, y).x - origin.x, height: px(x, y + h).y - origin.y};
      fill(args.fillAlpha ?? 0.25);
    }
    else if ( shape === "ellipse" || shape === "circle" || shape === "oval" ) {
      drawing.shape = {type: SHAPES.ELLIPSE, width: px(x + w, y).x - origin.x, height: px(x, y + h).y - origin.y};
      fill(args.fillAlpha ?? 0.25);
    }
    else if ( shape === "polygon" || shape === "line" || shape === "polyline" ) {
      // Foundry draws an unfilled polygon as an open line and a filled one as a closed shape.
      const closed = shape === "polygon";
      const points = (Array.isArray(args.points) && args.points.length >= 2 ? args.points : [[x, y], [x + w, y + h]]).map(([gx, gy]) => px(gx, gy));
      firstPoint = points[0];
      const xs = points.map(p => p.x);
      const ys = points.map(p => p.y);
      const left = Math.min(...xs);
      const top = Math.min(...ys);
      drawing.x = left;
      drawing.y = top;
      // Points are pixels measured from the drawing's own top-left corner.
      drawing.shape = {
        type: SHAPES.POLYGON,
        width: Math.max(...xs) - left, height: Math.max(...ys) - top,
        points: points.flatMap(p => [p.x - left, p.y - top])
      };
      fill(args.fillAlpha ?? (closed ? 0.25 : 0));
    }
    else if ( shape === "text" || shape === "label" ) {
      if ( args.text == null ) throw new Error("text is required.");
      drawing.shape = {type: SHAPES.RECTANGLE, width: px(x + w, y).x - origin.x, height: px(x, y + h).y - origin.y};
      drawing.text = String(args.text);
      drawing.textColor = args.color ?? "#FFFFFF";
      drawing.fontSize = Number(args.fontSize ?? 48);
      drawing.strokeAlpha = 0;
      drawing.textAlpha = args.alpha ?? 1;
    }
    else throw new Error(`Unknown shape "${shape}". Use rect, ellipse, polygon, line or text.`);

    const [created] = await scene.createEmbeddedDocuments("Drawing", [drawing], {});
    if ( !created ) throw new Error("Foundry rejected the drawing (it needs a visible line, fill or text).");
    // report the cell the drawing starts in: the given corner, or the first point of a polygon or line
    const half = isHex(scene) ? (scene.grid.size || 100) / 2 : 0;     // a hex cell is identified by its centre
    const start = firstPoint ? toGrid(firstPoint.x + half, firstPoint.y + half, scene) : {x, y};
    return {id: created.id, uuid: created.uuid, shape: created.shape.type, x: start.x, y: start.y};
  });

op("createTile", "Place an image tile on a scene. Sizes are in grid cells.",
  {src: "image path under Data, e.g. icons/svg/target.svg", scene: "optional scene id or name", x: "column", y: "row", units: "grid (default) or pixels", w: "width in cells", h: "height in cells", elevation: "optional", hidden: "optional", overhead: "optional", alpha: "optional"},
  async ({src, texture, img, scene, x, y, units, w, h, elevation, hidden, overhead, alpha} = {}) => {
    const source = src ?? texture ?? img;
    if ( !source ) throw new Error("src is required.");
    const holder = await sceneArg(scene);
    if ( !holder ) throw new Error("No scene is open and no scene id was given.");
    const pos = positionOf({x, y, units}, holder, null, {w: Number(w ?? 1), h: Number(h ?? 1)});
    const cell = (units ?? defaultUnits(holder)) === "pixels" ? 1 : (holder.grid.size || 100);   // w and h count cells
    const data = {
      x: Math.round(pos.x), y: Math.round(pos.y),
      width: Math.round(Number(w ?? 1) * cell), height: Math.round(Number(h ?? 1) * cell),
      texture: {src: String(source)},
      // Nothing on this tile blocks sight: v11 picks one occlusion mode, later cores a set of them.
      occlusion: MODERN ? {modes: [], alpha: 0} : {mode: CONST.OCCLUSION_MODES.NONE, alpha: 0}
    };
    if ( elevation != null ) data.elevation = Number(elevation);
    if ( hidden != null ) data.hidden = Boolean(hidden);
    if ( overhead != null && !MODERN ) data.overhead = Boolean(overhead);     // later cores have no overhead flag: a roof is a tile above scene level
    if ( alpha != null ) data.alpha = Number(alpha);
    const [tile] = await holder.createEmbeddedDocuments("Tile", [data], {});
    return {id: tile.id, uuid: tile.uuid, x: tile.x, y: tile.y, w: tile.width, h: tile.height};
  });

op("createNote", "Pin a journal entry page to a spot on a scene. Creates a new journal entry when no journal is given.",
  {x: "column", y: "row", scene: "optional scene id or name", text: "note text; also names a new entry", journal: "optional journal entry id or name", page: "optional page id or name", uuid: "optional journal or page uuid", icon: "optional icon path", label: "optional note label", units: "grid (default) or pixels"},
  async ({x, y, scene, text, journal, page, uuid, icon, label, units} = {}) => {
    const holder = await sceneArg(scene);
    if ( !holder ) throw new Error("No scene is open and no scene id was given.");
    let entry = null;
    let pageId = null;
    if ( uuid ) {
      const doc = await fromUuid(String(uuid));
      if ( doc?.documentName === "JournalEntryPage" ) {
        entry = doc.parent;
        pageId = doc.id;
      }
      else entry = doc;
      if ( !entry ) throw new Error(`No journal for uuid ${uuid}`);
    }
    else if ( journal ) {
      entry = await resolveDocument(refArgs("JournalEntry", journal));
      pageId = resolveSync(entry.pages, page)?.id ?? null;
    }
    else {
      const content = String(text ?? "").trim();
      if ( !content ) throw new Error("Give either a journal or some text.");
      const name = label ?? content.slice(0, 48);
      entry = await getDocumentClass("JournalEntry").create({name}, {});
      await entry.createEmbeddedDocuments("JournalEntryPage", [{name, text: {content, format: CONST.JOURNAL_ENTRY_PAGE_FORMATS.MARKDOWN}}], {});
    }
    const pos = positionOf({x, y, units}, holder, null, {w: 0, h: 0});     // the note's pin: the centre of the cell
    const data = {x: Math.round(pos.x), y: Math.round(pos.y), entryId: entry.id, text: label ?? text ?? entry.name};
    if ( pageId ) data.pageId = pageId;
    if ( icon ) {
      data.texture = {src: String(icon)};
      data.iconSize = 40;
    }
    const [note] = await holder.createEmbeddedDocuments("Note", [data], {});
    return {id: note.id, uuid: note.uuid, journal: entry.name, x: note.x, y: note.y};
  });

async function combatScene(combat) {
  const ref = combat.scene;
  return sceneArg(typeof ref === "string" ? ref : (ref?.id ?? combat._source?.scene ?? null));
}

/** Make a combat the active one and the one the GM's tracker shows, as the tracker's own buttons do. */
async function showCombat(combat) {
  await combat.activate({render: false});            // activates this one and deactivates the others
  const tracker = ui.combat;
  if ( !tracker ) return;
  if ( MODERN ) {                                    // v13 retired initialize(): the tracker shows its "viewed" combat
    tracker.viewed = combat;
    if ( tracker.rendered ) tracker.render();
  }
  else tracker.initialize({combat});                 // show it in the tracker
}

function findCombatant(combat, args = {}) {
  if ( !combat ) throw new Error("No combat is active. Use op 'create' first.");
  let found = null;
  if ( args.combatant ) found = combat.combatants.get(args.combatant, {strict: false});
  if ( !found && (args.token || args.actor) ) {
    const scene = game.scenes.get(typeof combat.scene === "string" ? combat.scene : combat.scene?.id ?? combat._source?.scene);
    let token = null;
    try {
      token = findToken(scene, args.token ?? args.actor);
    }
    catch ( err ) {
      token = null;
    }
    found = token ? combat.getCombatantByToken(token.id) : null;
    if ( !found && args.actor ) {
      const actor = game.actors.find(a => a.id === args.actor || a.name === args.actor);
      found = actor ? combat.combatants.find(c => c.actorId === actor.id) : null;
    }
  }
  if ( !found && args.name ) found = resolveSync(combat.combatants, args.name);
  if ( !found ) throw new Error("Combatant not found. Pass token, actor, combatant or name.");
  return found;
}

op("combat", "Manage the combat tracker. 'end' stops the encounter and keeps the combat; 'delete' removes it.",
  {op: "create, add, start, end, next, prev, nextround, prevround, initiative, set, remove, activate or delete", combat: "optional combat id or name (default: the combat the GM's tracker shows)", scene: "optional scene for create/add", token: "for add/set/remove/initiative: token id or name", actor: "for add: actor id or name", initiative: "for initiative: roll, or set this value when a token is named; for set: the value", formula: "initiative formula to roll (systems may use their own; dnd5e does)", hidden: "optional", defeated: "for set", name: "optional combatant name"},
  async args => {
    const action = String(args.op ?? args.action ?? "").toLowerCase();
    let combat = args.combat ? await resolveDocument(refArgs("Combat", args.combat)) : (game.combat ?? game.combats.find(c => c.active) ?? null);
    const need = () => {
      if ( !combat ) throw new Error("No combat is active. Use op 'create' first.");
      return combat;
    };
    const numeric = value => (value == null || value === "") ? undefined : Number(value);
    let highlight = null;

    switch ( action ) {
      case "create": {
        const scene = await sceneArg(args.scene);
        if ( !scene ) throw new Error("No scene is open and no scene id was given.");
        combat = await getDocumentClass("Combat").create({scene: scene.id}, {});
        await showCombat(combat);
        break;
      }
      case "add": {
        need();
        const scene = args.scene ? await sceneArg(args.scene) : await combatScene(combat);
        const data = {initiative: numeric(args.initiative), hidden: args.hidden ? true : undefined};
        if ( args.name ) data.name = String(args.name);
        if ( args.token ) {
          const token = findToken(scene, args.token);
          data.tokenId = token.id;
          data.actorId = token.actorId || undefined;
          data.sceneId = scene.id;                   // later cores record the token's scene on the combatant
        }
        else if ( args.actor ) {
          const actor = await resolveDocument(refArgs("Actor", args.actor));
          data.actorId = actor.id;
          data.tokenId = scene.tokens.find(t => t.actorId === actor.id)?.id;
        }
        else throw new Error("Pass token or actor to add.");
        if ( !data.tokenId && !data.actorId ) throw new Error("That actor has no token on this scene; it cannot be added.");
        const [combatant] = await combat.createEmbeddedDocuments("Combatant", [data], {});
        if ( !combatant ) throw new Error("Foundry did not add the combatant (the token must be on the combat's scene).");
        highlight = combatant.id;
        break;
      }
      case "initiative":
      case "rollinitiative": {
        const target = need();
        const named = args.token || args.actor || args.combatant || args.name;
        if ( args.initiative != null && named ) {
          // a value was given for one combatant: set it rather than rolling
          const combatant = findCombatant(target, args);
          await settledUpdate(combatant, {initiative: Number(args.initiative)}, {});
          highlight = combatant.id;
          break;
        }
        const ids = named ? [findCombatant(target, args).id] : target.combatants.filter(c => c.initiative == null).map(c => c.id);
        if ( !ids.length ) throw new Error("Every combatant already has an initiative. Name a token to reroll.");
        // v11 signature: rollInitiative(ids, {formula, updateTurn, messageOptions}); later cores add messageMode.
        // Always pass the options object: a bare null makes Foundry fail while reading it.
        await target.rollInitiative(ids, {
          formula: args.formula || null,
          updateTurn: args.updateTurn !== false,
          messageOptions: args.flavor ? {flavor: String(args.flavor)} : {}
        });
        break;
      }
      case "set": {
        const combatant = findCombatant(need(), args);
        const changes = {};
        if ( args.initiative != null ) changes.initiative = Number(args.initiative);
        if ( args.hidden != null ) changes.hidden = Boolean(args.hidden);
        if ( args.defeated != null ) changes.defeated = Boolean(args.defeated);
        await settledUpdate(combatant, changes, {});
        highlight = combatant.id;
        break;
      }
      case "remove": {
        const combatant = findCombatant(need(), args);
        await combatant.delete();
        break;
      }
      case "start": await need().startCombat(); break;
      case "end": {
        // v11's own endCombat() asks for confirmation in a dialog and then deletes the combat.
        // For an agent "end" stops the encounter; the combat and its log stay. Use delete to remove it.
        await settledUpdate(need(), {round: 0, turn: null}, {});
        break;
      }
      case "next":
      case "prev":
      case "nextround":
      case "prevround": {
        const target = need();
        if ( !target.combatants.size ) throw new Error("The combat has no combatants yet. Add some first.");
        if ( action === "next" ) await target.nextTurn();
        else if ( action === "prev" ) await target.previousTurn();
        else if ( action === "nextround" ) await target.nextRound();
        else await target.previousRound();
        break;
      }
      case "activate":
        await showCombat(need());
        break;
      case "delete": {
        const target = need();
        await target.delete();
        return {deleted: true, id: target.id};
      }
      case "": break;                                    // no op: just report
      default: throw new Error(`Unknown combat op "${action}". Use create, add, start, end, next, prev, nextround, prevround, initiative, set, remove, activate or delete.`);
    }
    return combatSummary(combat, highlight);
  });

op("activateScene", "Open a scene on the GM's canvas. Set active to also move the players there.",
  {id: "scene id or name", active: "optional boolean"},
  async ({id, name, active} = {}) => {
    if ( id == null && name == null ) throw new Error("Pass a scene id or name.");
    const scene = await resolveDocument(refArgs("Scene", id ?? name));
    if ( active ) await scene.activate();
    if ( !isViewed(scene) ) await scene.view();
    return sceneSummary(scene);
  });

op("nav", "Pan or zoom the GM's view of the open scene. x/y name the grid cell to centre on.",
  {x: "column", y: "row", zoom: "scale, 1 = 100 %", units: "grid (default) or pixels"},
  async (args = {}) => {
    requireCanvas();
    const scene = canvas.scene;
    const target = {};
    if ( args.x != null || args.y != null ) {
      const centre = positionOf(args, scene, null, {w: 0, h: 0});   // x/y name a cell: centre the view on the cell's centre
      target.x = centre.x;
      target.y = centre.y;
    }
    if ( args.zoom != null ) target.scale = Number(args.zoom);
    // A tab that is not being drawn (hidden, or its window covered) never finishes the animation,
    // so give up waiting and report the requested view; it settles once the GM looks at the window
    if ( Object.keys(target).length ) await Promise.race([canvas.animatePan(target), sleep(1200)]);
    const panning = Object.keys(CanvasAnimation.animations ?? {}).some(name => name.startsWith("canvas.animatePan"));
    const scale = target.scale ?? canvas.stage.scale.x;
    const pivot = panning && target.x != null ? target : canvas.stage.pivot;   // pivot = world point at the centre of the screen
    return {zoom: Number(scale.toFixed(3)), centre: toGrid(pivot.x, pivot.y, scene), settled: !panning};
  });

op("pause", "Pause or unpause the game for everyone.", {paused: "true or false; omit to toggle"},
  async ({paused} = {}) => {
    const current = !!(game.paused ?? game.data?.paused);
    const next = typeof paused === "boolean" ? paused : !current;
    if ( next !== current ) await game.togglePause(next, MODERN ? {broadcast: true} : true);   // v13 took the flag into an options object
    return {paused: next};
  });

op("notify", "Show a message to the GM in the Foundry interface.", {message: "the text", type: "info (default), warn or error"},
  async ({message, type = "info"} = {}) => {
    if ( message == null || message === "" ) throw new Error("message is required.");
    const level = {warn: "warn", warning: "warn", error: "error"}[String(type).toLowerCase()] ?? "info";
    ui.notifications[level](String(message));
    return {shown: true};
  });

op("runMacro", "Run a world macro by id, name or uuid.", {id: "macro id", name: "or name", uuid: "or uuid", args: "passed to the macro as its scope"},
  async ({id, name, uuid, args} = {}) => {
    if ( id == null && name == null && uuid == null ) throw new Error("Pass a macro id, name or uuid.");
    const macro = await resolveDocument({collection: "Macro", id, name, uuid});
    return macro.execute({args, arg: args});
  });

async function resolveTarget(target) {
  if ( target == null || target === "" ) throw new Error("target is required.");
  if ( typeof target === "object" ) return resolveDocument(target);
  const parts = String(target).split(".");
  const roots = {game, canvas, ui, Hooks, foundry, CONST, CONFIG};
  let node = parts[0] in roots ? roots[parts[0]] : game[parts[0]];
  for ( const part of parts.slice(1) ) {
    if ( node == null ) break;
    node = node[part];
  }
  if ( node === undefined ) throw new Error(`Nothing found at "${target}". Start a path with game, canvas, ui, Hooks, foundry, CONST or a game property.`);
  return node;
}

op("call", "Call a method on a document or on a game object, e.g. system-specific rolls.",
  {target: "{collection, id|name} or a path such as 'combat', 'user', 'canvas'", method: "method name", args: "array of arguments"},
  async ({target, method, args} = {}) => {
    if ( !method ) throw new Error("method is required.");
    const node = await resolveTarget(target);
    const fn = node[method];
    if ( typeof fn !== "function" ) throw new Error(`${node.documentName ?? typeof node} has no method "${method}".`);
    return fn.apply(node, Array.isArray(args) ? args : args === undefined ? [] : [args]);
  });

const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

op("eval", "Run JavaScript inside the GM client. game, canvas, ui, Hooks, foundry, CONST and arg are in scope; await works.",
  {code: "JavaScript, the body of an async function", arg: "anything you want passed in as arg"},
  async ({code, arg} = {}) => {
    if ( typeof code !== "string" || !code.trim() ) throw new Error("code is required.");
    const fn = new AsyncFunction("game", "canvas", "ui", "Hooks", "foundry", "CONST", "arg", `"use strict";\n${code}`);
    return fn(game, canvas, ui, Hooks, foundry, CONST, arg);
  });

op("screenshot", "Capture what the GM currently sees on the canvas.", {width: "longest side in pixels, default 1280", format: "jpeg (default), png or webp", quality: "0 to 1, default 0.8"},
  async ({width = 1280, format = "jpeg", quality = 0.8} = {}) => {
    requireCanvas();
    const renderer = canvas.app.renderer;
    const w = Math.floor(renderer.screen.width);
    const h = Math.floor(renderer.screen.height);
    const texture = PIXI.RenderTexture.create({width: w, height: h, resolution: 1, scaleMode: PIXI.SCALE_MODES.LINEAR, antialias: true});
    renderer.render(canvas.stage, {renderTexture: texture, clear: true});
    const frame = renderer.extract.canvas(texture);
    texture.destroy(true);
    const longest = Math.max(1, Math.min(Number(width) || 1280, Math.max(w, h)));
    const scale = longest / Math.max(w, h);
    const out = document.createElement("canvas");
    out.width = Math.max(1, Math.round(w * scale));
    out.height = Math.max(1, Math.round(h * scale));
    out.getContext("2d").drawImage(frame, 0, 0, out.width, out.height);
    const mime = format === "png" ? "image/png" : format === "webp" ? "image/webp" : "image/jpeg";
    return {
      mime,
      width: out.width,
      height: out.height,
      scene: {id: canvas.scene.id, name: canvas.scene.name},
      image: out.toDataURL(mime, Number(quality) || 0.8)
    };
  });

/* ------------------------------------------------------------------------- *
 * World events — a rolling record of what changed, for the agent to read.
 * Foundry fires only the type-specific hooks (createToken, updateActor, ...),
 * not the generic createDocument family — on 11 and on 14 alike — so every
 * document type is listed here.
 * ------------------------------------------------------------------------- */

const EVENT_DOCUMENTS = [
  // embedded in a scene, actor, journal, table, playlist or combat
  "Token", "Item", "ActiveEffect", "JournalEntryPage", "Combatant", "Wall", "AmbientLight", "AmbientSound",
  "Note", "Drawing", "Tile", "MeasuredTemplate", "TableResult", "PlaylistSound", "Card", "Region",
  // world-level
  "Actor", "JournalEntry", "Macro", "RollTable", "Playlist", "Cards", "Combat", "User", "Folder", "ChatMessage", "Scene"
];

function userName(userId) {
  return userId ? (game.users.get(userId)?.name ?? String(userId)) : null;
}

function compactValue(value, depth = 0) {
  if ( value === null || value === undefined ) return value;
  if ( typeof value === "string" ) return value.length > 300 ? `${value.slice(0, 300)}…` : value;
  if ( typeof value === "number" || typeof value === "boolean" ) return value;
  if ( Array.isArray(value) ) return depth > 2 ? `[${value.length} items]` : value.slice(0, 20).map(v => compactValue(v, depth + 1));
  if ( typeof value === "object" ) {
    if ( depth > 2 ) return "{…}";
    const out = {};
    for ( const [key, v] of Object.entries(value).slice(0, 40) ) out[key] = compactValue(v, depth + 1);
    return out;
  }
  return String(value);
}

function compactChange(change) {
  const out = {};
  for ( const [key, value] of Object.entries(change ?? {})) {
    if ( key.startsWith("_")) continue;
    out[key] = compactValue(value);
  }
  return out;
}

function record(event) {
  event.seq = ++state.seq;
  event.t = Date.now();
  state.events.push(event);
  state.lastEvent = event;
  const max = Number(setting("eventBufferSize")) || 1000;
  if ( state.events.length > max ) state.events.splice(0, state.events.length - max);
  Hooks.callAll("agentBridgeEvent", event);
}

/** Add type-specific context that makes an event readable on its own. */
function decorate(event, doc) {
  switch ( doc.documentName ) {
    case "Token":
      Object.assign(event, toGrid(doc.x, doc.y, doc.parent, {w: doc.width ?? 0, h: doc.height ?? 0}));
      event.scene = doc.parent?.name;
      break;
    case "ChatMessage":
      event.chat = chatSummary(doc);
      break;
    case "Combat":
      event.round = doc.round;
      event.turn = doc.turn;
      event.current = doc.combatant?.name ?? null;
      break;
    case "Actor":
      Object.assign(event, vitals(doc));
      break;
    case "Scene":
      event.active = !!doc.active;
      break;
    case "JournalEntryPage":
      event.page = doc.name;
      break;
  }
  return event;
}

function recordDoc(event, doc, change, userId) {
  if ( !doc?.documentName ) return;
  const kind = doc.documentName.toLowerCase();
  if ( kind === "token" ) {
    if ( event === "delete" ) state.targets.delete(doc.id);
    else rememberTokenTarget(doc, event === "create" ? {x: doc.x, y: doc.y, elevation: doc.elevation} : change);
  }
  const key = `${event}:${doc.uuid}`;
  const now = performance.now();

  // The same change can arrive through both the generic and the type-specific hook.
  if ( key === state.lastEventKey && now - state.lastEventAt < 50 ) {
    if ( event === "update" && change ) Object.assign(state.lastEvent.change ??= {}, compactChange(change));
    return;
  }
  // A combat tracker hook already described this exact change.
  if ( kind === "combat" && event === "update" && state.lastEvent?.kind === "combat" && state.lastEvent.event !== "update" && Date.now() - state.lastEvent.t <= 10 ) return;

  state.lastEventKey = key;
  state.lastEventAt = now;
  const entry = {kind, event, user: userName(userId), id: doc.id, name: doc.name, uuid: doc.uuid};
  if ( doc.parentDocument ) entry.parent = doc.parentDocument.name;
  if ( change ) entry.change = compactChange(change);
  record(decorate(entry, doc));
}

function registerEventHooks() {
  Hooks.on("createDocument", (doc, options, userId) => recordDoc("create", doc, null, userId));
  Hooks.on("updateDocument", (doc, change, options, userId) => recordDoc("update", doc, change, userId));
  Hooks.on("deleteDocument", (doc, options, userId) => recordDoc("delete", doc, null, userId));
  for ( const name of EVENT_DOCUMENTS ) {
    Hooks.on(`create${name}`, (doc, options, userId) => recordDoc("create", doc, null, userId));
    Hooks.on(`update${name}`, (doc, change, options, userId) => recordDoc("update", doc, change, userId));
    Hooks.on(`delete${name}`, (doc, options, userId) => recordDoc("delete", doc, null, userId));
  }
  Hooks.on("userConnected", (user, active) => record({
    kind: "user", event: active ? "connected" : "disconnected", id: user.id, name: user.name
  }));
  Hooks.on("pauseGame", paused => record({kind: "game", event: paused ? "paused" : "unpaused"}));
  Hooks.on("combatStart", combat => record({
    kind: "combat", event: "start", id: combat.id, round: combat.round, turn: combat.turn, current: combat.combatant?.name ?? null
  }));
  Hooks.on("combatTurn", combat => record({
    kind: "combat", event: "turn", id: combat.id, round: combat.round, turn: combat.turn, current: combat.combatant?.name ?? null
  }));
  Hooks.on("combatRound", combat => record({
    kind: "combat", event: "round", id: combat.id, round: combat.round, turn: combat.turn, current: combat.combatant?.name ?? null
  }));
}

/* ------------------------------------------------------------------------- *
 * Start-up
 * ------------------------------------------------------------------------- */

Hooks.once("init", registerSettings);

Hooks.once("ready", () => {
  if ( !game.user.isGM ) return;               // players never run the bridge
  registerEventHooks();
  console.log(`${LOG} ready v${version()} — waiting for a local agent`);
  startWatcher();
  window.addEventListener("pagehide", sayGoodbye);
  window.addEventListener("pageshow", () => {        // back from the browser's page cache
    farewellSent = false;
    if ( !state.session && !state.checking ) poll();
  });
  schedule(1000);
});

// React at once when the GM comes back to the tab (browsers throttle hidden timers)
document.addEventListener("visibilitychange", () => {
  if ( document.hidden || state.session || state.checking ) return;
  clearTimeout(state.timer);
  poll();
});
