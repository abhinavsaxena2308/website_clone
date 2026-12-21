#!/usr/bin/env node
/**
 * Sets this CMS project up on your computer: PostgreSQL database, .env, packages and content.
 *
 *   node setup.mjs                                  asks for what it needs
 *   node setup.mjs --database-url postgres://user:password@localhost:5432/mydb
 *   node setup.mjs --no-start                       set everything up but do not start the CMS
 *   node setup.mjs --port 3100                      start the CMS on another port
 *
 * Needs Node.js 22 or newer and a PostgreSQL server you can reach (installed locally, or a hosted one such as
 * Neon or Supabase). Safe to run again: it keeps your .env and secret, and the content seed adds nothing twice.
 */
import { spawn } from 'node:child_process'
import { randomBytes } from 'node:crypto'
import fs from 'node:fs'
import { createRequire } from 'node:module'
import net from 'node:net'
import path from 'node:path'
import readline from 'node:readline'
import { Writable } from 'node:stream'
import { fileURLToPath } from 'node:url'

const ROOT = path.dirname(fileURLToPath(import.meta.url))
export const MIN_NODE_MAJOR = 22

/** An error whose message is written for the person running the script. */
export class SetupError extends Error {}

const HELP = `Sets this CMS project up on your computer.

  node setup.mjs                      asks for the PostgreSQL details it needs
  node setup.mjs --database-url URL   use this PostgreSQL connection URL, ask nothing
  node setup.mjs --no-start           set everything up but do not start the CMS
  node setup.mjs --port 3100          start the CMS on another port (default 3000)
  node setup.mjs --help               show this text

It checks Node.js, connects to PostgreSQL (and creates the database if it does not exist), writes .env,
installs the packages, creates the tables, loads the content and starts the CMS.
Run it again at any time: nothing is added twice.`

/* ------------------------------------------------------------------ pure helpers (unit tested) */

export function parseArgs(argv) {
  const out = { databaseUrl: null, port: 3000, start: true, help: false }
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i]
    const eq = arg.indexOf('=')
    const key = eq === -1 ? arg : arg.slice(0, eq)
    const value = () => {
      if (eq !== -1) return arg.slice(eq + 1)
      if (i + 1 >= argv.length) throw new SetupError(`${key} needs a value.`)
      return argv[++i]
    }
    if (key === '--help' || key === '-h') out.help = true
    else if (key === '--no-start') out.start = false
    else if (key === '--database-url') out.databaseUrl = value()
    else if (key === '--port') {
      const n = Number(value())
      if (!Number.isInteger(n) || n < 1024 || n > 65535) throw new SetupError('--port must be a whole number from 1024 to 65535.')
      out.port = n
    } else throw new SetupError(`Unknown option ${arg}. Run node setup.mjs --help to see the options.`)
  }
  return out
}

export function checkNode(version = process.versions.node) {
  const major = Number(String(version).split('.')[0])
  if (!Number.isInteger(major) || major < MIN_NODE_MAJOR) {
    return {
      ok: false,
      message: `This CMS needs Node.js ${MIN_NODE_MAJOR} or newer, and you have ${version}. ` +
        'Install the current LTS release from https://nodejs.org and run this again.',
    }
  }
  return { ok: true, message: '' }
}

const PG_URL = /^postgres(ql)?:\/\//i
const URL_HELP =
  'If the password contains characters such as @ # / ? : or %, write them as %40 %23 %2F %3F %3A %25, ' +
  'or leave the URL empty and answer the questions one at a time instead.'

/** postgres://user:password@host:5432/database?sslmode=require -> its parts. Throws SetupError with advice. */
export function parsePostgresUrl(text) {
  const raw = String(text ?? '').trim()
  if (!raw) throw new SetupError('The connection URL is empty.')
  if (!PG_URL.test(raw)) {
    throw new SetupError('The connection URL must start with postgres:// or postgresql://, ' +
      'for example postgres://user:password@localhost:5432/mydb')
  }
  const authority = /^postgres(?:ql)?:\/\/([^/?#]*)/i.exec(raw)[1]
  const hostPart = authority.slice(authority.lastIndexOf('@') + 1)
  if (!hostPart || /^:\d*$/.test(hostPart)) throw new SetupError('The connection URL has no host name, for example postgres://user:password@localhost/mydb')
  let u
  try {
    u = new URL(raw.replace(/^postgresql:/i, 'postgres:'))
  } catch {
    throw new SetupError(`That connection URL could not be read. ${URL_HELP}`)
  }
  const host = u.hostname.replace(/^\[|\]$/g, '')
  if (!host) throw new SetupError('The connection URL has no host name, for example postgres://user:password@localhost/mydb')
  let user, password, database
  try {
    user = decodeURIComponent(u.username)
    password = decodeURIComponent(u.password)
    database = decodeURIComponent(u.pathname.replace(/^\//, ''))
  } catch {
    throw new SetupError(`The connection URL contains a broken % sequence. ${URL_HELP}`)
  }
  if (!database) throw new SetupError('The connection URL has no database name at the end, for example postgres://user:password@localhost/mydb')
  return { host, port: u.port ? Number(u.port) : 5432, user, password, database, query: u.search.replace(/^\?/, '') }
}

/** The inverse of parsePostgresUrl. Everything is percent-encoded, so the result is safe inside a .env file. */
export function buildPostgresUrl({ host, port = 5432, user = '', password = '', database, query = '' }) {
  // encodeURIComponent leaves ! ' ( ) * alone; encode those too so the URL can be pasted anywhere
  const enc = (v) => encodeURIComponent(v).replace(/[!'()*]/g, (c) => '%' + c.charCodeAt(0).toString(16).toUpperCase())
  const auth = user ? `${enc(user)}${password ? ':' + enc(password) : ''}@` : ''
  const h = host.includes(':') && !host.startsWith('[') ? `[${host}]` : host
  return `postgres://${auth}${h}:${port}/${enc(database)}${query ? '?' + query : ''}`
}

/** A URL that is safe to print: the password is hidden. */
export function redactUrl(url) {
  return String(url).replace(/^(postgres(?:ql)?:\/\/[^:@/]*:)[^@]*@/i, '$1***@')
}

export function defaultDatabaseName(packageName) {
  let name = String(packageName || '').toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '')
  if (/^[0-9]/.test(name)) name = 'cms_' + name
  return name.slice(0, 40).replace(/_+$/, '') || 'cms'
}

export function envQuote(value) {
  const v = String(value)
  if (/["\\`$\r\n]/.test(v)) {
    throw new SetupError('A value contains characters that cannot be stored in a .env file (a quote, backslash, $ or line break). ' +
      'Write such characters in the password as %-codes, for example %24 for $.')
  }
  return `"${v}"`
}

export function readEnvValue(text, key) {
  const m = new RegExp(`^[ \\t]*${key}[ \\t]*=[ \\t]*(.*?)[ \\t]*\\r?$`, 'm').exec(text || '')
  if (!m) return ''
  let v = m[1]
  if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) v = v.slice(1, -1)
  return v
}

/** Set keys in a .env text, keeping every other line (comments included). Running it twice changes nothing. */
export function updateEnv(text, updates) {
  let out = text || ''
  for (const [key, value] of Object.entries(updates)) {
    const line = `${key}=${envQuote(value)}`
    const re = new RegExp(`^[ \\t]*${key}[ \\t]*=.*?(\\r?)$`, 'm')
    if (re.test(out)) out = out.replace(re, (_m, cr) => line + cr)
    else out += (out && !out.endsWith('\n') ? '\n' : '') + line + '\n'
  }
  return out
}

/** A message for a connection error, written for someone who is not a database administrator. */
export function describePgError(err, conn) {
  const code = err && err.code
  const where = `${conn.host}:${conn.port}`
  if (code === 'ECONNREFUSED') return `Nothing is accepting connections at ${where}. Is PostgreSQL running, and is that the right port?`
  if (code === 'ENOTFOUND' || code === 'EAI_AGAIN') return `The host name "${conn.host}" could not be found. Check the spelling and your network.`
  if (code === 'ETIMEDOUT' || (err && /timeout/i.test(err.message || ''))) {
    return `Timed out connecting to ${where}. A firewall may be blocking it, or the host is not reachable from this computer.`
  }
  if (code === '28P01') return `PostgreSQL refused the password for user "${conn.user}". Check the user name and password.`
  if (code === '28000') {
    const msg = err.message || ''
    if (/ssl|tls|encrypt/i.test(msg)) return 'The server requires an encrypted connection. Add ?sslmode=require to the end of the connection URL.'
    return `PostgreSQL does not allow user "${conn.user}" to connect from this computer (${msg}).`
  }
  if (code === '28001') return `PostgreSQL refused the login for user "${conn.user}".`
  if (code === '42501') return `User "${conn.user}" is not allowed to create databases. Ask an administrator to create "${conn.database}" for you, then run this again.`
  if (code === '3D000') return `The database "${conn.database}" does not exist.`
  return (err && err.message) || String(err)
}

export function validDatabaseName(name) {
  return /^[A-Za-z0-9_][A-Za-z0-9_-]{0,62}$/.test(name)
}

export const quoteIdent = (name) => `"${String(name).replace(/"/g, '""')}"`

/* ------------------------------------------------------------------ small I/O helpers (also tested) */

export function canConnect(host, port, timeoutMs = 5000) {
  return new Promise((resolve) => {
    const socket = net.connect({ host, port })
    const done = (result) => { socket.destroy(); resolve(result) }
    socket.setTimeout(timeoutMs, () => done({ ok: false, code: 'ETIMEDOUT' }))
    socket.once('connect', () => done({ ok: true }))
    socket.once('error', (e) => done({ ok: false, code: e.code || 'ERROR' }))
  })
}

export async function findFreePort(start, tries = 20) {
  for (let port = start; port < start + tries && port <= 65535; port++) {
    if (!(await canConnect('127.0.0.1', port, 400)).ok) return port
  }
  throw new SetupError(`No free port from ${start} to ${start + tries - 1}. Pick one with --port.`)
}

/* ------------------------------------------------------------------ questions */

function createPrompter() {
  const tty = Boolean(process.stdin.isTTY)
  let muted = false
  const output = new Writable({ write(chunk, _enc, cb) { if (!muted) process.stdout.write(chunk); cb() } })
  const rl = readline.createInterface({ input: process.stdin, output, terminal: tty })
  const queue = []
  const waiters = []
  let closed = false
  rl.on('line', (line) => (waiters.length ? waiters.shift()(line) : queue.push(line)))
  rl.on('close', () => { closed = true; while (waiters.length) waiters.shift()(null) })
  rl.on('SIGINT', () => { process.stdout.write('\n'); process.exit(130) })
  const nextLine = () => (queue.length ? Promise.resolve(queue.shift()) : closed ? Promise.resolve(null) : new Promise((r) => waiters.push(r)))
  return {
    async ask(question, { hidden = false, defaultValue = '' } = {}) {
      process.stdout.write(`${question}${defaultValue ? ` [${defaultValue}]` : ''}: `)
      muted = hidden
      const line = await nextLine()
      muted = false
      if (hidden && tty) process.stdout.write('\n')
      if (line === null) throw new SetupError('No answer was given. Run this again, or pass the database with --database-url.')
      return line.trim() || defaultValue
    },
    close() { rl.close() },
  }
}

const yes = (answer) => !/^n/i.test(answer)

async function collectConnection({ args, envText, prompter, packageName }) {
  if (args.databaseUrl) return parsePostgresUrl(args.databaseUrl)
  const existing = readEnvValue(envText, 'DATABASE_URL')
  if (PG_URL.test(existing)) {
    let parsed = null
    try { parsed = parsePostgresUrl(existing) } catch { /* ignore a damaged value and ask again */ }
    if (parsed && yes(await prompter.ask(`Use the database already in .env (${redactUrl(existing)})? Y/n`, { defaultValue: 'Y' }))) return parsed
  }
  console.log('\nWhich PostgreSQL database should the CMS use?')
  const url = await prompter.ask('Connection URL, or press Enter to answer one question at a time')
  if (url) return parsePostgresUrl(url)
  const host = await prompter.ask('Host', { defaultValue: 'localhost' })
  const portText = await prompter.ask('Port', { defaultValue: '5432' })
  const port = Number(portText)
  if (!Number.isInteger(port) || port < 1 || port > 65535) throw new SetupError(`"${portText}" is not a valid port.`)
  const user = await prompter.ask('User', { defaultValue: 'postgres' })
  const password = await prompter.ask('Password (typing is hidden)', { hidden: true })
  const database = await prompter.ask('Database name (created for you if it does not exist)', { defaultValue: defaultDatabaseName(packageName) })
  return { host, port, user, password, database, query: '' }
}

/* ------------------------------------------------------------------ doing the work */

function run(command, args) {
  return new Promise((resolve, reject) => {
    const win = process.platform === 'win32'
    const child = spawn(command, args, { cwd: ROOT, stdio: 'inherit', shell: win })   // npm is npm.cmd on Windows
    child.on('error', (e) => reject(new SetupError(`Could not run ${command}: ${e.message}. Is Node.js installed correctly?`)))
    child.on('exit', (code, signal) => {
      if (code === 0) resolve()
      else reject(new SetupError(`"${command} ${args.join(' ')}" failed${signal ? ` (${signal})` : ` with exit code ${code}`}. The messages above say why.`))
    })
  })
}

function loadPg() {
  try { return createRequire(path.join(ROOT, 'package.json'))('pg') } catch { return null }
}

/** Connect with the given details, creating the database first if it is missing. */
export async function ensureDatabase(pg, conn, say = () => {}) {
  const attempt = async (database) => {
    const client = new pg.Client({ connectionString: buildPostgresUrl({ ...conn, database }), connectionTimeoutMillis: 8000 })
    try {
      await client.connect()
      return (await client.query('select version() as v')).rows[0].v
    } finally {
      await client.end().catch(() => {})
    }
  }
  try {
    return { version: await attempt(conn.database), created: false }
  } catch (err) {
    if (!err || err.code !== '3D000') throw new SetupError(describePgError(err, conn))
  }
  if (!validDatabaseName(conn.database)) {
    throw new SetupError(`The database "${conn.database}" does not exist, and its name has characters this script will not create. Create it yourself, then run this again.`)
  }
  say(`The database "${conn.database}" does not exist yet. Creating it…`)
  let lastError = null
  for (const maintenance of ['postgres', 'template1']) {
    const client = new pg.Client({ connectionString: buildPostgresUrl({ ...conn, database: maintenance }), connectionTimeoutMillis: 8000 })
    try {
      await client.connect()
      await client.query(`CREATE DATABASE ${quoteIdent(conn.database)}`)
      lastError = null
      break
    } catch (err) {
      lastError = err
      if (err && err.code !== '3D000') break
    } finally {
      await client.end().catch(() => {})
    }
  }
  if (lastError) {
    if (lastError.code === '42501') throw new SetupError(describePgError(lastError, conn))
    throw new SetupError(`Could not create the database "${conn.database}": ${describePgError(lastError, conn)}`)
  }
  try {
    return { version: await attempt(conn.database), created: true }
  } catch (err) {
    throw new SetupError(describePgError(err, conn))
  }
}

/** Write DATABASE_URL and PAYLOAD_SECRET into .env, keeping every other line and any secret already there. */
export function writeEnv(envPath, url, generateSecret = () => randomBytes(24).toString('hex')) {
  const text = fs.existsSync(envPath) ? fs.readFileSync(envPath, 'utf8') : ''
  const existing = readEnvValue(text, 'PAYLOAD_SECRET')
  const secret = existing || generateSecret()
  fs.writeFileSync(envPath, updateEnv(text, { DATABASE_URL: url, PAYLOAD_SECRET: secret }), { mode: 0o600 })
  try { fs.chmodSync(envPath, 0o600) } catch { /* not supported on this system */ }
  return { secret, keptSecret: Boolean(existing) }
}

export async function main(argv = process.argv.slice(2)) {
  const args = parseArgs(argv)
  if (args.help) { console.log(HELP); return 0 }

  const node = checkNode()
  if (!node.ok) throw new SetupError(node.message)
  if (!fs.existsSync(path.join(ROOT, 'src', 'seed', 'seed-data.json'))) {
    throw new SetupError('This does not look like a Cloner CMS project (src/seed/seed-data.json is missing). Run this inside the unzipped folder.')
  }
  const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'))
  const envPath = path.join(ROOT, '.env')
  const envText = fs.existsSync(envPath) ? fs.readFileSync(envPath, 'utf8') : ''

  console.log(`\nSetting up ${pkg.name || 'the CMS'} (Node.js ${process.versions.node})`)
  const prompter = createPrompter()
  let conn
  try {
    conn = await collectConnection({ args, envText, prompter, packageName: pkg.name })
  } finally {
    prompter.close()
  }
  const url = buildPostgresUrl(conn)
  console.log(`\nDatabase: ${conn.database} on ${conn.host}:${conn.port}${conn.user ? ` as ${conn.user}` : ''}`)

  console.log('\n[1/6] Checking that PostgreSQL answers…')
  const reach = await canConnect(conn.host, conn.port)
  if (!reach.ok) throw new SetupError(describePgError({ code: reach.code }, conn))
  console.log('      PostgreSQL is reachable.')

  console.log('\n[2/6] Installing packages (the first time this takes a few minutes)…')
  await run('npm', ['install', '--no-audit', '--no-fund'])

  console.log('\n[3/6] Connecting to the database…')
  const pg = loadPg()
  if (pg) {
    const { version, created } = await ensureDatabase(pg, conn, (m) => console.log('      ' + m))
    console.log(`      ${created ? 'Created and connected' : 'Connected'}: ${String(version).split(' on ')[0]}`)
  } else {
    console.log('      (the pg package was not found, so this check is skipped; the next step will report any problem)')
  }

  console.log('\n[4/6] Writing .env…')
  const { keptSecret } = writeEnv(envPath, url)
  console.log(`      Saved DATABASE_URL and ${keptSecret ? 'kept your existing' : 'created a new'} PAYLOAD_SECRET. Keep this file private.`)

  console.log('\n[5/6] Preparing the admin panel…')
  await run('npm', ['run', 'generate:importmap'])

  console.log('\n[6/6] Creating the tables and loading the content…')
  await run('npm', ['run', 'seed'])

  if (!args.start) {
    console.log('\nDone. Start the CMS any time with:  npm run dev')
    return 0
  }
  const port = await findFreePort(args.port)
  if (port !== args.port) console.log(`\nPort ${args.port} is busy, using ${port} instead.`)
  console.log(`\nDone. Starting the CMS…\n  Website: http://localhost:${port}\n  Admin:   http://localhost:${port}/admin  (the first visit creates your admin user)\n  Stop it with Ctrl+C.\n`)
  await run('npm', ['run', 'dev', '--', '-p', String(port)])
  return 0
}

function isMain() {
  try { return fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1]) } catch { return false }
}

if (isMain()) {
  main().then(
    (code) => process.exit(code ?? 0),
    (err) => {
      console.error(`\nSetup stopped: ${err instanceof SetupError ? err.message : (err && err.stack) || err}`)
      process.exit(1)
    },
  )
}
