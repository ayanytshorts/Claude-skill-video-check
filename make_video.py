#!/usr/bin/env python3
"""3D finance Shorts maker (no publishing - it only gives you a ready mp4).

Pipeline: scenario -> exact math -> 5 hooks scored -> narration (numbers verified) -> voice
          -> 3D render (three.js in headless Chromium) -> out/video.mp4 + cover + post.txt
Env: SCENARIO (pani | kabadi | ai | <file in scenarios/>), TOPIC, NUMBERS, VID_LANG (ur|en),
     ANTHROPIC_API_KEY (optional), VID_W/VID_H/FPS, TTS_FAKE=1 (test without internet voice)
"""
import functools, http.server, json, os, re, shutil, socketserver, subprocess, sys, threading, urllib.request
from pathlib import Path

ROOT = Path(__file__).parent
OUT, WORK = ROOT / "out", ROOT / "work"
W, H, FPS = int(os.getenv("VID_W", 1080)), int(os.getenv("VID_H", 1920)), int(os.getenv("FPS", 24))
LANG = os.getenv("VID_LANG", "ur")
VOICES = {"ur": "ur-PK-AsadNeural", "en": "en-US-GuyNeural"}
MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")

# ---------------------------------------------------------------- scenarios (numbers are PLACEHOLDERS: edit them)
BUILTIN = {
 "pani": {"icon": "tanker", "days": 26, "assumed": True,
  "title": {"ur": "پانی سپلائی والا", "en": "Water tanker supplier"},
  "items": [
   {"kind": "income", "name": {"ur": "ٹینکر کی فروخت", "en": "Tanker sales"}, "qty": 8, "price": 3000, "per": "day"},
   {"kind": "cost", "name": {"ur": "ہائیڈرنٹ کا پانی", "en": "Hydrant water"}, "qty": 8, "price": 1000, "per": "day"},
   {"kind": "cost", "name": {"ur": "ڈیزل", "en": "Diesel"}, "qty": 1, "price": 3500, "per": "day"},
   {"kind": "cost", "name": {"ur": "ڈرائیور", "en": "Driver"}, "qty": 1, "price": 2000, "per": "day"},
   {"kind": "cost", "name": {"ur": "مرمت اور ٹائر", "en": "Repairs & tyres"}, "qty": 1, "price": 30000, "per": "month"}]},
 "kabadi": {"icon": "cart", "days": 26, "assumed": True,
  "title": {"ur": "کباڑی والا", "en": "Scrap dealer (kabadi)"},
  "items": [
   {"kind": "income", "name": {"ur": "کباڑ کی دوبارہ فروخت", "en": "Scrap resale"}, "qty": 200, "price": 80, "per": "day"},
   {"kind": "cost", "name": {"ur": "کباڑ کی خریداری", "en": "Buying scrap"}, "qty": 200, "price": 60, "per": "day"},
   {"kind": "cost", "name": {"ur": "مددگار", "en": "Helper"}, "qty": 1, "price": 800, "per": "day"},
   {"kind": "cost", "name": {"ur": "لوڈر رکشہ", "en": "Loader rickshaw"}, "qty": 1, "price": 700, "per": "day"},
   {"kind": "cost", "name": {"ur": "دکان کا کرایہ", "en": "Shop rent"}, "qty": 1, "price": 15000, "per": "month"}]},
}

# ---------------------------------------------------------------- helpers
def fmt(n): return f"{int(round(n)):,}"

def claude(prompt, system, max_tokens=2000):
    key = os.getenv("ANTHROPIC_API_KEY")
    if not key: return None
    body = json.dumps({"model": MODEL, "max_tokens": max_tokens, "system": system,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", body, {
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            j = json.load(r)
        return "".join(b.get("text", "") for b in j["content"] if b["type"] == "text")
    except Exception as e:
        print("   [claude] failed:", e); return None

def claude_json(prompt, system):
    t = claude(prompt, system)
    if not t: return None
    try: return json.loads(t[t.index("{"): t.rindex("}") + 1])
    except Exception: print("   [claude] bad JSON, ignoring"); return None

def load_scenario():
    name, topic, numbers = os.getenv("SCENARIO", "pani"), os.getenv("TOPIC", ""), os.getenv("NUMBERS", "")
    f = ROOT / "scenarios" / f"{name}.json"
    if f.exists(): return json.loads(f.read_text(encoding="utf-8"))
    if name in BUILTIN: return BUILTIN[name]
    if name == "ai":
        if not os.getenv("ANTHROPIC_API_KEY"): sys.exit("SCENARIO=ai needs the ANTHROPIC_API_KEY secret.")
        sc = claude_json(
            f"Topic: {topic}\nNumbers given by the user (use EXACTLY these, never change them): {numbers or 'none'}\n"
            'Return ONLY JSON: {"icon":"tanker|cart|stall","days":26,"assumed":true|false,'
            '"title":{"ur":"...","en":"..."},"items":[{"kind":"income|cost","name":{"ur":"...","en":"..."},'
            '"qty":number,"price":number,"per":"day|month"}]}. 1-2 income items and 3-4 cost items, PKR, '
            "realistic for Pakistan. assumed=true if you had to estimate anything the user did not give.",
            "You build simple monthly profit/loss scenarios for small businesses. Output JSON only.")
        if not sc: sys.exit("AI scenario failed.")
        return sc
    sys.exit(f"Unknown scenario '{name}'. Use pani, kabadi, ai, or add scenarios/{name}.json")

def compute(sc):
    days, items = sc.get("days", 26), []
    for it in sc["items"]:
        base = it.get("qty", 1) * it["price"]
        items.append({**it, "monthly": base * days if it.get("per", "day") == "day" else base})
    inc = sum(i["monthly"] for i in items if i["kind"] == "income")
    cost = sum(i["monthly"] for i in items if i["kind"] == "cost")
    items.sort(key=lambda i: i["kind"] != "income")           # incomes first, costs after
    top = max((i for i in items if i["kind"] == "cost"), key=lambda i: i["monthly"])
    return {"items": items, "income": inc, "cost": cost, "net": inc - cost, "days": days,
            "perday": round((inc - cost) / days), "margin": round(100 * (inc - cost) / inc), "top": top}

# ---------------------------------------------------------------- hooks: write 5, score, keep best
def template_hooks(t, c, lang):
    if lang == "ur": return [
        f"{t} مہینے میں کتنا کماتا ہے؟ جواب آپ کو حیران کر دے گا۔",
        f"{fmt(c['income'])} روپے کی کمائی، مگر ہاتھ میں صرف {fmt(c['net'])} روپے۔ باقی کہاں گئے؟",
        f"آپ سمجھتے ہیں {t} بہت کماتا ہے؟ آئیے پورا حساب کرتے ہیں۔",
        f"{t} کا ہر مہینے {fmt(c['cost'])} روپے خرچ ہو جاتا ہے۔ پھر بچتا کیا ہے؟",
        f"ایک مہینے میں {t} کا حساب، سیدھا اور سادہ۔"]
    return [
        f"How much does a {t} really make in a month? The answer may surprise you.",
        f"Rs {fmt(c['income'])} comes in, but only Rs {fmt(c['net'])} stays. Where does the rest go?",
        f"You think a {t} makes a fortune? Let's do the real math.",
        f"A {t} spends Rs {fmt(c['cost'])} every month. So what is left for you?",
        f"One month of a {t}'s money, simple and honest."]

STAKE = r"(کہاں|کیا|کتنا|کیوں|where|what|how|why|left|lose|cost|خرچ|بچ)"
YOU = r"(آپ|you|your)"
def score_hook(h):
    n = len(re.findall(r"\w+", h))
    parts = {"number": 30 if re.search(r"\d", h) else 0,
             "gap": 25 if re.search(r"[؟?]", h) else 0,
             "you": 15 if re.search(YOU, h, re.I) else 0,
             "stakes": 15 if re.search(STAKE, h, re.I) else 0,
             "length": 15 if 6 <= n <= 18 else 5}
    return sum(parts.values()), parts

# ---------------------------------------------------------------- narration (template; LLM may replace it)
def template_lines(t, c, lang):
    L = {}
    for i in c["items"]:
        n, m = i["name"][lang], fmt(i["monthly"])
        if lang == "ur":
            L[id(i)] = f"{n} سے مہینے کے {m} روپے آتے ہیں۔" if i["kind"] == "income" else f"لیکن {n} میں {m} روپے نکل جاتے ہیں۔"
        else:
            L[id(i)] = f"{n} brings in Rs {m} a month." if i["kind"] == "income" else f"But {n} takes out Rs {m}."
    if lang == "ur":
        res = (f"کمائی {fmt(c['income'])}، خرچہ {fmt(c['cost'])}، بچت {fmt(c['net'])} روپے۔ "
               f"یعنی روزانہ تقریباً {fmt(c['perday'])} روپے۔")
        close = "آپ کے خیال میں سب سے بڑا خرچہ کون سا ہے؟ کمنٹ میں بتائیں۔"
    else:
        res = (f"Income {fmt(c['income'])}, costs {fmt(c['cost'])}. Left in hand: Rs {fmt(c['net'])}, "
               f"about Rs {fmt(c['perday'])} a day.")
        close = "Which cost surprised you most? Tell me in the comments."
    return L, res, close

def allowed_numbers(c):
    s = {str(x) for x in range(0, 11)} | {str(c[k]) for k in ("income", "cost", "net", "days", "perday", "margin")}
    for i in c["items"]:
        s |= {str(i["monthly"]), str(i.get("qty", 1)), str(i["price"])}
    return s

def numbers_ok(text, ok):
    return all(n.replace(",", "") in ok for n in re.findall(r"\d[\d,]*", text))

def write_script(sc, c, lang):
    t = sc["title"][lang]
    hooks = template_hooks(t, c, lang)
    L, res, close = template_lines(t, c, lang)
    ai = claude_json(
        f"Language: {'Urdu (Urdu script)' if lang == 'ur' else 'English'}. Channel: short 3D finance math videos.\n"
        f"Subject: {t}. Monthly numbers (PKR): " + json.dumps(
            {"income": c["income"], "cost": c["cost"], "net": c["net"], "per_day_net": c["perday"], "days": c["days"],
             "items": [{"name": i["name"][lang], "kind": i["kind"], "monthly": i["monthly"], "qty": i.get("qty", 1),
                        "price": i["price"]} for i in c["items"]]}, ensure_ascii=False) +
        '\nReturn ONLY JSON: {"hooks":[5 different opening lines, 8-16 words, each with a number or a question],'
        '"items":[one spoken line per item, same order],"result":"...","close":"one question for comments"}.\n'
        "Rules: spoken, simple, friendly. Use ASCII digits. NEVER use a number that is not in the data above. "
        "No claims about real people or companies.",
        "You write punchy, honest scripts for 40-second finance explainer Shorts. Output JSON only.")
    ok = allowed_numbers(c)
    if ai:
        good = [h for h in ai.get("hooks", []) if isinstance(h, str) and numbers_ok(h, ok)]
        hooks = good + hooks if good else hooks
        lines = ai.get("items", [])
        if len(lines) == len(c["items"]):
            for i, ln in zip(c["items"], lines):
                if isinstance(ln, str) and numbers_ok(ln, ok): L[id(i)] = ln
        if isinstance(ai.get("result"), str) and numbers_ok(ai["result"], ok): res = ai["result"]
        if isinstance(ai.get("close"), str) and numbers_ok(ai["close"], ok): close = ai["close"]
    ranked = sorted(((score_hook(h), h) for h in hooks), key=lambda x: -x[0][0])
    return ranked, L, res, close

# ---------------------------------------------------------------- voice
def probe(path):
    return float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                          "-of", "csv=p=0", str(path)]).decode().strip())

def speak(text, path, lang):
    if os.getenv("TTS_FAKE"):                                   # test mode: silent clip, length ~ text
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "anullsrc=r=24000:cl=mono", "-t", str(max(1.5, len(text) / 14)), str(path)], check=True)
        return
    voice = os.getenv("VOICE", VOICES[lang])
    try:
        import asyncio, edge_tts
        asyncio.run(edge_tts.Communicate(text, voice).save(str(path)))
        if probe(path) > 0.3: return
    except Exception as e:
        print("   [tts] edge-tts failed, trying gTTS:", str(e)[:120])
    from gtts import gTTS
    gTTS(text, lang=lang).save(str(path))

# ---------------------------------------------------------------- render
class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass

def render(data, total, audio, outfile, cover_t):
    from playwright.sync_api import sync_playwright
    site = WORK / "site"; site.mkdir(parents=True, exist_ok=True)
    three = next((p for p in [Path(os.getenv("THREE_PATH", "x")), ROOT / "node_modules/three/build/three.module.js"] if p.exists()), None)
    if not three: sys.exit("three.module.js not found (run: npm i three@0.160.0)")
    shutil.copy(three, site / "three.module.js"); shutil.copy(ROOT / "scene.html", site / "scene.html")
    srv = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(site)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    n = int(total * FPS)
    ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "image2pipe", "-framerate", str(FPS), "-c:v", "mjpeg",
        "-i", "-", "-i", str(audio), "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", "-t", f"{total:.2f}", str(outfile)],
        stdin=subprocess.PIPE)
    with sync_playwright() as p:
        b = p.chromium.launch(args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader",
                                    "--ignore-gpu-blocklist", "--enable-webgl"])
        pg = b.new_page(viewport={"width": W, "height": H})
        pg.on("console", lambda m: print("   [page]", m.text) if m.type in ("error", "warning") else None)
        pg.on("pageerror", lambda e: print("   [page error]", e))
        pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/scene.html")
        pg.wait_for_function("window.ready === true", timeout=30000)
        pg.evaluate("d => window.init(d)", data)
        pg.evaluate("document.fonts.ready.then(() => true)")
        for i in range(n):
            pg.evaluate("t => window.frame(t)", i / FPS)
            ff.stdin.write(pg.screenshot(type="jpeg", quality=92))
            if i % (FPS * 5) == 0: print(f"   frame {i}/{n}", flush=True)
        pg.evaluate("t => window.frame(t)", cover_t)
        pg.screenshot(path=str(OUT / "cover.png"))
        b.close()
    ff.stdin.close(); ff.wait(); srv.shutdown()
    if ff.returncode: sys.exit("ffmpeg failed")

# ---------------------------------------------------------------- main
def main():
    OUT.mkdir(exist_ok=True); WORK.mkdir(exist_ok=True)
    sc = load_scenario(); c = compute(sc); t = sc["title"][LANG]
    print(f"== {t}: income {fmt(c['income'])}  cost {fmt(c['cost'])}  net {fmt(c['net'])}  ({c['margin']}%)")
    ranked, L, res, close = write_script(sc, c, LANG)
    (sc_, hook) = ranked[0]
    print("== hook scores:"); [print(f"   {s[0]:3d}  {h}") for s, h in ranked]

    beats = [{"kind": "hook", "text": hook, "label": "", "amount": 0}]
    for i in c["items"]:
        beats.append({"kind": i["kind"], "text": L[id(i)], "label": i["name"][LANG], "amount": i["monthly"]})
    beats.append({"kind": "result", "text": res, "label": "ہاتھ میں بچت" if LANG == "ur" else "Left in hand", "amount": c["net"]})
    beats.append({"kind": "close", "text": close, "label": "", "amount": 0})

    clips, now = [], 0.3
    for k, b in enumerate(beats):
        p = WORK / f"v{k}.mp3"; speak(b["text"], p, LANG)
        d = probe(p); b["start"] = round(now, 3); b["end"] = round(now + max(d + 0.4, 2.2), 3)
        clips.append((p, b["start"] + 0.1)); now = b["end"]
    total = now + 0.5
    print(f"== runtime {total:.1f}s" + ("  (WARNING: over 59s for a Short)" if total > 59 else ""))

    ins = sum([["-i", str(p)] for p, _ in clips], [])
    flt = ";".join(f"[{k}:a]adelay={int(s * 1000)}:all=1[a{k}]" for k, (_, s) in enumerate(clips))
    flt += ";" + "".join(f"[a{k}]" for k in range(len(clips))) + f"amix=inputs={len(clips)}:normalize=0:duration=longest[o]"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *ins, "-filter_complex", flt, "-map", "[o]", "-ar", "44100",
                    str(WORK / "audio.m4a")], check=True)

    data = {"title": t, "icon": sc.get("icon", "stall"), "rtl": LANG == "ur", "beats": beats,
            "totals": {"income": c["income"], "cost": c["cost"], "net": c["net"]},
            "perday": f"≈ Rs {fmt(c['perday'])} per day",
            "note": ("اندازے پر مبنی نمبر، اصل مختلف ہو سکتے ہیں" if LANG == "ur" else "Estimated numbers - real ones vary") if sc.get("assumed") else ""}
    res_start = next(b["start"] for b in beats if b["kind"] == "result")
    render(data, total, WORK / "audio.m4a", OUT / "video.mp4", res_start + 1.2)

    tag = "#shorts #money #finance #pakistan #business"
    ttl = (f"{t} ماہانہ کتنا کماتا ہے؟ پورا حساب 💰" if LANG == "ur" else f"How much does a {t} really make? 💰") + " #shorts"
    desc = (f"{t}: ماہانہ آمدن {fmt(c['income'])}، خرچہ {fmt(c['cost'])}، بچت {fmt(c['net'])} روپے۔\n"
            if LANG == "ur" else f"{t}: monthly income Rs {fmt(c['income'])}, costs Rs {fmt(c['cost'])}, left Rs {fmt(c['net'])}.\n")
    if sc.get("assumed"): desc += ("نوٹ: یہ نمبر اندازے پر مبنی ہیں۔\n" if LANG == "ur" else "Note: numbers are estimates.\n")
    (OUT / "post.txt").write_text(f"TITLE:\n{ttl}\n\nDESCRIPTION:\n{desc}\n{tag}\n\nHOOK (best of 5):\n{hook}\n\nSCRIPT:\n" +
                                  "\n".join(b["text"] for b in beats) + "\n\nHOOK SCORES:\n" +
                                  "\n".join(f"{s[0]:3d}  {h}" for s, h in ranked) + "\n", encoding="utf-8")
    print("== done: out/video.mp4, out/cover.png, out/post.txt")

if __name__ == "__main__":
    main()
