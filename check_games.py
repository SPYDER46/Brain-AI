import os, csv, json, time, math, requests
from concurrent.futures import ThreadPoolExecutor
from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright
from google import genai
from google.genai import types
from urllib.parse import urljoin

client = genai.Client()  # Automatically reads GEMINI_API_KEY from environment
SLACK_BOT_TOKEN = os.environ.get("SLACK_BOT_TOKEN")
SLACK_CHANNEL_ID = os.environ.get("SLACK_CHANNEL_ID")

SYSTEM_PROMPT = """
You are a QA agent verifying Unity WebGL games. Inspect the screenshot FIRST, then check console/network errors.
Return ONLY valid JSON:
{
  "status": "PASS" | "FAIL" | "NEEDS_PLAY_CLICK",
  "click_xy": [x, y] or null,
  "reason": "1 short sentence explaining visual load/connection state"
}
Rules:
- PASS if the screenshot clearly shows the game's main menu, lobby, betting/game UI, or active gameplay (even if minor background 404s or console warnings exist).
- NEEDS_PLAY_CLICK ONLY if a 'Play' or 'Start' button is visibly blocking the game from loading, and provide pixel [x, y] center.
- FAIL ONLY if the screenshot shows a stuck loading bar, blank/black/frozen screen, WebGL crash banner, or a visible server connection/timeout error popup.
"""

def inspect_screen(page, errors):
    img_bytes = page.screenshot(type="jpeg", quality=75)
    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite", "gemini-3-flash-preview"]
    last_err = None

    for attempt in range(3):
        model_name = models_to_try[attempt % len(models_to_try)]
        try:
            res = client.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
                    f"Console/Network Errors: {errors[:5]}"
                ],
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    response_mime_type="application/json",
                    temperature=0.1,
                )
            )
            return json.loads(res.text)
        except Exception as e:
            last_err = e
            time.sleep(3 * (attempt + 1))

    raise last_err

def upload_to_slack(file_path, comment):
    if not (SLACK_BOT_TOKEN and SLACK_CHANNEL_ID and os.path.exists(file_path)):
        print(f"Missing Slack config: token={bool(SLACK_BOT_TOKEN)}, channel={bool(SLACK_CHANNEL_ID)}, file={os.path.exists(file_path)}")
        return

    headers = {"Authorization": f"Bearer {SLACK_BOT_TOKEN}"}
    size = os.path.getsize(file_path)
    api_prefix = "/api/"
    base = "https://slack.com" + api_prefix



    # 1. Get upload URL
    r1 = requests.get(
        base + "files.getUploadURLExternal",
        headers=headers,
        params={"filename": os.path.basename(file_path), "length": size}
    ).json()

    if not r1.get("ok"):
        print("Slack upload URL error:", r1)
        requests.post(
            base + "chat.postMessage",
            headers=headers,
            json={"channel": SLACK_CHANNEL_ID, "text": f"{comment}\n*(Image upload failed: {r1.get('error')})*"}
        )
        return

    # 2. Upload binary
    with open(file_path, "rb") as f:
        requests.post(r1["upload_url"], files={"file": f})

    # 3. Complete & post to channel
    r3 = requests.post(
        base + "files.completeUploadExternal",
        headers=headers,
        json={
            "files": [{"id": r1["file_id"], "title": os.path.basename(file_path)}],
            "channel_id": SLACK_CHANNEL_ID,
            "initial_comment": comment
        }
    ).json()
    print("Slack completeUploadExternal response:", r3)

def build_proof_collage(results, out_path="daily_proof_grid.jpg"):
    cols = min(5, max(1, len(results)))
    rows = math.ceil(len(results) / cols)
    thumb_w, thumb_h = 384, 216
    canvas = Image.new("RGB", (cols * thumb_w, rows * thumb_h), (25, 25, 25))
    draw = ImageDraw.Draw(canvas)

    for idx, r in enumerate(results):
        if not os.path.exists(r["screenshot"]):
            continue
        im = Image.open(r["screenshot"]).resize((thumb_w, thumb_h))
        x = (idx % cols) * thumb_w
        y = (idx // cols) * thumb_h
        canvas.paste(im, (x, y))
        badge_color = (22, 163, 74) if r["status"] == "PASS" else (220, 38, 38)
        draw.rectangle([x, y, x + thumb_w, y + 26], fill=badge_color)
        draw.text((x + 8, y + 6), f"{r['status']} | {r['name'][:32]}", fill=(255, 255, 255))

    canvas.save(out_path, quality=80)
    return out_path

def check_single_game(game):
    name, url = game["name"], game["url"]
    safe_name = "".join(c if c.isalnum() else "_" for c in name)
    os.makedirs("screenshots", exist_ok=True)
    shot_path = f"screenshots/{safe_name}.jpg"
    errors = []
    start = time.time()

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--use-gl=angle", "--use-angle=swiftshader", "--enable-webgl", "--ignore-gpu-blocklist"]
        )
        page = browser.new_page(viewport={"width": 960, "height": 540})
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("requestfailed", lambda req: errors.append(f"Failed: {req.url}"))

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            for frame in page.frames:
                btn = frame.locator("button, a, [role='button']").filter(has_text="Play").first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=3000)
                    break

            page.wait_for_timeout(18000)
            verdict = inspect_screen(page, errors)

            if verdict["status"] == "NEEDS_PLAY_CLICK" and verdict.get("click_xy"):
                x, y = verdict["click_xy"]
                page.mouse.click(x, y)
                page.wait_for_timeout(15000)
                verdict = inspect_screen(page, errors)

            page.screenshot(path=shot_path, type="jpeg", quality=80)

        except Exception as e:
            verdict = {"status": "FAIL", "reason": f"Page load exception: {str(e)[:100]}"}
            try:
                page.screenshot(path=shot_path, type="jpeg", quality=80)
            except Exception:
                pass
        finally:
            browser.close()

    return {
        "name": name,
        "url": url,
        "status": verdict["status"],
        "reason": verdict["reason"],
        "seconds": round(time.time() - start, 1),
        "screenshot": shot_path
    }

def main():
    with open("games.csv") as f:
        games = list(csv.DictReader(f))

    # Keep max_workers=3 to stay comfortably within Gemini free-tier rate limits
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(check_single_game, games))

    passed = [r for r in results if r["status"] == "PASS"]
    failures = [r for r in results if r["status"] != "PASS"]

    with open("daily_report.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["name", "url", "status", "reason", "seconds"])
        writer.writeheader()
        for r in results:
            writer.writerow({k: r[k] for k in ["name", "url", "status", "reason", "seconds"]})

    # Build visual proof grid of all games & upload to Slack
    collage_path = build_proof_collage(results)
    summary = (
        f"🎮 *Daily Unity WebGL Proof Report:* *{len(passed)}/{len(results)} Passed*\n"
        + ("\n".join([f"• ❌ *{f['name']}*: {f['reason']} (<{f['url']}|Link>)" for f in failures]) if failures else "✅ All games loaded and connected cleanly!")
    )
    upload_to_slack(collage_path, summary)

    # Also upload full-size individual screenshots for any failed games
    for f in failures:
        upload_to_slack(f["screenshot"], f"❌ Failure proof for *{f['name']}*: {f['reason']}")

if __name__ == "__main__":
    main()
