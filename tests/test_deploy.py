"""Running Cloner on a server for a team: shared library, any-address access, limits, health, restart handling."""
import http.client
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cloner  # noqa: E402
from tests.test_workspaces import Client, ServerCase  # noqa: E402


def raw(port, method, path, host=None, headers=None, body=None):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    h = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    c.request(method, path, data, h)
    r = c.getresponse()
    out = r.read()
    c.close()
    return r.status, r, out


class SharedLibrary(ServerCase):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(cloner, "SHARED", True)
        p.start()
        self.addCleanup(p.stop)

    def test_everybody_sees_the_same_sites_and_nobody_gets_a_cookie(self):
        a, b = Client(self.port), Client(self.port)
        _s, r, _b = a.request("GET", "/sites")
        self.assertIsNone(r.getheader("Set-Cookie"))
        self.make_site(cloner.SHARED_FOLDER, "team.com", {"index.html": "<p>hi</p>", "about.html": "x"})
        for who in (a, b):
            self.assertEqual([s["site"] for s in who.json("GET", "/sites")[1]["sites"]], ["team.com"])
        # a second person can preview, download and refresh what the first one cloned
        s, _r, body = b.request("GET", f"/view/{cloner.SHARED_FOLDER}/team.com/")
        self.assertEqual((s, body), (200, b"<p>hi</p>"))
        _s, _r, z = b.request("GET", "/download/team.com.zip")
        self.assertEqual(sorted(zipfile.ZipFile(io.BytesIO(z)).namelist()), ["about.html", "index.html"])
        self.assertEqual(b.json("GET", "/sites/info?site=team.com")[0], 200)

    def test_a_site_cloned_by_one_person_can_be_deleted_by_another(self):
        a, b = Client(self.port), Client(self.port)
        d = self.make_site(cloner.SHARED_FOLDER, "team.com")
        self.assertEqual(b.json("POST", "/sites/delete", {"site": "team.com"})[0], 200)
        self.assertFalse(os.path.exists(d))
        self.assertEqual(a.json("GET", "/sites")[1]["sites"], [])

    def test_jobs_are_shared_too_so_a_running_site_shows_as_busy_for_everyone(self):
        a, b = Client(self.port), Client(self.port)
        self.make_site(cloner.SHARED_FOLDER, "team.com")
        job = cloner.Cloner("https://team.com", render="never", root=os.path.join(self.data, cloner.SHARED_FOLDER),
                            owner=cloner.SHARED_FOLDER)
        jid = cloner.register_job(job)
        for who in (a, b):
            self.assertEqual(who.json("GET", "/sites")[1]["sites"][0]["busy"], "clone")
            self.assertEqual(who.json("GET", f"/status?id={jid}")[0], 200)
        job.finished = True
        self.assertIsNone(b.json("GET", "/sites")[1]["sites"][0]["busy"])

    def test_the_second_person_cloning_the_same_site_is_told_it_is_in_progress(self):
        a, b = Client(self.port), Client(self.port)
        with mock.patch.object(cloner, "run_job"):
            self.assertEqual(a.json("POST", "/clone", {"url": "http://same.test"})[0], 200)
            status, body = b.json("POST", "/clone", {"url": "http://same.test"})
        self.assertEqual(status, 409)
        self.assertIn("already being cloned", body["error"])

    def test_config_says_shared(self):
        self.assertEqual(Client(self.port).json("GET", "/config")[1]["shared"], True)


class NotShared(ServerCase):
    def test_config_and_busy_flag_in_the_normal_mode(self):
        a = self.client()
        self.assertEqual(a.json("GET", "/config")[1], {"shared": False, "cms_dev": False, "max_clones": 4, "max_builds": 2})
        self.make_site(a.folder, "a.com")
        self.assertIsNone(a.json("GET", "/sites")[1]["sites"][0]["busy"])


class AnyAddress(ServerCase):
    def test_an_unlisted_address_is_refused_with_a_hint_and_allowed_with_a_star(self):
        status, _r, body = raw(self.port, "GET", "/sites", host="10.9.8.7:8000")
        self.assertEqual(status, 403)
        self.assertIn("CLONER_ALLOWED_HOSTS", json.loads(body)["error"])
        with mock.patch.object(cloner, "ANY_HOST", True):
            self.assertEqual(raw(self.port, "GET", "/sites", host="10.9.8.7:8000")[0], 200)
            self.assertEqual(raw(self.port, "GET", "/sites", host="cloner.internal")[0], 200)

    def test_with_a_star_a_page_may_call_the_server_from_its_own_address_only(self):
        with mock.patch.object(cloner, "ANY_HOST", True):
            ok = raw(self.port, "POST", "/clone", host="10.9.8.7:8000", headers={"Origin": "http://10.9.8.7:8000"},
                     body={"url": ""})
            self.assertEqual(ok[0], 400)          # got past the origin check, then failed on the empty address
            bad = raw(self.port, "POST", "/clone", host="10.9.8.7:8000", headers={"Origin": "http://evil.example"},
                      body={"url": "http://a.test"})
            self.assertEqual(bad[0], 403)
            self.assertEqual(json.loads(bad[2])["error"], "Forbidden origin")

    def test_a_request_without_a_host_header_is_never_accepted(self):
        with mock.patch.object(cloner, "ANY_HOST", True):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            c.putrequest("GET", "/sites", skip_host=True)
            c.endheaders()
            self.assertEqual(c.getresponse().status, 403)


class Health(ServerCase):
    def test_health_needs_no_host_or_cookie_and_reports_the_running_count(self):
        status, r, body = raw(self.port, "GET", "/health", host="whatever.internal")
        self.assertEqual((status, json.loads(body)), (200, {"ok": True, "running": 0}))
        self.assertIsNone(r.getheader("Set-Cookie"))
        job = cloner.Cloner("https://a.com", render="never", root=os.path.join(self.data, "x" * 32), owner="o")
        cloner.register_job(job)
        self.assertEqual(json.loads(raw(self.port, "GET", "/health")[2])["running"], 1)

    def test_health_fails_when_the_data_folder_is_not_usable(self):
        with mock.patch.object(cloner, "OUT_DIR", os.path.join(self.data, "missing")):
            status, _r, body = raw(self.port, "GET", "/health")
        self.assertEqual((status, json.loads(body)["ok"]), (503, False))


class Limits(ServerCase):
    def clone(self, who, url):
        with mock.patch.object(cloner, "run_job"):
            return who.json("POST", "/clone", {"url": url})

    def test_the_server_wide_clone_limit(self):
        a, b = self.client(), self.client()
        with mock.patch.object(cloner, "MAX_CLONES", 2), mock.patch.object(cloner, "MAX_PER_USER", 0):
            self.assertEqual(self.clone(a, "http://one.test")[0], 200)
            self.assertEqual(self.clone(b, "http://two.test")[0], 200)
            status, body = self.clone(a, "http://three.test")
        self.assertEqual(status, 429)
        self.assertIn("limit", body["error"])

    def test_finished_clones_free_their_slot(self):
        a = self.client()
        with mock.patch.object(cloner, "MAX_CLONES", 1), mock.patch.object(cloner, "MAX_PER_USER", 0):
            _s, first = self.clone(a, "http://one.test")
            self.assertEqual(self.clone(a, "http://two.test")[0], 429)
            cloner.JOBS[first["id"]].finished = True
            self.assertEqual(self.clone(a, "http://two.test")[0], 200)

    def test_the_per_person_limit_does_not_block_other_people_and_is_off_in_shared_mode(self):
        a, b = self.client(), self.client()
        with mock.patch.object(cloner, "MAX_CLONES", 10), mock.patch.object(cloner, "MAX_PER_USER", 1):
            self.assertEqual(self.clone(a, "http://one.test")[0], 200)
            status, body = self.clone(a, "http://two.test")
            self.assertEqual(status, 429)
            self.assertIn("You already have 1", body["error"])
            self.assertEqual(self.clone(b, "http://three.test")[0], 200)
        cloner.JOBS.clear()
        with mock.patch.object(cloner, "MAX_CLONES", 10), mock.patch.object(cloner, "MAX_PER_USER", 1), \
                mock.patch.object(cloner, "SHARED", True):
            c, d = Client(self.port), Client(self.port)
            self.assertEqual(self.clone(c, "http://one.test")[0], 200)
            self.assertEqual(self.clone(d, "http://two.test")[0], 200)

    def test_zero_means_no_limit(self):
        a = self.client()
        with mock.patch.object(cloner, "MAX_CLONES", 0), mock.patch.object(cloner, "MAX_PER_USER", 0):
            for i in range(6):
                self.assertEqual(self.clone(a, f"http://s{i}.test")[0], 200)

    def test_the_build_and_dev_server_limits(self):
        a = self.client()
        for name in ("a.com", "b.com", "c.com"):
            self.make_site(a.folder, name)
        build = lambda site, **kw: a.json("POST", "/payload", {"site": site, "db_url": "postgres://u:p@localhost/db", **kw})
        with mock.patch.object(cloner, "run_payload_job"), mock.patch.object(cloner, "MAX_BUILDS", 2):
            self.assertEqual(build("a.com")[0], 200)
            self.assertEqual(build("b.com")[0], 200)
            status, body = build("c.com")
            self.assertEqual(status, 429)
            self.assertIn("CMS projects", body["error"])
        cloner.JOBS.clear()
        alive = mock.Mock()
        alive.poll.return_value = None
        with mock.patch.object(cloner, "run_payload_job"), mock.patch.object(cloner, "MAX_DEV_SERVERS", 1), \
                mock.patch.object(cloner, "CMS_DEV", True), \
                mock.patch.dict(cloner.DEV_SERVERS, {("someone", "x.com"): (alive, 3001)}, clear=True):
            status, body = build("a.com", start=True)
            self.assertEqual(status, 429)
            self.assertIn("dev servers", body["error"])
            self.assertEqual(build("a.com", start=False)[0], 200)       # not starting a server is fine
            own = mock.Mock()
            own.poll.return_value = None
            cloner.DEV_SERVERS[(a.folder, "b.com")] = (own, 3002)       # restarting your own server does not count twice
        cloner.JOBS.clear()
        with mock.patch.object(cloner, "run_payload_job"), mock.patch.object(cloner, "MAX_DEV_SERVERS", 2), \
                mock.patch.object(cloner, "CMS_DEV", True), \
                mock.patch.dict(cloner.DEV_SERVERS, {("someone", "x.com"): (alive, 3001), (a.folder, "b.com"): (own, 3002)}, clear=True):
            self.assertEqual(build("b.com", start=True)[0], 200)


class ServerWithoutCmsDevServers(ServerCase):
    def test_only_the_project_is_generated(self):
        a = self.client()
        self.make_site(a.folder, "a.com")
        with mock.patch.object(cloner, "run_payload_job"), mock.patch.object(cloner, "CMS_DEV", False):
            status, body = a.json("POST", "/payload", {"site": "a.com", "install": True, "seed": True, "start": True})
        job = cloner.JOBS[body["id"]]
        self.assertEqual((status, job.install, job.seed, job.start), (200, False, False, False))

    def test_by_default_nothing_runs_on_the_server(self):
        self.assertFalse(cloner.CMS_DEV)
        a = self.client()
        self.make_site(a.folder, "a.com")
        with mock.patch.object(cloner, "run_payload_job"):
            _s, body = a.json("POST", "/payload", {"site": "a.com", "install": True, "seed": True, "start": True})
        job = cloner.JOBS[body["id"]]
        self.assertEqual((job.install, job.seed, job.start), (False, False, False))

    def test_with_the_setting_turned_on_the_options_are_honoured(self):
        a = self.client()
        self.make_site(a.folder, "a.com")
        with mock.patch.object(cloner, "run_payload_job"), mock.patch.object(cloner, "CMS_DEV", True):
            _s, body = a.json("POST", "/payload", {"site": "a.com", "db_url": "postgres://u:p@localhost/db",
                                                   "install": True, "seed": False, "start": True})
        job = cloner.JOBS[body["id"]]
        self.assertEqual((job.install, job.seed, job.start), (True, False, True))

    def test_config_tells_the_page(self):
        with mock.patch.object(cloner, "CMS_DEV", False):
            self.assertFalse(self.client().json("GET", "/config")[1]["cms_dev"])


class Restart(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(cloner, "OUT_DIR", self.tmp.name)
        p.start()
        self.addCleanup(p.stop)

    def meta(self, *parts, status):
        d = os.path.join(self.tmp.name, *parts)
        os.makedirs(d, exist_ok=True)
        cloner.write_json(os.path.join(d, "meta.json"), {"url": "https://x.test/", "status": status, "pages": 3})
        return os.path.join(d, "meta.json")

    def test_clones_that_were_running_when_the_server_stopped_are_marked(self):
        inside = self.meta("a" * 32, "x.com", status="running")
        legacy = self.meta("old.com", status="running")
        done = self.meta("a" * 32, "done.com", status="done")
        cancelled = self.meta("b" * 32, "c.com", status="cancelled")
        os.makedirs(os.path.join(self.tmp.name, "a" * 32, "x.com", "assets"))
        os.makedirs(os.path.join(self.tmp.name, "a" * 32, "no-meta.com"))        # an old clone without meta.json
        self.assertEqual(cloner.mark_interrupted(), 2)
        self.assertEqual(cloner.read_json(inside)["status"], "interrupted")
        self.assertEqual(cloner.read_json(legacy)["status"], "interrupted")
        self.assertRegex(cloner.read_json(inside)["finished_at"], r"^\d{4}-")
        self.assertEqual(cloner.read_json(inside)["pages"], 3)                   # the rest of meta.json is kept
        self.assertEqual(cloner.read_json(done)["status"], "done")
        self.assertEqual(cloner.read_json(cancelled)["status"], "cancelled")
        self.assertEqual(cloner.mark_interrupted(), 0)                           # nothing left to mark

    def test_a_missing_data_folder_is_not_an_error(self):
        with mock.patch.object(cloner, "OUT_DIR", os.path.join(self.tmp.name, "nope")):
            self.assertEqual(cloner.mark_interrupted(), 0)

    def test_the_status_reaches_the_library(self):
        self.meta("a" * 32, "x.com", status="running")
        open(os.path.join(self.tmp.name, "a" * 32, "x.com", "index.html"), "w").close()
        cloner.mark_interrupted()
        site = cloner.list_sites(os.path.join(self.tmp.name, "a" * 32), "a" * 32)[0]
        self.assertEqual(site["status"], "interrupted")


class Logging(ServerCase):
    def test_requests_are_logged_but_constant_polling_is_not(self):
        client = self.client()
        with self.assertLogs("cloner.access", level="INFO") as logs:
            client.request("GET", "/")
        self.assertTrue(any("GET / " in line for line in logs.output))
        for path in ("/sites", "/jobs", "/config", "/status?id=x"):
            with self.assertNoLogs("cloner.access", level="INFO"):
                client.request("GET", path)

    def test_a_clone_is_logged_without_credentials(self):
        a = self.client()
        with mock.patch.object(cloner, "run_job"), self.assertLogs("cloner", level="INFO") as logs:
            a.json("POST", "/clone", {"url": "https://bob:hunter2@secret.test/p?q=1", "cookie": "sid=TOPSECRET",
                                      "headers": "Authorization: Bearer TOPSECRET"})
        text = "\n".join(logs.output)
        self.assertIn("clone started site=secret.test", text)
        self.assertIn("login=True", text)
        for secret in ("hunter2", "bob:", "TOPSECRET"):
            self.assertNotIn(secret, text)

    def test_log_url(self):
        self.assertEqual(cloner.log_url("https://u:p@a.test:8443/x?y=1#f"), "https://a.test:8443/x?y=1")
        self.assertEqual(cloner.log_url("https://a.test/"), "https://a.test/")

    def test_finishing_a_clone_is_logged(self):
        job = cloner.Cloner("https://a.com", render="never", root=self.data, owner="o")
        job.run = mock.Mock(side_effect=RuntimeError("boom"))
        with self.assertLogs("cloner", level="INFO") as logs:
            cloner.run_job(job)
        text = "\n".join(logs.output)
        self.assertIn("clone failed site=a.com: boom", text)
        self.assertIn("clone finished site=a.com", text)
        self.assertTrue(job.finished and job.error == "boom")


if __name__ == "__main__":
    unittest.main()
