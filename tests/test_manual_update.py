"""Manual-update guide and "Discard changes and update" (1.15.0).

When program files in the install folder were edited the page shows the commands to update by hand and a button that
restores exactly the edited tracked files, then updates. Every repository here is a scratch one (a bare "remote" plus
clones); the real checkout is never fetched, pulled, checked out or changed, and the updater is never really spawned
(the scratch server's ``spawn`` is a stub that only writes a marker file).
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from _helpers import ROOT, read_text, request, scratch, start_server, stop_server
import test_update as tu
from test_update import g, commit

import self_update  # noqa: E402
import usage_history  # noqa: E402
import usage_history_l10n as l10n  # noqa: E402

HAVE_GIT = shutil.which("git") is not None
NODE = shutil.which("node")
NEW_KEYS = ("discard", "discard_confirm", "discard_running", "discard_failed", "discard_changed", "discard_blocked",
            "guide_title", "guide_win", "guide_posix", "guide_files", "guide_warn", "guide_more", "copy", "copied")


def names(calls):
    out = []
    for c in calls:
        s = " ".join(c)
        out.append("checkout" if " checkout " in s else "pull" if " pull " in s else "stop" if "stop" in s
                   else "install" if ("install" in s) else "start" if "start" in s else "?")
    return out


@unittest.skipUnless(HAVE_GIT, "git not installed")
class Fixture(unittest.TestCase):
    """app/ = the user's clone, dev/ = where releases come from, remote.git between them."""

    def setUp(self):
        self.dir = Path(scratch())
        self.remote = self.dir / "remote.git"
        g(self.dir, "init", "-q", "--bare", str(self.remote))
        g(self.remote, "symbolic-ref", "HEAD", "refs/heads/main")
        self.dev, self.app = self.dir / "dev", self.dir / "app"
        g(self.dir, "clone", "-q", str(self.remote), str(self.dev))
        g(self.dev, "checkout", "-q", "-b", "main")
        for n in ("app.py", "other.py", "service.py"):
            (self.dev / n).write_text(n + " v1\n", encoding="utf-8")
        g(self.dev, "add", ".")
        g(self.dev, "commit", "-q", "-m", "first version")
        g(self.dev, "push", "-q", "origin", "main")
        g(self.dir, "clone", "-q", str(self.remote), str(self.app))
        (self.app / "usage_config.json").write_text('{"lang": "en"}', encoding="utf-8")  # untracked: must survive
        (self.app / "notes.txt").write_text("mine\n", encoding="utf-8")                  # untracked
        self.data = self.app / "usage-data"
        self.data.mkdir()
        (self.data / "samples.csv").write_text("keep me\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def publish(self, **files):
        for n, t in (files or {"app.py": "app.py v2\n"}).items():
            (self.dev / n).write_text(t, encoding="utf-8")
        g(self.dev, "add", "-A")
        g(self.dev, "commit", "-q", "-m", "second version")
        g(self.dev, "push", "-q", "origin", "main")
        g(self.app, "fetch", "-q", "origin", "main")
        return g(self.dev, "rev-parse", "HEAD")

    def edit(self, name="app.py", text="my edit\n"):
        (self.app / name).write_text(text, encoding="utf-8")


class ServerSideListTests(Fixture):
    def test_files_come_from_git_not_from_anyone_else(self):
        self.publish()
        self.edit("app.py")                       # unstaged edit
        self.edit("other.py")                     # staged edit
        g(self.app, "add", "other.py")
        (self.app / "service.py").unlink()        # deleted tracked file
        r = self_update.check(self.app, fetch=False)
        self.assertEqual(r["state"], self_update.LOCAL_CHANGES)
        self.assertEqual(r["files"], ["app.py", "other.py", "service.py"])  # untracked notes.txt / usage-data / config are not in it
        self.assertEqual(r["files_total"], 3)
        self.assertTrue(r["can_discard"])
        self.assertEqual(r["blocked"], [])
        self.assertEqual(r["digest"], self_update.files_digest(["service.py", "app.py", "other.py"]))  # order does not matter
        self.assertRegex(r["digest"], r"^[0-9a-f]{16}$")

    def test_other_states_have_no_discard(self):
        self.publish()
        r = self_update.check(self.app, fetch=False)
        self.assertEqual(r["state"], self_update.BEHIND)
        for k in ("files", "can_discard", "digest"):
            self.assertNotIn(k, r)
        self.edit()
        commit(self.app, "mine.txt", "x\n", "local commit")   # now diverged, still with an edit
        r = self_update.check(self.app, fetch=False)
        self.assertEqual(r["state"], self_update.DIVERGED)
        self.assertNotIn("can_discard", r)

    def test_added_and_renamed_files_block_discard(self):
        self.publish()
        (self.app / "new.py").write_text("x\n", encoding="utf-8")
        g(self.app, "add", "new.py")                          # staged new file: not in HEAD, nothing to restore it from
        self.edit()
        r = self_update.check(self.app, fetch=False)
        self.assertEqual(r["state"], self_update.LOCAL_CHANGES)
        self.assertFalse(r["can_discard"])
        self.assertEqual(r["blocked"], ["new.py"])
        self.assertIn("app.py", r["files"])

    def test_digest_changes_with_the_list(self):
        self.publish()
        self.edit()
        a = self_update.check(self.app, fetch=False)["digest"]
        self.edit("other.py")
        b = self_update.check(self.app, fetch=False)["digest"]
        self.assertNotEqual(a, b)

    def test_discard_plan_limits(self):
        self.edit()
        many = [f"f{i}.py" for i in range(self_update.DISCARD_MAX_FILES + 1)]
        p = self_update.discard_plan(self.app, many)
        self.assertFalse(p["can_discard"])
        self.assertFalse(self_update.discard_plan(self.app, [])["can_discard"])


class PathSafetyTests(unittest.TestCase):
    def test_unsafe_names(self):
        ok = self_update._safe_name
        for good in ("app.py", "tests/test_update.py", "dir with space/a b.py", "é.py", "docs/media/x.png"):
            self.assertTrue(ok(good), good)
        for bad in ("", "/etc/passwd", "../x.py", "a/../../x", "a//b", "./a", ".git/config", "a/.git/x", "C:/x", "C:x",
                    ":(top)x", ":/x", "a\\b", "a*b", "a?b", "a[1]", "a\nb", "a\x00b", "a\x1b[31m", "bad\udcff.py", "x" * 300):
            self.assertFalse(ok(bad), repr(bad))

    def test_unsafe_names_are_blocked_not_restored(self):
        with mock.patch.object(self_update, "git_bytes", return_value=b"100644 blob abc\tok.py\x00"):
            p = self_update.discard_plan("/x", ["ok.py", "../evil", ":(glob)*"])
        self.assertFalse(p["can_discard"])
        self.assertEqual(sorted(p["blocked"]), ["../evil", ":(glob)*"])

    def test_links_and_submodules_are_blocked(self):
        out = b"100644 blob a\tok.py\x00120000 blob b\tlink\x00160000 commit c\tsub\x00"
        with mock.patch.object(self_update, "git_bytes", return_value=out):
            p = self_update.discard_plan("/x", ["ok.py", "link", "sub", "missing.py"])
        self.assertEqual(sorted(p["blocked"]), ["link", "missing.py", "sub"])

    def test_checkout_command_is_literal_and_ends_options(self):
        a = self_update.discard_argv("/app", ["a.py", "-rf", "b c.py"])
        self.assertEqual(a[:2], ["git", "--literal-pathspecs"])
        i = a.index("--")
        self.assertEqual(a[i - 2:i], ["checkout", "HEAD"])
        self.assertEqual(a[i + 1:], ["a.py", "-rf", "b c.py"])
        for bad in ("reset", "clean", "stash", "--hard", "--force", "-f"):
            self.assertNotIn(bad, a)


class ManualStepsTests(unittest.TestCase):
    def test_windows_sequence(self):
        s = self_update.manual_steps(["service.py", "start.ps1", "tests/test_start_open.py"], windows=True)
        self.assertEqual(s[0], r"powershell -ExecutionPolicy Bypass -File .\stop.ps1")
        self.assertEqual(s[1], "git checkout HEAD -- service.py start.ps1 tests/test_start_open.py")
        self.assertEqual(s[2], "git pull --ff-only")
        self.assertEqual(s[3], r"powershell -ExecutionPolicy Bypass -File .\install.ps1")
        self.assertEqual(s[4], r"powershell -ExecutionPolicy Bypass -File .\start.ps1")
        self.assertEqual(len(s), 5)

    def test_posix_sequence(self):
        s = self_update.manual_steps(["service.py", "start.ps1"], windows=False)
        self.assertEqual(s, ["python3 service.py stop", "git checkout HEAD -- service.py start.ps1", "git pull --ff-only",
                             "python3 -m pip install -r requirements.txt", "python3 service.py start"])

    def test_quoting(self):
        self.assertEqual(self_update.manual_steps(["my file.py", "it's.py"], windows=True)[1],
                         "git checkout HEAD -- 'my file.py' 'it''s.py'")
        self.assertEqual(self_update.manual_steps(["my file.py", "it's.py"], windows=False)[1],
                         "git checkout HEAD -- 'my file.py' 'it'\"'\"'s.py'")
        s = self_update.manual_steps(["a$(x).py", "b`c`.py"], windows=True)[1]
        self.assertEqual(s, "git checkout HEAD -- 'a$(x).py' 'b`c`.py'")  # single quotes: PowerShell does not expand anything

    def test_never_destructive_beyond_the_listed_files(self):
        for win in (True, False):
            joined = "\n".join(self_update.manual_steps(["a.py"], windows=win))
            for bad in ("reset", "clean", "stash", "--hard", "--force", "rm ", "Remove-Item", " . "):
                self.assertNotIn(bad, joined)


class UpdaterSequenceTests(Fixture):
    """run(discard=True) with the runner mocked: the order of the commands and what is (not) restored."""

    def run_updater(self, win, runner, **kw):
        with mock.patch.object(self_update, "use_windows_scripts", return_value=win):
            return self_update.run(self.app, self.data, delay=0, runner=runner, discard=True, **kw)

    def test_sequence_posix_and_windows(self):
        self.publish(**{"requirements.txt": "x\n"})
        self.edit()
        for win in (False, True):
            calls = []
            self.edit()
            g(self.app, "checkout", "-q", "main")

            def runner(argv, timeout, say, cwd):
                calls.append(argv)
                return self_update._run_step(argv, timeout, say, cwd) if "checkout" in argv else True  # only the restore is real
            self.run_updater(win, runner)
            self.assertEqual(names(calls)[:3], ["stop", "checkout", "pull"], (win, names(calls)))
            self.assertEqual(names(calls)[-1], "start")
            co = calls[1]
            self.assertEqual(co[co.index("--") + 1:], ["app.py"])  # only the file git reports as modified
            self.assertEqual(co[:2], ["git", "--literal-pathspecs"])
            self.assertIn("pull --ff-only origin main", " ".join(calls[2]))
            if win:
                self.assertIn("powershell", calls[0][0])
                self.assertIn("start.ps1", calls[-1][-2] if calls[-1][-1] == "-NoBrowser" else " ".join(calls[-1]))
            else:
                self.assertTrue(calls[0][1].endswith("service.py"))

    def test_really_restores_updates_and_keeps_everything_else(self):
        head = self.publish(**{"app.py": "app.py v2\n", "service.py": "service.py v2\n"})
        self.edit("app.py")
        self.edit("other.py")
        g(self.app, "add", "other.py")
        calls = []

        def runner(argv, timeout, say, cwd):
            calls.append(argv)
            return self_update._run_step(argv, timeout, say, cwd) if ("checkout" in argv or "pull" in argv) else True
        self.assertTrue(self.run_updater(False, runner))
        self.assertEqual(g(self.app, "rev-parse", "HEAD"), head)
        self.assertEqual((self.app / "app.py").read_text(encoding="utf-8"), "app.py v2\n")
        self.assertEqual((self.app / "other.py").read_text(encoding="utf-8"), "other.py v1\n")  # staged edit is gone too
        self.assertEqual(g(self.app, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertEqual((self.app / "usage_config.json").read_text(encoding="utf-8"), '{"lang": "en"}')
        self.assertEqual((self.app / "notes.txt").read_text(encoding="utf-8"), "mine\n")
        self.assertEqual((self.data / "samples.csv").read_text(encoding="utf-8"), "keep me\n")
        self.assertEqual(g(self.app, "stash", "list"), "")
        self.assertEqual(g(self.app, "rev-list", "--count", "origin/main..HEAD"), "0")
        log = (self.data / "update.log").read_text(encoding="utf-8")
        self.assertIn("discarding your edits to 2 program file(s): app.py, other.py", log)
        self.assertIn("git --literal-pathspecs", log)
        self.assertIn("updated ", log)
        self.assertTrue((self.data / "update_prev.json").exists())  # rollback still works after this update

    def test_files_edited_after_the_page_was_loaded_are_the_ones_restored(self):
        self.publish()
        self.edit("app.py")
        calls = []
        self.edit("other.py")  # a second file edited later: the updater recomputes, so it is included (and shown in the log)
        self.run_updater(False, lambda a, t, s, c: calls.append(a) or True)
        co = calls[1]
        self.assertEqual(co[co.index("--") + 1:], ["app.py", "other.py"])

    def test_restore_failure_still_starts_and_does_not_pull(self):
        self.publish()
        self.edit()
        calls = []

        def runner(argv, timeout, say, cwd):
            calls.append(argv)
            return "checkout" not in argv
        self.assertFalse(self.run_updater(False, runner))
        self.assertEqual(names(calls), ["stop", "checkout", "start"])
        self.assertEqual((self.app / "app.py").read_text(encoding="utf-8"), "my edit\n")  # nothing was lost by the failure
        self.assertIn("ERROR: restoring the files failed", (self.data / "update.log").read_text(encoding="utf-8"))

    def test_pull_failure_still_starts(self):
        self.publish()
        self.edit()
        calls = []

        def runner(argv, timeout, say, cwd):
            calls.append(argv)
            if "checkout" in argv:
                return self_update._run_step(argv, timeout, say, cwd)
            return "pull" not in argv
        self.assertFalse(self.run_updater(False, runner))
        self.assertEqual(names(calls), ["stop", "checkout", "pull", "start"])

    def test_nothing_is_restored_unless_state_is_local_changes(self):
        for setup in ("diverged", "wrong_branch", "clean", "uptodate"):
            with self.subTest(setup):
                shutil.rmtree(self.dir, ignore_errors=True)
                Fixture.setUp(self)
                if setup == "uptodate":
                    self.edit()
                else:
                    self.publish()
                if setup == "diverged":
                    commit(self.app, "mine.txt", "x\n", "local commit")
                    self.edit()
                elif setup == "wrong_branch":
                    g(self.app, "checkout", "-q", "-b", "other")
                    self.edit()
                calls = []
                self.run_updater(False, lambda a, t, s, c: calls.append(a) or True)
                self.assertNotIn("checkout", names(calls), setup)
                if setup in ("diverged", "wrong_branch", "uptodate"):
                    self.assertEqual((self.app / "app.py").read_text(encoding="utf-8"), "my edit\n" if setup != "clean" else "app.py v2\n")
                self.assertEqual(names(calls)[-1], "start")

    def test_blocked_files_are_never_restored(self):
        self.publish()
        (self.app / "new.py").write_text("x\n", encoding="utf-8")
        g(self.app, "add", "new.py")
        self.edit()
        calls = []
        self.run_updater(False, lambda a, t, s, c: calls.append(a) or True)
        self.assertNotIn("checkout", names(calls))
        self.assertIn("not discarding", (self.data / "update.log").read_text(encoding="utf-8"))

    def test_rollback_and_discard_cannot_be_combined(self):
        with self.assertRaises(SystemExit):
            self_update.main(["run", "--data-dir", str(self.data), "--repo", str(self.app), "--rollback", "--discard"])

    def test_spawn_passes_only_the_flag(self):
        seen = []
        with mock.patch.object(self_update, "_popen_detached", side_effect=lambda argv, cwd: seen.append(argv) or mock.Mock(wait=lambda timeout=None: 0, returncode=0)):
            self.assertTrue(self_update.spawn(self.app, self.data, None, wait_pid=1, python="py", discard=True))
        self.assertIn("--discard", seen[0])
        self.assertNotIn("--rollback", seen[0])
        self.assertEqual([a for a in seen[0] if a.endswith(".py") and "self_update" not in a], [])  # no file names travel to the updater


class DiscardWithLineEndingsTests(unittest.TestCase):
    """The reporter's case: start.ps1 is listed as modified because of line endings (CRLF blob, eol=crlf) and other files
    were really edited. Discard still ends in a normal update."""
    setUp = tu.LineEndingTests.setUp
    tearDown = tu.LineEndingTests.tearDown
    publish = tu.LineEndingTests.publish

    def test_discard_then_update(self):
        head = self.publish()
        (self.app / "app.py").write_text("my edit\n", encoding="utf-8")
        data = self.app / "usage-data"
        data.mkdir(exist_ok=True)
        pre = self_update.check(self.app)
        self.assertEqual((pre["state"], pre["files"]), (self_update.LOCAL_CHANGES, ["app.py"]))  # start.ps1 is not "your edit"

        def runner(argv, timeout, say, cwd):
            return self_update._run_step(argv, timeout, say, cwd) if ("checkout" in argv or "pull" in argv) else True
        with mock.patch.object(self_update, "use_windows_scripts", return_value=False):
            self.assertTrue(self_update.run(self.app, data, delay=0, runner=runner, discard=True))
        self.assertEqual(g(self.app, "rev-parse", "HEAD"), head)
        self.assertEqual((self.app / "app.py").read_text(encoding="utf-8"), "v2\n")
        self.assertEqual((self.app / "usage_config.json").read_text(encoding="utf-8"), '{"lang": "en"}')
        attrs = self.app / ".git" / "info" / "attributes"
        self.assertNotIn("self_update", attrs.read_text(encoding="utf-8") if attrs.exists() else "")


# ---------------------------------------------------------------- the served page and endpoint, in a scratch install
class ScratchServer(Fixture):
    """A real ``usage_history.py serve`` running from a scratch git clone of the program files, so the update endpoints
    see a repository we control. ``self_update.spawn`` is replaced (in the copy) by a stub that writes ``spawned.json``."""
    privacy = False

    def setUp(self):
        super().setUp()
        shutil.rmtree(self.app, ignore_errors=True)
        app = self.app
        app.mkdir()
        for p in Path(ROOT).iterdir():
            if p.is_file() and p.suffix in (".py", ".txt") or p.name in ("VERSION",):
                shutil.copy(p, app / p.name)
        shutil.copytree(Path(ROOT) / "themes", app / "themes")
        shutil.copy(Path(ROOT) / "LICENSE", app / "LICENSE")
        (app / "README.md").write_text("# scratch readme\n", encoding="utf-8")  # tracked files that are never imported: safe to edit
        with open(app / "self_update.py", "a", encoding="utf-8") as fh:
            fh.write('\n\ndef spawn(repo, data_dir, config=None, wait_pid=None, python=None, rollback=False, discard=False):\n'
                     '    Path(data_dir, "spawned.json").write_text(json.dumps({"discard": discard, "rollback": rollback}), encoding="utf-8")\n'
                     '    return True\n')
        g(app, "init", "-q", "-b", "main")
        g(app, "remote", "add", "origin", str(self.remote))
        g(app, "add", ".")
        g(app, "commit", "-q", "-m", "scratch program files")
        g(app, "push", "-q", "-f", "origin", "main")
        g(self.dev, "fetch", "-q", "origin")
        g(self.dev, "reset", "-q", "--hard", "origin/main")
        self.publish(**{"CHANGELOG.md": "# Changelog\n"})
        (app / "usage_config.json").write_text("{}", encoding="utf-8")
        self.data = Path(self.dir) / "data"
        self.data.mkdir()
        cfg = Path(self.dir) / "cfg.json"
        cfg.write_text(json.dumps({"pct_source": "manual", "tz": "UTC", "update_check": "off"}), encoding="utf-8")
        argv = ["serve", "--config", str(cfg), "--data-dir", str(self.data), "--port", "0"] + (["--privacy"] if self.privacy else [])
        env = dict(os.environ, MPLBACKEND="Agg", USAGE_NO_AUTO_UPDATE_CHECK="1")
        info_file = self.data / "history_server.json"
        self.proc = subprocess.Popen([sys.executable, str(app / "usage_history.py")] + argv, cwd=str(app), stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, env=env)
        t0 = time.time()
        while time.time() - t0 < 60 and not info_file.exists():
            time.sleep(0.2)
        self.info = json.loads(info_file.read_text(encoding="utf-8"))
        self.url = self.info["url"]
        for _ in range(100):
            if os.path.exists(self.info["token_file"]):
                break
            time.sleep(0.1)
        self.token = read_text(self.info["token_file"])
        self.h = {"X-Usage-Token": self.token, "Content-Type": "application/json"}

    def tearDown(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        super().tearDown()

    def post(self, path, obj=None, headers=None):
        code, body = request(self.url + path, "POST", self.h if headers is None else headers,
                             b"" if obj is None else json.dumps(obj).encode())
        return code, json.loads(body)

    def edit(self, name="README.md", text="my edit\n"):
        super().edit(name, text)

    def spawned(self):
        p = self.data / "spawned.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def check(self):
        code, j = self.post("api/update/check")
        self.assertEqual(code, 200, j)
        return j


class EndpointTests(ScratchServer):
    def test_check_result_carries_files_digest_and_manual_steps(self):
        self.edit("requirements.txt")
        self.edit("LICENSE")
        j = self.check()
        self.assertEqual(j["state"], "local_changes")
        self.assertEqual(j["files"], ["LICENSE", "requirements.txt"])
        self.assertTrue(j["can_discard"])
        self.assertEqual(j["digest"], self_update.files_digest(j["files"]))
        win = os.name == "nt"
        self.assertEqual(j["manual"]["windows"], win)
        self.assertEqual(j["manual"]["steps"], self_update.manual_steps(["LICENSE", "requirements.txt"], win))
        st = json.loads(request(self.url + "api/update/state")[1])["result"]  # the page reads this
        self.assertEqual(st["manual"], j["manual"])
        self.assertNotIn("usage_config.json", json.dumps(j))  # untracked files never appear

    def test_clean_behind_has_no_discard_fields(self):
        j = self.check()
        self.assertEqual(j["state"], "behind")
        for k in ("files", "can_discard", "digest", "manual"):
            self.assertNotIn(k, j)

    def test_guards_token_origin_and_body(self):
        p = "api/update/discard_apply"
        self.assertEqual(request(self.url + p)[0], 405)                                   # GET
        self.assertEqual(request(self.url + p, "POST", {}, b"")[0], 403)                  # no token
        self.assertEqual(request(self.url + p, "POST", {"X-Usage-Token": "wrong"}, b"")[0], 403)
        self.assertEqual(request(self.url + p, "POST", {"X-Usage-Token": self.token, "Origin": "http://attacker.example"}, b"{}")[0], 403)
        self.assertIn(request(self.url + p, "POST", {"X-Usage-Token": self.token, "Host": "attacker.example"}, b"{}")[0], (403, 421))
        self.assertEqual(self.post(p, {})[0], 400)                                        # digest required
        self.assertEqual(self.post(p, {"digest": 5})[0], 400)
        self.assertEqual(self.post(p, {"digest": "../../etc/passwd"})[0], 400)
        self.assertEqual(self.post(p, {"files": ["x.py"]})[0], 400)                       # client-supplied paths are not a thing
        self.assertEqual(request(self.url + p, "POST", self.h, b"not json")[0], 400)
        self.assertIsNone(self.spawned())

    def test_only_in_local_changes(self):
        p = "api/update/discard_apply"
        digest = "0" * 16
        code, j = self.post(p, {"digest": digest})            # clean, behind
        self.assertEqual((code, j["error"]), (409, "behind"))
        self.edit()
        commit(self.app, "mine.txt", "x\n", "local commit")   # diverged (and edited)
        self.edit()
        code, j = self.post(p, {"digest": digest})
        self.assertEqual((code, j["error"]), (409, "diverged"))
        self.assertIsNone(self.spawned())

    def test_wrong_branch_refused(self):
        g(self.app, "checkout", "-q", "-b", "other")
        self.edit()
        code, j = self.post("api/update/discard_apply", {"digest": "0" * 16})
        self.assertEqual((code, j["error"]), (409, "wrong_branch"))
        self.assertIsNone(self.spawned())

    def test_changed_list_is_refused_with_the_new_list(self):
        self.edit("requirements.txt")
        shown = self.check()
        self.edit("LICENSE")                                  # edited after the page showed its list
        code, j = self.post("api/update/discard_apply", {"digest": shown["digest"]})
        self.assertEqual((code, j["error"]), (409, "changed"))
        self.assertEqual(j["files"], ["LICENSE", "requirements.txt"])
        self.assertNotEqual(j["digest"], shown["digest"])
        self.assertIsNone(self.spawned())

    def test_blocked_files_are_refused(self):
        (self.app / "new.py").write_text("x\n", encoding="utf-8")
        g(self.app, "add", "new.py")
        self.edit()
        j = self.check()
        self.assertFalse(j["can_discard"])
        code, r = self.post("api/update/discard_apply", {"digest": j["digest"]})
        self.assertEqual((code, r["error"]), (409, "cannot_discard"))
        self.assertIsNone(self.spawned())

    def test_starts_the_updater_in_discard_mode_and_then_says_busy(self):
        self.edit("requirements.txt")
        j = self.check()
        code, r = self.post("api/update/discard_apply", {"digest": j["digest"]})
        self.assertEqual(code, 200, r)
        self.assertTrue(r["ok"])
        self.assertTrue(r["boot"])
        self.assertEqual(r["files"], 1)
        self.assertEqual(self.spawned(), {"discard": True, "rollback": False})
        self.assertTrue(json.loads(request(self.url + "api/status")[1])["updating"])
        for p, body in (("api/update/discard_apply", {"digest": j["digest"]}), ("api/update/apply", None), ("api/update/rollback", None)):
            code, r = self.post(p, body)
            self.assertEqual((code, r["error"]), (409, "busy"), p)
        self.assertEqual((self.app / "requirements.txt").read_text(encoding="utf-8"), "my edit\n")  # the endpoint itself restores nothing

    def test_busy_when_an_updater_lock_is_alive(self):
        self.edit()
        j = self.check()
        (self.data / "update.lock").write_text(str(os.getpid()), encoding="utf-8")  # a live pid other than the server's
        code, r = self.post("api/update/discard_apply", {"digest": j["digest"]})
        self.assertEqual((code, r["error"]), (409, "busy"))
        self.assertIsNone(self.spawned())

    def test_plain_update_endpoints_unchanged(self):
        self.edit()
        self.check()
        code, r = self.post("api/update/apply")
        self.assertEqual((code, r["error"]), (409, "local_changes"))  # apply never discards anything
        self.assertIsNone(self.spawned())


class PrivacyEndpointTests(ScratchServer):
    privacy = True

    def test_no_file_names_or_steps_but_button_still_works(self):
        self.edit("requirements.txt")
        j = self.check()
        text = json.dumps(j)
        self.assertNotIn("requirements.txt", text)
        for k in ("files", "manual", "blocked"):
            self.assertNotIn(k, j)
        self.assertEqual(j["state"], "local_changes")
        self.assertTrue(j["can_discard"])
        self.assertEqual(j["files_total"], 1)
        self.assertEqual(j["detail"], "")
        code, r = self.post("api/update/discard_apply", {"digest": j["digest"]})  # same protections, same behaviour
        self.assertEqual(code, 200, r)
        self.assertNotIn("requirements.txt", json.dumps(r))
        self.assertEqual(self.spawned(), {"discard": True, "rollback": False})

    def test_error_bodies_do_not_name_files(self):
        self.edit("requirements.txt")
        self.check()
        code, r = self.post("api/update/discard_apply", {"digest": "1" * 16})
        self.assertEqual((code, r["error"]), (409, "changed"))
        self.assertNotIn("requirements.txt", json.dumps(r))


# ---------------------------------------------------------------- strings and page
class StringTests(unittest.TestCase):
    def test_every_language_has_every_key(self):
        for lg in l10n.LANGS:
            self.assertTrue(set(NEW_KEYS) <= set(l10n.UPDATE[lg]), lg)            # real translations, not the English fallback
            for k in NEW_KEYS:
                self.assertTrue(l10n.UPDATE[lg][k].strip(), (lg, k))
                if k != "copy":
                    self.assertNotEqual(l10n.UPDATE[lg][k], usage_history.UPDATE_STR["en"][k], (lg, k))
        for lg in ("en", "zh-TW", "numeric") + tuple(l10n.LANGS):
            self.assertTrue(set(NEW_KEYS) <= set(usage_history.UPDATE_STR[lg]), lg)

    def test_placeholders_survive_translation(self):
        for lg in ("en", "zh-TW") + tuple(l10n.LANGS):
            S = usage_history.UPDATE_STR[lg]
            self.assertIn("{files}", S["discard_confirm"], lg)
            self.assertIn("{e}", S["discard_failed"], lg)
            self.assertIn("{n}", S["guide_more"], lg)
            for k in NEW_KEYS:  # no stray placeholders the page does not fill
                self.assertLessEqual(set(re.findall(r"\{(\w+)\}", S[k])), {"files", "e", "n"}, (lg, k))
        self.assertIn("{n}", usage_history.UPDATE_STR["numeric"]["discard_confirm"])

    def test_wording(self):
        self.assertEqual(usage_history.UPDATE_STR["en"]["discard"], "Discard changes and update")
        self.assertEqual(usage_history.UPDATE_STR["zh-TW"]["discard"], "捨棄修改並更新")
        for lg in ("en", "zh-TW") + tuple(l10n.LANGS):  # the warning names the checkout line and says it discards edits
            self.assertIn("git checkout", usage_history.UPDATE_STR[lg]["guide_warn"], lg)
        self.assertIn("discards your edits", usage_history.UPDATE_STR["en"]["guide_warn"])

    def test_privacy_strings_are_symbols_only(self):
        for k in NEW_KEYS:
            self.assertNotRegex(usage_history.UPDATE_STR["numeric"][k], r"(?i)grok|github|update|discard|copy|[a-z]{3,}|[\u4e00-\u9fff]", k)


class PageTests(unittest.TestCase):
    def render(self, *flags):
        d = scratch()
        try:
            data = os.path.join(d, "data")
            subprocess.run([sys.executable, os.path.join(ROOT, "usage_history.py"), "history", "--data-dir", data, "--tz", "UTC"] + list(flags),
                           cwd=ROOT, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=dict(os.environ, MPLBACKEND="Agg"))
            return Path(data, "history", "index.html").read_text(encoding="utf-8")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_zh_page(self):
        page = self.render("--lang", "zh-TW")
        self.assertIn('id="updforce"', page)
        self.assertIn(">捨棄修改並更新<", page)
        self.assertIn('id="uguide"', page)
        self.assertIn("/api/update/discard_apply", page)
        self.assertIn("手動更新的步驟", page)

    def test_privacy_page_has_no_words(self):
        page = self.render("--privacy")
        self.assertIn('id="updforce"', page)
        self.assertIn(">✎ ⇪<", page)
        self.assertNotIn("Discard changes", page)
        self.assertNotIn("How to update by hand", page)


# ---------------------------------------------------------------- the page script (UPDATE_JS) under node, fake DOM
HARNESS = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
function mk(tag) {
  const e = {tag, className: '', hidden: false, disabled: false, checked: false, children: [], _t: '', onclick: null, onchange: null, style: {}};
  Object.defineProperty(e, 'textContent', {get() { return this._t + this.children.map(c => c.textContent).join(''); },
    set(v) { this._t = String(v); this.children = []; }});
  e.appendChild = c => { e.children.push(c); return c; };
  e.select = () => {};
  return e;
}
const ids = {};
['updbtn','updgo','umsg','urow','updauto','updautol','updback','unotes','updforce','uguide'].forEach(i => { ids[i] = mk('x'); });
ids.urow.hidden = true; ids.updbtn.hidden = true; ids.updback.hidden = true; ids.updgo.hidden = true; ids.updforce.hidden = true;
ids.uguide.hidden = true; ids.unotes.hidden = true; ids.updautol.hidden = true;
ids.updstr = {textContent: JSON.stringify(input.S)};
const clip = [], posts = [], confirms = [];
global.document = {getElementById: i => ids[i], createElement: mk, body: mk('body'),
  querySelector: () => ({content: 'TOKEN'}), execCommand: () => true};
global.location = {protocol: 'http:', reload() {}};
Object.defineProperty(global, 'navigator', {value: {clipboard: {writeText: t => { clip.push(t); return Promise.resolve(); }}}, configurable: true});
global.setInterval = () => 0; global.setTimeout = (f) => 0;
global.confirm = m => { confirms.push(m); return input.confirm; };
global.fetch = (url, opt) => {
  if (opt && opt.method === 'POST') {
    posts.push([url, opt.body, opt.headers['X-Usage-Token']]);
    const r = (input.post || {})[url] || {ok: false, error: 'x'};
    return Promise.resolve({ok: true, json: () => Promise.resolve(r)});
  }
  if (url === '/api/status') return Promise.resolve({ok: true, json: () => Promise.resolve({ok: true, boot: 'b0'})});
  return Promise.resolve({ok: true, json: () => Promise.resolve({ok: true, auto: true, result: input.result, previous: null})});
};
eval(input.js);
const tick = () => new Promise(r => setImmediate(r));
function find(e, f, out) { out = out || []; if (f(e)) out.push(e); e.children.forEach(c => find(c, f, out)); return out; }
(async () => {
  await tick(); await tick();
  const g = ids.uguide;
  const res = {};
  const snap = () => ({go: ids.updgo.hidden, force: ids.updforce.hidden, guide: g.hidden, row: ids.urow.hidden, msg: ids.umsg.textContent,
    lines: find(g, e => e.tag === 'code').map(e => e.textContent), files: find(g, e => e.tag === 'li').map(e => e.textContent),
    text: g.textContent});
  res.initial = snap();
  if (input.click) {
    const copyBtns = find(g, e => (e.className || '').indexOf('ucopy') >= 0);
    if (copyBtns.length) { copyBtns[1].onclick(); await tick(); await tick(); res.clip = clip.slice(); res.copyLabel = copyBtns[1].textContent; }
    ids.updforce.onclick(); await tick(); await tick(); await tick();
    res.confirms = confirms; res.posts = posts; res.after = snap();
  }
  console.log(JSON.stringify(res));
})();
"""


@unittest.skipUnless(NODE, "node not installed")
class PageScriptTests(unittest.TestCase):
    FILES = ["service.py", "start.ps1", "tests/test_start_open.py"]

    def lc(self, windows=True, **kw):
        r = {"ok": True, "state": "local_changes", "can_update": False, "behind": 2, "latest": {"hash": "abc1234", "subject": "Fix"},
             "detail": "changed: " + ", ".join(self.FILES), "files": self.FILES, "files_total": 3, "can_discard": True,
             "digest": "0123456789abcdef", "blocked": [],
             "manual": {"windows": windows, "steps": self_update.manual_steps(self.FILES, windows)}}
        r.update(kw)
        return r

    def run_js(self, result, lang="en", click=False, confirm=True, post=None):
        S = dict(usage_history.UPDATE_STR[lang])
        S["privacy"] = lang == "numeric"
        payload = {"js": usage_history.UPDATE_JS, "S": S, "result": result, "click": click, "confirm": confirm, "post": post or {}}
        r = subprocess.run([NODE, "-e", HARNESS], input=json.dumps(payload), capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_guide_and_button_in_local_changes(self):
        for win in (True, False):
            r = self.run_js(self.lc(win))["initial"]
            self.assertFalse(r["force"])                      # the discard button is visible
            self.assertFalse(r["guide"])                      # so is the guide
            self.assertTrue(r["go"])                          # the plain Update button is not
            self.assertFalse(r["row"])
            self.assertEqual(r["lines"], self_update.manual_steps(self.FILES, win))
            self.assertEqual(r["files"], self.FILES)
            self.assertIn(usage_history.UPDATE_STR["en"]["guide_win" if win else "guide_posix"], r["text"])
            self.assertIn("discards your edits", r["text"])

    def test_zh_text(self):
        r = self.run_js(self.lc(True), lang="zh-TW")["initial"]
        self.assertIn("手動更新的步驟", r["text"])
        self.assertIn("開啟 PowerShell", r["text"])

    def test_other_states_show_neither(self):
        for st in ("behind", "diverged", "wrong_branch", "up_to_date", "fetch_failed", "not_git"):
            res = {"ok": True, "state": st, "behind": 1, "latest": {"hash": "a", "subject": "s"}, "detail": "", "can_update": st == "behind"}
            r = self.run_js(res)["initial"]
            self.assertTrue(r["force"], st)
            self.assertTrue(r["guide"], st)
            self.assertEqual(r["lines"], [], st)

    def test_state_changing_away_from_local_changes_hides_them(self):
        diverged_with_leftovers = dict(self.lc(), state="diverged")  # stale local_changes fields must not matter
        r = self.run_js(diverged_with_leftovers)["initial"]
        self.assertTrue(r["force"])
        self.assertTrue(r["guide"])

    def test_blocked_files_hide_button_keep_guide(self):
        r = self.run_js(self.lc(can_discard=False, blocked=["new.py"]))["initial"]
        self.assertTrue(r["force"])
        self.assertFalse(r["guide"])
        self.assertIn(usage_history.UPDATE_STR["en"]["discard_blocked"], r["msg"])

    def test_privacy_has_button_but_no_guide_or_names(self):
        res = self.lc()
        for k in ("files", "manual", "blocked"):
            res.pop(k)
        res.update(detail="", latest={"hash": "abc1234", "subject": ""})
        r = self.run_js(res, lang="numeric")["initial"]
        self.assertFalse(r["force"])
        self.assertTrue(r["guide"])
        self.assertNotIn("service.py", json.dumps(r))

    def test_copy_buttons_and_confirmation_lists_files(self):
        r = self.run_js(self.lc(True), click=True, confirm=True, post={"/api/update/discard_apply": {"ok": True, "boot": "b0"}})
        self.assertEqual(r["clip"], [self_update.manual_steps(self.FILES, True)[1]])    # the 2nd line's copy button copies exactly that line
        self.assertEqual(r["copyLabel"], "Copied")
        self.assertEqual(len(r["confirms"]), 1)
        for f in self.FILES:
            self.assertIn(f, r["confirms"][0])
        self.assertIn("discarding your edits", r["confirms"][0])
        self.assertEqual(len(r["posts"]), 1)
        url, body, tok = r["posts"][0]
        self.assertEqual(url, "/api/update/discard_apply")
        self.assertEqual(json.loads(body), {"digest": "0123456789abcdef"})              # a fingerprint only, never paths
        self.assertEqual(tok, "TOKEN")

    def test_cancel_sends_nothing(self):
        r = self.run_js(self.lc(), click=True, confirm=False)
        self.assertEqual(len(r["confirms"]), 1)
        self.assertEqual(r["posts"], [])

    def test_changed_list_is_shown_again(self):
        new = self.lc(files=self.FILES + ["a.py"], files_total=4, digest="f" * 16)
        new["manual"]["steps"] = self_update.manual_steps(new["files"], True)
        r = self.run_js(self.lc(), click=True, post={"/api/update/discard_apply": dict(new, ok=False, error="changed")})
        self.assertEqual(r["after"]["files"], self.FILES + ["a.py"])
        self.assertIn(usage_history.UPDATE_STR["en"]["discard_changed"], r["after"]["msg"])
        self.assertFalse(r["after"]["force"])

    def test_busy_and_failure_messages(self):
        r = self.run_js(self.lc(), click=True, post={"/api/update/discard_apply": {"ok": False, "error": "busy"}})
        self.assertEqual(r["after"]["msg"], usage_history.UPDATE_STR["en"]["busy"])
        r = self.run_js(self.lc(), click=True, post={"/api/update/discard_apply": {"ok": False, "error": "could not start the updater"}})
        self.assertIn("could not start the updater", r["after"]["msg"])

    def test_file_names_are_inserted_as_text(self):
        evil = ["<img src=x onerror=alert(1)>.py"]
        r = self.run_js(self.lc(files=evil, files_total=1, manual={"windows": False, "steps": ["git checkout HEAD -- <b>"]}))["initial"]
        self.assertEqual(r["files"], evil)           # textContent only: the fake DOM has no innerHTML at all, so any use would throw
        self.assertEqual(r["lines"], ["git checkout HEAD -- <b>"])
        self.assertNotIn("innerHTML", usage_history.UPDATE_JS)


if __name__ == "__main__":
    unittest.main()
