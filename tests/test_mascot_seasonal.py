"""Seasonal accessories on the built-in title mascot: date windows (incl. boundaries and the New Year wrap), one
accessory per window, the Seasonal auto / off setting, privacy, never on the custom mascot.svg, reduced motion.

Everything runs in scratch dirs with made-up EXAMPLE readings; nothing touches real data.
"""
import json
import os
import re
import shutil
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("MPLBACKEND", "Agg")

from _helpers import read_text, request, scratch, start_server, stop_server
from test_clock_palette import write_samples
from test_gauge_anim import write_week
from test_mascot import GOOD_SVG, make_ctx

import usage_history as uh  # noqa: E402

WINDOWS = {"newyear": ((12, 31), (1, 2)), "valentine": ((2, 13), (2, 15)), "childrensday": ((5, 1), (5, 5)),
           "halloween": ((10, 25), (11, 1)), "christmas": ((12, 20), (12, 26))}
# one day inside each window, plus days just outside
INSIDE = {"newyear": (2027, 1, 1), "valentine": (2027, 2, 14), "childrensday": (2027, 5, 3),
          "halloween": (2026, 10, 31), "christmas": (2026, 12, 25)}
OUTSIDE = [(2026, 12, 30), (2027, 1, 3), (2027, 2, 12), (2027, 2, 16), (2027, 4, 30), (2027, 5, 6),
           (2026, 10, 24), (2026, 11, 2), (2026, 12, 19), (2026, 12, 27), (2026, 7, 1), (2026, 3, 15)]


def at(y, m, d, h=12):
    return lambda self: datetime(y, m, d, h, 0, tzinfo=timezone.utc)


class SeasonDates(unittest.TestCase):
    def test_windows_table(self):
        self.assertEqual({n: (a, b) for n, a, b in uh.MASCOT_SEASONS}, WINDOWS)  # the fixed-date seasons (no lunar one)
        self.assertEqual(set(uh.MASCOT_ACCESSORIES), set(WINDOWS) | {"lunarnewyear", "lanternfestival", "dragonboat", "qixi", "midautumn"})

    def test_boundaries(self):
        for name, (a, b) in WINDOWS.items():
            for y in (2026, 2027, 2028):  # 2028: leap year
                first, last = date(y, *a), date(y, *b)
                self.assertEqual(uh.mascot_season(first), name, first)
                self.assertEqual(uh.mascot_season(last), name, last)
                self.assertIsNone(uh.mascot_season(first - timedelta(days=1)), first - timedelta(days=1))
                self.assertIsNone(uh.mascot_season(last + timedelta(days=1)), last + timedelta(days=1))

    def test_new_year_wraps(self):
        for d in (date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 2), date(2028, 12, 31), date(2029, 1, 1)):
            self.assertEqual(uh.mascot_season(d), "newyear", d)
        self.assertEqual(uh.mascot_season(date(2026, 12, 30)), None)
        self.assertEqual(uh.mascot_season(date(2027, 1, 3)), None)
        self.assertEqual(uh.mascot_season(date(2026, 12, 26)), "christmas")  # the two December windows don't touch

    def test_whole_year_one_accessory_per_day(self):
        d, seen = date(2027, 1, 1), {}
        while d.year == 2027:
            s = uh.mascot_season(d)
            if s:
                seen[s] = seen.get(s, 0) + 1
            d += timedelta(days=1)
        self.assertEqual(seen, {"newyear": 3, "valentine": 3, "childrensday": 5, "halloween": 8, "christmas": 7})

    def test_datetime_and_display_zone(self):
        # 2026-12-31 15:30 UTC is still Dec 31 in New York but already Jan 1 in Taipei: both New Year;
        # 2026-12-30 20:00 UTC is Dec 30 in UTC (no accessory) but Dec 31 in Taipei (New Year)
        inst = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
        self.assertIsNone(uh.mascot_season(inst))
        data = scratch()
        try:
            class FakeDT(datetime):
                @classmethod
                def now(cls, tz=None):
                    return inst.astimezone(tz) if tz else inst.replace(tzinfo=None)
            with mock.patch.object(uh, "datetime", FakeDT):
                tpe = make_ctx(data)
                tpe.tz = tpe._tz("Asia/Taipei")  # the display zone (page Time zone menu / --tz)
                self.assertEqual(uh.mascot_accessory(tpe), "newyear")
                utc = make_ctx(data)
                self.assertIsNone(uh.mascot_accessory(utc))
        finally:
            shutil.rmtree(data)

    def test_setting_values(self):
        self.assertEqual(uh.SEASONAL_DEFAULT, "auto")
        self.assertEqual(uh.SEASONAL_CHOICES, ("auto", "off"))
        for v, want in ((None, "auto"), ("", "auto"), ("AUTO", "auto"), ("off", "off"), (" Off ", "off"),
                        (False, "off"), ("none", "off"), ("hidden", "off"), (True, "auto"), ("on", "auto"),
                        ("christmas", "auto"), ("<x>", "auto")):
            self.assertEqual(uh.page_seasonal(v), want, v)


class PageHarness(unittest.TestCase):
    """Scratch data dir + a page built at an injected clock (no real date, no real data)."""

    def setUp(self):
        self.data = scratch()
        write_samples(self.data, days=8)
        write_week(self.data)
        self.settings({"mascot": "teal"})

    def tearDown(self):
        shutil.rmtree(self.data)

    def settings(self, d):
        with open(os.path.join(self.data, uh.PAGE_SETTINGS), "w", encoding="utf-8") as fh:
            json.dump(d, fh)

    def page(self, when, **kw):
        with mock.patch.object(uh.Ctx, "now", at(*when)):
            uh.rewrite_page(make_ctx(self.data, **kw))
        return read_text(os.path.join(self.data, "history", "index.html"))

    def button(self, page):
        return re.search(r'<button type="button" class="mascot" id="mascot"[^>]*>.*?</button>', page, re.S).group(0)

    def accessories(self, page):
        return re.findall(r'<svg class="macc" data-s="(\w+)"', page)


class SeasonalPageTests(PageHarness):
    def test_each_accessory_only_in_its_window(self):
        for name, when in INSIDE.items():
            page = self.page(when)
            btn = self.button(page)
            self.assertEqual(self.accessories(page), [name], when)
            self.assertIn(f'data-s="{name}"', btn.split(">", 1)[0])
            self.assertIn(uh.MASCOT_SVG + uh.mascot_accessory_svg(name), btn)  # laid over the unchanged blob
            for other in set(WINDOWS) - {name}:
                self.assertNotIn(uh.MASCOT_ACCESSORIES[other], page, (name, other))
        for when in OUTSIDE:
            page = self.page(when)
            self.assertEqual(self.accessories(page), [], when)
            self.assertNotIn('class="macc"', page, when)
            self.assertNotIn(" data-s=", self.button(page).split(">", 1)[0])

    def test_boundaries_on_the_page(self):
        for name, (a, b) in WINDOWS.items():
            y = 2026
            first = date(y, *a)
            last = date(y + 1 if b < a else y, *b)
            for d, want in ((first, [name]), (last, [name]), (first - timedelta(days=1), []), (last + timedelta(days=1), [])):
                self.assertEqual(self.accessories(self.page((d.year, d.month, d.day))), want, (name, d))

    def test_off_setting(self):
        self.settings({"mascot": "teal", "seasonal": "off"})
        for when in INSIDE.values():
            page = self.page(when)
            self.assertEqual(self.accessories(page), [])
            self.assertIn("<option value='off' selected>Off</option>", re.search(r'<select id="seasonsel".*?</select>', page, re.S).group(0))
        self.settings({"mascot": "teal", "seasonal": "auto"})
        self.assertEqual(self.accessories(self.page(INSIDE["christmas"])), ["christmas"])

    def test_menu(self):
        page = self.page(INSIDE["halloween"])
        m = re.search(r'<label class="pal" id="seasonl">Seasonal <select id="seasonsel"([^>]*)>(.*?)</select></label>', page, re.S)
        self.assertIsNotNone(m)
        for a in ('data-api="/api/seasonal"', 'data-k="usage.seasonal"', 'data-f="seasonal"'):
            self.assertIn(a, m.group(1))
        self.assertNotIn("data-live", m.group(1))  # drawn at build time: the change reloads the rebuilt page
        self.assertEqual(re.findall(r"<option value='(\w+)'", m.group(2)), ["auto", "off"])
        self.assertIn("<option value='auto' selected>Auto (by date)</option>", m.group(2))
        # right after the Mascot menu on toolbar row 2
        self.assertLess(page.index('id="mascotsel"'), page.index('id="seasonsel"'))
        self.assertLess(page.index('id="seasonsel"'), page.index('id="applying"'))
        zh = self.page(INSIDE["halloween"], lang="zh-TW")
        self.assertIn('id="seasonl">節日裝扮 <select', zh)
        self.assertIn(">自動（依日期）</option>", zh)
        for lk, S in uh.MASCOT_STR.items():
            self.assertEqual(set(S["sopts"]), set(uh.SEASONAL_CHOICES), lk)
            self.assertTrue(S["seasonal"], lk)

    def test_hidden_with_mascot_off(self):
        self.settings({})  # mascot off by default
        page = self.page(INSIDE["christmas"])
        tag = self.button(page).split(">", 1)[0]
        self.assertIn(" hidden", tag)  # the accessory sits inside the hidden button
        self.assertRegex(page, r'<label class="pal" id="seasonl" hidden>')
        self.assertIn("l.hidden=v==='off'||v==='custom'", uh.MASCOT_JS)  # the Mascot menu hides the Seasonal menu at once

    def test_privacy_hides_it(self):
        for when in INSIDE.values():
            page = self.page(when, privacy=True)
            for s in ('id="mascot"', 'class="macc"', 'id="seasonsel"', 'id="seasonl"'):
                self.assertNotIn(s, page)
            self.assertIsNone(uh.mascot_accessory(make_ctx(self.data, privacy=True)))

    def test_not_on_custom_image(self):
        with open(os.path.join(self.data, uh.MASCOT_FILE), "w", encoding="utf-8") as fh:
            fh.write(GOOD_SVG)
        self.settings({"mascot": "custom"})
        page = self.page(INSIDE["halloween"])
        btn = self.button(page)
        self.assertIn('data-c="custom"', btn)
        self.assertIn('<img class="mcustom"', btn)
        # the overlay is an svg in the button, and every svg there is hidden while Custom is picked
        self.assertIn(".mascot[data-c=custom] svg{display:none}", uh.mascot_css())
        self.assertNotIn("macc", btn.split('<img class="mcustom"', 1)[1])  # nothing drawn over or after the image
        self.assertRegex(page, r'<label class="pal" id="seasonl" hidden>')

    def test_reduced_motion_and_blink(self):
        css = uh.mascot_css()
        self.assertIn(".mascot .mspark{transform-origin:center;animation:mspark", css)
        self.assertIn(".mascot .mwave{transform-origin:left center;animation:mwave", css)
        self.assertIn("@media (prefers-reduced-motion: reduce){.mascot .mspark,.mascot .mwave{animation:none!important;transition:none!important}}", css)
        self.assertIn("@media (prefers-reduced-motion: reduce){.mascot .meye,.mascot.blink .meye{animation:none!important", css)  # unchanged
        # the overlay never takes the click / hover, so blinking keeps working; the eyes stay in the blob svg
        self.assertIn(".mascot svg.macc{position:absolute;left:0;top:0;pointer-events:none}", css)
        for name, art in uh.MASCOT_ACCESSORIES.items():
            self.assertNotIn("meye", art, name)
        self.assertIn("b.addEventListener('click',blink)", uh.MASCOT_JS)
        self.assertIn(".mascot.blink .meye{animation:mblink", css)
        self.assertIn('class="mspark"', uh.MASCOT_ACCESSORIES["newyear"])
        self.assertIn('class="mwave"', uh.MASCOT_ACCESSORIES["childrensday"])
        for name in ("valentine", "halloween", "christmas", "lunarnewyear", "dragonboat", "qixi", "midautumn"):  # static art
            self.assertNotIn("mspark", uh.MASCOT_ACCESSORIES[name])
            self.assertNotIn("mwave", uh.MASCOT_ACCESSORIES[name])
        self.assertIn('class="mwave"', uh.MASCOT_ACCESSORIES["lanternfestival"])  # the carried lantern sways

    def test_art_is_self_contained(self):
        for name, art in uh.MASCOT_ACCESSORIES.items():
            svg = uh.mascot_accessory_svg(name)
            self.assertTrue(svg.startswith(f'<svg class="macc" data-s="{name}" viewBox="0 0 40 40" aria-hidden="true" focusable="false">'))
            for bad in ("http", "://", "url(", "<image", "<img", "href", "src=", "<script", "<text", "var(--"):
                self.assertNotIn(bad, svg, (name, bad))  # fixed colours, no theme variables, no external assets
            self.assertEqual(svg.count("<svg"), 1)
            self.assertTrue(re.search(r'fill="#[0-9A-F]{6}"|stroke="#[0-9A-F]{6}"', art), name)
        # fixed signature colours
        self.assertIn("#FF8A1F", uh.MASCOT_ACCESSORIES["halloween"])   # orange pumpkin
        self.assertIn("#E0303A", uh.MASCOT_ACCESSORIES["christmas"])   # red hat ...
        self.assertIn("#FFFFFF", uh.MASCOT_ACCESSORIES["christmas"])   # ... white brim
        self.assertIn("#FF4D73", uh.MASCOT_ACCESSORIES["valentine"])   # pink-red heart
        self.assertIn("#E8960E", uh.MASCOT_ACCESSORIES["newyear"])     # classic gold fireworks ...
        for c in ("#FF4D8D", "#FF5FA2", "#9B5CFF", "#B38CFF", "#33C4F5", "#3CC8F0", "#29B6F6"):
            self.assertNotIn(c, uh.MASCOT_ACCESSORIES["newyear"])      # ... no pink / purple / cyan (read as flowers)
        self.assertIn("#F0453A", uh.MASCOT_ACCESSORIES["childrensday"])  # red carp
        self.assertIn("#2F7CF0", uh.MASCOT_ACCESSORIES["childrensday"])  # blue carp


# --- Lunar New Year and Mid-Autumn (zh-TW / zh-CN only): a date table, eve .. day 2, Chinese pages only, wins over Valentine's Day ---
ZH = ("zh-TW", "zh-CN")
NOT_ZH = ("en", "ja", "ko", "es", "pt", "fr", "de", "id", "numeric", "zh", "zh-HK", "ZH-TW", "", None)
# spot checks against published calendars (2034 and 2029 are the usual trouble spots for hand-made tables)
KNOWN_DAY1 = {2026: (2, 17), 2027: (2, 6), 2028: (1, 26), 2029: (2, 13), 2033: (1, 31), 2034: (2, 19), 2040: (2, 12), 2046: (2, 6)}


def day1(y):
    return date(y, *uh.LUNAR_NEW_YEAR[y])


class LunarNewYearDates(unittest.TestCase):
    def test_table_coverage(self):
        self.assertTrue(set(range(2026, 2051)) <= set(uh.LUNAR_NEW_YEAR))  # 2027-2046 and a margin both sides
        self.assertEqual(set(uh.LUNAR_NEW_YEAR), set(range(2026, 2051)))  # no gaps, nothing odd
        for y, md in KNOWN_DAY1.items():
            self.assertEqual(uh.LUNAR_NEW_YEAR[y], md, y)
        self.assertEqual(uh.LUNAR_NEW_YEAR[2027], (2, 6))

    def test_table_is_a_plausible_calendar(self):
        for y in uh.LUNAR_NEW_YEAR:
            d = day1(y)  # a real date, between Jan 21 and Feb 20 (the Lunar New Year can never fall outside that)
            self.assertTrue(date(y, 1, 21) <= d <= date(y, 2, 20), d)
            if y + 1 in uh.LUNAR_NEW_YEAR:  # 12 or 13 lunar months: 353-355 / 383-385 days apart
                self.assertIn((day1(y + 1) - d).days, (353, 354, 355, 383, 384, 385), y)

    def test_window_is_eve_to_day_two(self):
        self.assertEqual((uh.LUNAR_NEW_YEAR_BEFORE, uh.LUNAR_NEW_YEAR_AFTER), (1, 1))
        for y in uh.LUNAR_NEW_YEAR:
            d1 = day1(y)
            eve, day2 = d1 - timedelta(days=1), d1 + timedelta(days=1)  # 除夕 is simply the day before day 1
            self.assertEqual(uh.lunar_new_year_window(y), (eve, day2))
            for lang in ZH:
                for d in (eve, d1, day2):
                    self.assertEqual(uh.mascot_season(d, lang), "lunarnewyear", (lang, d))
                for d in (eve - timedelta(days=1), day2 + timedelta(days=1)):
                    self.assertNotEqual(uh.mascot_season(d, lang), "lunarnewyear", (lang, d))
        # 2027: Fri Feb 5 (eve) .. Sun Feb 7 (day 2)
        self.assertEqual([uh.mascot_season(date(2027, 2, d), "zh-TW") for d in (4, 5, 6, 7, 8)],
                         [None, "lunarnewyear", "lunarnewyear", "lunarnewyear", None])
        # a datetime works like its date
        self.assertEqual(uh.mascot_season(datetime(2027, 2, 7, 23, 59), "zh-CN"), "lunarnewyear")
        self.assertIsNone(uh.mascot_season(datetime(2027, 2, 8, 0, 0), "zh-CN"))

    def test_only_chinese_languages(self):
        self.assertEqual(uh.LUNAR_NEW_YEAR_LANGS, ZH)
        for y in uh.LUNAR_NEW_YEAR:
            for d in (day1(y) - timedelta(days=1), day1(y), day1(y) + timedelta(days=1)):
                for lang in NOT_ZH:
                    self.assertNotEqual(uh.mascot_season(d, lang), "lunarnewyear", (lang, d))
                self.assertNotEqual(uh.mascot_season(d), "lunarnewyear", d)  # no language given: not shown

    def test_outside_the_table(self):
        self.assertIsNone(uh.lunar_new_year_window(2025))
        self.assertIsNone(uh.lunar_new_year_window(2051))
        for d in (date(2025, 1, 29), date(2051, 2, 11)):  # real Lunar New Years, but beyond the table: quietly nothing
            for lang in ZH:
                self.assertIsNone(uh.mascot_season(d, lang), (lang, d))

    def test_overlap_lunar_new_year_wins_in_chinese(self):
        overlap = []
        for y in uh.LUNAR_NEW_YEAR:
            a_, b_ = uh.lunar_new_year_window(y)
            if any(a_ <= date(y, 2, d) <= b_ for d in (13, 14, 15)):  # Valentine's Day days inside the Chinese window
                overlap.append(y)
        self.assertEqual(overlap, [2029, 2037, 2040, 2048])
        for y in overlap:
            for d in (date(y, 2, 13), date(y, 2, 14), date(y, 2, 15)):
                w = uh.lunar_new_year_window(y)
                if w[0] <= d <= w[1]:
                    for lang in ZH:
                        self.assertEqual(uh.mascot_season(d, lang), "lunarnewyear", (lang, d))
                    for lang in ("en", "ja", None):  # everyone else still gets Valentine's Day
                        self.assertEqual(uh.mascot_season(d, lang), "valentine", (lang, d))
        # the Valentine days after the Chinese window ended still show the heart (2029: window Feb 12-14)
        self.assertEqual(uh.mascot_season(date(2029, 2, 15), "zh-TW"), "valentine")
        self.assertEqual(uh.mascot_season(date(2029, 2, 13), "zh-TW"), "lunarnewyear")
        self.assertEqual(uh.mascot_season(date(2040, 2, 13), "zh-CN"), "lunarnewyear")  # 2040: window Feb 11-13
        self.assertEqual(uh.mascot_season(date(2040, 2, 14), "zh-CN"), "valentine")

    def test_no_other_overlap(self):
        for y in uh.LUNAR_NEW_YEAR:  # only Valentine's Day can ever meet it; New Year (Jan 2) and Children's Day are far away
            a, b = uh.lunar_new_year_window(y)
            d = a
            while d <= b:
                self.assertIn(uh.mascot_season(d), (None, "valentine"), d)
                d += timedelta(days=1)

    def test_whole_year_counts(self):
        for lang, extra in (("zh-TW", 3), ("zh-CN", 3), ("en", 0)):
            d, n = date(2027, 1, 1), 0
            while d.year == 2027:
                n += uh.mascot_season(d, lang) == "lunarnewyear"
                d += timedelta(days=1)
            self.assertEqual(n, extra, lang)


KNOWN_MID_AUTUMN = {2026: (9, 25), 2027: (9, 15), 2028: (10, 3), 2033: (9, 8), 2034: (9, 27), 2036: (10, 4), 2040: (9, 20), 2046: (9, 15)}


def mid(y):
    return date(y, *uh.MID_AUTUMN[y])


class MidAutumnDates(unittest.TestCase):
    def test_table_coverage(self):
        self.assertEqual(set(uh.MID_AUTUMN), set(range(2026, 2051)))
        for y, md in KNOWN_MID_AUTUMN.items():  # 2033 is the "2033 problem" year: the common Chinese convention is Sep 8
            self.assertEqual(uh.MID_AUTUMN[y], md, y)

    def test_table_is_a_plausible_calendar(self):
        for y in uh.MID_AUTUMN:
            d = mid(y)  # the 15th of lunar month 8 is always between Sep 8 and Oct 7
            self.assertTrue(date(y, 9, 8) <= d <= date(y, 10, 7), d)
            if y + 1 in uh.MID_AUTUMN:
                self.assertIn((mid(y + 1) - d).days, (354, 355, 384, 385, 353, 383), y)
            # roughly 7 months after the Lunar New Year, never before it
            self.assertGreater((d - day1(y)).days, 200)
            self.assertLess((d - day1(y)).days, 260)

    def test_window_is_day_before_to_day_after(self):
        self.assertEqual((uh.MID_AUTUMN_BEFORE, uh.MID_AUTUMN_AFTER), (1, 1))
        for y in uh.MID_AUTUMN:
            d = mid(y)
            self.assertEqual(uh.mid_autumn_window(y), (d - timedelta(days=1), d + timedelta(days=1)))
            for lang in ZH:
                for x in (d - timedelta(days=1), d, d + timedelta(days=1)):
                    self.assertEqual(uh.mascot_season(x, lang), "midautumn", (lang, x))
                for x in (d - timedelta(days=2), d + timedelta(days=2)):
                    self.assertNotEqual(uh.mascot_season(x, lang), "midautumn", (lang, x))
        self.assertEqual([uh.mascot_season(date(2027, 9, n), "zh-TW") for n in (13, 14, 15, 16, 17)],
                         [None, "midautumn", "midautumn", "midautumn", None])
        self.assertEqual(uh.mascot_season(datetime(2027, 9, 16, 23, 59), "zh-CN"), "midautumn")

    def test_only_chinese_languages(self):
        for y in uh.MID_AUTUMN:
            for x in (mid(y) - timedelta(days=1), mid(y), mid(y) + timedelta(days=1)):
                for lang in NOT_ZH:
                    self.assertNotEqual(uh.mascot_season(x, lang), "midautumn", (lang, x))
                self.assertNotEqual(uh.mascot_season(x), "midautumn", x)

    def test_outside_the_table(self):
        self.assertIsNone(uh.mid_autumn_window(2025))
        self.assertIsNone(uh.mid_autumn_window(2051))
        self.assertIsNone(uh.mascot_season(date(2051, 9, 15), "zh-TW"))

    def test_never_overlaps_another_season(self):
        for y in uh.MID_AUTUMN:
            a, b = uh.mid_autumn_window(y)
            x = a
            while x <= b:
                self.assertIsNone(uh.mascot_season(x), x)  # no fixed-date season (Halloween starts Oct 25) ...
                x += timedelta(days=1)
            w = uh.lunar_new_year_window(y)
            self.assertTrue(w[1] < a)  # ... and the Lunar New Year window of the same year is long over

    def test_whole_year_counts(self):
        for lang, n in (("zh-TW", 3), ("zh-CN", 3), ("en", 0)):
            x, got = date(2027, 1, 1), 0
            while x.year == 2027:
                got += uh.mascot_season(x, lang) == "midautumn"
                x += timedelta(days=1)
            self.assertEqual(got, n, lang)


class LunarNewYearPageTests(PageHarness):
    """Same page harness as the other seasons (scratch data, injected clock), on the 2027 Lunar New Year."""
    DAY1 = (2027, 2, 6)

    def acc(self, when, **kw):
        return self.accessories(self.page(when, **kw))

    def test_shown_only_in_zh_pages(self):
        for lang in ZH:
            page = self.page(self.DAY1, lang=lang)
            btn = self.button(page)
            self.assertEqual(self.accessories(page), ["lunarnewyear"], lang)
            self.assertIn('data-s="lunarnewyear"', btn.split(">", 1)[0])
            self.assertIn(uh.MASCOT_SVG + uh.mascot_accessory_svg("lunarnewyear", date(*self.DAY1)), btn)  # lantern + 2027 goat, over the unchanged blob
        for lang in ("en", "ja", "ko", "es", "fr", "numeric"):  # numeric = the '123456' option (privacy: no mascot at all)
            page = self.page(self.DAY1, lang=lang)
            self.assertEqual(self.accessories(page), [], lang)
            self.assertNotIn('class="macc"', page, lang)
            self.assertNotIn(uh.MASCOT_ACCESSORIES["lunarnewyear"], page, lang)

    def test_window_on_the_page(self):
        for when, want in (((2027, 2, 4), []), ((2027, 2, 5), ["lunarnewyear"]), ((2027, 2, 6), ["lunarnewyear"]),
                           ((2027, 2, 7), ["lunarnewyear"]), ((2027, 2, 8), [])):
            self.assertEqual(self.acc(when, lang="zh-TW"), want, when)
            self.assertEqual(self.acc(when, lang="en"), [], when)

    def test_overlap_on_the_page(self):
        self.assertEqual(self.acc((2029, 2, 14), lang="zh-CN"), ["lunarnewyear"])
        self.assertEqual(self.acc((2029, 2, 14), lang="en"), ["valentine"])
        self.assertEqual(self.acc((2029, 2, 15), lang="zh-CN"), ["valentine"])  # Chinese window over (Feb 12-14)

    def test_auto_language_follows_the_system(self):
        import chart_hud
        for sys_lang, want in (("zh-TW", ["lunarnewyear"]), ("zh-CN", ["lunarnewyear"]), ("en", []), ("ja", [])):
            with mock.patch.object(chart_hud, "detect_lang", return_value=sys_lang):
                self.assertEqual(self.acc(self.DAY1, lang="auto"), want, sys_lang)

    def test_off_privacy_mascot_off_and_custom(self):
        self.settings({"mascot": "teal", "seasonal": "off"})
        self.assertEqual(self.acc(self.DAY1, lang="zh-TW"), [])
        self.settings({"mascot": "teal"})
        self.assertEqual(self.acc(self.DAY1, lang="zh-TW", privacy=True), [])  # hidden like the mascot
        self.assertNotIn('id="mascot"', self.page(self.DAY1, lang="zh-TW", privacy=True))
        self.settings({})  # mascot off: the accessory sits inside the hidden button
        self.assertIn(" hidden", self.button(self.page(self.DAY1, lang="zh-CN")).split(">", 1)[0])
        with open(os.path.join(self.data, uh.MASCOT_FILE), "w", encoding="utf-8") as fh:
            fh.write(GOOD_SVG)
        self.settings({"mascot": "custom"})  # never on the user's own mascot.svg
        btn = self.button(self.page(self.DAY1, lang="zh-TW"))
        self.assertIn('<img class="mcustom"', btn)
        self.assertNotIn("macc", btn.split('<img class="mcustom"', 1)[1])

    MID = (2027, 9, 15)

    def test_mid_autumn_on_the_page(self):
        for lang in ZH:
            page = self.page(self.MID, lang=lang)
            btn = self.button(page)
            self.assertEqual(self.accessories(page), ["midautumn"], lang)
            self.assertIn(uh.MASCOT_SVG + uh.mascot_accessory_svg("midautumn"), btn)
            self.assertNotIn(uh.MASCOT_ACCESSORIES["lunarnewyear"], page)
        for lang in ("en", "ja", "ko", "numeric"):
            page = self.page(self.MID, lang=lang)
            self.assertEqual(self.accessories(page), [], lang)
            self.assertNotIn(uh.MASCOT_ACCESSORIES["midautumn"], page, lang)
        for when, want in (((2027, 9, 13), []), ((2027, 9, 14), ["midautumn"]), ((2027, 9, 16), ["midautumn"]), ((2027, 9, 17), [])):
            self.assertEqual(self.acc(when, lang="zh-TW"), want, when)
        self.settings({"mascot": "teal", "seasonal": "off"})
        self.assertEqual(self.acc(self.MID, lang="zh-TW"), [])
        self.settings({"mascot": "teal"})
        self.assertEqual(self.acc(self.MID, lang="zh-CN", privacy=True), [])

    def test_mid_autumn_art_has_mooncake_and_moon(self):
        art = uh.MASCOT_ACCESSORIES["midautumn"]
        svg = uh.mascot_accessory_svg("midautumn")
        self.assertIn("#FFE08A", art)  # the pale-gold moon (a circle) ...
        self.assertRegex(art, r'<circle cx="31\.6"[^>]*fill="#FFE08A"')
        self.assertIn("#D99A45", art)  # ... and the golden-brown mooncake (a stamped, thick disc) together
        self.assertGreaterEqual(art.count("<ellipse"), 2)
        for bad in ("<text", "href", "url(", "var(--", "mspark", "mwave", "meye", "animation"):
            self.assertNotIn(bad, svg)
        for warn in ("#FFB000", "#FF8A1F", "#E0A800"):
            self.assertNotIn(warn, art)
        self.assertEqual(svg.count("<svg"), 1)

    def test_lantern_art(self):
        art = uh.MASCOT_ACCESSORIES["lunarnewyear"]
        svg = uh.mascot_accessory_svg("lunarnewyear")
        self.assertIn("#D8232A", art)  # red paper lantern ...
        self.assertIn("#F2B632", art)  # ... with gold caps
        for bad in ("<text", "href", "url(", "var(--", "mspark", "mwave", "meye", "animation"):
            self.assertNotIn(bad, svg)  # no characters, no animation (the canvas repaint covers still art), no theme variables
        for warn in ("#FFB000", "#FF8A1F", "#E0A800"):  # nothing in the amber warning family
            self.assertNotIn(warn, art)
        self.assertEqual(svg.count("<svg"), 1)
        # the canvas repaint (dark mode) draws still accessories: this one is not marked animated
        self.assertIn("!x.querySelector('.mspark,.mwave')", uh.MASCOT_JS)


KNOWN_LANTERN = {2026: (3, 3), 2027: (2, 20), 2028: (2, 9), 2033: (2, 14), 2041: (2, 15), 2044: (2, 13), 2046: (2, 20)}
KNOWN_DRAGON_BOAT = {2026: (6, 19), 2027: (6, 9), 2028: (5, 28), 2033: (6, 1), 2044: (5, 31), 2046: (6, 8), 2050: (6, 23)}
KNOWN_QIXI = {2026: (8, 19), 2027: (8, 8), 2028: (8, 26), 2033: (8, 1), 2044: (7, 31), 2046: (8, 8), 2050: (8, 23)}
# 2020 was a rat year; the animal is the incoming Lunar New Year's, including on the eve
KNOWN_ZODIAC = {2026: "horse", 2027: "goat", 2028: "monkey", 2029: "rooster", 2030: "dog", 2031: "pig",
                2032: "rat", 2033: "ox", 2034: "tiger", 2035: "rabbit", 2036: "dragon", 2037: "snake"}


def yuanxiao(y):
    return date(y, *uh.LANTERN_FESTIVAL[y])


def duanwu(y):
    return date(y, *uh.DRAGON_BOAT[y])


def qixi(y):
    return date(y, *uh.QIXI[y])


class ZodiacDates(unittest.TestCase):
    def test_cycle_and_known_years(self):
        self.assertEqual(uh.ZODIAC_ANIMALS, ("rat", "ox", "tiger", "rabbit", "dragon", "snake",
                                             "horse", "goat", "monkey", "rooster", "dog", "pig"))
        self.assertEqual(uh.ZODIAC_EPOCH, 2020)
        self.assertEqual(uh.lunar_zodiac(2020), "rat")
        for y, name in KNOWN_ZODIAC.items():
            self.assertEqual(uh.lunar_zodiac(y), name, y)
        # a full cycle, then it repeats
        names = [uh.lunar_zodiac(y) for y in range(2026, 2038)]
        self.assertEqual(names, list(KNOWN_ZODIAC[y] for y in range(2026, 2038)))
        self.assertEqual(len(set(names)), 12)
        self.assertEqual(uh.lunar_zodiac(2038), "horse")
        self.assertEqual(set(uh.ZODIAC_ART), set(uh.ZODIAC_ANIMALS))

    def test_art_on_the_lantern_svg(self):
        # without a date the hanging lantern is alone (the stored accessory); with a date the year's animal is added
        alone = uh.mascot_accessory_svg("lunarnewyear")
        self.assertNotIn("data-z=", alone)
        self.assertIn("#D8232A", alone)
        for y, name in KNOWN_ZODIAC.items():
            svg = uh.mascot_accessory_svg("lunarnewyear", date(y, *uh.LUNAR_NEW_YEAR[y]))
            self.assertIn(f'data-z="{name}"', svg, y)
            self.assertIn("#D8232A", svg)  # lantern still there
            self.assertIn(uh.ZODIAC_ART[name], svg)
            for other in uh.ZODIAC_ANIMALS:
                if other != name:
                    self.assertNotIn(f'data-z="{other}"', svg, (y, other))
            for bad in ("<text", "href", "url(", "var(--", "mspark", "mwave", "meye", "animation"):
                self.assertNotIn(bad, uh.ZODIAC_ART[name], (name, bad))
        # the eve uses the incoming year's animal (2027 goat, not 2026 horse)
        eve = uh.mascot_accessory_svg("lunarnewyear", date(2027, 2, 5))
        self.assertIn('data-z="goat"', eve)
        self.assertNotIn('data-z="horse"', eve)


class LanternFestivalDates(unittest.TestCase):
    def test_table_coverage_and_day_fifteen(self):
        self.assertEqual(set(uh.LANTERN_FESTIVAL), set(range(2026, 2051)))
        for y, md in KNOWN_LANTERN.items():
            self.assertEqual(uh.LANTERN_FESTIVAL[y], md, y)
        for y in uh.LUNAR_NEW_YEAR:  # 正月十五 is always 14 days after 正月初一
            self.assertEqual(yuanxiao(y), day1(y) + timedelta(days=14), y)

    def test_table_is_a_plausible_calendar(self):
        for y in uh.LANTERN_FESTIVAL:
            d = yuanxiao(y)
            self.assertTrue(date(y, 2, 4) <= d <= date(y, 3, 6), d)  # 14 days after a late-Jan / mid-Feb New Year
            if y + 1 in uh.LANTERN_FESTIVAL:
                self.assertIn((yuanxiao(y + 1) - d).days, (353, 354, 355, 383, 384, 385), y)

    def test_window_is_day_before_to_day_after(self):
        self.assertEqual((uh.LANTERN_FESTIVAL_BEFORE, uh.LANTERN_FESTIVAL_AFTER), (1, 1))
        for y in uh.LANTERN_FESTIVAL:
            d = yuanxiao(y)
            self.assertEqual(uh.lantern_festival_window(y), (d - timedelta(days=1), d + timedelta(days=1)))
            for lang in ZH:
                for x in (d - timedelta(days=1), d, d + timedelta(days=1)):
                    self.assertEqual(uh.mascot_season(x, lang), "lanternfestival", (lang, x))
                for x in (d - timedelta(days=2), d + timedelta(days=2)):
                    self.assertNotEqual(uh.mascot_season(x, lang), "lanternfestival", (lang, x))
        self.assertEqual([uh.mascot_season(date(2027, 2, n), "zh-TW") for n in (18, 19, 20, 21, 22)],
                         [None, "lanternfestival", "lanternfestival", "lanternfestival", None])

    def test_only_chinese_languages(self):
        for y in uh.LANTERN_FESTIVAL:
            for x in (yuanxiao(y) - timedelta(days=1), yuanxiao(y), yuanxiao(y) + timedelta(days=1)):
                for lang in NOT_ZH:
                    self.assertNotEqual(uh.mascot_season(x, lang), "lanternfestival", (lang, x))
                self.assertNotEqual(uh.mascot_season(x), "lanternfestival", x)

    def test_outside_the_table(self):
        self.assertIsNone(uh.lantern_festival_window(2025))
        self.assertIsNone(uh.lantern_festival_window(2051))
        self.assertIsNone(uh.mascot_season(date(2025, 2, 12), "zh-TW"))

    def test_overlap_lantern_festival_wins_in_chinese(self):
        overlap = []
        for y in uh.LANTERN_FESTIVAL:
            a_, b_ = uh.lantern_festival_window(y)
            if any(a_ <= date(y, 2, d) <= b_ for d in (13, 14, 15)):
                overlap.append(y)
        self.assertEqual(overlap, [2033, 2041, 2044, 2049])
        for y in overlap:
            for d in (date(y, 2, 13), date(y, 2, 14), date(y, 2, 15)):
                w = uh.lantern_festival_window(y)
                if w[0] <= d <= w[1]:
                    for lang in ZH:
                        self.assertEqual(uh.mascot_season(d, lang), "lanternfestival", (lang, d))
                    for lang in ("en", "ja", None):
                        self.assertEqual(uh.mascot_season(d, lang), "valentine", (lang, d))

    def test_no_overlap_with_lunar_new_year(self):
        for y in uh.LANTERN_FESTIVAL:
            a, b = uh.lantern_festival_window(y)
            w = uh.lunar_new_year_window(y)
            self.assertTrue(w[1] < a, y)  # day 2 is long before 元宵 eve


class DragonBoatDates(unittest.TestCase):
    def test_table_coverage(self):
        self.assertEqual(set(uh.DRAGON_BOAT), set(range(2026, 2051)))
        for y, md in KNOWN_DRAGON_BOAT.items():
            self.assertEqual(uh.DRAGON_BOAT[y], md, y)

    def test_table_is_a_plausible_calendar(self):
        for y in uh.DRAGON_BOAT:
            d = duanwu(y)  # the 5th of lunar month 5 is always between late May and late June
            self.assertTrue(date(y, 5, 26) <= d <= date(y, 6, 25), d)
            if y + 1 in uh.DRAGON_BOAT:
                self.assertIn((duanwu(y + 1) - d).days, (353, 354, 355, 383, 384, 385), y)
            self.assertGreater((d - day1(y)).days, 110)
            self.assertLess((d - day1(y)).days, 160)

    def test_window_is_day_before_to_day_after(self):
        self.assertEqual((uh.DRAGON_BOAT_BEFORE, uh.DRAGON_BOAT_AFTER), (1, 1))
        for y in uh.DRAGON_BOAT:
            d = duanwu(y)
            self.assertEqual(uh.dragon_boat_window(y), (d - timedelta(days=1), d + timedelta(days=1)))
            for lang in ZH:
                for x in (d - timedelta(days=1), d, d + timedelta(days=1)):
                    self.assertEqual(uh.mascot_season(x, lang), "dragonboat", (lang, x))
                for x in (d - timedelta(days=2), d + timedelta(days=2)):
                    self.assertNotEqual(uh.mascot_season(x, lang), "dragonboat", (lang, x))
        self.assertEqual([uh.mascot_season(date(2027, 6, n), "zh-TW") for n in (7, 8, 9, 10, 11)],
                         [None, "dragonboat", "dragonboat", "dragonboat", None])

    def test_only_chinese_languages(self):
        for y in uh.DRAGON_BOAT:
            for x in (duanwu(y) - timedelta(days=1), duanwu(y), duanwu(y) + timedelta(days=1)):
                for lang in NOT_ZH:
                    self.assertNotEqual(uh.mascot_season(x, lang), "dragonboat", (lang, x))
                self.assertNotEqual(uh.mascot_season(x), "dragonboat", x)

    def test_outside_the_table(self):
        self.assertIsNone(uh.dragon_boat_window(2025))
        self.assertIsNone(uh.dragon_boat_window(2051))

    def test_never_overlaps_another_season(self):
        for y in uh.DRAGON_BOAT:
            a, b = uh.dragon_boat_window(y)
            x = a
            while x <= b:
                self.assertIsNone(uh.mascot_season(x), x)  # no fixed-date season (Children's Day ends May 5)
                x += timedelta(days=1)
            self.assertTrue(uh.lantern_festival_window(y)[1] < a)
            self.assertTrue(b < uh.qixi_window(y)[0])


class QixiDates(unittest.TestCase):
    def test_table_coverage(self):
        self.assertEqual(set(uh.QIXI), set(range(2026, 2051)))
        for y, md in KNOWN_QIXI.items():
            self.assertEqual(uh.QIXI[y], md, y)

    def test_table_is_a_plausible_calendar(self):
        for y in uh.QIXI:
            d = qixi(y)  # the 7th of lunar month 7 is always between late July and late August
            self.assertTrue(date(y, 7, 28) <= d <= date(y, 8, 29), d)
            if y + 1 in uh.QIXI:
                self.assertIn((qixi(y + 1) - d).days, (353, 354, 355, 383, 384, 385), y)
            self.assertGreater((d - duanwu(y)).days, 50)
            self.assertLess((mid(y) - d).days, 80)  # ~38 days, or ~66 when a leap month falls between them
            self.assertGreater((mid(y) - d).days, 20)

    def test_window_is_day_before_to_day_after(self):
        self.assertEqual((uh.QIXI_BEFORE, uh.QIXI_AFTER), (1, 1))
        for y in uh.QIXI:
            d = qixi(y)
            self.assertEqual(uh.qixi_window(y), (d - timedelta(days=1), d + timedelta(days=1)))
            for lang in ZH:
                for x in (d - timedelta(days=1), d, d + timedelta(days=1)):
                    self.assertEqual(uh.mascot_season(x, lang), "qixi", (lang, x))
                for x in (d - timedelta(days=2), d + timedelta(days=2)):
                    self.assertNotEqual(uh.mascot_season(x, lang), "qixi", (lang, x))
        self.assertEqual([uh.mascot_season(date(2027, 8, n), "zh-TW") for n in (6, 7, 8, 9, 10)],
                         [None, "qixi", "qixi", "qixi", None])

    def test_only_chinese_languages(self):
        for y in uh.QIXI:
            for x in (qixi(y) - timedelta(days=1), qixi(y), qixi(y) + timedelta(days=1)):
                for lang in NOT_ZH:
                    self.assertNotEqual(uh.mascot_season(x, lang), "qixi", (lang, x))
                self.assertNotEqual(uh.mascot_season(x), "qixi", x)

    def test_outside_the_table(self):
        self.assertIsNone(uh.qixi_window(2025))
        self.assertIsNone(uh.qixi_window(2051))

    def test_never_overlaps_another_season(self):
        for y in uh.QIXI:
            a, b = uh.qixi_window(y)
            x = a
            while x <= b:
                self.assertIsNone(uh.mascot_season(x), x)
                x += timedelta(days=1)
            self.assertTrue(b < uh.mid_autumn_window(y)[0], y)


class MoreLunarPageTests(PageHarness):
    """Scratch data and an injected clock, on the 2027 festival days."""
    YUANXIAO = (2027, 2, 20)
    DUANWU = (2027, 6, 9)
    QIXI = (2027, 8, 8)

    def acc(self, when, **kw):
        return self.accessories(self.page(when, **kw))

    def _shown_only_in_zh(self, when, name):
        for lang in ZH:
            page = self.page(when, lang=lang)
            btn = self.button(page)
            self.assertEqual(self.accessories(page), [name], lang)
            self.assertIn(f'data-s="{name}"', btn.split(">", 1)[0])
            self.assertIn(uh.MASCOT_SVG + uh.mascot_accessory_svg(name), btn)
        for lang in ("en", "ja", "ko", "numeric"):
            page = self.page(when, lang=lang)
            self.assertEqual(self.accessories(page), [], lang)
            self.assertNotIn(uh.MASCOT_ACCESSORIES[name], page, lang)

    def test_lantern_festival_on_the_page(self):
        self._shown_only_in_zh(self.YUANXIAO, "lanternfestival")
        for when, want in (((2027, 2, 18), []), ((2027, 2, 19), ["lanternfestival"]),
                           ((2027, 2, 21), ["lanternfestival"]), ((2027, 2, 22), [])):
            self.assertEqual(self.acc(when, lang="zh-TW"), want, when)
        self.assertEqual(self.acc((2033, 2, 14), lang="zh-CN"), ["lanternfestival"])
        self.assertEqual(self.acc((2033, 2, 14), lang="en"), ["valentine"])
        self.settings({"mascot": "teal", "seasonal": "off"})
        self.assertEqual(self.acc(self.YUANXIAO, lang="zh-TW"), [])
        self.settings({"mascot": "teal"})
        self.assertEqual(self.acc(self.YUANXIAO, lang="zh-CN", privacy=True), [])

    def test_dragon_boat_on_the_page(self):
        self._shown_only_in_zh(self.DUANWU, "dragonboat")
        for when, want in (((2027, 6, 7), []), ((2027, 6, 8), ["dragonboat"]),
                           ((2027, 6, 10), ["dragonboat"]), ((2027, 6, 11), [])):
            self.assertEqual(self.acc(when, lang="zh-TW"), want, when)
        self.settings({"mascot": "teal", "seasonal": "off"})
        self.assertEqual(self.acc(self.DUANWU, lang="zh-TW"), [])

    def test_qixi_on_the_page(self):
        self._shown_only_in_zh(self.QIXI, "qixi")
        for when, want in (((2027, 8, 6), []), ((2027, 8, 7), ["qixi"]),
                           ((2027, 8, 9), ["qixi"]), ((2027, 8, 10), [])):
            self.assertEqual(self.acc(when, lang="zh-TW"), want, when)
        self.settings({"mascot": "teal", "seasonal": "off"})
        self.assertEqual(self.acc(self.QIXI, lang="zh-TW"), [])

    def test_zodiac_on_the_lunar_new_year_page(self):
        page = self.page((2027, 2, 6), lang="zh-TW")
        self.assertIn('data-z="goat"', page)
        self.assertNotIn('data-z="horse"', page)
        page = self.page((2026, 2, 17), lang="zh-CN")
        self.assertIn('data-z="horse"', page)

    def test_lantern_festival_art_is_the_carried_lantern(self):
        art = uh.MASCOT_ACCESSORIES["lanternfestival"]
        svg = uh.mascot_accessory_svg("lanternfestival")
        self.assertIn("#D8232A", art)
        self.assertIn("#F2B632", art)
        self.assertIn('class="mwave"', art)
        self.assertIn("#C08A55", art)  # the carrying stick
        for bad in ("<text", "href", "url(", "var(--", "meye"):
            self.assertNotIn(bad, svg)
        for warn in ("#FFB000", "#FF8A1F", "#E0A800"):
            self.assertNotIn(warn, art)
        self.assertEqual(svg.count("<svg"), 1)

    def test_dragon_boat_art_has_zongzi_and_boat(self):
        art = uh.MASCOT_ACCESSORIES["dragonboat"]
        svg = uh.mascot_accessory_svg("dragonboat")
        self.assertIn("#3E8E3A", art)  # green zongzi ...
        self.assertIn("#C43A2A", art)  # ... and the red boat together
        self.assertIn("#F2B632", art)  # gold dragon head
        for bad in ("<text", "href", "url(", "var(--", "mspark", "mwave", "meye", "animation"):
            self.assertNotIn(bad, svg)
        for warn in ("#FFB000", "#FF8A1F", "#E0A800"):
            self.assertNotIn(warn, art)
        self.assertEqual(svg.count("<svg"), 1)

    def test_qixi_art_has_two_stars_and_a_bridge(self):
        art = uh.MASCOT_ACCESSORIES["qixi"]
        svg = uh.mascot_accessory_svg("qixi")
        self.assertIn("#F7E7A1", art)  # pale-gold star ...
        self.assertIn("#DCE8F8", art)  # ... and the pale silver-blue one
        self.assertIn("stroke-dasharray", art)  # the magpie-bridge arc
        self.assertGreaterEqual(art.count("<ellipse"), 3)  # three little magpies
        for bad in ("<text", "href", "url(", "var(--", "mspark", "mwave", "meye", "animation"):
            self.assertNotIn(bad, svg)
        for warn in ("#FFB000", "#FF8A1F", "#E0A800"):
            self.assertNotIn(warn, art)
        self.assertEqual(svg.count("<svg"), 1)



class SeasonalServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = scratch()
        cls.data = os.path.join(cls.dir, "data")
        os.makedirs(cls.data)
        write_samples(cls.data, days=8)
        write_week(cls.data)
        cls.proc, info = start_server(["usage_history.py", "serve", "--data-dir", cls.data, "--port", "0"],
                                      os.path.join(cls.data, "history_server.json"))
        cls.url, cls.token = info["url"], read_text(info["token_file"])

    @classmethod
    def tearDownClass(cls):
        stop_server(cls.proc)
        shutil.rmtree(cls.dir)

    def _post(self, body, token=True):
        h = {"Origin": self.url.rstrip("/"), "Content-Type": "application/json"}
        if token:
            h["X-Usage-Token"] = self.token
        code, raw = request(self.url + "api/seasonal", "POST", h, json.dumps(body).encode())
        return code, (json.loads(raw) if raw.strip().startswith(b"{") else {})

    def test_seasonal_endpoint(self):
        for bad in ({"seasonal": "on"}, {"seasonal": "christmas"}, {"seasonal": 1}, {}):
            self.assertEqual(self._post(bad)[0], 400, bad)
        self.assertEqual(self._post({"seasonal": "off"}, token=False)[0], 403)
        self.assertEqual(request(self.url + "api/seasonal")[0], 405)
        code, j = self._post({"seasonal": "off"})
        self.assertEqual((code, j.get("seasonal")), (200, "off"))
        self.assertEqual(json.loads(read_text(os.path.join(self.data, "page_settings.json")))["seasonal"], "off")
        page = read_text(os.path.join(self.data, "history", "index.html"))
        self.assertIn("<option value='off' selected>Off</option>", page)
        self.assertNotIn('class="macc"', page)
        code, j = self._post({"seasonal": "auto"})
        self.assertEqual((code, j.get("seasonal")), (200, "auto"))
        self.assertEqual(json.loads(read_text(os.path.join(self.data, "page_settings.json")))["seasonal"], "auto")


if __name__ == "__main__":
    unittest.main()
