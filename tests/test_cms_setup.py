"""The CMS download: PostgreSQL only, and the setup.mjs script that turns the ZIP into a running CMS."""
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import cloner  # noqa: E402
import payload_gen  # noqa: E402
from tests.test_workspaces import ServerCase  # noqa: E402

SETUP = os.path.join(ROOT, "templates", "payload-blank", "setup.mjs")
NODE = shutil.which("node")
PG_URL = "postgres://app:s3cret@db.internal:5432/shop"


class Generator(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        site = os.path.join(self.tmp.name, "a.com")
        os.makedirs(os.path.join(site, "assets"))
        with open(os.path.join(site, "index.html"), "w", encoding="utf-8") as f:
            f.write("<html><head><title>T</title></head><body><header>h</header><main><p>hello</p></main><footer>f</footer></body></html>")
        self.root = self.tmp.name

    def generate(self, db="postgres", url=PG_URL):
        return payload_gen.generate_project("a.com", db, url, lambda *_: None, root=self.root)

    def read(self, proj, *parts):
        with open(os.path.join(proj, *parts), encoding="utf-8") as f:
            return f.read()

    def test_postgres_is_the_only_database(self):
        self.assertEqual(list(payload_gen.DB), ["postgres"])
        for other in ("sqlite", "mongodb", "mysql", ""):
            with self.assertRaises(RuntimeError) as ctx:
                self.generate(db=other)
            self.assertIn("Only PostgreSQL", str(ctx.exception))

    def test_the_project_uses_the_postgres_adapter_and_nothing_else(self):
        proj = self.generate()
        pkg = json.loads(self.read(proj, "package.json"))
        self.assertEqual([d for d in pkg["dependencies"] if d.startswith("@payloadcms/db-")], ["@payloadcms/db-postgres"])
        self.assertEqual(pkg["scripts"]["setup"], "node setup.mjs")
        config = self.read(proj, "src", "payload.config.ts")
        self.assertIn("postgresAdapter", config)
        self.assertNotIn("sqlite", config.lower())
        self.assertNotIn("mongoose", config)

    def test_setup_script_and_quick_start_are_in_the_project(self):
        proj = self.generate()
        self.assertTrue(os.path.isfile(os.path.join(proj, "setup.mjs")))
        with open(SETUP, encoding="utf-8") as a, open(os.path.join(proj, "setup.mjs"), encoding="utf-8") as b:
            self.assertEqual(a.read(), b.read())
        readme = self.read(proj, "README.md")
        for needle in ("node setup.mjs", "Node.js 22", "PostgreSQL", "--database-url", "%40", "a.com"):
            self.assertIn(needle, readme)
        self.assertNotIn("%%", readme)               # the format escapes were resolved
        self.assertNotIn("SQLite", readme)

    def test_long_page_sections_fit_in_the_text_limit_payload_applies(self):
        """Payload rejects any text field over 40000 characters unless the config raises the limit. A real site has
        sections far longer than that (93,795 characters in one), and the seed failed with "Template is invalid"."""
        site = os.path.join(self.root, "a.com")
        with open(os.path.join(site, "index.html"), "w", encoding="utf-8") as f:
            f.write("<html><head><title>T</title></head><body><header>h</header><main><section>" + "<p>word</p>" * 9000
                    + "</section><section><p>short</p></section></main><footer>f</footer></body></html>")
        proj = self.generate()
        data = json.loads(self.read(proj, "src", "seed", "seed-data.json"))
        longest = max(len(b["template"]) for p in data["pages"] for b in p["layout"])
        self.assertGreater(longest, 40000, "the fixture must be longer than Payload's default limit")
        config = self.read(proj, "src", "payload.config.ts")
        m = re.search(r"defaultMaxTextLength:\s*([\d_]+)", config)
        self.assertIsNotNone(m, "the generated config does not raise Payload's text limit")
        limit = int(m.group(1).replace("_", ""))
        self.assertGreater(limit, 40000)
        self.assertGreater(limit, longest * 10)                                   # plenty of room, not just enough

    def test_env_is_written_only_when_the_server_will_run_the_cms(self):
        proj = self.generate(url=PG_URL)
        env = self.read(proj, ".env")
        self.assertIn('DATABASE_URL="postgres://app:s3cret@db.internal:5432/shop"', env)
        secret = [l for l in env.splitlines() if l.startswith("PAYLOAD_SECRET=")][0]
        self.assertEqual([l for l in self.read(self.generate(url=PG_URL), ".env").splitlines() if l.startswith("PAYLOAD_SECRET=")][0], secret)
        shutil.rmtree(proj)
        proj = self.generate(url="")
        self.assertFalse(os.path.exists(os.path.join(proj, ".env")))     # nothing for the ZIP to leak

    def test_zip_has_the_script_and_a_documented_empty_env_example(self):
        proj = self.generate(url="")
        files, extra = cloner.zip_entries(os.path.dirname(proj), "cms")
        names = [arc for _p, arc in files]
        self.assertIn("setup.mjs", names)
        self.assertIn("seed-data.json", [os.path.basename(n) for n in names])
        self.assertNotIn(".env", names)
        example = dict(extra)[".env.example"].decode()
        self.assertEqual(example, cloner.ENV_EXAMPLE)
        self.assertIn("node setup.mjs", example)
        self.assertRegex(example, r"(?m)^DATABASE_URL=$")
        self.assertRegex(example, r"(?m)^PAYLOAD_SECRET=$")
        self.assertNotIn("sqlite", example.lower())


class ServerRules(ServerCase):
    def build(self, client, **body):
        with mock.patch.object(cloner, "run_payload_job"):
            return client.json("POST", "/payload", {"site": "a.com", **body})

    def setUp(self):
        super().setUp()
        self.a = self.client()
        self.make_site(self.a.folder, "a.com")

    def test_other_databases_are_refused_with_a_clear_message(self):
        for db in ("sqlite", "mongodb", "mysql"):
            status, body = self.build(self.a, db=db, db_url="x://y")
            self.assertEqual(status, 400, db)
            self.assertIn("Only PostgreSQL", body["error"])

    def test_the_database_defaults_to_postgres_and_needs_a_url_when_the_server_runs_the_cms(self):
        with mock.patch.object(cloner, "CMS_DEV", True):
            status, body = self.build(self.a)
        self.assertEqual(status, 400)
        self.assertIn("PostgreSQL connection URL", body["error"])
        with mock.patch.object(cloner, "CMS_DEV", True):
            status, body = self.build(self.a, db_url=PG_URL)
        self.assertEqual(status, 200)
        self.assertEqual(cloner.JOBS[body["id"]].db, "postgres")

    def test_the_url_must_look_like_a_postgres_url(self):
        with mock.patch.object(cloner, "CMS_DEV", True):
            for bad in ("mongodb://x/y", "file:./payload.db", "localhost:5432", "postgres//x", "postgres://x\nDROP"):
                self.assertEqual(self.build(self.a, db_url=bad)[0], 400, repr(bad))
            for good in ("postgres://u@h/db", "postgresql://u:p@h:5433/db?sslmode=require", "POSTGRES://u@h/d"):
                cloner.JOBS.clear()
                self.assertEqual(self.build(self.a, db_url=good)[0], 200, good)

    def test_by_default_no_url_is_needed_and_any_url_sent_is_discarded(self):
        self.assertFalse(cloner.CMS_DEV)                              # zip-only is the default
        status, body = self.build(self.a)
        self.assertEqual(status, 200)
        cloner.JOBS.clear()
        status, body = self.build(self.a, db_url="postgres://u:topsecret@h/db")
        job = cloner.JOBS[body["id"]]
        self.assertEqual((status, job.db_url), (200, ""))          # a password is never kept on the server

    def test_the_setting_reads_the_environment_and_defaults_to_off(self):
        code = "import sys; sys.path.insert(0, sys.argv[1]); import cloner; print(cloner.CMS_DEV)"
        def value(**env):
            clean = {k: v for k, v in os.environ.items() if k != "CLONER_CMS_DEV"}
            r = subprocess.run([sys.executable, "-c", code, ROOT], capture_output=True, text=True, env={**clean, **env})
            return r.stdout.strip()
        self.assertEqual(value(), "False")
        self.assertEqual([value(CLONER_CMS_DEV=v) for v in ("0", "", "no", "1", "true", "YES", "on")],
                         ["False", "False", "False", "True", "True", "True", "True"])

    def test_the_page_has_no_database_choice_left(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as f:
            page = f.read()
        for gone in ("SQLite", "MongoDB", 'id="pDb"'):
            self.assertNotIn(gone, page)
        self.assertIn("PostgreSQL connection URL", page)
        self.assertIn("node setup.mjs", page)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@unittest.skipUnless(NODE, "Node.js is not installed")
class SetupLogic(unittest.TestCase):
    """The pure functions of setup.mjs, run by Node."""

    def js(self, body):
        code = ("const m = await import(process.env.SETUP_URL);\n" + body)
        env = dict(os.environ, SETUP_URL="file:///" + SETUP.replace("\\", "/"))
        r = subprocess.run([NODE, "--input-type=module", "-e", code], capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_parse_args(self):
        out = self.js("""
          const t = (a) => { try { return m.parseArgs(a) } catch (e) { return { error: e.message } } }
          console.log(JSON.stringify([t([]), t(['--no-start', '--port', '3100']), t(['--database-url=postgres://a/b']),
            t(['--database-url', 'postgres://a/b']), t(['--port', '80']), t(['--port']), t(['--nope']), t(['-h'])]))""")
        self.assertEqual(out[0], {"databaseUrl": None, "port": 3000, "start": True, "help": False})
        self.assertEqual((out[1]["start"], out[1]["port"]), (False, 3100))
        self.assertEqual(out[2]["databaseUrl"], "postgres://a/b")
        self.assertEqual(out[3]["databaseUrl"], "postgres://a/b")
        self.assertIn("1024 to 65535", out[4]["error"])
        self.assertIn("needs a value", out[5]["error"])
        self.assertIn("Unknown option --nope", out[6]["error"])
        self.assertTrue(out[7]["help"])

    def test_node_version_check(self):
        out = self.js("console.log(JSON.stringify(['20.11.1', '21.9.0', '22.0.0', '24.1.0', 'garbage', ''].map(v => m.checkNode(v).ok)))")
        self.assertEqual(out, [False, False, True, True, False, False])
        msg = self.js("console.log(JSON.stringify(m.checkNode('18.0.0').message))")
        self.assertIn("22 or newer", msg)
        self.assertIn("nodejs.org", msg)

    def test_parse_postgres_url(self):
        out = self.js("""
          const t = (u) => { try { return m.parsePostgresUrl(u) } catch (e) { return { error: e.message } } }
          console.log(JSON.stringify([
            t('postgres://app:pw@db.internal:5433/shop'), t('postgresql://u@h/d'), t('postgres://u:p%40ss%23%2F@h/d'),
            t('postgres://u:p@ss@h/d'), t('postgres://u:p@[::1]:5432/d?sslmode=require'),
            t('mysql://u@h/d'), t(''), t('postgres://u@h'), t('postgres://u:p%ZZ@h/d'), t('postgres://u@/d'), t(null)]))""")
        self.assertEqual(out[0], {"host": "db.internal", "port": 5433, "user": "app", "password": "pw", "database": "shop", "query": ""})
        self.assertEqual((out[1]["port"], out[1]["password"], out[1]["database"]), (5432, "", "d"))
        self.assertEqual(out[2]["password"], "p@ss#/")
        self.assertEqual(out[3]["password"], "p@ss")                      # an unescaped @ in the password still works
        self.assertEqual((out[4]["host"], out[4]["query"]), ("::1", "sslmode=require"))
        self.assertIn("postgres://", out[5]["error"])
        self.assertIn("empty", out[6]["error"])
        self.assertIn("no database name", out[7]["error"])
        self.assertIn("% sequence", out[8]["error"])
        self.assertIn("no host", out[9]["error"])
        self.assertIn("empty", out[10]["error"])

    def test_build_and_parse_round_trip_with_awkward_passwords(self):
        out = self.js("""
          const pw = ['p@ss', 'a/b#c?d', 'sp ace', 'q"uo\\'te', 'back\\\\slash', 'dollar$1', '100%', 'üñí', 'a:b', '']
          const res = pw.map(p => { const c = { host: 'db.internal', port: 5432, user: 'us er', password: p, database: 'my db', query: '' }
            const url = m.buildPostgresUrl(c); const back = m.parsePostgresUrl(url)
            return { url, same: back.password === p && back.user === 'us er' && back.database === 'my db' && back.host === 'db.internal',
                     envOk: (() => { try { m.envQuote(url); return true } catch { return false } })() } })
          console.log(JSON.stringify(res))""")
        for r in out:
            self.assertTrue(r["same"], r)
            self.assertTrue(r["envOk"], r)                                   # always storable in .env
            self.assertNotRegex(r["url"].split("://", 1)[1].split("@", 1)[0], r"[\"'$#?/ ]")
        v6 = self.js("console.log(JSON.stringify(m.buildPostgresUrl({ host: '::1', database: 'd' })))")
        self.assertEqual(v6, "postgres://[::1]:5432/d")

    def test_redaction_never_shows_the_password(self):
        out = self.js("console.log(JSON.stringify([m.redactUrl('postgres://u:hunter2@h:5432/d?x=1'), m.redactUrl('postgresql://u:a%40b@h/d'), m.redactUrl('postgres://u@h/d')]))")
        self.assertEqual(out, ["postgres://u:***@h:5432/d?x=1", "postgresql://u:***@h/d", "postgres://u@h/d"])

    def test_default_database_names(self):
        out = self.js("console.log(JSON.stringify(['www-du-ac-in-cms', 'Example.COM', '9lives', '', '---', 'a'.repeat(80)].map(m.defaultDatabaseName)))")
        self.assertEqual(out[:5], ["www_du_ac_in_cms", "example_com", "cms_9lives", "cms", "cms"])
        self.assertLessEqual(len(out[5]), 40)

    def test_env_editing_keeps_everything_else(self):
        out = self.js("""
          const before = '# my notes\\nOTHER=keep me\\nDATABASE_URL="old"\\nPAYLOAD_SECRET=oldsecret\\n'
          const a = m.updateEnv(before, { DATABASE_URL: 'postgres://u:p@h:5432/d', PAYLOAD_SECRET: 'abc' })
          const crlf = m.updateEnv('A=1\\r\\nDATABASE_URL=x\\r\\n', { DATABASE_URL: 'new' })
          console.log(JSON.stringify({ a, twice: m.updateEnv(a, { DATABASE_URL: 'postgres://u:p@h:5432/d', PAYLOAD_SECRET: 'abc' }) === a,
            empty: m.updateEnv('', { K: 'v' }), nonl: m.updateEnv('X=1', { K: 'v' }), crlf,
            read: [m.readEnvValue(a, 'DATABASE_URL'), m.readEnvValue("S='single'", 'S'), m.readEnvValue('S=plain  \\r\\n', 'S'), m.readEnvValue(a, 'MISSING')],
            bad: ['has"quote', 'back\\\\slash', 'dollar$x', 'line\\nbreak', 'tick`'].map(v => { try { m.envQuote(v); return 'ok' } catch (e) { return 'rejected' } }) }))""")
        self.assertEqual(out["a"], '# my notes\nOTHER=keep me\nDATABASE_URL="postgres://u:p@h:5432/d"\nPAYLOAD_SECRET="abc"\n')
        self.assertTrue(out["twice"])
        self.assertEqual(out["empty"], 'K="v"\n')
        self.assertEqual(out["nonl"], 'X=1\nK="v"\n')
        self.assertEqual(out["crlf"], 'A=1\r\nDATABASE_URL="new"\r\n')
        self.assertEqual(out["read"], ["postgres://u:p@h:5432/d", "single", "plain", ""])
        self.assertEqual(out["bad"], ["rejected"] * 5)

    def test_writing_env_keeps_the_secret_and_other_lines_on_a_rerun(self):
        with tempfile.TemporaryDirectory() as d:
            env = os.path.join(d, ".env").replace("\\", "/")
            out = self.js(f"""
              import fs from 'node:fs'
              const p = '{env}'
              const first = m.writeEnv(p, 'postgres://u:p@h:5432/one')
              const firstText = fs.readFileSync(p, 'utf8')
              fs.appendFileSync(p, '# my own note\\nOTHER="keep"\\n')
              const second = m.writeEnv(p, 'postgres://u:p@h:5432/two')
              const secondText = fs.readFileSync(p, 'utf8')
              fs.rmSync(p)
              const third = m.writeEnv(p, 'postgres://u:p@h:5432/one')
              console.log(JSON.stringify({{ first, second, third, firstText, secondText, mode: (fs.statSync(p).mode & 0o777).toString(8) }}))""")
        self.assertFalse(out["first"]["keptSecret"])
        self.assertRegex(out["first"]["secret"], r"^[0-9a-f]{48}$")
        self.assertTrue(out["second"]["keptSecret"])
        self.assertEqual(out["second"]["secret"], out["first"]["secret"])              # logins survive a rerun
        self.assertIn('DATABASE_URL="postgres://u:p@h:5432/two"', out["secondText"])
        self.assertNotIn("/one", out["secondText"])
        self.assertIn("# my own note", out["secondText"])
        self.assertIn('OTHER="keep"', out["secondText"])
        self.assertEqual(out["secondText"].count("PAYLOAD_SECRET"), 1)
        self.assertNotEqual(out["third"]["secret"], out["first"]["secret"])            # a fresh file gets a fresh secret
        if os.name != "nt":
            self.assertEqual(out["mode"], "600")

    def test_error_messages_name_the_fix(self):
        out = self.js("""
          const c = { host: 'db', port: 5432, user: 'app', database: 'shop' }
          const e = (code, message = '') => m.describePgError({ code, message }, c)
          console.log(JSON.stringify({ refused: e('ECONNREFUSED'), dns: e('ENOTFOUND'), pw: e('28P01'),
            ssl: e('28000', 'no pg_hba.conf entry for host, no encryption'), auth: e('28000', 'role missing'),
            create: e('42501'), timeout: e(undefined, 'Connection terminated due to connection timeout'), other: e('XX', 'weird') }))""")
        self.assertIn("Is PostgreSQL running", out["refused"])
        self.assertIn("db:5432", out["refused"])
        self.assertIn("could not be found", out["dns"])
        self.assertIn('password for user "app"', out["pw"])
        self.assertIn("sslmode=require", out["ssl"])
        self.assertIn("does not allow user", out["auth"])
        self.assertIn('create "shop"', out["create"])
        self.assertIn("Timed out", out["timeout"])
        self.assertEqual(out["other"], "weird")

    def test_database_names_that_may_be_created(self):
        out = self.js("""console.log(JSON.stringify({ ok: ['shop', 'my_db', 'a-b', '9x'].map(m.validDatabaseName),
          bad: ['', 'a b', 'x;drop', 'a"b', '-x', 'x'.repeat(64)].map(m.validDatabaseName), q: m.quoteIdent('a"b') }))""")
        self.assertEqual(out["ok"], [True] * 4)
        self.assertEqual(out["bad"], [False] * 6)
        self.assertEqual(out["q"], '"a""b"')

    def test_reachability_and_free_port(self):
        out = self.js("""
          import('node:net').then(async ({ default: net }) => {
            const srv = net.createServer(s => s.end()); await new Promise(r => srv.listen(0, '127.0.0.1', r))
            const port = srv.address().port
            const open = await m.canConnect('127.0.0.1', port, 2000)
            const free = await m.findFreePort(port, 10)
            srv.close(); await new Promise(r => setTimeout(r, 100))
            const closed = await m.canConnect('127.0.0.1', port, 2000)
            console.log(JSON.stringify({ open, closed, skipped: free !== port, after: free > port }))
          })""")
        self.assertTrue(out["open"]["ok"])
        self.assertFalse(out["closed"]["ok"])
        self.assertEqual(out["closed"]["code"], "ECONNREFUSED")
        self.assertTrue(out["skipped"] and out["after"])

    def test_creates_a_missing_database_and_reports_failures_with_a_fake_pg(self):
        out = self.js("""
          const calls = []
          const fakePg = (behaviour) => ({ Client: class { constructor(o) { this.o = o }
            async connect() { const db = new URL(this.o.connectionString).pathname.slice(1); calls.push('connect ' + db); behaviour.connect?.(db, calls) }
            async query(sql) { calls.push(sql); behaviour.query?.(sql); return { rows: [{ v: 'PostgreSQL 16.2 on x86_64' }] } }
            async end() { calls.push('end') } } })
          const conn = { host: 'h', port: 5432, user: 'u', password: 'p', database: 'shop', query: '' }
          const res = {}
          // 1. database exists
          res.exists = await m.ensureDatabase(fakePg({}), conn)
          // 2. database missing, creatable
          calls.length = 0; let created = false
          res.created = await m.ensureDatabase(fakePg({ connect: (db) => { if (db === 'shop' && !created) throw Object.assign(new Error('x'), { code: '3D000' }) },
            query: (sql) => { if (sql.startsWith('CREATE')) created = true } }), conn)
          res.createdCalls = calls.filter(c => c.startsWith('CREATE') || c.startsWith('connect'))
          // 3. not allowed to create
          try { await m.ensureDatabase(fakePg({ connect: (db) => { if (db === 'shop') throw Object.assign(new Error('x'), { code: '3D000' }) },
            query: (sql) => { if (sql.startsWith('CREATE')) throw Object.assign(new Error('denied'), { code: '42501' }) } }), conn) } catch (e) { res.denied = e.message }
          // 4. wrong password
          try { await m.ensureDatabase(fakePg({ connect: () => { throw Object.assign(new Error('x'), { code: '28P01' }) } }), conn) } catch (e) { res.badpw = e.message }
          // 5. odd name is never created
          try { await m.ensureDatabase(fakePg({ connect: () => { throw Object.assign(new Error('x'), { code: '3D000' }) } }), { ...conn, database: 'a b;c' }) } catch (e) { res.odd = e.message }
          console.log(JSON.stringify(res))""")
        self.assertEqual(out["exists"], {"version": "PostgreSQL 16.2 on x86_64", "created": False})
        self.assertTrue(out["created"]["created"])
        self.assertIn('CREATE DATABASE "shop"', out["createdCalls"])
        self.assertIn("connect postgres", out["createdCalls"])
        self.assertIn("not allowed to create databases", out["denied"])
        self.assertIn("refused the password", out["badpw"])
        self.assertIn("Create it yourself", out["odd"])


@unittest.skipUnless(NODE, "Node.js is not installed")
class SetupCommandLine(unittest.TestCase):
    """setup.mjs as a person runs it. Everything here stops before npm install, so it needs no network."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        shutil.copy(SETUP, os.path.join(self.dir, "setup.mjs"))
        with open(os.path.join(self.dir, "package.json"), "w") as f:
            json.dump({"name": "demo-cms"}, f)

    def project(self):
        os.makedirs(os.path.join(self.dir, "src", "seed"))
        with open(os.path.join(self.dir, "src", "seed", "seed-data.json"), "w") as f:
            f.write("{}")

    def run_setup(self, *args, stdin=""):
        r = subprocess.run([NODE, "setup.mjs", *args], cwd=self.dir, input=stdin, capture_output=True, text=True, timeout=60)
        return r.returncode, r.stdout, r.stderr

    def test_help(self):
        code, out, _ = self.run_setup("--help")
        self.assertEqual(code, 0)
        for needle in ("--database-url", "--no-start", "--port", "creates the database"):
            self.assertIn(needle, out)

    def test_bad_options_fail_with_a_message_not_a_stack_trace(self):
        code, _out, err = self.run_setup("--wat")
        self.assertEqual(code, 1)
        self.assertIn("Setup stopped: Unknown option --wat", err)
        self.assertNotIn("    at ", err)

    def test_it_refuses_to_run_outside_a_cms_project(self):
        code, _out, err = self.run_setup("--database-url", PG_URL)
        self.assertEqual(code, 1)
        self.assertIn("does not look like a Cloner CMS project", err)

    def test_a_postgres_that_is_not_running_is_reported_before_anything_slow(self):
        self.project()
        port = free_port()
        code, out, err = self.run_setup("--database-url", f"postgres://app:HUNTER2@127.0.0.1:{port}/shop", "--no-start")
        self.assertEqual(code, 1)
        self.assertIn("Is PostgreSQL running", err)
        self.assertIn(f"127.0.0.1:{port}", err)
        self.assertNotIn("HUNTER2", out + err)                              # the password is never printed
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".env")))   # nothing was written
        self.assertFalse(os.path.exists(os.path.join(self.dir, "node_modules")))
        self.assertNotIn("Installing packages", out)

    def test_a_bad_url_is_explained(self):
        self.project()
        code, _o, err = self.run_setup("--database-url", "mysql://u@h/d")
        self.assertEqual(code, 1)
        self.assertIn("must start with postgres://", err)

    def test_the_questions_are_asked_one_by_one_and_the_password_is_not_echoed(self):
        self.project()
        port = free_port()
        answers = f"\n127.0.0.1\n{port}\nme\nHUNTER2\nmydb\n"        # empty URL, then host, port, user, password, database
        code, out, err = self.run_setup("--no-start", stdin=answers)
        self.assertEqual(code, 1)
        for question in ("Connection URL", "Host", "Port", "User", "Password (typing is hidden)", "Database name"):
            self.assertIn(question, out)
        self.assertIn(f"Database: mydb on 127.0.0.1:{port} as me", out)
        self.assertNotIn("HUNTER2", out + err)
        self.assertIn("Is PostgreSQL running", err)

    def test_defaults_come_from_the_project_name(self):
        self.project()
        port = free_port()
        code, out, _e = self.run_setup("--no-start", stdin=f"\n127.0.0.1\n{port}\n\n\n\n")   # accept the defaults
        self.assertIn("on 127.0.0.1:%d as postgres" % port, out)
        self.assertIn("Database: demo_cms", out)

    def test_it_stops_politely_when_nobody_answers(self):
        self.project()
        code, _out, err = self.run_setup("--no-start", stdin="")
        self.assertEqual(code, 1)
        self.assertIn("No answer was given", err)
        self.assertIn("--database-url", err)

    def test_an_existing_env_is_offered_and_its_password_is_hidden(self):
        self.project()
        port = free_port()
        with open(os.path.join(self.dir, ".env"), "w") as f:
            f.write(f'DATABASE_URL="postgres://old:HUNTER2@127.0.0.1:{port}/olddb"\nPAYLOAD_SECRET="keepme"\n')
        code, out, err = self.run_setup("--no-start", stdin="y\n")
        self.assertIn("Use the database already in .env (postgres://old:***@", out)
        self.assertIn("Database: olddb", out)
        self.assertNotIn("HUNTER2", out + err)
        with open(os.path.join(self.dir, ".env")) as f:
            self.assertIn("keepme", f.read())                                # nothing was rewritten before the failure


if __name__ == "__main__":
    unittest.main()
