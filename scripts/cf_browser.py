"""
Shared SeleniumBase UC + CDP Mode helpers for pages protected by a Cloudflare challenge.

Both scrapers use these helpers so they start the browser, solve the challenge and report
failures in exactly the same way.
"""
import os
import sys
import json
from datetime import datetime, timezone

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEBUG_DIR = os.path.join(ROOT_DIR, "debug")

# Page titles Cloudflare uses for its bot challenge / block pages
CHALLENGE_TITLES = ("Just a moment", "Attention Required", "Cloudflare")

# Collected in the page when a challenge cannot be passed, to explain why on CI
_DIAGNOSTICS_JS = """JSON.stringify({
  ua: navigator.userAgent,
  webdriver: navigator.webdriver,
  turnstile: !!document.querySelector(
    '[name="cf-turnstile-response"], .cf-turnstile, #challenge-form, [id*="turnstile"], [class*="turnstile"]'),
  text: ((document.body && document.body.innerText) || '').replace(/\\s+/g, ' ').trim().slice(0, 280)
})"""


def is_challenge_title(title):
    return any(marker in (title or "") for marker in CHALLENGE_TITLES)


def annotate(level, message):
    """Print a message; on GitHub Actions it is also raised as a run annotation (notice/warning)."""
    prefix = f"::{level}::" if os.environ.get("GITHUB_ACTIONS") == "true" else ""
    print(f"{prefix}{message}")


def start_browser(label):
    """Start a SeleniumBase UC + CDP Mode browser. Returns (context, sb) or (None, None)."""
    print(f"[{label}] Initializing SeleniumBase UC + CDP Mode session...")
    try:
        from seleniumbase import SB

        is_linux = sys.platform.startswith("linux")
        # Linux runs headed inside a virtual display (Xvfb) so real OS-level clicks reach Turnstile.
        context = SB(uc=True, test=False, xvfb=is_linux, headless=not is_linux)
        return context, context.__enter__()
    except Exception as e:
        print(f"[{label}] Failed to start SeleniumBase UC + CDP session: {e}")
        return None, None


def stop_browser(context):
    if context:
        try:
            context.__exit__(None, None, None)
        except Exception:
            pass


def _solvers(sb):
    """
    Challenge solvers in the order they are tried.

    The real OS-level click (PyAutoGUI inside Xvfb) goes first because it produces genuine input
    events; the Chrome DevTools click is kept as the alternative.
    """
    cdp = getattr(sb, "cdp", None)
    solvers = []
    if cdp is not None and hasattr(cdp, "gui_click_captcha"):
        solvers.append(("gui-click", cdp.gui_click_captcha))
    if cdp is not None and hasattr(cdp, "solve_captcha"):
        solvers.append(("cdp-click", cdp.solve_captcha))
    elif hasattr(sb, "solve_captcha"):
        solvers.append(("cdp-click", sb.solve_captcha))
    if not solvers and hasattr(sb, "uc_gui_click_captcha"):
        solvers.append(("uc-gui-click", sb.uc_gui_click_captcha))
    return solvers


def pass_challenge(sb, label, url, max_checks=8, wait_seconds=3):
    """
    Wait for a Cloudflare challenge on the current page to clear, clicking it when needed.

    Returns True once the page is no longer a challenge page.
    """
    solvers = _solvers(sb)
    for check in range(max_checks):
        title = sb.get_title() or ""
        if not is_challenge_title(title):
            return True
        if check == 0 or not solvers:
            # The non-interactive challenge often clears by itself within a few seconds
            print(f"[{label} UC+CDP] Challenge detected for {url}: '{title}'. Waiting...")
        else:
            name, solve = solvers[(check - 1) % len(solvers)]
            print(f"[{label} UC+CDP] Challenge still shown for {url} (check {check + 1}): solving with {name}...")
            try:
                solve()
            except Exception as e:
                print(f"[{label} UC+CDP] {name} notice: {e}")
        sb.sleep(wait_seconds)
    return not is_challenge_title(sb.get_title() or "")


def report_blocked(sb, label, url):
    """Record why a challenge could not be passed: a run annotation plus a screenshot and the HTML."""
    try:
        import seleniumbase
        sb_version = seleniumbase.__version__
    except Exception:
        sb_version = "unknown"

    details = {}
    cdp = getattr(sb, "cdp", None)
    try:
        details = json.loads(cdp.evaluate(_DIAGNOSTICS_JS)) if cdp is not None else {}
    except Exception as e:
        details = {"error": str(e)[:120]}

    annotate(
        "notice",
        f"[{label}] Cloudflare challenge not passed for {url} | SeleniumBase {sb_version} | "
        f"title='{sb.get_title() or ''}' | UA={details.get('ua')} | webdriver={details.get('webdriver')} | "
        f"turnstile={details.get('turnstile')} | text='{details.get('text', details.get('error', ''))}'"
    )

    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        stem = os.path.join(DEBUG_DIR, f"{label.lower()}_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}")
        with open(stem + ".html", "w", encoding="utf-8") as f:
            f.write(sb.get_page_source() or "")
        if cdp is not None:
            cdp.save_screenshot(stem + ".png")
    except Exception as e:
        print(f"[{label} UC+CDP] Could not save diagnostics: {e}")
