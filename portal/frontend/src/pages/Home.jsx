import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import { Link, NavLink, useMatch } from 'react-router-dom'
import { api, consolePath, kindOf } from '../api'
import { Button, ErrorBanner, Field, PlatformBadge, Spinner, ThemeToggle, inputCls } from '../components/ui'
import { copyText, EmptyState, Icon, Logo, PageHeader, useConfirm, useToast } from '../components/kit'
const Packet = lazy(() => import('./Packet'))

// One page, three states: signed out (Quotient team/admin login), a team's boxes, or the white
// team's view of every team plus the access gate. /api/me decides which.

const tab = ({ isActive }) =>
  `rounded-ui px-3 py-1.5 text-sm font-medium transition ${isActive
    ? 'bg-accent-soft font-semibold text-accent'
    : 'text-muted hover:bg-sunken hover:text-fg'}`

function TopBar({ me, onLogout, onPacket }) {
  return (
    <header className="mb-4 flex flex-wrap items-center justify-between gap-3 border-b border-line pb-3">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <Link to="/" className="flex items-center gap-2 text-fg transition hover:opacity-85">
          <Logo className="h-6 w-6" />
          <span className="text-sm font-semibold tracking-tight">tezcatlipoca</span>
        </Link>
        {me && (me.has_packet || onPacket) && <>
          <span className="hidden h-4 w-px bg-line sm:block" aria-hidden="true" />
          <nav className="flex items-center gap-1" aria-label="Sections">
            <NavLink to="/" end className={tab}>Range home</NavLink>
            {me.has_packet && <NavLink to="/packet" className={tab}>Packet</NavLink>}
          </nav>
        </>}
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {me && (
          <span className="chip gap-1.5 border border-line bg-sunken text-muted" title={me.display ? `signed in as ${me.user} (${me.display})` : `signed in as ${me.user}`}>
            <span className="h-1.5 w-1.5 rounded-full bg-accent" />{me.user}{me.display && <span className="text-faint">· {me.display}</span>}
          </span>
        )}
        {me?.scoreboard_url && (
          <a className="btn" href={me.scoreboard_url} target="_blank" rel="noopener noreferrer"><Icon name="overview" />Scoreboard</a>
        )}
        {me?.scoreboard_url && (
          <a className="btn" href={`${me.scoreboard_url.replace(/\/+$/, '')}/injects`} target="_blank" rel="noopener noreferrer"><Icon name="injects" />Injects</a>
        )}
        <ThemeToggle />
        {me && <Button variant="ghost" onClick={onLogout}>Sign out</Button>}
      </div>
    </header>
  )
}

function Login({ onDone }) {
  const [form, setForm] = useState({ username: '', password: '', display: '' })
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(false)
  const [event, setEvent] = useState(null)
  useEffect(() => { api.health().then((h) => setEvent(h.event_name || null)).catch(() => {}) }, [])
  const set = (k) => (e) => setForm({ ...form, [k]: e.target.value })
  const submit = async (e) => {
    e.preventDefault()
    setBusy(true); setErr(null)
    try {
      await api.login(form.username.trim(), form.password, form.display.trim())
      onDone()
    } catch (e) { setErr(e) } finally { setBusy(false) }
  }
  return (
    <section className="mx-auto mt-8 max-w-md">
      <PageHeader title={event || 'Range portal'} sub="Sign in with your team's scoreboard login to reach your boxes." />
      <form onSubmit={submit} className="panel rise rise-1 space-y-4 p-5">
        <ErrorBanner error={err} />
        <Field label="Team">
          <input className={`${inputCls} font-mono`} value={form.username} onChange={set('username')} required autoFocus autoComplete="username" placeholder="team1" />
        </Field>
        <Field label="Password">
          <input className={inputCls} type="password" value={form.password} onChange={set('password')} required autoComplete="current-password" />
        </Field>
        <Field label="Your name" hint="Optional. Your team shares one login; this is how the access log tells you apart.">
          <input className={inputCls} value={form.display} onChange={set('display')} maxLength={40} placeholder="Ada" />
        </Field>
        <div className="flex justify-end pt-2">
          <Button variant="primary" disabled={busy}>{busy ? <Spinner /> : <Icon name="chevron" />}Sign in</Button>
        </div>
      </form>
    </section>
  )
}

// Labels the reset-request lifecycle the dashboard drives (ops_sync converges them here).
const RESET_LABEL = {
  pending: 'reset requested',
  approved: 'reset in progress',
  denied: 'reset denied',
  done: 'reset done',
  failed: 'reset failed',
}

function BoxCard({ team, box, enabled, i = 0, reqState, requesting, onRequest }) {
  const kind = kindOf(box)
  const active = reqState === 'pending' || reqState === 'approved'
  return (
    <div className={`panel rise flex min-w-0 flex-col gap-3.5 p-5 ${i < 4 ? `rise-${i + 1}` : ''}`}>
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 className="truncate font-mono text-base font-semibold tracking-tight">{box.name}</h3>
          <p className="mt-0.5 font-mono text-xs text-faint">{box.ip}</p>
        </div>
        <PlatformBadge platform={kind} />
      </div>
      <div className="mt-auto flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3">
        <span className="text-xs text-faint">{kind === 'windows' ? 'Ctrl-Alt-Del from the toolbar' : kind === 'firewall' ? 'the appliance console menu' : 'log in with your box credentials'}</span>
        <div className="flex flex-wrap items-center gap-2">
          {reqState && <span className={`chip ${active ? 'bg-warn-soft text-warn' : 'bg-sunken text-muted'}`}>{RESET_LABEL[reqState] || reqState}</span>}
          {onRequest && !active && (
            <Button variant="ghost" disabled={requesting} onClick={() => onRequest(box.name)}>Request reset</Button>
          )}
          {enabled
            ? <Link to={consolePath(team, box.name)} target="_blank" rel="noopener" className="btn btn-primary"><Icon name="terminal" />Console</Link>
            : <span className="btn pointer-events-none opacity-45"><Icon name="terminal" />Console</span>}
        </div>
      </div>
    </div>
  )
}

function VpnSetup({ vpn }) {
  const toast = useToast()
  const copy = async (cmd) => {
    if (await copyText(cmd)) toast('Command copied')
    else toast('Could not copy command', 'error')
  }
  return (
    <section className="panel rise rise-2 mb-6 p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h2 className="display text-xl">VPN setup</h2>
        <a className="btn" href="https://tailscale.com/download" target="_blank" rel="noopener noreferrer"><Icon name="net" />Get Tailscale</a>
      </div>
      <p className="mt-2 text-sm text-muted">
        To reach your boxes over the network (SSH, RDP) and the scoreboard, install Tailscale
        and enroll your device: find your name below, run its command once, one device per key.
        <code>--accept-routes</code> is required — without it the range router is visible in
        Tailscale but no box answers.
      </p>
      <div className="mt-4 space-y-2">
        {vpn.people.map((p) => {
          const cmd = `tailscale up --login-server ${vpn.server_url} --authkey ${p.key} --accept-routes`
          return (
            <div key={p.person} className="flex flex-col gap-1.5 sm:flex-row sm:items-baseline sm:gap-3">
              <span className="shrink-0 truncate font-mono text-xs text-faint sm:w-28 sm:text-right">{p.person}</span>
              <div className="flex min-w-0 flex-1 items-center gap-2">
                <code className="block min-w-0 flex-1 overflow-x-auto rounded-ui border border-line bg-sunken px-3 py-2 font-mono text-[12px] shadow-inset">
                  {cmd}
                </code>
                <Button variant="ghost" type="button" onClick={() => copy(cmd)}>Copy</Button>
              </div>
            </div>
          )
        })}
      </div>
      <p className="mt-3 text-xs text-faint">It worked when your boxes' 192.168 addresses answer and other teams' don't.</p>
    </section>
  )
}

function TeamView({ me }) {
  const open = me.access.open
  const usable = open && me.console
  const toast = useToast()
  const [reqs, setReqs] = useState({})
  const [requesting, setRequesting] = useState({})
  const reloadReqs = useCallback(() => api.requests()
    .then((d) => {
      const latest = {}
      for (const r of d.requests) if (!(r.box in latest)) latest[r.box] = r
      setReqs(latest)
    })
    .catch(() => {}), [])
  useEffect(() => { reloadReqs(); const t = setInterval(reloadReqs, 15000); return () => clearInterval(t) }, [reloadReqs])
  const requestReset = async (box) => {
    if (requesting[box]) return
    setRequesting((prev) => ({ ...prev, [box]: true }))
    try {
      await api.requestReset(box)
      toast('Reset requested — the white team will take a look')
      reloadReqs()
    } catch (e) { toast(e.message, 'error') }
    finally { setRequesting((prev) => { const n = { ...prev }; delete n[box]; return n }) }
  }
  return (
    <>
      <PageHeader title={me.team} sub={`${me.event_name ? `${me.event_name} · ` : ''}${me.boxes.length} ${me.boxes.length === 1 ? 'box' : 'boxes'} · ${open ? 'access open' : 'access opens at the start'}`} />
      {!open && (
        <div role="status" className="rise rise-2 mb-6 flex items-center gap-3 rounded-ui border border-warn/25 bg-warn-soft px-4 py-2.5 text-sm text-warn">
          <Icon name="clock" className="h-5 w-5 shrink-0" />
          Box access hasn't opened yet. Your consoles unlock when the competition starts. This page updates on its own.
        </div>
      )}
      {open && !me.console && (
        <ErrorBanner error="Consoles aren't configured for this competition. Tell the organizers." />
      )}
      {me.vpn && <VpnSetup vpn={me.vpn} />}
      <section>
        <h2 className="display mb-3 text-2xl">VM access</h2>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
          {me.boxes.map((b, i) => <BoxCard key={b.name} team={me.team} box={b} enabled={usable} i={i}
            reqState={reqs[b.name]?.status} requesting={!!requesting[b.name]} onRequest={requestReset} />)}
        </div>
        {!me.boxes.length && <EmptyState icon="boxes" title="No boxes">This team has no boxes in this competition.</EmptyState>}
      </section>
    </>
  )
}

function AccessLog() {
  const [entries, setEntries] = useState(null)
  const [err, setErr] = useState(null)
  const load = useCallback(() => api.log()
    .then((d) => { setEntries(d.entries); setErr(null) })
    .catch((e) => setErr(e)), [])
  useEffect(() => { load(); const t = setInterval(load, 10000); return () => clearInterval(t) }, [load])
  const rows = (entries || []).slice(-80).reverse()
  return (
    <section className="panel rise p-5">
      <div className="mb-4 flex items-center justify-between">
        <h2 className="display text-xl">Access log</h2>
        <Button variant="ghost" onClick={load}>Refresh</Button>
      </div>
      <ErrorBanner error={err} />
      {!entries && !err ? <Spinner /> : !rows.length && !err ? <p className="text-sm text-faint">Nothing yet.</p> : rows.length > 0 && (
        <div className="max-h-96 overflow-auto rounded-ui border border-line bg-sunken p-4 font-mono text-[12px] leading-relaxed text-muted shadow-inset">
          {rows.map((e, i) => {
            const { at, event, ...rest } = e
            return (
              <div key={i} className="whitespace-pre-wrap break-all">
                <span className="text-faint">{at}</span>{'  '}
                <span className={/failed|refused|error|blocked/.test(event) ? 'text-danger' : 'text-fg'}>{event}</span>{'  '}
                {Object.entries(rest).map(([k, v]) => `${k}=${v}`).join(' ')}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}

function AdminView({ me, reload }) {
  const confirm = useConfirm()
  const toast = useToast()
  const open = me.access.open
  const flip = async () => {
    const ok = await confirm({
      title: open ? 'Close box access?' : 'Open box access?',
      body: open
        ? 'Every team loses the Console button and any open team consoles are disconnected immediately.'
        : 'Every team can open consoles on its boxes from now on.',
      confirm: open ? 'Close access' : 'Open access', danger: open,
    })
    if (!ok) return
    try { await api.setAccess(!open); toast(open ? 'Access closed' : 'Access open'); reload() } catch (e) { toast(e.message, 'error') }
  }
  const teams = Object.entries(me.teams)
  return (
    <>
      <PageHeader title="White team" sub={`${me.event_name ? `${me.event_name} · ` : ''}${teams.length} teams · ${teams.reduce((n, [, b]) => n + b.length, 0)} boxes`} />
      <div className="panel rise rise-2 mb-6 flex flex-wrap items-center justify-between gap-4 p-5">
        <div>
          <div className="label !mb-1">Team box access</div>
          <div className="flex items-center gap-2 text-sm">
            <span className={`h-2 w-2 rounded-full ${open ? 'bg-accent' : 'bg-danger'}`} />
            <span className="font-semibold">{open ? 'Open' : 'Closed'}</span>
            {me.access.opened_by && <span className="text-faint">· last changed by {me.access.opened_by}{me.access.opened_at ? ` at ${me.access.opened_at}` : ''}</span>}
          </div>
          <p className="mt-1 text-xs text-faint">White team consoles always work, open or closed.</p>
        </div>
        <Button variant={open ? 'danger' : 'primary'} onClick={flip}>{open ? 'Close access' : 'Open access'}</Button>
      </div>
      {!me.console && <ErrorBanner error="No console token on any node: logins work, consoles don't. See docs/portal.md → Operating it." />}
      {teams.map(([team, boxes]) => (
        <section key={team} className="mb-6">
          <h2 className="display mb-3 text-2xl">{team}</h2>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2 xl:grid-cols-3">
            {boxes.map((b, i) => <BoxCard key={b.name} team={team} box={b} enabled={me.console} i={i} />)}
          </div>
        </section>
      ))}
      <AccessLog />
    </>
  )
}

export default function Home() {
  const onPacket = Boolean(useMatch('/packet'))
  const [me, setMe] = useState(undefined)   // undefined = loading, null = signed out
  const [err, setErr] = useState(null)
  const reload = useCallback(() => api.me().then(setMe).catch((e) => (e.status === 401 ? setMe(null) : setErr(e))), [])
  useEffect(() => { reload() }, [reload])
  // A team waiting at the gate sees it open without reloading.
  useEffect(() => {
    if (me?.role !== 'team' || me.access.open) return
    const t = setInterval(reload, 15000)
    return () => clearInterval(t)
  }, [me, reload])
  useEffect(() => {
    const page = onPacket ? 'Competitor packet' : 'Range portal'
    document.title = me?.event_name ? `${page} · ${me.event_name}` : page
  }, [me?.event_name, onPacket])
  const logout = async () => { await api.logout().catch(() => {}); setMe(null) }

  return (
    <div className="page-shell">
      <TopBar me={me} onLogout={logout} onPacket={onPacket} />
      <ErrorBanner error={err} onClose={() => setErr(null)} />
      {me === undefined && <div className="flex justify-center py-20"><Spinner /></div>}
      {me === null && <Login onDone={reload} />}
      {me && onPacket && (
        <Suspense fallback={<div className="flex justify-center py-20"><Spinner /></div>}>
          <Packet hasPacket={me.has_packet} onSessionExpired={reload} />
        </Suspense>
      )}
      {!onPacket && me?.role === 'team' && <TeamView me={me} />}
      {!onPacket && me?.role === 'admin' && <AdminView me={me} reload={reload} />}
    </div>
  )
}
