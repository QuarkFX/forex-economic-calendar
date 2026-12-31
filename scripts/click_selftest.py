"""
Self-test for the Cloudflare Turnstile click on the machine it runs on (the GitHub runner on manual runs).

It opens SeleniumBase's Turnstile test page, where the widget stays a plain checkbox until a click really
lands on it, and ticks it once with each available method: the real OS mouse (X11 inside Xvfb, Linux only)
and the DevTools mouse. Each result is printed and raised as a run annotation, so it is visible without
opening the logs. It never fails the workflow.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cf_browser

TEST_URL = "https://seleniumbase.io/apps/turnstile"
TEST_HOST = "seleniumbase.io"


def check_method(sb, method):
    """Load the test page, tick its checkbox with `method`, and report (ok, trail, click info)."""
    cf_browser.open_page(sb, TEST_URL)
    base = cf_browser.debug_base(sb)
    trail = []
    for _ in range(15):
        state = cf_browser.turnstile_state(base) if base else "unknown"
        cf_browser._note(trail, state)
        if state == "checkbox":
            break
        sb.sleep(1)
    else:
        return False, cf_browser._trail_text(trail), None

    sb.sleep(1)
    info = cf_browser.tick_checkbox(sb, base, TEST_HOST, method)
    if not info:
        cf_browser._note(trail, "NO-WIDGET")
        return False, cf_browser._trail_text(trail), None
    cf_browser._note(trail, f"{info['method'].upper()}-CLICK")
    for _ in range(10):
        sb.sleep(1)
        state = cf_browser.turnstile_state(base)
        cf_browser._note(trail, state)
        if state == "success":
            return info["method"] == method, cf_browser._trail_text(trail), info
    return False, cf_browser._trail_text(trail), info


def main():
    context, sb = cf_browser.start_browser("SelfTest")
    if not sb:
        cf_browser.annotate("warning", "[SelfTest] The browser could not be started.")
        return 0
    # Decided only now: the Xvfb display (and so DISPLAY) exists once the browser has started
    methods = ["os", "cdp"] if cf_browser.use_os_mouse() else ["cdp"]
    try:
        for method in methods:
            try:
                ok, trail, info = check_method(sb, method)
            except Exception as e:
                ok, trail, info = False, f"error: {str(e)[:200]}", None
            cf_browser.annotate(
                "notice",
                f"[SelfTest] Turnstile tick with the {method} mouse in {cf_browser.BROWSER_USED.get('SelfTest', '?')}: "
                f"{'OK' if ok else 'FAILED'} | "
                f"states: {trail} | click: {info} | DISPLAY={os.environ.get('DISPLAY')}"
            )
    finally:
        cf_browser.stop_browser(context)
    return 0


if __name__ == "__main__":
    sys.exit(main())
