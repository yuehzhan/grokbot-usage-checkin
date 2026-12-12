"""Display offset applied in the browser: the menu never reloads or waits, the numbers / ring / bar / weekly tables switch in the
page, and the charts swap to the image folder drawn for that offset (drawn in the background, kept per offset).

The page scripts run under node with a tiny fake DOM (skipped when node is not installed); the server parts use scratch dirs
with made-up readings."""
import argparse
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

os.environ.setdefault("MPLBACKEND", "Agg")

from _helpers import read_text, request, scratch, start_server, stop_server
from test_clock_palette import write_samples

import usage_history as uh  # noqa: E402
import usage_offset as uo  # noqa: E402

NODE = shutil.which("node")


def node_json(js):
    p = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


# ---------------------------------------------------------------------------------------------- the offset menu script
MENU = r"""
var calls = [], reloads = 0, store = {}, hooks = [], answers = __ANSWERS__;
function cell(t) { return {className: '', textContent: t}; }
function row(raw, pr) { var tds = [cell('2026-01-01'), cell('7/7'), cell('x'), cell('14%'), cell('-')];
  return {children: tds, getAttribute: function (k) { return String(k === 'data-rp' ? raw : pr); }}; }
var rows = [row(12.5, 14), row(13.5, 14), row(0.4, 14), row(99.6, 14), row(20, 14)];
var table = {getAttribute: function (k) { return {'data-up': 'UP', 'data-dn': 'DN', 'data-yes': 'YES'}[k]; }, querySelectorAll: function () { return rows; }};
var sel = {value: '0', disabled: false};
var document = {getElementById: function (id) { return id === 'offsel' ? sel : null; }, querySelector: function () { return {content: 'tok'}; },
  querySelectorAll: function (q) { return /table\[data-up\]/.test(q) ? [table] : []; }};
var localStorage = {setItem: function (k, v) { store[k] = String(v); }};
var location = {protocol: 'http:', reload: function () { reloads++; }};
var window = {usageLedgerOffset: function (v) { hooks.push(['ledger', v]); }, usageGaugePreview: function (v) { hooks.push(['gauge', v]); },
  usageOffsetCharts: function (v) { hooks.push(['charts', v]); }, usageApplying: function () { hooks.push(['applying']); }};
var pending = [];
function fetch(u, o) { calls.push(u + ' ' + o.body); return new Promise(function (res) { pending.push(function () { var a = answers.shift(); res({json: function () { return Promise.resolve(a); }}); }); }); }
__JS__
function pick(v) { sel.value = String(v); sel.onchange(); }
function texts() { return rows.map(function (r) { return r.children[2].className + ':' + r.children[2].textContent + '|' + r.children[4].textContent; }); }
function flush() { var p = pending.shift(); if (p) p(); return new Promise(function (r) { setTimeout(r, 5); }); }
(async function () {
  var out = {start: texts(), off0: window.usageOffset};
  __ACT__
  out.reloads = reloads; out.hooks = hooks; out.calls = calls; out.sel = sel.value; out.off = window.usageOffset; out.store = store; out.texts = texts();
  console.log(JSON.stringify(out));
})();
"""


def run_menu(act, answers=(), initial="0"):
    js = MENU.replace("__JS__", uh.OFFSET_JS).replace("__ACT__", act).replace("__ANSWERS__", json.dumps(list(answers)))
    js = js.replace("var sel = {value: '0'", "var sel = {value: '%s'" % initial)
    return node_json(js)


@unittest.skipUnless(NODE, "node not installed")
class OffsetMenuScriptTests(unittest.TestCase):
    def test_change_switches_everything_at_once_without_reload(self):
        r = run_menu("pick(1); out.mid = {hooks: hooks.slice(), texts: texts(), calls: calls.slice()}; await flush(); await flush();", [{"ok": True}])
        self.assertEqual(r["reloads"], 0)
        self.assertEqual(r["mid"]["hooks"], [["ledger", 1], ["gauge", 1], ["charts", 1]])  # before the save has even been answered
        self.assertNotIn(["applying"], r["hooks"])  # no waiting state
        self.assertEqual(r["off"], 1)
        self.assertEqual(r["store"]["usage.displayOffset"], "1")
        self.assertEqual(r["calls"], ['/api/display-offset {"offset":1}'])
        # the weekly table: raw peak + offset, never below 0, half-way values round to even like the server's {:.0f}, over/under and 100 % follow
        self.assertEqual(r["start"][0], ":x|-")  # untouched until the offset changes (the server wrote the initial text)
        self.assertEqual(r["texts"], ["under:DN 14%|\u2014", "over:UP 14%|\u2014", "under:DN 1%|\u2014", "over:UP 101%|YES", "over:UP 21%|\u2014"])

    def test_table_values_match_the_server(self):
        # the same rule the server applies to every reading (usage_offset.apply) and its {:.0f} formatting
        r = run_menu("for (var o of [-2, -1, 0, 1, 2]) { pick(o); out['t' + o] = texts(); } ", [{"ok": True}] * 5)
        raws, pace = [12.5, 13.5, 0.4, 99.6, 20], 14.0
        for o in (-2, -1, 0, 1, 2):
            want = []
            for raw in raws:
                pk = uo.apply(raw, o)
                over = pk > pace
                want.append(f"{'over' if over else 'under'}:{'UP' if over else 'DN'} {pk:.0f}%|{'YES' if pk >= 100 else '-'}")
            got = r[f"t{o}"]
            self.assertEqual([g.split("|")[0] for g in got], [w.split("|")[0] for w in want], o)
            self.assertEqual([g.split("|")[1] == "YES" for g in got], [w.split("|")[1] == "YES" for w in want], o)

    def test_failed_save_goes_back_to_the_last_saved_offset(self):
        r = run_menu("pick(2); await flush(); await flush(); await flush();", [{"ok": False}])
        self.assertEqual((r["sel"], r["off"], r["reloads"]), ("0", 0, 0))
        self.assertEqual(r["hooks"][-3:], [["ledger", 0], ["gauge", 0], ["charts", 0]])
        self.assertEqual(r["store"]["usage.displayOffset"], "0")

    def test_quick_changes_save_one_at_a_time_and_the_last_wins(self):
        r = run_menu("pick(1); pick(-1); pick(2); await flush(); await flush(); await flush(); await flush();", [{"ok": True}] * 3)
        self.assertEqual(r["calls"], ['/api/display-offset {"offset":1}', '/api/display-offset {"offset":2}'])  # -1 was replaced before it was sent
        self.assertEqual((r["sel"], r["off"], r["reloads"]), ("2", 2, 0))

    def test_no_reload_or_waiting_state_in_the_source(self):
        self.assertNotIn("location.reload", uh.OFFSET_JS)
        self.assertNotIn("usageApplying", uh.OFFSET_JS)


# ----------------------------------------------------------------------------------- the palette script (chart images)
PAL = r"""
var calls = [], store = {}, reloads = 0, bodies = [], now = 1000000;
function El(id) { this.id = id; this.dataset = {}; this.style = {setProperty: function () {}}; this.children = []; this.hidden = false; this.value = ''; this.checked = false; this.innerHTML = '';
  var cl = this.cl = {}; this.classList = {toggle: function (k, on) { cl[k] = !!on; }, add: function () {}, remove: function () {}};
  Object.defineProperty(this, 'textContent', {configurable: true, get: function () { return this.children.map(function (c) { return c.t || ''; }).join(''); }, set: function (v) { this.children = v ? [{t: String(v)}] : []; }}); }
El.prototype = {setAttribute: function () {}, removeAttribute: function () {}, getAttribute: function () { return this.dataset.orig; }, appendChild: function (c) { this.children.push(c); },
  querySelectorAll: function () { return this.opts || []; }, addEventListener: function () {}, focus: function () {}, contains: function () { return false; }, scrollIntoView: function () {}};
var els = {};
function get(id) { return els[id] || (els[id] = new El(id)); }
['clkbtn', 'clklist', 'clobtn', 'clolist', 'clfbtn', 'clflist', 'cldbtn', 'cldlist', 'pallist', 'palbtn', 'offl'].forEach(function (id) { get(id); });
function opts(list, vals) { get(list).opts = vals.map(function (v) { var o = new El(list + '-' + v); o.dataset.v = v; o.dataset.orig = ''; return o; }); }
opts('cldlist', ['24', 'auto', 'am', 'pm']); opts('clklist', ['wk', '1m']); opts('clolist', ['ov', 'sd']); opts('clflist', ['t', 's']); opts('pallist', ['orange-teal', 'gold-sky']);
get('paldata').textContent = JSON.stringify({default: 'orange-teal', base: 'orange-teal', pat: false, osfx: '', off: 0, gen: 'g0', light: false, alias: {}, cc: {under: '#112233', over: '#445566'},
  bg: '#000000', accent: '#00ffcc', under: '#00ffcc', over: '#ffaa00', fixed: {}, pf: false, s: {busy: 'busy', fail: 'FAILED', file: 'file'},
  table: {'orange-teal': {dark: {over: '#fa0', under: '#0fc', baseline: '#888', notice: '#a0f'}, light: {over: '#fa0', under: '#0fc', baseline: '#888', notice: '#a0f'}}}});
get('clksub').dataset.s = JSON.stringify({'24': 'T24'}); get('clksub').textContent = 'T24';
var imgs = ['week-current.png', 'history-1m.png'].map(function (f) { var i = get('img-' + f); i.dataset.f = f; i.src = 'data:orig'; i.getAttribute = function () { return 'data:orig'; }; return i; });
var clkimgs = [get('clk1img'), get('clkimg')]; clkimgs[0].dataset.f = 'clock-1d.png'; clkimgs[1].dataset.f = 'clock-wk-ot.png';
clkimgs.forEach(function (i) { i.src = 'data:orig'; i.getAttribute = function () { return 'data:orig'; }; }); get('clkimg').nodeName = 'IMG';
imgs = imgs.concat(clkimgs);
var document = {hidden: false, getElementById: get, querySelector: function (q) { return /usage-token/.test(q) ? {content: 'tok'} : null; },
  querySelectorAll: function (q) { return /img\[data-f\]/.test(q) ? imgs : []; }, createElement: function () { return new El('x'); }, addEventListener: function () {}, removeEventListener: function () {},
  createTextNode: function (t) { return {t: t}; }, documentElement: new El('html')};
var localStorage = {getItem: function (k) { return k in store ? store[k] : null; }, setItem: function (k, v) { store[k] = String(v); }};
var sessionStorage = {getItem: function () { return null; }, setItem: function () {}};
var location = {protocol: 'http:', reload: function () { reloads++; }};
var realST = setTimeout; setTimeout = function (f) { return realST(f, 0); };  // the warm-up pauses run at once
function Image() { var me = this; Object.defineProperty(this, 'src', {set: function (u) { realST(function () { me.onload(); }, 0); }}); }
var window = {};
function fetch(u, o) { calls.push(u); var b = o && o.body ? JSON.parse(o.body) : null; if (b) bodies.push(b);
  if (/api\/palette\/render/.test(u)) { return Promise.resolve({status: 200, json: function () { return Promise.resolve({ok: true, v: 'g0', dial: '24'}); }}); }
  return Promise.resolve({status: 200, blob: function () { return Promise.resolve({}); }, json: function () { return Promise.resolve({}); }}); }
__JS__
(async function () {
  var wait = function (ms) { return new Promise(function (r) { realST(r, ms); }); };
  var out = {};
  __ACT__
  out.reloads = reloads; out.bodies = bodies; out.srcs = imgs.map(function (i) { return i.src; }); out.msg = get('palmsg').textContent; out.offwait = get('offl').cl.offwait;
  console.log(JSON.stringify(out));
})();
"""


def run_pal(act, warm=None):
    src = PAL.replace("__JS__", uh.PALETTE_JS).replace("__ACT__", act)
    if warm is not None:
        src = src.replace("osfx: '', off: 0,", "osfx: '', off: 0, warm: " + ("true" if warm else "false") + ",")
    return node_json(src)


@unittest.skipUnless(NODE, "node not installed")
class ChartSwapScriptTests(unittest.TestCase):
    def test_other_offsets_are_drawn_in_the_background_nearest_first(self):
        r = run_pal("await wait(300);")
        warm = [b["offset"] for b in r["bodies"] if b.get("warm")]
        self.assertEqual(warm, [-1, 1, -2, 2])  # offset 0 is the page's own; the neighbours come first
        self.assertTrue(all(b["name"] == "orange-teal" and b["patterns"] is False for b in r["bodies"] if b.get("warm")))

    def test_a_warmed_offset_swaps_the_images_without_asking_the_server(self):
        r = run_pal("await wait(300); var n = bodies.length; window.usageOffsetCharts(1); await wait(100); out.after = bodies.slice(n).filter(function (b) { return !b.warm; }); out.n = n;")
        self.assertEqual(r["after"], [])  # no /api/palette/render call: everything is already drawn
        self.assertTrue(all("pal/orange-teal-o+1/" in s for s in r["srcs"]), r["srcs"])
        self.assertEqual((r["reloads"], r["msg"], r["offwait"]), (0, "", False))  # no reload, no "busy" text, no waiting mark left

    def test_an_offset_not_drawn_yet_is_asked_for_quietly(self):
        r = run_pal("window.usageOffsetCharts(2); await wait(100);")
        asked = [b for b in r["bodies"] if b.get("offset") == 2 and not b.get("warm")]
        self.assertEqual(len(asked), 1)  # one render request for the chosen offset (the click, not the warm-up)
        self.assertTrue(all("pal/orange-teal-o+2/" in s for s in r["srcs"]), r["srcs"])
        self.assertEqual((r["reloads"], r["msg"], r["offwait"]), (0, "", False))

    def test_key_carries_the_offset_in_the_browser(self):
        self.assertIn("function osf(o)", uh.PALETTE_JS)
        self.assertIn("-o", uh.PALETTE_JS.split("function osf(o)")[1][:80])
        r = run_pal("window.usageOffsetCharts(-2); await wait(100);")
        self.assertTrue(all("pal/orange-teal-o-2/" in s for s in r["srcs"]), r["srcs"])


# ------------------------------------------------------------------------------------------------------- the server
class OffsetKeyTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(scratch())
        self.data = self.dir / "data"
        self.data.mkdir()
        write_samples(str(self.data))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def ctx(self, tz="UTC", lang="en"):
        a = argparse.Namespace(config=None, data_dir=str(self.data), tz=tz, lang=lang, theme=None, pace=None, palette=None,
                               privacy=False, host=None, port=None)
        return uh.Ctx(a)

    def test_keys_split_into_offset_and_the_rest(self):
        uh.save_page_setting(None, self.data, "lang", "ja")
        uh.save_page_setting(None, self.data, "display_offset", 1)
        c = self.ctx(tz=None, lang=None)  # not fixed by a flag: the page's choice is part of the key
        self.assertEqual((c.key_suffix, c.rest_suffix), ("-o+1-Lja", "-Lja"))
        self.assertEqual(c.dir_key("gold-sky", True), "gold-sky-pat-o+1-Lja")
        self.assertEqual(c.dir_key("gold-sky", True, offset=-2), "gold-sky-pat-o-2-Lja")
        self.assertEqual(c.dir_key("gold-sky", False, offset=0), "gold-sky-Lja")
        self.assertEqual(uh.strip_offset(c.dir_key("gold-sky", True, offset=2)), "gold-sky-pat")

    def test_at_offset_is_a_copy(self):
        c = self.ctx()
        d = c.at_offset(2)
        self.assertEqual((c.display_offset, d.display_offset, d.pal_key), (0, 2, "orange-teal-o+2"))
        self.assertEqual(c.pal_key, "orange-teal")
        self.assertEqual(c.at_offset(9).display_offset, 2)  # clamped like every offset

    def test_range_rows_carry_the_raw_peak_for_the_browser(self):
        (self.data / "week-2026-01-04.csv").write_text("day,date,pct,note\n1,2026-01-04,0.4,\n2,2026-01-05,12.5,\n3,2026-01-06,30,\n", encoding="utf-8")
        base = {w["start"]: w for w in uh.load_weeks(self.ctx())}
        self.assertTrue(base)
        for off in (-2, -1, 0, 1, 2):
            uh.save_page_setting(None, self.data, "display_offset", off)
            c = self.ctx()
            for w in uh.load_weeks(c):
                b = base[w["start"]]
                self.assertEqual(w["raw_peak"], b["raw_peak"])  # the stored value never moves
                self.assertEqual(w["peak"], uo.apply(w["raw_peak"], off))  # what the page computes: max(0, raw + offset)
                self.assertEqual(w["over"], w["peak"] > w["pace_ref"])
                self.assertEqual(w["hit100"], w["peak"] >= 100)
            sums = [uh.summarize(c, uh.load_weeks(c), uh.load_extra(c), k, m, mw, c.now().replace(tzinfo=None)) for k, m, mw in uh.RANGES]
            rows = uh._range_tables_data(c, sums)["1y"]["weeks"]
            self.assertTrue(rows)
            self.assertTrue(all(len(r) == 8 for r in rows))
            self.assertEqual([r[6] for r in rows], [w["raw_peak"] for w in reversed(sums[-1]["weeks"])])
            self.assertEqual([r[7] for r in rows], [w["pace_ref"] for w in reversed(sums[-1]["weeks"])])


class OffsetNoRedrawServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = scratch()
        data = os.path.join(cls.dir, "data")
        os.makedirs(data)
        write_samples(data)
        a = argparse.Namespace(config=None, data_dir=data, tz="UTC", lang="en", theme=None, pace=None, palette=None, privacy=False, host=None, port=None)
        c = uh.Ctx(a)
        ws = uh._period_start(c, c.now())
        (Path(data) / f"week-{ws.astimezone(c.tz):%Y-%m-%d}.csv").write_text(f"day,date,pct,note\n1,{ws.astimezone(c.tz):%Y-%m-%d},3.4,\n", encoding="utf-8")
        cls.data = data
        cls.proc, info = start_server(["usage_history.py", "serve", "--data-dir", data, "--tz", "UTC", "--port", "0"],
                                      os.path.join(data, "history_server.json"))
        cls.url, cls.token = info["url"], read_text(info["token_file"])
        cls.hist = os.path.join(data, "history")

    @classmethod
    def tearDownClass(cls):
        stop_server(cls.proc)
        shutil.rmtree(cls.dir)

    def _post(self, path, body):
        h = {"Origin": self.url.rstrip("/"), "Content-Type": "application/json", "X-Usage-Token": self.token}
        code, raw = request(self.url + path, "POST", h, json.dumps(body).encode())
        return code, (json.loads(raw) if raw.strip().startswith(b"{") else {})

    def _same_as(self, folder):
        """Every file of the folder that history/ keeps a copy of is the published one (and the chart files are among them)."""
        pal = Path(self.hist, "pal", folder)
        names = [fn for fn in uh.default_files() if (pal / fn).exists()]
        self.assertTrue({"week-current.png", "history-1m.png", "clock-1d.png"} <= set(names), names)
        for fn in names:
            self.assertEqual(Path(self.hist, fn).read_bytes(), (pal / fn).read_bytes(), fn)

    def _gen(self, *parts):
        return read_text(os.path.join(self.hist, *parts, ".gen")).strip()

    def test_neighbouring_offsets_are_drawn_beside_the_configured_one(self):
        for bad in ({"offset": 3}, {"offset": "1"}, {"offset": True}, {"offset": 1.5}, {"warm": "yes"}):
            self.assertEqual(self._post("api/palette/render", dict({"name": "orange-teal"}, **bad))[0], 400, bad)
        code, j = self._post("api/palette/render", {"name": "orange-teal", "offset": 1, "warm": True})
        self.assertEqual((code, j.get("name")), (200, "orange-teal-o+1"))
        self.assertTrue(os.path.exists(os.path.join(self.hist, "pal", "orange-teal-o+1", "history-1m.png")))
        code, j2 = self._post("api/palette/render", {"name": "orange-teal", "offset": 1})
        self.assertEqual((code, j2.get("cached")), (200, True))  # a click on it later finds the images already there
        code, raw = request(self.url)
        self.assertIn("<option value='0' selected>", raw.decode("utf-8"))  # the configured offset did not move
        self.assertEqual(self._gen(), self._gen("pal", "orange-teal"))

    def test_saving_the_offset_publishes_its_images_without_a_new_render(self):
        for o in (2, 1):
            self._post("api/palette/render", {"name": "orange-teal", "offset": o, "warm": True})
        gen, before = self._gen(), {o: self._gen("pal", f"orange-teal-o+{o}") for o in (1, 2)}
        code, j = self._post("api/display-offset", {"offset": 2})
        self.assertEqual((code, j.get("display_offset")), (200, 2))
        self.assertEqual(self._gen(), gen)  # no new render round: the other offsets' images stay valid
        self.assertEqual({o: self._gen("pal", f"orange-teal-o+{o}") for o in (1, 2)}, before)
        self._same_as("orange-teal-o+2")
        page = request(self.url)[1].decode("utf-8")
        self.assertIn("<option value='2' selected>", page)
        self.assertIn('"off": 2', page)
        self.assertIn("data-rp='", page)  # weekly table rows carry the raw peak
        code, j = self._post("api/display-offset", {"offset": 0})
        self.assertEqual((code, j.get("display_offset")), (200, 0))
        self._same_as("orange-teal")


class DocsTests(unittest.TestCase):
    def test_docs_describe_the_browser_side_switch(self):
        root = Path(__file__).resolve().parent.parent
        en = (root / "README.md").read_text(encoding="utf-8")
        zh = (root / "README.zh-TW.md").read_text(encoding="utf-8")
        self.assertIn("without reloading", en)
        self.assertIn("不用重新載入", zh)
        self.assertIn(uh.APP_VERSION, (root / "CHANGELOG.md").read_text(encoding="utf-8"))

# ------------------------------------------------------------------------------------------- the warm-up switch
WARM = r"""
var calls = [], store = {}, warmCalls = [], answers = __ANSWERS__;
var chk = {checked: true, disabled: false};
var sel = {value: '0', disabled: false};
var document = {getElementById: function (id) { return id === 'offsel' ? sel : id === 'warmchk' ? chk : null; }, querySelector: function () { return {content: 'tok'}; },
  querySelectorAll: function () { return []; }};
var localStorage = {setItem: function (k, v) { store[k] = String(v); }, getItem: function () { return null; }};
var location = {protocol: '__PROTO__', reload: function () { calls.push('reload'); }};
var window = {usageOffsetWarmup: function (on) { warmCalls.push(on); }};
var pending = [];
function fetch(u, o) { calls.push(u + ' ' + o.body); return new Promise(function (res) { pending.push(function () { var a = answers.shift(); res({json: function () { return Promise.resolve(a); }}); }); }); }
__JS__
function flush() { var p = pending.shift(); if (p) p(); return new Promise(function (r) { setTimeout(r, 5); }); }
(async function () {
  var out = {};
  __ACT__
  out.calls = calls; out.warmCalls = warmCalls; out.checked = chk.checked; out.disabled = chk.disabled; out.store = store;
  console.log(JSON.stringify(out));
})();
"""


def run_warm(act, answers=(), proto="http:"):
    return node_json(WARM.replace("__JS__", uh.OFFSET_JS).replace("__ACT__", act).replace("__ANSWERS__", json.dumps(list(answers)))
                     .replace("__PROTO__", proto))


@unittest.skipUnless(NODE, "node not installed")
class WarmupSwitchScriptTests(unittest.TestCase):
    def test_turning_it_off_applies_at_once_and_saves_in_the_background(self):
        r = run_warm("chk.checked = false; chk.onchange(); out.right_away = warmCalls.slice(); await flush();", [{"ok": True}])
        self.assertEqual(r["right_away"], [False])
        self.assertEqual(r["calls"], ['/api/offset-warmup {"on":false}'])  # no reload
        self.assertEqual(r["store"].get("usage.offsetWarmup"), "0")
        self.assertFalse(r["checked"])

    def test_turning_it_on_again(self):
        r = run_warm("chk.checked = true; chk.onchange(); await flush();", [{"ok": True}])
        self.assertEqual(r["warmCalls"], [True])
        self.assertEqual(r["store"].get("usage.offsetWarmup"), "1")

    def test_a_failed_save_puts_the_switch_back(self):
        r = run_warm("chk.checked = false; chk.onchange(); await flush();", [{"ok": False}])
        self.assertEqual(r["warmCalls"], [False, True])
        self.assertTrue(r["checked"])
        self.assertEqual(r["store"].get("usage.offsetWarmup"), "1")

    def test_a_page_opened_as_a_file_cannot_change_it(self):
        r = run_warm("chk.checked = false; if (chk.onchange) chk.onchange();", [], "file:")
        self.assertEqual((r["disabled"], r["calls"], r["warmCalls"]), (True, [], []))


@unittest.skipUnless(NODE, "node not installed")
class WarmupSwitchChartTests(unittest.TestCase):
    def test_page_data_off_means_no_warm_requests(self):
        r = run_pal("await wait(300);")
        self.assertEqual(len([b for b in r["bodies"] if b.get("warm")]), 4)  # on by default in this harness

    def test_the_page_data_can_switch_the_warm_up_off(self):
        r = run_pal("await wait(300);", warm=False)
        self.assertEqual([b for b in r["bodies"] if b.get("warm")], [])

    def test_switching_the_warm_up_off_stops_it_and_on_starts_it(self):
        r = run_pal("window.usageOffsetWarmup(false); await wait(300); out.warm = bodies.filter(function (b) { return b.warm; }).length;"
                    " window.usageOffsetWarmup(true); await wait(300); out.warm2 = bodies.filter(function (b) { return b.warm; }).length;")
        self.assertEqual((r["warm"], r["warm2"]), (0, 4))

    def test_an_unwarmed_offset_still_switches_when_the_warm_up_is_off(self):
        r = run_pal("window.usageOffsetWarmup(false); window.usageOffsetCharts(2); await wait(100);")
        asked = [b for b in r["bodies"] if b.get("offset") == 2 and not b.get("warm")]
        self.assertEqual(len(asked), 1)
        self.assertEqual([b for b in r["bodies"] if b.get("warm")], [])
        self.assertTrue(all("pal/orange-teal-o+2/" in s for s in r["srcs"]), r["srcs"])
        self.assertEqual((r["reloads"], r["msg"], r["offwait"]), (0, "", False))

    def test_the_page_setting_is_read_from_the_page_data(self):
        self.assertIn("WARM_ON=P.warm!==false", uh.PALETTE_JS)


class WarmupSwitchServerTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(scratch())
        self.data = self.dir / "data"
        self.data.mkdir()
        write_samples(str(self.data))

    def tearDown(self):
        shutil.rmtree(self.dir)

    def ctx(self, **kw):
        a = argparse.Namespace(config=kw.get("config"), data_dir=str(self.data), tz="UTC", lang=kw.get("lang", "en"), theme=None, pace=None,
                               palette=None, privacy=kw.get("privacy", False), host=None, port=None)
        return uh.Ctx(a)

    def test_default_is_on_and_settings_are_read(self):
        self.assertTrue(self.ctx().offset_warmup)
        for v, want in ((False, False), (True, True), ("off", False), ("false", False), (0, False), ("on", True)):
            self.assertEqual(uh.offset_warmup_on(v), want, v)
        (self.data / "page_settings.json").write_text(json.dumps({"offset_warmup": False}), encoding="utf-8")
        self.assertFalse(self.ctx().offset_warmup)
        cfg = self.dir / "usage_config.json"
        cfg.write_text(json.dumps({"offset_warmup": True}), encoding="utf-8")
        self.assertTrue(self.ctx(config=str(cfg)).offset_warmup)  # the config file wins over page_settings.json



class WarmupSwitchLiveServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = scratch()
        data = os.path.join(cls.dir, "data")
        os.makedirs(data)
        write_samples(data)
        cls.data = data
        cls.proc, info = start_server(["usage_history.py", "serve", "--data-dir", data, "--tz", "UTC", "--port", "0"],
                                      os.path.join(data, "history_server.json"))
        cls.url, cls.token = info["url"], read_text(info["token_file"])
        cls.hist = os.path.join(data, "history")

    @classmethod
    def tearDownClass(cls):
        stop_server(cls.proc)
        shutil.rmtree(cls.dir)

    def _post(self, path, body, token=True):
        h = {"Origin": self.url.rstrip("/"), "Content-Type": "application/json"}
        if token:
            h["X-Usage-Token"] = self.token
        code, raw = request(self.url + path, "POST", h, json.dumps(body).encode())
        return code, (json.loads(raw) if raw.strip().startswith(b"{") else {})

    def _page(self):
        return request(self.url)[1].decode("utf-8")

    def test_switch_is_saved_and_warm_requests_are_ignored_while_off(self):
        page = self._page()
        self.assertIn('id="warmchk" checked', page)
        self.assertIn('"warm": true', page)
        for bad in ({}, {"on": "no"}, {"on": 1}):
            self.assertEqual(self._post("api/offset-warmup", bad)[0], 400, bad)
        self.assertEqual(self._post("api/offset-warmup", {"on": False}, token=False)[0], 403)
        code, j = self._post("api/offset-warmup", {"on": False})
        self.assertEqual((code, j.get("offset_warmup")), (200, False))
        self.assertIs(json.loads(read_text(os.path.join(self.data, "page_settings.json")))["offset_warmup"], False)
        page = self._page()
        self.assertIn('id="warmchk"', page)
        self.assertNotIn('id="warmchk" checked', page)
        self.assertIn('"warm": false', page)
        folder = os.path.join(self.hist, "pal", "orange-teal-o-2")
        code, j = self._post("api/palette/render", {"name": "orange-teal", "offset": -2, "warm": True})
        self.assertEqual((code, j.get("skipped")), (200, True))
        self.assertFalse(os.path.exists(os.path.join(folder, "history-1m.png")))  # ignored: nothing drawn
        code, j = self._post("api/palette/render", {"name": "orange-teal", "offset": -2})
        self.assertEqual(code, 200)  # a click on an unwarmed offset still draws it
        self.assertTrue(os.path.exists(os.path.join(folder, "history-1m.png")))
        code, j = self._post("api/offset-warmup", {"on": True})
        self.assertEqual((code, j.get("offset_warmup")), (200, True))
        code, j = self._post("api/palette/render", {"name": "orange-teal", "offset": 2, "warm": True})
        self.assertEqual(code, 200)
        self.assertFalse(j.get("skipped"))
        self.assertTrue(os.path.exists(os.path.join(self.hist, "pal", "orange-teal-o+2", "history-1m.png")))


class WarmupLabelTests(unittest.TestCase):
    def test_every_page_language_has_a_label(self):
        for lang in ("zh-TW", "zh-CN", "en", "ja", "ko", "es", "pt", "fr", "de", "id", "numeric"):
            self.assertTrue(uh.WARM_LABEL.get(lang), lang)
        self.assertEqual(uh.WARM_LABEL["zh-TW"], "預先畫好其他校正的圖")


if __name__ == "__main__":
    unittest.main()
