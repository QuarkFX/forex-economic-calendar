"""
Shared SeleniumBase UC + CDP Mode helpers for pages protected by a Cloudflare challenge.

Both scrapers use these helpers so they start the browser, pass the challenge and report
failures in exactly the same way.

The challenge is handled the way a person handles it:
- Turnstile's real state is read from Cloudflare's own frame over the browser's debug port
  (the frame lives in a closed shadow root that the page itself cannot read);
- nothing is clicked while the widget is loading or "Verifying..." (a click then looks like a bot);
- only when the plain checkbox is shown, the mouse glides to it, rests, and clicks once;
- after a tick Cloudflare is only watched for a while before the box is ticked again.
"""
import os
import sys
import json
import time
import random
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlparse

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEBUG_DIR = os.path.join(ROOT_DIR, "debug")

# Page titles Cloudflare uses for its bot challenge / block pages
CHALLENGE_TITLES = ("Just a moment", "Attention Required", "Cloudflare")
CF_FRAME_HOST = "challenges.cloudflare.com"

# What the last pass_challenge() call saw per scraper label, e.g. "loading x3 > checkbox > CLICK > success"
LAST_TRAIL = {}

# The debug port is local: never route it through a proxy configured in the environment
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Collected in the page when a challenge cannot be passed, to explain why on CI
_DIAGNOSTICS_JS = """JSON.stringify({
  ua: navigator.userAgent,
  webdriver: navigator.webdriver,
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
        # Linux runs headed inside a virtual display (Xvfb): UC Mode may be detectable when headless.
        # incognito=True is what the SeleniumBase docs suggest for sites that detect UC Mode without it.
        context = SB(uc=True, test=False, incognito=True, xvfb=is_linux, headless=not is_linux)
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


# ---------------------------------------------------------------------------------------------
# DevTools access over the browser's debug port
# ---------------------------------------------------------------------------------------------

def debug_base(sb):
    """http://host:port of the browser's debug port, or None when it is not known."""
    cdp = getattr(sb, "cdp", None)
    try:
        url = cdp.get_endpoint_url() if cdp is not None else None
        if isinstance(url, str) and url.startswith("http"):
            return url.rstrip("/")
    except Exception:
        pass
    config = getattr(getattr(getattr(sb, "driver", None), "cdp_base", None), "config", None)
    port = getattr(config, "port", None)
    if isinstance(port, int):
        host = getattr(config, "host", None)
        return f"http://{host if isinstance(host, str) else '127.0.0.1'}:{port}"
    return None


def _targets(base):
    with _LOCAL.open(f"{base}/json/list", timeout=3) as r:
        return json.load(r)


class _DevTools:
    """A minimal DevTools client for one target (a page, or Cloudflare's frame)."""

    def __init__(self, ws_url, timeout=4):
        import websocket  # websocket-client, installed with selenium

        self.timeout = timeout
        self.ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
        self.next_id = 0

    def call(self, method, params=None):
        self.next_id += 1
        self.ws.send(json.dumps({"id": self.next_id, "method": method, "params": params or {}}))
        end = time.time() + self.timeout
        while time.time() < end:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == self.next_id:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result") or {}
        raise TimeoutError(method)

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def _page_target(base, host=None):
    pages = [t for t in _targets(base)
             if t.get("type") == "page" and t.get("url", "").startswith(("http", "about:", "data:"))]
    if host:
        pages = [t for t in pages if host in t.get("url", "")] or pages
    return pages[0] if pages else None


def _walk(node):
    """Every node of a pierced DOM tree, including shadow roots and same-process frame documents."""
    stack = [node] if node else []
    while stack:
        n = stack.pop()
        yield n
        stack.extend(n.get("children") or [])
        stack.extend(n.get("shadowRoots") or [])
        if n.get("contentDocument"):
            stack.append(n["contentDocument"])


def _attrs(node):
    a = node.get("attributes") or []
    return dict(zip(a[::2], a[1::2]))


def state_from_dom(root):
    """
    Turnstile's state from the DOM of Cloudflare's frame: 'fail', 'success', 'verifying', 'loading' or 'checkbox'.

    The widget's ids are random on every load, but its states are always a row of sibling DIVs sharing
    one class (verifying, success, fail, expired, timeout, in this order) and only the shown one loses
    its display:none. The old fixed ids (#verifying, #fail, ...) are understood too.
    """
    shown, rows = set(), []
    for n in _walk(root):
        a = _attrs(n)
        if a.get("id") in ("fail", "expired", "timeout", "challenge-error", "verifying", "success") \
                and "display: none" not in a.get("style", "display: none"):
            shown.add(a["id"])
        by_class = {}
        for k in n.get("children") or []:
            ka = _attrs(k)
            if k.get("nodeName") == "DIV" and ka.get("class") and "display:" in ka.get("style", ""):
                by_class.setdefault(ka["class"], []).append(ka["style"])
        rows.extend(v for v in by_class.values() if len(v) >= 4)
    for styles in rows:
        for i, style in enumerate(styles):
            if "display: none" not in style:
                shown.add(("verifying", "success")[i] if i < 2 else "fail")
    if shown & {"fail", "expired", "timeout", "challenge-error"}:
        return "fail"
    if "success" in shown:
        return "success"
    if "verifying" in shown:
        return "verifying"
    if not rows:
        return "loading"  # "Checking your browser...": the widget is not drawn yet
    return "checkbox"


def turnstile_state(base):
    """'none' (no Cloudflare frame), 'unknown' (could not read it), or the frame's state_from_dom()."""
    try:
        frames = [t for t in _targets(base) if t.get("type") == "iframe" and CF_FRAME_HOST in t.get("url", "")]
    except Exception:
        return "unknown"
    if not frames:
        return "none"
    for t in frames:
        try:
            dt = _DevTools(t["webSocketDebuggerUrl"])
        except Exception:
            continue
        try:
            return state_from_dom(dt.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root"))
        except Exception:
            continue
        finally:
            dt.close()
    return "unknown"


def turnstile_box(base, host):
    """Viewport box {x, y, w, h} of Cloudflare's frame in the page (found through closed shadow roots), or None."""
    target = _page_target(base, host)
    if not target:
        return None
    dt = _DevTools(target["webSocketDebuggerUrl"])
    try:
        root = dt.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root")
        for n in _walk(root):
            if n.get("nodeName") == "IFRAME" and CF_FRAME_HOST in _attrs(n).get("src", ""):
                quad = dt.call("DOM.getBoxModel", {"nodeId": n["nodeId"]})["model"]["border"]
                xs, ys = quad[0::2], quad[1::2]
                box = {"x": min(xs), "y": min(ys), "w": max(xs) - min(xs), "h": max(ys) - min(ys)}
                if box["w"] >= 30 and box["h"] >= 30:
                    return box
        return None
    finally:
        dt.close()


def use_os_mouse():
    """True on Linux inside the Xvfb display SeleniumBase starts: there a real X11 mouse can be used."""
    return sys.platform.startswith("linux") and bool(os.environ.get("DISPLAY"))


def os_click(sb, vx, vy):
    """
    A real operating-system mouse click (PyAutoGUI -> X11 inside Xvfb) at viewport point (vx, vy).

    The viewport point is converted to screen coordinates exactly as SeleniumBase does for its own GUI
    captcha click (get_gui_element_rect): x = window.screenX + vx and
    y = window.screenY + window.outerHeight - window.innerHeight + vy. The pointer then moves there at
    human speed (easeOutQuad) and clicks, so the browser receives genuine input with real screen coordinates.
    Returns the screen point.
    """
    metrics = json.loads(sb.cdp.evaluate(
        "JSON.stringify({sx: window.screenX, sy: window.screenY,"
        " oh: window.outerHeight, ih: window.innerHeight})"
    ))
    x = metrics["sx"] + vx
    y = metrics["sy"] + metrics["oh"] - metrics["ih"] + vy
    sb.cdp.gui_click_x_y(x, y, timeframe=random.uniform(0.45, 0.9))
    return round(x), round(y)


def tick_checkbox(sb, base, host, method):
    """
    Tick the Turnstile checkbox (left part of the widget, vertically centred) with the given method:
    'os' (real X11 mouse, Linux) or 'cdp' (DevTools mouse glide). An OS click that cannot be made falls
    back to the DevTools click. Returns {'method', 'page', 'screen'} or None when no widget is drawn.
    """
    box = turnstile_box(base, host)
    if not box:
        return None
    vx = box["x"] + min(32, box["w"] * 0.12) + random.uniform(-3, 3)
    vy = box["y"] + box["h"] / 2 + random.uniform(-3, 3)
    info = {"method": method, "page": (round(vx), round(vy)), "screen": None}
    if method == "os":
        try:
            info["screen"] = os_click(sb, vx, vy)
            return info
        except Exception as e:
            print(f"[UC+CDP] OS mouse click failed ({str(e)[:120]}); using the DevTools click")
            info["method"] = "cdp"
    return info if human_click(base, host, vx, vy) else None


def watch_after_tick(sb, base, trail, seconds=15):
    """
    Cloudflare checks for a few seconds after a tick: only watch, never click meanwhile.
    Returns (reacted, seconds_used); reacted is False when the widget stayed a plain checkbox (the tick missed).
    """
    reacted = False
    for sec in range(seconds):
        sb.sleep(1)
        if not is_challenge_title(sb.get_title() or ""):
            return True, sec + 1
        state = turnstile_state(base)
        _note(trail, state)
        if state != "checkbox":
            reacted = True
        if state == "fail" or (state == "checkbox" and sec >= 4):
            return reacted, sec + 1  # red widget, or back to / still the plain checkbox
    return reacted, seconds


def human_click(base, host, x, y):
    """
    A DevTools mouse click at viewport point (x, y): the pointer glides there along a slightly curved path,
    quick in the middle and slow at both ends, rests a moment over the target, then presses and releases.
    """
    target = _page_target(base, host)
    if not target:
        return False
    dt = _DevTools(target["webSocketDebuggerUrl"])
    try:
        # Let the tab act as the focused one (document.hasFocus()) for the click
        dt.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
        sx, sy = max(1.0, x + random.uniform(-160, 160)), max(1.0, y + random.uniform(-90, 90))
        dist = ((x - sx) ** 2 + (y - sy) ** 2) ** 0.5
        if dist >= 2:
            steps = max(6, min(28, int(dist / 22)))
            bow = random.uniform(-0.25, 0.25) * dist  # control point off the straight line, to a random side
            cx = (sx + x) / 2 + bow * (-(y - sy) / dist)
            cy = (sy + y) / 2 + bow * ((x - sx) / dist)
            for i in range(1, steps + 1):
                t = i / steps
                t = t * t * (3 - 2 * t)  # ease in / ease out
                px = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cx + t * t * x
                py = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cy + t * t * y
                if i < steps:
                    px, py = px + random.uniform(-1.2, 1.2), py + random.uniform(-1.2, 1.2)
                dt.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": px, "y": py})
                time.sleep(random.uniform(0.008, 0.022))
        time.sleep(random.uniform(0.08, 0.25))  # the pointer is on the box; then the press
        press = {"x": x, "y": y, "button": "left", "buttons": 1, "clickCount": 1}
        dt.call("Input.dispatchMouseEvent", dict(press, type="mousePressed"))
        time.sleep(random.uniform(0.06, 0.12))
        dt.call("Input.dispatchMouseEvent", dict(press, type="mouseReleased"))
        return True
    finally:
        dt.close()


# ---------------------------------------------------------------------------------------------
# Navigation and the challenge
# ---------------------------------------------------------------------------------------------

def open_page(sb, url):
    """
    Load url in the browser. The first load switches UC Mode to CDP Mode; later loads use a plain
    Page.navigate, so SeleniumBase does not fire its own automatic captcha click right after loading.
    """
    if getattr(sb, "cdp", None) is None:
        sb.activate_cdp_mode(url)
    else:
        base = debug_base(sb)
        target = None
        try:
            target = _page_target(base) if base else None
        except Exception:
            target = None
        if target:
            dt = _DevTools(target["webSocketDebuggerUrl"])
            try:
                dt.call("Page.navigate", {"url": url})
            finally:
                dt.close()
        else:
            sb.activate_cdp_mode(url)
    sb.sleep(2)


def wait_until(sb, ready, timeout=20):
    """After a passed challenge the real page is still loading: wait (up to timeout seconds) for ready() to hold."""
    for _ in range(timeout):
        try:
            if ready():
                return True
        except Exception:
            pass
        sb.sleep(1)
    try:
        return bool(ready())
    except Exception:
        return False


def _note(trail, item):
    if trail and trail[-1][0] == item:
        trail[-1][1] += 1
    else:
        trail.append([item, 1])


def _trail_text(trail):
    return " > ".join(f"{s} x{n}" if n > 1 else s for s, n in trail) or "-"


def pass_challenge(sb, label, url, max_wait=60, max_clicks=3):
    """
    Wait (about max_wait seconds) for a Cloudflare challenge on the current page to clear, ticking the
    Turnstile checkbox like a person when it is shown. Returns True once the page is no longer a challenge.
    """
    base = debug_base(sb)
    host = urlparse(url).hostname or ""
    trail, clicks, reloaded, tick = [], 0, False, 0
    method = "os" if use_os_mouse() else "cdp"

    while tick < max_wait:
        if not is_challenge_title(sb.get_title() or ""):
            break
        state = turnstile_state(base) if base else "unknown"
        _note(trail, state)

        if state == "checkbox" and clicks < max_clicks:
            sb.sleep(random.uniform(0.6, 1.4))  # a person looks at the widget before ticking it
            try:
                info = tick_checkbox(sb, base, host, method)
            except Exception as e:
                print(f"[{label} UC+CDP] Click notice: {e}")
                info = None
            if info:
                clicks += 1
                _note(trail, f"{info['method'].upper()}-CLICK")
                where = f"screen {info['screen']}" if info["screen"] else f"page {info['page']}"
                print(f"[{label} UC+CDP] Turnstile ticked with the {info['method']} mouse at {where} "
                      f"({clicks}/{max_clicks}) - waiting for Cloudflare...")
                reacted, used = watch_after_tick(sb, base, trail)
                tick += used
                if not reacted and info["method"] == "os":
                    # The widget did not react at all: the OS click missed it, so use the DevTools click next
                    _note(trail, "NO-REACTION")
                    method = "cdp"
                continue
        elif state == "fail" and not reloaded:
            # A red / expired widget does not recover by itself: load the page once more
            reloaded = True
            _note(trail, "RELOAD")
            open_page(sb, url)
            tick += 2
            continue
        elif state == "unknown" and not base and clicks == 0 and tick >= 3:
            # Without the debug port the state cannot be read; fall back to SeleniumBase's own click once
            solve = getattr(getattr(sb, "cdp", None), "solve_captcha", None) or getattr(sb, "solve_captcha", None)
            if solve:
                clicks += 1
                _note(trail, "SB-CLICK")
                try:
                    solve()
                except Exception as e:
                    print(f"[{label} UC+CDP] solve_captcha notice: {e}")

        sb.sleep(1)
        tick += 1

    passed = not is_challenge_title(sb.get_title() or "")
    LAST_TRAIL[label] = _trail_text(trail)
    if trail:
        print(f"[{label} UC+CDP] Challenge {'passed' if passed else 'NOT passed'} for {url}: {LAST_TRAIL[label]}")
    return passed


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
        f"title='{sb.get_title() or ''}' | states: {LAST_TRAIL.get(label, '-')} | UA={details.get('ua')} | "
        f"webdriver={details.get('webdriver')} | text='{details.get('text', details.get('error', ''))}'"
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
