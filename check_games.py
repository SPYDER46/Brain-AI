import os, csv, json, time, base64, requests
from concurrent.futures import ThreadPoolExecutor
from playwright.sync_api import sync_playwright
from openai import OpenAI

client = OpenAI()
SLACK_WEBHOOK = os.environ.get("SLACK_WEBHOOK_URL")

SYSTEM_PROMPT = """
You are a QA agent verifying Unity WebGL games. Inspect the screenshot and console/network errors.
Return ONLY valid JSON:
{
  "status": "PASS" | "FAIL" | "NEEDS_PLAY_CLICK",
  "click_xy": [x, y] or null,
  "reason": "1 short sentence explaining load/connection state"
}
Rules:
- FAIL if stuck on loading bar, black/frozen screen, WebGL error, or server connection/timeout popup.
- NEEDS_PLAY_CLICK if a 'Play' or 'Start' button is blocking the game load, and provide pixel [x, y] center.
- PASS if the game reached its main menu, lobby, or active gameplay without connection errors.
"""

def inspect_screen(page, errors):
    img_b64 = base64.b64encode(page.screenshot(type="jpeg", quality=75)).decode()
    res = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": f"Console/Network Errors: {errors[:5]}"},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"}}
            ]}
        ]
    )
    return json.loads(res.choices[0].message.content)

def check_single_game(game):
    name, url = game["name"], game["url"]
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
            # 1. Try clicking common HTML Play buttons (including inside iframes)
            for frame in page.frames:
                btn = frame.locator("button, a, [role='button']").filter(has_text="Play").first
                if btn.count() > 0 and btn.is_visible():
                    btn.click(timeout=3000)
                    break

            # 2. Wait for Unity WebGL bundle download & server handshake
            page.wait_for_timeout(18000)
            verdict = inspect_screen(page, errors)

            # 3. If Vision AI spots an in-canvas Play button, click it and re-verify
            if verdict["status"] == "NEEDS_PLAY_CLICK" and verdict.get("click_xy"):
                x, y = verdict["click_xy"]
                page.mouse.click(x, y)
                page.wait_for_timeout(15000)
                verdict = inspect_screen(page, errors)

            if verdict["status"] == "FAIL":
                os.makedirs("failures", exist_ok=True)
                page.screenshot(path=f"failures/{name.replace(' ', '_')}.png")

        except Exception as e:
            verdict = {"status": "FAIL", "reason": f"Page load exception: {str(e)[:100]}"}
        finally:
            browser.close()

    return {
        "name": name,
        "url": url,
        "status": verdict["status"],
        "reason": verdict["reason"],
        "seconds": round(time.time() - start, 1)
    }

def main():
    with open("games.csv") as f:
        games = list(csv.DictReader(f))

    # Run 5 games concurrently to finish 50 games in ~4 minutes
    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(check_single_game, games))

    failures = [r for r in results if r["status"] != "PASS"]
    
    # Save daily CSV report (can also push directly to Google Sheets via gspread)
    with open("daily_report.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["name", "url", "status", "reason", "seconds"])
        writer.writeheader()
        writer.writerows(results)

    # Alert Slack if any game failed
    if failures and SLACK_WEBHOOK:
        lines = [f"• *{f['name']}*: {f['reason']} (<{f['url']}|Link>)" for f in failures]
        requests.post(SLACK_WEBHOOK, json={
            "text": f"🚨 *Daily Unity WebGL Check:* {len(failures)}/{len(results)} games failed\n" + "\n".join(lines)
        })

if __name__ == "__main__":
    main()
