import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
import forex_factory_scraper as ffs

# Diagnostics printed by the tests must not become annotations on the CI run
os.environ.pop("GITHUB_ACTIONS", None)

FEED_KEYS = {
    "id", "title", "country", "datetime", "timestamp", "date", "time", "timezone",
    "impact", "forecast", "consensus", "previous", "actual", "actual_state", "raw_date",
}

# Real records captured from forexfactory.com (week of Oct 25 2026 and Nov 1 2026, rendered in UTC)
DAYS = [
    {"date": "Sun <span>Oct 25</span>", "events": [
        {"id": 147447, "name": "Bank Holiday", "currency": "NZD", "dateline": 1792954800, "timeLabel": "All Day",
         "date": "Oct 25, 2026", "impactName": "holiday", "actual": "", "forecast": "", "previous": "",
         "revision": "", "actualBetterWorse": 0},
    ]},
    {"date": "Mon <span>Oct 26</span>", "events": [
        {"id": 149955, "name": "SPPI y/y", "currency": "JPY", "dateline": 1793058600, "timeLabel": "11:50pm",
         "date": "Oct 26, 2026", "impactName": "low", "actual": "3.7%", "forecast": "3.7%", "previous": "3.7%",
         "revision": "3.5%", "actualBetterWorse": 0},
    ]},
    {"date": "Thu <span>Oct 29</span>", "events": [
        {"id": 149931, "name": "Tokyo Core CPI y/y", "currency": "JPY", "dateline": 1793316600, "timeLabel": "11:30pm",
         "date": "Oct 29, 2026", "impactName": "medium", "actual": "2.8%", "forecast": "2.6%", "previous": "2.7%",
         "revision": "", "actualBetterWorse": 1},
    ]},
    {"date": "Fri <span>Oct 30</span>", "events": [
        {"id": 148562, "name": "BOJ Policy Rate", "currency": "JPY", "dateline": 1793327400, "timeLabel": "Tentative",
         "date": "Oct 30, 2026", "impactName": "high", "actual": "", "forecast": "<1.25%", "previous": "<1.25%",
         "revision": "", "actualBetterWorse": 0},
        {"id": 151201, "name": "German Prelim CPI m/m", "currency": "EUR", "dateline": 1793345340, "timeLabel": "All Day",
         "date": "Oct 30, 2026", "impactName": "medium", "actual": "-0.1%", "forecast": "0.1%", "previous": "0.6%",
         "revision": "", "actualBetterWorse": 2},
    ]},
    {"date": "Fri <span>Nov 6</span>", "events": [
        {"id": 146914, "name": "Non-Farm Employment Change", "currency": "USD", "dateline": 1793971800,
         "timeLabel": "1:30pm", "date": "Nov 6, 2026", "impactName": "high", "actual": "", "forecast": "",
         "previous": "29K", "revision": "", "actualBetterWorse": 0},
        {"id": 999001, "name": "IMF Meetings", "currency": "All", "dateline": 1794000000, "timeLabel": "Day 3",
         "date": "Nov 6, 2026", "impactName": "low", "actual": "", "forecast": "", "previous": "",
         "revision": "", "actualBetterWorse": 0},
    ]},
]


def _page(days, timezone_name="Etc/UTC"):
    """Build a minimal calendar page with the same embedded-state layout as forexfactory.com."""
    return (
        "<html><head><script>window.FF = {timezone: '0'.replace('+', ''), "
        f"timezone_name: '{timezone_name}'}};</script></head><body>"
        "<script type=\"text/javascript\">if (typeof window.calendarComponentStates === 'undefined') "
        "{ window.calendarComponentStates = {} }\nwindow.calendarComponentStates[1] = {\n"
        f"days: {json.dumps(days)},\ntime: 1793246681}};</script></body></html>"
    )


def _by_title(events):
    return {e["title"]: e for e in events}


class ParseCalendarJsonTests(unittest.TestCase):
    def setUp(self):
        self.events = _by_title(ffs.ForexFactoryScraper()._parse_html(_page(DAYS)))

    def test_tentative_event_uses_real_release_instant(self):
        # Regression: BOJ Policy Rate was anchored to 2026-10-29 (US printed date). FF GMT and Myfxbook say Oct 30.
        ev = self.events["BOJ Policy Rate"]
        self.assertEqual(ev["date"], "2026-10-30")
        self.assertEqual(ev["time"], "Tentative")
        self.assertEqual(ev["datetime"], "2026-10-30T02:30:00Z")
        self.assertEqual(ev["timestamp"], 1793327400)
        self.assertEqual(ev["raw_date"], "Fri Oct 30 Tentative")

    def test_all_day_event_keeps_printed_date_at_utc_midnight(self):
        # All Day datelines are placeholders (07:29 here) and must not move the event
        ev = self.events["German Prelim CPI m/m"]
        self.assertEqual(ev["date"], "2026-10-30")
        self.assertEqual(ev["time"], "All Day")
        self.assertEqual(ev["datetime"], "2026-10-30T00:00:00Z")

        holiday = self.events["Bank Holiday"]
        self.assertEqual(holiday["datetime"], "2026-10-25T00:00:00Z")
        self.assertEqual(holiday["impact"], "Non-Economic")

    def test_multi_day_label_is_treated_like_all_day(self):
        ev = self.events["IMF Meetings"]
        self.assertEqual((ev["date"], ev["time"], ev["datetime"]), ("2026-11-06", "Day 3", "2026-11-06T00:00:00Z"))

    def test_timed_event_after_us_dst_change_is_exact(self):
        # Regression: a single page offset (-7) put NFP at 12:30Z after US DST ended on Nov 1
        ev = self.events["Non-Farm Employment Change"]
        self.assertEqual((ev["date"], ev["time"], ev["datetime"]), ("2026-11-06", "13:30", "2026-11-06T13:30:00Z"))

    def test_late_utc_event_stays_on_its_utc_day(self):
        ev = self.events["Tokyo Core CPI y/y"]
        self.assertEqual((ev["date"], ev["time"]), ("2026-10-29", "23:30"))

    def test_value_fields(self):
        cpi = self.events["Tokyo Core CPI y/y"]
        self.assertEqual((cpi["impact"], cpi["actual_state"], cpi["forecast"], cpi["consensus"]),
                         ("Medium", "better", "2.6%", "2.6%"))
        self.assertEqual(self.events["German Prelim CPI m/m"]["actual_state"], "worse")
        self.assertEqual(self.events["BOJ Policy Rate"]["impact"], "High")
        # FF shows the revised previous value when one exists
        self.assertEqual(self.events["SPPI y/y"]["previous"], "3.5%")

    def test_output_schema_is_unchanged(self):
        for ev in self.events.values():
            self.assertEqual(set(ev), FEED_KEYS)
            self.assertEqual(ev["timezone"], "UTC")
            self.assertTrue(ev["id"].startswith("ff_"))

    def test_events_are_sorted_chronologically(self):
        events = ffs.ForexFactoryScraper()._parse_html(_page(DAYS))
        stamps = [e["timestamp"] for e in events]
        self.assertEqual(stamps, sorted(stamps))


class HtmlFallbackTests(unittest.TestCase):
    def test_falls_back_to_table_when_embedded_json_is_missing(self):
        html = """<script>window.FF = {timezone: '0'};</script><table>
        <tr class="calendar__row" data-event-id="148562">
          <td class="calendar__date"><span class="date">Fri <span>Oct 30</span></span></td>
          <td class="calendar__time">Tentative</td><td class="calendar__currency">JPY</td>
          <td class="calendar__impact"><span class="icon icon--ff-impact-red"></span></td>
          <td><span class="calendar__event-title">BOJ Policy Rate</span></td>
          <td class="calendar__actual"></td><td class="calendar__forecast">&lt;1.25%</td>
          <td class="calendar__previous">&lt;1.25%</td></tr>
        <tr class="calendar__row" data-event-id="149931">
          <td class="calendar__time">11:30pm</td><td class="calendar__currency">JPY</td>
          <td class="calendar__impact"><span class="icon icon--ff-impact-ora"></span></td>
          <td><span class="calendar__event-title">Tokyo Core CPI y/y</span></td>
          <td class="calendar__actual"><span class="better">2.8%</span></td>
          <td class="calendar__forecast">2.6%</td><td class="calendar__previous">2.7%</td></tr>
        </table>"""
        with mock.patch.object(ffs, "datetime", wraps=ffs.datetime) as dt:
            dt.now.return_value = ffs.datetime(2026, 10, 29, tzinfo=ffs.timezone.utc)
            events = _by_title(ffs.ForexFactoryScraper()._parse_html(html))
        self.assertEqual(events["BOJ Policy Rate"]["datetime"], "2026-10-30T00:00:00Z")
        self.assertEqual(events["BOJ Policy Rate"]["forecast"], "<1.25%")
        cpi = events["Tokyo Core CPI y/y"]
        self.assertEqual((cpi["datetime"], cpi["impact"], cpi["actual_state"]), ("2026-10-30T23:30:00Z", "Medium", "better"))
        self.assertEqual(set(cpi), FEED_KEYS)


class FetchTests(unittest.TestCase):
    def test_requests_calendar_in_utc(self):
        scraper = ffs.ForexFactoryScraper()
        response = mock.Mock(status_code=200, text=_page(DAYS))
        scraper.session = mock.Mock(get=mock.Mock(return_value=response))
        events = scraper._scrape_html_calendar("week=this")
        self.assertEqual(len(events), 7)
        kwargs = scraper.session.get.call_args.kwargs
        self.assertEqual(kwargs["cookies"], {"fftimezone": "Etc%2FUTC"})

    def test_retries_when_page_has_no_events(self):
        scraper = ffs.ForexFactoryScraper()
        challenge = mock.Mock(status_code=200, text="<html><title>Just a moment...</title></html>")
        good = mock.Mock(status_code=200, text=_page(DAYS))
        scraper.session = mock.Mock(get=mock.Mock(side_effect=[challenge, good]))
        with mock.patch.object(ffs.time, "sleep"):
            events = scraper._scrape_html_calendar("week=this")
        self.assertEqual(len(events), 7)
        self.assertEqual(scraper.session.get.call_count, 2)


CHALLENGE_PAGE = "<html><head><title>Just a moment...</title></head><body></body></html>"


class FakeCDP:
    """CDP-mode methods of the fake browser; a solver click advances to the next canned page."""

    def __init__(self, sb):
        self.sb = sb
        self.clicks = []
        self.evaluate = mock.Mock(return_value='{"ua": "Chrome/158", "webdriver": false, "text": "Verify"}')
        self.save_screenshot = mock.Mock()

    def _click(self, name):
        self.clicks.append(name)
        if self.sb.solvable and self.sb.pages:
            self.sb._html = self.sb.pages.pop(0)

    def gui_click_captcha(self):
        self._click("gui-click")

    def solve_captcha(self):
        self._click("cdp-click")


class FakeSB:
    """Minimal stand-in for a SeleniumBase UC + CDP session that serves canned pages per navigation."""

    def __init__(self, pages, solvable=True):
        self.pages = list(pages)
        self.solvable = solvable
        self.visits = []
        self.cdp = FakeCDP(self)
        self._html = ""

    def activate_cdp_mode(self, url):
        self.visits.append(url)
        self._html = self.pages.pop(0) if self.pages else CHALLENGE_PAGE

    def sleep(self, seconds):
        pass

    def get_title(self):
        return ffs._page_title(self._html)

    def get_page_source(self):
        return self._html


class BrowserFallbackTests(unittest.TestCase):
    def test_cloudflare_403_switches_to_browser_without_http_retries(self):
        scraper = ffs.ForexFactoryScraper()
        blocked = mock.Mock(status_code=403, text=CHALLENGE_PAGE, headers={"cf-mitigated": "challenge"})
        scraper.session = mock.Mock(get=mock.Mock(return_value=blocked))
        sb = FakeSB([CHALLENGE_PAGE, _page(DAYS)])
        scraper._get_sb = mock.Mock(return_value=sb)
        with mock.patch.object(ffs.time, "sleep"):
            self.assertEqual(len(scraper._scrape_html_calendar("week=this")), 7)
            self.assertEqual(scraper.session.get.call_count, 1)

            # Later weeks go straight to the browser
            sb.pages.append(_page(DAYS))
            self.assertEqual(len(scraper._scrape_html_calendar("week=next")), 7)
        self.assertEqual(scraper.session.get.call_count, 1)
        self.assertEqual(sb.visits[-1], "https://www.forexfactory.com/calendar?week=next")

    def test_browser_reloads_page_in_utc(self):
        scraper = ffs.ForexFactoryScraper()
        sb = FakeSB([_page(DAYS, timezone_name="America/Los_Angeles"), _page(DAYS)])
        scraper._get_sb = mock.Mock(return_value=sb)
        events = scraper._fetch_events_uc("https://www.forexfactory.com/calendar?week=this")
        self.assertEqual(len(events), 7)
        self.assertEqual(len(sb.visits), 2)
        self.assertIn("fftimezone=Etc%2FUTC", sb.cdp.evaluate.call_args.args[0])

    def test_returns_empty_when_browser_is_unavailable(self):
        scraper = ffs.ForexFactoryScraper()
        scraper._http_blocked = True
        scraper._get_sb = mock.Mock(return_value=None)
        self.assertEqual(scraper._scrape_html_calendar("week=this"), [])

    def test_unsolvable_challenge_stops_the_browser_for_later_weeks(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ffs.cf_browser, "DEBUG_DIR", tmp):
            scraper = ffs.ForexFactoryScraper()
            scraper._http_blocked = True
            sb = FakeSB([], solvable=False)
            scraper._get_sb = mock.Mock(return_value=sb)
            self.assertEqual(scraper._scrape_html_calendar("week=this"), [])
            visits = len(sb.visits)
            self.assertEqual(visits, 2)  # two attempts on the first week, then give up
            self.assertEqual(scraper._scrape_html_calendar("week=next"), [])
            self.assertEqual(len(sb.visits), visits)
            self.assertTrue(any(name.endswith(".html") for name in os.listdir(tmp)))
            sb.cdp.save_screenshot.assert_called_once()


def _node(name, attrs=None, children=None):
    flat = [v for kv in (attrs or {}).items() for v in kv]
    return {"nodeName": name, "attributes": flat, "children": children or []}


def _turnstile_frame(shown_index=None):
    """Cloudflare's frame DOM: a row of five state DIVs sharing one class; only the shown one lacks display:none."""
    row = [_node("DIV", {"class": "abc1", "style": "display: flex;" if i == shown_index else "display: none;"})
           for i in range(5)]
    return _node("#document", children=[_node("BODY", children=[_node("DIV", {"id": "content"}, row)])])


class TurnstileStateTests(unittest.TestCase):
    def test_states_are_read_from_the_widget_row(self):
        cfb = ffs.cf_browser
        self.assertEqual(cfb.state_from_dom(_node("#document")), "loading")
        self.assertEqual(cfb.state_from_dom(_turnstile_frame()), "checkbox")
        self.assertEqual(cfb.state_from_dom(_turnstile_frame(0)), "verifying")
        self.assertEqual(cfb.state_from_dom(_turnstile_frame(1)), "success")
        self.assertEqual(cfb.state_from_dom(_turnstile_frame(3)), "fail")

    def test_fixed_ids_are_understood(self):
        frame = _node("#document", children=[_node("DIV", {"id": "fail", "style": "display: block;"})])
        self.assertEqual(ffs.cf_browser.state_from_dom(frame), "fail")


class PassChallengeTests(unittest.TestCase):
    def _run(self, states, sb, os_mouse=False, os_lands=True):
        cfb = ffs.cf_browser
        clicks = []
        seq = iter(states)

        def click(base, host, x, y):
            clicks.append(("cdp", round(x), round(y)))
            if sb.solvable:
                sb._html = _page(DAYS)
            return True

        def os_click(sb_, x, y, hover=None):
            # The pointer first reaches the widget (its label area), then the checkbox
            self.assertTrue(100 < hover[0] < 400 and 200 < hover[1] < 265)
            clicks.append(("os", round(x), round(y)))
            if sb.solvable and os_lands:
                sb._html = _page(DAYS)
            return (round(x), round(y) + 120)

        self.annotations = []
        with mock.patch.object(cfb, "debug_base", return_value="http://127.0.0.1:9222"), \
                mock.patch.object(cfb, "turnstile_view",
                                  side_effect=lambda base: {"state": next(seq, states[-1]), "text": "Verify you are human"}), \
                mock.patch.object(cfb, "turnstile_box", return_value={"x": 100, "y": 200, "w": 300, "h": 65}), \
                mock.patch.object(cfb, "human_click", side_effect=click), \
                mock.patch.object(cfb, "os_click", side_effect=os_click), \
                mock.patch.object(cfb, "use_os_mouse", return_value=os_mouse), \
                mock.patch.object(cfb, "page_status", return_value="Performing security verification"), \
                mock.patch.object(cfb, "_NetLog", return_value=mock.Mock(take=mock.Mock(return_value=[]))), \
                mock.patch.object(cfb, "_shot"), \
                mock.patch.object(cfb, "page_snapshot", return_value={"title": "Just a moment...", "cookies": ["__cf_bm"]}), \
                mock.patch.object(cfb, "save_snapshot"), \
                mock.patch.object(cfb, "_DOCUMENTED_TICKS", {}), \
                mock.patch.object(cfb, "annotate", side_effect=lambda level, msg: self.annotations.append(msg)), \
                mock.patch.object(cfb.random, "uniform", side_effect=lambda a, b: (a + b) / 2):
            passed = cfb.pass_challenge(sb, "Test", "https://www.forexfactory.com/calendar", max_wait=60)
        return passed, [c[1:] for c in clicks] if not os_mouse else clicks

    def test_never_clicks_while_cloudflare_is_verifying(self):
        sb = FakeSB([], solvable=False)
        sb._html = CHALLENGE_PAGE
        passed, clicks = self._run(["loading", "verifying"], sb)
        self.assertFalse(passed)
        self.assertEqual(clicks, [])
        self.assertEqual(ffs.cf_browser.LAST_TRAIL["Test"], "loading > verifying x59")

    def test_ticks_the_checkbox_once_at_its_left_side(self):
        sb = FakeSB([])
        sb._html = CHALLENGE_PAGE
        passed, clicks = self._run(["loading", "verifying", "checkbox"], sb)
        self.assertTrue(passed)
        self.assertEqual(clicks, [(132, 232)])  # 32 px into the widget, vertically centred
        # Only after the checkbox stayed clickable for two checks in a row
        self.assertEqual(ffs.cf_browser.LAST_TRAIL["Test"], "loading > verifying > checkbox x2 > CDP-CLICK > passed")
        self.assertIn("widget before: 'Verify you are human'", self.annotations[0])
        self.assertIn("AFTER, second by second: +1s passed", self.annotations[0])

    def test_waits_after_a_tick_before_ticking_again(self):
        sb = FakeSB([], solvable=False)
        sb._html = CHALLENGE_PAGE
        passed, clicks = self._run(["checkbox"] * 3 + ["verifying"] * 10 + ["checkbox"], sb)
        self.assertFalse(passed)
        self.assertEqual(len(clicks), 3)  # capped, and never while "verifying"
        self.assertTrue(ffs.cf_browser.LAST_TRAIL["Test"].startswith("checkbox x2 > CDP-CLICK > verifying x10 > checkbox"))
        self.assertIn("AFTER, second by second: +1-10s verifying widget='Verify you are human' page='Performing security verification'",
                      self.annotations[0])

    def test_linux_ticks_with_the_real_os_mouse(self):
        sb = FakeSB([])
        sb._html = CHALLENGE_PAGE
        passed, clicks = self._run(["verifying", "checkbox"], sb, os_mouse=True)
        self.assertTrue(passed)
        self.assertEqual(clicks, [("os", 132, 232)])
        self.assertEqual(ffs.cf_browser.LAST_TRAIL["Test"], "verifying > checkbox x2 > OS-CLICK > passed")

    def test_os_click_that_does_not_land_switches_to_devtools_click(self):
        sb = FakeSB([])
        sb._html = CHALLENGE_PAGE
        passed, clicks = self._run(["checkbox"], sb, os_mouse=True, os_lands=False)
        self.assertTrue(passed)
        self.assertEqual([c[0] for c in clicks], ["os", "cdp"])
        self.assertIn("OS-CLICK > checkbox x6 > NO-REACTION > checkbox x2 > CDP-CLICK > passed", ffs.cf_browser.LAST_TRAIL["Test"])

    def test_os_click_converts_the_page_point_to_screen_coordinates(self):
        sb = FakeSB([])
        sb.cdp.evaluate = mock.Mock(return_value='{"sx": 10, "sy": 20, "oh": 1000, "ih": 880}')
        sb.cdp.gui_click_x_y = mock.Mock()
        self.assertEqual(ffs.cf_browser.os_click(sb, 100, 200), (110, 340))
        args, kwargs = sb.cdp.gui_click_x_y.call_args
        self.assertEqual(args, (110, 340))
        self.assertTrue(0.3 <= kwargs["timeframe"] <= 0.6)


class BrowserStartTests(unittest.TestCase):
    def test_default_is_chrome_in_incognito(self):
        with mock.patch.dict(os.environ, {"SCRAPER_BROWSER": ""}):
            options = ffs.cf_browser._browser_options()
        self.assertEqual([name for name, _ in options], ["Chrome"])
        self.assertTrue(options[0][1]["incognito"])

    def test_chromium_comes_first_without_incognito_when_requested(self):
        with mock.patch.dict(os.environ, {"SCRAPER_BROWSER": "chromium"}):
            options = ffs.cf_browser._browser_options()
        self.assertEqual([name for name, _ in options], ["anti-detect Chromium", "Chrome"])
        self.assertTrue(options[0][1]["use_chromium"])
        self.assertNotIn("incognito", options[0][1])

    def _start(self, chromium_fails_at):
        started, exited = [], []

        class FakeDriver:
            def __init__(self, crashes):
                self.crashes, self.title = crashes, ""

            def get(self, url):
                if self.crashes:
                    raise RuntimeError("tab crashed")
                self.title = "browser-ok"

        class FakeSBContext:
            def __init__(self, **kwargs):
                if kwargs.get("use_chromium") and chromium_fails_at == "start":
                    raise RuntimeError("chrome not reachable")
                self.kwargs = kwargs

            def __enter__(self):
                started.append(self.kwargs)
                sb = mock.Mock()
                sb.driver = FakeDriver(crashes=bool(self.kwargs.get("use_chromium")) and chromium_fails_at == "tab")
                return sb

            def __exit__(self, *args):
                exited.append(self.kwargs)

        with mock.patch.dict(os.environ, {"SCRAPER_BROWSER": "chromium"}), \
                mock.patch("seleniumbase.SB", FakeSBContext):
            context, sb = ffs.cf_browser.start_browser("Test")
        return sb, started, exited

    def test_falls_back_to_chrome_when_chromium_cannot_start(self):
        sb, started, exited = self._start(chromium_fails_at="start")
        self.assertIsNotNone(sb)
        self.assertTrue(started[-1]["incognito"])
        self.assertEqual(ffs.cf_browser.BROWSER_USED["Test"], "Chrome")

    def test_falls_back_to_chrome_when_chromium_crashes_its_first_tab(self):
        sb, started, exited = self._start(chromium_fails_at="tab")
        self.assertIsNotNone(sb)
        self.assertEqual(len(started), 2)
        self.assertTrue(exited[0]["use_chromium"])  # the broken Chromium was closed before Chrome started
        self.assertEqual(ffs.cf_browser.BROWSER_USED["Test"], "Chrome")

    def test_uses_chromium_when_it_renders_pages(self):
        sb, started, exited = self._start(chromium_fails_at=None)
        self.assertEqual(len(started), 1)
        self.assertEqual(ffs.cf_browser.BROWSER_USED["Test"], "anti-detect Chromium")


class ObservationTests(unittest.TestCase):
    def test_visible_text_skips_hidden_states(self):
        frame = _node("#document", children=[
            _node("DIV", {"style": "display: flex;"}, [{"nodeName": "#text", "nodeType": 3, "nodeValue": "Verify you are human"}]),
            _node("DIV", {"style": "display: none;"}, [{"nodeName": "#text", "nodeType": 3, "nodeValue": "Success!"}]),
            _node("SCRIPT", {}, [{"nodeName": "#text", "nodeType": 3, "nodeValue": "var x = 1;"}]),
        ])
        self.assertEqual(ffs.cf_browser.visible_text(frame), "Verify you are human")

    def test_timeline_merges_identical_seconds(self):
        rows = [(1, "none", "", "Verification successful", []), (2, "none", "", "Verification successful", []),
                (3, "none", "", "Verification successful", ["POST forexfactory.com/calendar 403 cf-mitigated=challenge"]),
                (4, "verifying", "Verifying...", "Performing security verification", [])]
        self.assertEqual(ffs.cf_browser._timeline_text(rows),
                         "+1-2s none page='Verification successful' ; "
                         "+3s none page='Verification successful' net=[POST forexfactory.com/calendar 403 cf-mitigated=challenge] ; "
                         "+4s verifying widget='Verifying...' page='Performing security verification'")


class ImpactTests(unittest.TestCase):
    def test_falls_back_to_folder_icon_class(self):
        self.assertEqual(ffs._ff_impact({"impactName": "red-folder", "impactClass": "icon--ff-impact-red"}), "High")
        self.assertEqual(ffs._ff_impact({"impactName": "", "impactClass": "icon--ff-impact-gra"}), "Non-Economic")
        self.assertEqual(ffs._ff_impact({"impactName": "?", "impactClass": "?"}), "Low")


class TwentyOneDayTests(unittest.TestCase):
    def test_missing_week_is_never_published(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ffs, "CACHE_DIR", tmp), \
                mock.patch.object(ffs.time, "sleep"):
            scraper = ffs.ForexFactoryScraper()
            week = {"week=last": [{"id": "ff_1", "timestamp": 1}], "week=this": [{"id": "ff_2", "timestamp": 2}],
                    "week=next": []}
            scraper._scrape_html_calendar = mock.Mock(side_effect=lambda q: week[q])
            self.assertEqual(scraper.get_21_days(), [])

            week["week=next"] = [{"id": "ff_3", "timestamp": 3}]
            self.assertEqual([e["id"] for e in scraper.get_21_days()], ["ff_1", "ff_2", "ff_3"])


class WeekCacheTests(unittest.TestCase):
    def test_week_key_is_sunday_of_utc_week(self):
        with mock.patch.object(ffs, "datetime", wraps=ffs.datetime) as dt:
            dt.now.return_value = ffs.datetime(2026, 10, 29, 12, tzinfo=ffs.timezone.utc)  # Thursday
            self.assertEqual(ffs._week_key(0), "2026-10-25")
            self.assertEqual(ffs._week_key(-1), "2026-10-18")
            self.assertEqual(ffs._week_key(1), "2026-11-01")
            dt.now.return_value = ffs.datetime(2026, 11, 1, 0, 5, tzinfo=ffs.timezone.utc)  # Sunday
            self.assertEqual(ffs._week_key(0), "2026-11-01")

    def test_fallback_cache_never_serves_a_different_week(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(ffs, "CACHE_DIR", tmp):
            scraper = ffs.ForexFactoryScraper()
            scraper._write_cache("this_week_2026-10-18", [{"id": "ff_old"}])
            scraper._scrape_html_calendar = mock.Mock(return_value=[])
            with mock.patch.object(ffs, "_week_key", return_value="2026-10-25"):
                self.assertEqual(scraper.get_this_week(), [])
                scraper._write_cache("this_week_2026-10-25", [{"id": "ff_new"}])
                self.assertEqual(scraper.get_this_week(), [{"id": "ff_new"}])


if __name__ == "__main__":
    unittest.main()
