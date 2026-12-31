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


BROWSER_USED = {}  # label -> name of the browser build that started for it


def _browser_options():
    """
    Browser builds to try, in order. With SCRAPER_BROWSER=chromium (set by the workflow) SeleniumBase's
    anti-detect Chromium build comes first (`use_chromium=True`, the build `sbase get chromium` downloads;
    recommended by the SeleniumBase maintainer in issue #4620), without incognito, which the maintainer
    says is no longer needed (issue #4628). Regular Chrome in incognito, the setup used so far, always
    stays as the fallback, so a Chromium build that cannot start never stops a run.
    """
    is_linux = sys.platform.startswith("linux")
    # Linux runs headed inside a virtual display (Xvfb): UC Mode may be detectable when headless.
    common = dict(uc=True, test=False, xvfb=is_linux, headless=not is_linux)
    options = []
    if os.environ.get("SCRAPER_BROWSER", "").strip().lower() == "chromium":
        options.append(("anti-detect Chromium", dict(common, use_chromium=True)))
    options.append(("Chrome", dict(common, incognito=True)))
    return options


def start_browser(label):
    """Start a SeleniumBase UC + CDP Mode browser. Returns (context, sb) or (None, None)."""
    print(f"[{label}] Initializing SeleniumBase UC + CDP Mode session...")
    try:
        from seleniumbase import SB
    except Exception as e:
        print(f"[{label}] SeleniumBase is not available: {e}")
        return None, None
    for name, options in _browser_options():
        context = None
        try:
            context = SB(**options)
            sb = context.__enter__()
            if not _renders_pages(sb):
                raise RuntimeError("the browser started but could not render a local test page")
            BROWSER_USED[label] = name
            print(f"[{label}] Browser: {name}")
            return context, sb
        except Exception as e:
            print(f"[{label}] Failed to start {name}: {str(e)[:300]}")
            stop_browser(context)
    return None, None


_HEALTH_PAGE = "data:text/html,<title>browser-ok</title>"


def _renders_pages(sb):
    """
    True when the browser can render a page: a build can start yet crash its first tab. A local data: page
    is used (no network request), which is also the kind of page SeleniumBase expects before CDP Mode starts.
    """
    try:
        sb.driver.get(_HEALTH_PAGE)
        return sb.driver.title == "browser-ok"
    except Exception as e:
        print(f"[browser] Health check failed: {str(e)[:200]}")
        return False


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


def visible_text(root, limit=80):
    """The text a person sees in Cloudflare's frame: text outside elements hidden with an inline display:none."""
    text = " ".join(" ".join(_visible_texts(root)).split())
    return text.split(" Privacy")[0][:limit]  # the footer (Privacy / Help links) says nothing about the state


def _visible_texts(root):
    """Text nodes outside elements hidden with an inline display:none (shadow roots included), in page order."""
    out = []
    stack = [(root, False)] if root else []
    while stack:
        n, hidden = stack.pop()
        style = _attrs(n).get("style", "").replace(" ", "")
        hidden = hidden or "display:none" in style or n.get("nodeName") in ("SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE")
        if n.get("nodeType") == 3 and not hidden and (n.get("nodeValue") or "").strip():
            out.append(n["nodeValue"].strip())
        kids = list(n.get("children") or []) + list(n.get("shadowRoots") or [])
        if n.get("contentDocument"):
            kids.append(n["contentDocument"])
        stack.extend((k, hidden) for k in reversed(kids))
    return out


def turnstile_view(base):
    """
    What Cloudflare's widget shows now: {'state': ..., 'text': ...}. The state is 'none' (no Cloudflare frame),
    'unknown' (could not read it), or state_from_dom(); the text is what is written in the widget.
    """
    try:
        frames = [t for t in _targets(base) if t.get("type") == "iframe" and CF_FRAME_HOST in t.get("url", "")]
    except Exception:
        return {"state": "unknown", "text": ""}
    if not frames:
        return {"state": "none", "text": ""}
    for t in frames:
        try:
            dt = _DevTools(t["webSocketDebuggerUrl"])
        except Exception:
            continue
        try:
            root = dt.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root")
            return {"state": state_from_dom(root), "text": visible_text(root)}
        except Exception:
            continue
        finally:
            dt.close()
    return {"state": "unknown", "text": ""}


def turnstile_state(base):
    """Only the state of turnstile_view()."""
    return turnstile_view(base)["state"]


def page_status(sb, host=""):
    """
    The challenge page's own status line, e.g. 'Performing security verification' or
    'Verification successful. Waiting for www.forexfactory.com to respond' (boilerplate removed).
    """
    try:
        text = sb.cdp.evaluate("((document.body && document.body.innerText) || '').replace(/\\s+/g, ' ').trim()")
    except Exception:
        return ""
    text = str(text or "").split("This website uses")[0].strip()
    if host and text.startswith(host):
        text = text[len(host):].strip()
    return text[:90]


class _NetLog:
    """
    Records the page's document / XHR responses (method, status, cf-mitigated header) on its own DevTools
    session, so a run shows whether the site accepted a solved challenge or answered with a new one.
    """

    def __init__(self, base, host):
        import threading

        self._host = host
        self._events, self._methods, self._stop = [], {}, False
        self._lock = threading.Lock()
        self._ws = None
        try:
            import websocket

            target = _page_target(base, host)
            self._ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=4, suppress_origin=True)
            self._ws.send(json.dumps({"id": 1, "method": "Network.enable", "params": {}}))
            self._ws.settimeout(0.5)
            threading.Thread(target=self._run, daemon=True).start()
        except Exception:
            self._ws = None

    def _run(self):
        import websocket

        while not self._stop:
            try:
                msg = json.loads(self._ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            except Exception:
                break
            method, p = msg.get("method"), msg.get("params") or {}
            if method == "Network.requestWillBeSent":
                self._methods[p.get("requestId")] = (p.get("request") or {}).get("method", "GET")
            elif method == "Network.responseReceived" and p.get("type") in ("Document", "XHR", "Fetch"):
                r = p.get("response") or {}
                u = urlparse(r.get("url", ""))
                if not ((self._host and self._host in (u.hostname or "")) or "/cdn-cgi/" in u.path):
                    continue  # only the site itself and Cloudflare's challenge endpoints
                headers = {k.lower(): v for k, v in (r.get("headers") or {}).items()}
                entry = f"{self._methods.get(p.get('requestId'), 'GET')} {(u.hostname or '')[:24]}{u.path[:40]} {r.get('status')}"
                if headers.get("cf-mitigated"):
                    entry += f" cf-mitigated={headers['cf-mitigated']}"
                with self._lock:
                    self._events.append(entry)

    def take(self):
        with self._lock:
            events, self._events = self._events, []
        return events

    def close(self):
        self._stop = True
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass


_WINDOW_JS = """JSON.stringify({url: location.href, screenX: window.screenX, screenY: window.screenY,
  outer: [window.outerWidth, window.outerHeight], inner: [window.innerWidth, window.innerHeight],
  screen: [screen.width, screen.height], dpr: window.devicePixelRatio})"""


def page_snapshot(sb, base, host):
    """
    Everything needed to see what is on the screen: the title, the full visible text of the page (closed
    shadow roots included, which the page's own innerText does not show), every iframe with its address and
    exact box on the page, Cloudflare's widget state and text, the window / screen metrics used to turn
    page points into mouse positions, and the names of the site's cookies (cf_clearance = challenge passed).
    """
    snap = {"title": sb.get_title() or ""}
    try:
        snap["window"] = json.loads(sb.cdp.evaluate(_WINDOW_JS))
    except Exception as e:
        snap["window"] = {"error": str(e)[:100]}
    try:
        target = _page_target(base, host) if base else None
    except Exception:
        target = None
    if target:
        dt = _DevTools(target["webSocketDebuggerUrl"])
        try:
            root = dt.call("DOM.getDocument", {"depth": -1, "pierce": True}).get("root")
            snap["text"] = " ".join(" ".join(_visible_texts(root)).split())[:3000]
            frames = []
            for n in _walk(root):
                if n.get("nodeName") != "IFRAME":
                    continue
                box = None
                try:
                    quad = dt.call("DOM.getBoxModel", {"nodeId": n["nodeId"]})["model"]["border"]
                    xs, ys = quad[0::2], quad[1::2]
                    box = [round(min(xs)), round(min(ys)), round(max(xs) - min(xs)), round(max(ys) - min(ys))]
                except Exception:
                    pass  # not rendered
                frames.append({"src": _attrs(n).get("src", "")[:100], "box_xywh": box})
            snap["iframes"] = frames
            cookies = dt.call("Network.getCookies", {"urls": [f"https://{host}/"]}).get("cookies", [])
            snap["cookies"] = sorted({c.get("name", "") for c in cookies})
        except Exception as e:
            snap["dom_error"] = str(e)[:100]
        finally:
            dt.close()
    if base:
        view = turnstile_view(base)
        snap["widget"] = {"state": view["state"], "text": view["text"]}
    return snap


def _snapshot_brief(snap):
    """One line for a run annotation: where the captcha is, the window, the cookies and what the page says."""
    cf = [f["box_xywh"] for f in snap.get("iframes", []) if CF_FRAME_HOST in f.get("src", "")]
    w = snap.get("window", {})
    widget = snap.get("widget", {})
    return (f"captcha box(x,y,w,h)={cf or 'none'} | window pos=({w.get('screenX')},{w.get('screenY')}) "
            f"outer={w.get('outer')} inner={w.get('inner')} screen={w.get('screen')} | "
            f"cookies={','.join(snap.get('cookies', [])) or '-'} | widget={widget.get('state')} '{widget.get('text', '')}' | "
            f"page text='{snap.get('text', '')[:300]}'")


def save_snapshot(sb, label, name, snap):
    """Print the full snapshot in the log and keep it (plus the HTML) in the diagnostics folder."""
    body = json.dumps(snap, indent=2, ensure_ascii=False)
    print(f"[{label} UC+CDP] ---- page snapshot '{name}' ----\n{body}\n[{label} UC+CDP] ---- end of snapshot ----")
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        stem = os.path.join(DEBUG_DIR, f"{label.lower()}_{_RUN_STAMP}_{name}")
        with open(stem + ".json", "w", encoding="utf-8") as f:
            f.write(body)
        with open(stem + ".html", "w", encoding="utf-8") as f:
            f.write(sb.get_page_source() or "")
    except Exception as e:
        print(f"[{label} UC+CDP] Could not save the snapshot: {e}")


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


def os_click(sb, vx, vy, hover=None):
    """
    A real operating-system mouse click (PyAutoGUI -> X11 inside Xvfb) at viewport point (vx, vy).

    Viewport points are converted to screen coordinates exactly as SeleniumBase does for its own GUI
    captcha click (get_gui_element_rect): x = window.screenX + vx and
    y = window.screenY + window.outerHeight - window.innerHeight + vy. When `hover` is given, the pointer
    first moves onto that viewport point (the widget's label) and rests, like a hand reaching the widget;
    then it moves to the checkbox at human speed (easeOutQuad) and clicks. The browser receives genuine
    input with real screen coordinates. Returns the screen point of the click.
    """
    metrics = json.loads(sb.cdp.evaluate(
        "JSON.stringify({sx: window.screenX, sy: window.screenY,"
        " oh: window.outerHeight, ih: window.innerHeight})"
    ))

    def to_screen(px, py):
        return metrics["sx"] + px, metrics["sy"] + metrics["oh"] - metrics["ih"] + py

    if hover:
        hx, hy = to_screen(*hover)
        sb.cdp.gui_hover_x_y(hx, hy, timeframe=random.uniform(0.5, 1.0))
        time.sleep(random.uniform(0.4, 1.0))
    x, y = to_screen(vx, vy)
    sb.cdp.gui_click_x_y(x, y, timeframe=random.uniform(0.3, 0.6))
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
        label_point = (box["x"] + box["w"] * random.uniform(0.35, 0.55), box["y"] + box["h"] * random.uniform(0.4, 0.6))
        try:
            info["screen"] = os_click(sb, vx, vy, hover=label_point)
            return info
        except Exception as e:
            print(f"[UC+CDP] OS mouse click failed ({str(e)[:120]}); using the DevTools click")
            info["method"] = "cdp"
    return info if human_click(base, host, vx, vy) else None


_RUN_STAMP = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
_DOCUMENTED_TICKS = {}  # label -> ticks documented with screenshots and an annotation in this run
DOCUMENTED_TICKS_PER_LABEL = 2


def _shot(sb, label, name):
    """Save a screenshot of the page into the diagnostics folder (uploaded by the workflow)."""
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        sb.cdp.save_screenshot(os.path.join(DEBUG_DIR, f"{label.lower()}_{_RUN_STAMP}_{name}.png"))
    except Exception:
        pass


def _timeline_text(rows, limit=1800):
    """Compact per-second timeline; consecutive identical seconds are merged into one range."""
    groups = []
    for sec, state, widget, page, net in rows:
        key = (state, widget, page)
        if groups and groups[-1]["key"] == key and not net and not groups[-1]["net"]:
            groups[-1]["end"] = sec
            continue
        groups.append({"key": key, "start": sec, "end": sec, "net": list(net)})
    parts = []
    for g in groups:
        state, widget, page = g["key"]
        span = f"+{g['start']}s" if g["start"] == g["end"] else f"+{g['start']}-{g['end']}s"
        part = f"{span} {state}"
        if widget:
            part += f" widget='{widget}'"
        if page:
            part += f" page='{page}'"
        if g["net"]:
            part += f" net=[{'; '.join(g['net'])}]"
        parts.append(part)
    return " ; ".join(parts)[:limit] or "-"


def observe_after_tick(sb, base, host, trail, label, tick_no, net=None, seconds=20):
    """
    Watch, second by second, what happens after a tick, never clicking meanwhile: what the widget shows
    (spinner, success, error), the page's status line and the site's responses. Returns
    (reacted, seconds_used, timeline); reacted is False when the widget stayed a plain checkbox (the tick missed).
    """
    reacted, rows = False, []
    document = _DOCUMENTED_TICKS.get(label, 0) <= DOCUMENTED_TICKS_PER_LABEL
    sec = 0
    for sec in range(1, seconds + 1):
        sb.sleep(1)
        title = sb.get_title() or ""
        if not is_challenge_title(title):
            view, page = {"state": "passed", "text": ""}, title[:60]
        else:
            view, page = turnstile_view(base), page_status(sb, host)
        _note(trail, view["state"])
        if view["state"] != "checkbox":
            reacted = True
        rows.append((sec, view["state"], view["text"], page, net.take() if net else []))
        print(f"[{label} UC+CDP]   +{sec}s widget={view['state']} '{view['text']}' | page='{page}' | net={rows[-1][4]}")
        if document and sec in (1, 3, 8):
            _shot(sb, label, f"tick{tick_no}_{sec}s")
        if view["state"] == "passed":
            break
        if view["state"] == "fail" or (view["state"] == "checkbox" and sec >= 6):
            break  # red widget, or back to / still the plain checkbox
    if document:
        _shot(sb, label, f"tick{tick_no}_end")
    return reacted, sec, _timeline_text(rows)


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


def pass_challenge(sb, label, url, max_wait=90, max_clicks=3):
    """
    Wait (about max_wait seconds) for a Cloudflare challenge on the current page to clear, ticking the
    Turnstile checkbox like a person when it is shown. Returns True once the page is no longer a challenge.

    Step by step: the widget must be fully drawn and stay a clickable checkbox for two checks in a row
    (not loading, not "Verifying..."); then it is looked at for a few seconds, the mouse reaches the
    widget and ticks the box; then every second is watched and recorded (widget, page status line, the
    site's responses) until the page passes, the widget turns red, or the checkbox comes back.
    """
    base = debug_base(sb)
    host = urlparse(url).hostname or ""
    trail, clicks, reloaded, tick, ready_reads = [], 0, False, 0, 0
    method = "os" if use_os_mouse() else "cdp"

    while tick < max_wait:
        if not is_challenge_title(sb.get_title() or ""):
            break
        view = turnstile_view(base) if base else {"state": "unknown", "text": ""}
        state = view["state"]
        _note(trail, state)
        ready_reads = ready_reads + 1 if state == "checkbox" else 0

        if state == "checkbox" and clicks < max_clicks and ready_reads >= 2:
            # Fully drawn and still clickable: a person reads the widget for a few seconds before ticking it
            pause = random.uniform(2.0, 4.0)
            sb.sleep(pause)
            tick += int(pause)
            before = turnstile_view(base)
            if before["state"] != "checkbox":
                ready_reads = 0
                continue
            _DOCUMENTED_TICKS[label] = _DOCUMENTED_TICKS.get(label, 0) + 1
            documented = _DOCUMENTED_TICKS[label] <= DOCUMENTED_TICKS_PER_LABEL
            snap_before = None
            if documented:
                _shot(sb, label, f"tick{clicks + 1}_0s_before")
                snap_before = page_snapshot(sb, base, host)
                save_snapshot(sb, label, f"tick{clicks + 1}_0s_before", snap_before)
            net = _NetLog(base, host)
            try:
                info = tick_checkbox(sb, base, host, method)
            except Exception as e:
                print(f"[{label} UC+CDP] Click notice: {e}")
                info = None
            if not info:
                net.close()
                sb.sleep(1)
                tick += 1
                continue
            clicks += 1
            ready_reads = 0
            _note(trail, f"{info['method'].upper()}-CLICK")
            where = f"screen {info['screen']}" if info["screen"] else f"page {info['page']}"
            print(f"[{label} UC+CDP] Turnstile ticked with the {info['method']} mouse at {where} "
                  f"({clicks}/{max_clicks}); widget before: '{before['text']}'. Watching Cloudflare...")
            try:
                reacted, used, timeline = observe_after_tick(sb, base, host, trail, label, clicks, net)
            finally:
                net.close()
            tick += used
            if documented:
                snap_after = page_snapshot(sb, base, host)
                save_snapshot(sb, label, f"tick{clicks}_end", snap_after)
                annotate("notice", (
                    f"[{label}] Tick {clicks}/{max_clicks} with the {info['method']} mouse at {where} "
                    f"{'(page point ' + str(info['page']) + ') ' if info['screen'] else ''}on {url} | widget before: '{before['text']}' | "
                    f"BEFORE: {_snapshot_brief(snap_before)} | AFTER, second by second: {timeline} | "
                    f"END: {_snapshot_brief(snap_after)}"
                )[:4000])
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

    snap = {}
    try:
        snap = page_snapshot(sb, debug_base(sb), urlparse(url).hostname or "")
        save_snapshot(sb, label, "blocked", snap)
    except Exception as e:
        print(f"[{label} UC+CDP] Could not take the final snapshot: {e}")

    annotate(
        "notice",
        (f"[{label}] Cloudflare challenge not passed for {url} | SeleniumBase {sb_version} | "
         f"browser={BROWSER_USED.get(label, '?')} | "
         f"title='{sb.get_title() or ''}' | states: {LAST_TRAIL.get(label, '-')} | UA={details.get('ua')} | "
         f"webdriver={details.get('webdriver')} | FINAL: {_snapshot_brief(snap) if snap else details.get('text', '')}")[:4000]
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
