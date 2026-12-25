"""Runs every fvtt.py subcommand the way an agent would, and reports exit codes and output heads.

Builds its own scene and token first, so the checks do not depend on which scene is open.

usage: cli_smoke.py <fvtt.py> <sandbox module dir> <output dir>
"""
import json
import os
import subprocess
import sys
import time

fvtt, module_dir, out_dir = sys.argv[1], sys.argv[2], sys.argv[3]
env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
problems = []


def run(label, args, expect=0, show=170, background=False):
    command = [sys.executable, fvtt, "--dir", module_dir, *(str(a) for a in args)]
    started = time.perf_counter()
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env)
    if background:
        return process
    out, err = process.communicate(timeout=120)
    elapsed = time.perf_counter() - started
    ok = process.returncode == expect
    if not ok:
        problems.append(f"{label}: exit {process.returncode} (expected {expect}) {err.strip()[:200]}")
    text = (out.strip() or err.strip()).replace("\n", " ")
    print(f"[{'PASS' if ok else 'FAIL'}] {label:<44} exit={process.returncode} {elapsed:5.2f}s  {text[:show]}", flush=True)
    return out


def data_of(label, args):
    out = run(label, args, show=0)
    try:
        return json.loads(out)
    except ValueError:
        problems.append(f"{label}: output is not JSON: {out[:120]}")
        return {}


def check(label, condition, detail=""):
    if not condition:
        problems.append(f"{label}: {detail}")
    print(f"[{'PASS' if condition else 'FAIL'}] {label:<44} {detail}", flush=True)


run("status", ["status"])
run("help", ["help"], show=90)
run("call help", ["call", "help"], show=90)

# ---- fixture: a scene of our own with one goblin token ------------------- #
actor_id = data_of("eval: ensure the Goblin actor", ["eval", """
const existing = game.actors.find(a => a.name === "Goblin");
if ( existing ) return existing.id;
const pack = game.packs.get("dnd5e.monsters");
const entry = pack.index.find(i => i.name === "Goblin");
const doc = await pack.getDocument(entry._id);
const data = doc.toObject(); delete data._id; delete data.folder;
return (await Actor.createDocuments([data]))[0].id;
"""])
check("fixture: Goblin actor present", bool(actor_id), str(actor_id))
data_of("eval: remove an old fixture scene", ["eval", """
await Scene.deleteDocuments(game.scenes.filter(s => s.name === "Smoke Test").map(s => s.id));
return "ok";
"""])
scene_id = (data_of("call create scene", ["call", "create", "-d", "collection=scenes",
                                          "-d", 'data={"name": "Smoke Test", "width": 2000, "height": 1500, "grid": {"type": 1, "size": 100}}'])
            or [{}])[0].get("id")
check("fixture: scene created", bool(scene_id), str(scene_id))
run("call activateScene", ["call", "activateScene", "-d", f"id={scene_id}"], show=120)
time.sleep(2.0)   # let the GM canvas finish drawing the new scene
token = data_of("call createToken", ["call", "createToken", "-d", "actor=Goblin", "-d", "x=5", "-d", "y=4"]) or {}
check("fixture: token created at (5,4)", (token.get("x"), token.get("y")) == (5, 4), f"({token.get('x')},{token.get('y')})")

run("call getScene with JSON", ["call", "getScene", '{"lights": false, "notes": false, "drawings": false, "tiles": false}'])
run("call find with -d pairs", ["call", "find", "-d", "collection=actors", "-d", "limit=5"])
run("eval", ["eval", "return {actors: game.actors.size, scene: canvas.scene.name};"])
run("eval with --arg", ["eval", "return arg.n * 2;", "--arg", '{"n": 21}'])
script = os.path.join(out_dir, "eval-script.js")
with open(script, "w", encoding="utf-8") as handle:
    handle.write("const total = game.messages.size;\nreturn {messages: total};\n")
run("eval --file", ["eval", "--file", script])

# ---- chat and dice ------------------------------------------------------- #
run("chat (GM voice)", ["chat", "The bartender slides two mugs across the counter."])
run("chat --as", ["chat", "What do you know about the cellar?", "--as", "Zanna (Gnome Wizard)"])
run("chat --ooc", ["chat", "brb 5 minutes", "--ooc"])
run("chat --whisper gm", ["chat", "The cellar door is barred.", "--whisper", "gm"])
run("roll", ["roll", "1d20+2", "--flavor", "Initiative"])
run("roll --adv --as --no-send", ["roll", "1d20+3", "--adv", "--as", "Zanna (Gnome Wizard)", "--no-send"])
run("roll --mode gmroll", ["roll", "8d6", "--flavor", "Fireball", "--mode", "gmroll"])

# ---- tokens, scenes, lookups --------------------------------------------- #
moved = data_of("move to cell", ["move", "Goblin", 7, 3])
check("move to cell lands on (7,3)", (moved.get("x"), moved.get("y")) == (7, 3), f"({moved.get('x')},{moved.get('y')})")
moved = data_of("move --by --elev", ["move", "Goblin", 1, 1, "--by", "--elev", 5])
check("move --by lands on (8,4)", (moved.get("x"), moved.get("y"), moved.get("elevation")) == (8, 4, 5),
      f"({moved.get('x')},{moved.get('y')}) elev {moved.get('elevation')}")
run("scene", ["scene", "--no-drawings", "--no-tiles", "--no-lights", "--no-notes"])
run("scene --walls", ["scene", "--walls", "--no-tokens"])
run("scene by name", ["scene", "Smoke Test", "--no-tokens"])
run("tokens", ["tokens"])
run("tokens with filter", ["tokens", "", "gob"])
run("find actors", ["find", "actors", "gob"])
run("find in pack", ["find", "spells", "magic missile", "--pack", "dnd5e.spells"])
run("find compendiums", ["find", "compendium", "spell"])
run("get actor by name", ["get", "actors", "Goblin", "--fields", "name,system.attributes.hp"])
run("get actor by id", ["get", "actors", actor_id, "--fields", "name"])
run("get --no-embeds", ["get", "actors", "Goblin", "--no-embeds", "--omit", "flags,prototypeToken,img"])
run("get from pack by name", ["get", "spells", "Fireball", "--pack", "dnd5e.spells", "--fields", "name,system.level"])
run("screenshot", ["screenshot", os.path.join(out_dir, "cli-smoke-shot.jpg"), "--width", 640])
run("doctor", ["doctor"])

# blocking wait, satisfied by a chat from a second process
waiter = run("wait --for chat (background)", ["wait", "--for", "chat", "--timeout", "30"], background=True)
time.sleep(3.5)
run("chat (feeds the waiting process)", ["chat", "Anyone seen my dice?"])
out, err = waiter.communicate(timeout=60)
ok = waiter.returncode == 0 and "Anyone seen my dice" in out
if not ok:
    problems.append(f"wait: exit {waiter.returncode} {out[:200]} {err[:200]}")
print(f"[{'PASS' if ok else 'FAIL'}] {'wait --for chat returned the message':<44} exit={waiter.returncode}         {out.strip()[:170]}", flush=True)

run("wait times out (exit 4)", ["wait", "--for", "scene", "--timeout", "3", "--since", "999999"], expect=4)
run("error: unknown document (exit 1)", ["get", "actors", "Nobody"], expect=1)
run("error: unknown collection (exit 1)", ["find", "dragons"], expect=1)
run("events replay", ["events", "--since", "0", "--kinds", "chatmessage", "--limit", "2"])

run("cleanup: delete fixture scene", ["call", "delete", "-d", "collection=scenes", "-d", f"id={scene_id}"], show=60)

print()
print("PROBLEMS:", json.dumps(problems, ensure_ascii=False) if problems else "none")
sys.exit(1 if problems else 0)
