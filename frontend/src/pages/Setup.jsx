import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { api } from '../api.js'
import Wordmark from '../components/Wordmark.jsx'
import { Button, Checkbox, Input, Select } from '../components/index.js'
import './runtime.css'
import { modelCaption } from '../modelInfo.js'

// First run: the one page a fresh server shows before anyone can log in.
// App.jsx routes here while GET /api/setup/status says `needed` and away once
// it does not; the backend refuses every /api/setup call after the first user
// exists, so this page is a door that closes behind the operator.
//
// It asks for a login and a model provider with its key. The rest has defaults
// the page states and does not ask about: the security profile new projects use
// (/api/setup/profile says what they are, where projects can run on this host,
// and whether a profile already exists), with "Change it" for who wants to.
//
// The key is checked first (/api/setup/test), and the answer lists the models
// this provider really has, the default marked; nothing is saved before Finish.
// A local model server that is running on the host (/api/setup/local) comes
// first in the list and is asked for its models as soon as it is picked. The
// provider list comes from /api/setup/providers; the seed below is only for a
// server that cannot answer that.

const SEED = [
  { id: 'deepseek', label: 'DeepSeek', needs_key: true },
  { id: 'openai', label: 'OpenAI', needs_key: true },
  { id: 'anthropic', label: 'Anthropic', needs_key: true },
  { id: 'google', label: 'Google', needs_key: true },
  { id: 'openrouter', label: 'OpenRouter', needs_key: true },
  { id: 'ollama', label: 'Ollama (local, no key)', needs_key: false },
]
const MIN_PASSWORD = 8
const NETWORK = [
  { value: 'ask', label: 'Ask me (blocked until I approve it)' },
  { value: 'allow', label: 'Allow it' },
  { value: 'off', label: 'No network at all' },
]
const WHERE = [
  { value: 'shared', label: 'The shared box' },
  { value: 'vm', label: 'Each project in its own VM' },
  { value: 'container', label: 'Each project in its own container (lighter, less isolated)' },
]

const MISSING = { shared: 'The shared box', vm: 'Own VM', container: 'Own container' }

// A hint, not a gate: the server enforces only the minimum length.
function strength(pw) {
  if (!pw) return null
  if (pw.length < MIN_PASSWORD) return { label: `at least ${MIN_PASSWORD} characters`, tone: 'warn' }
  const classes = [/[a-z]/, /[A-Z]/, /\d/, /[^A-Za-z0-9]/].filter((r) => r.test(pw)).length
  const score = (pw.length >= 12) + (pw.length >= 16) + (classes >= 3) + (/\s/.test(pw))
  if (score >= 2) return { label: 'strong', tone: 'good' }
  if (score === 1) return { label: 'fair, longer is stronger', tone: '' }
  return { label: 'weak, a few unrelated words beat one clever one', tone: 'warn' }
}

// The one-time token from the setup link the installer printed
// (…/setup?token=…). Kept for the tab in case the query is lost on a reload.
function setupToken() {
  const q = new URLSearchParams(window.location.search).get('token')
  try {
    if (q) sessionStorage.setItem('jav3-setup-token', q)
    return q || sessionStorage.getItem('jav3-setup-token') || ''
  } catch { return q || '' }
}

export default function Setup({ onDone }) {
  const navigate = useNavigate()
  const [token] = useState(setupToken)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [providers, setProviders] = useState(null)
  const [provider, setProvider] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [baseUrl, setBaseUrl] = useState('')
  const [local, setLocal] = useState([])       // servers running on the host
  const [models, setModels] = useState([])     // what the check found
  const [model, setModel] = useState('')
  const checking = useRef(0)
  const [test, setTest] = useState(null)       // {busy} | {ok, text, note}
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(null)
  const [profState, setProfState] = useState(null)   // {current, options, defaults}
  const [prof, setProf] = useState(null)             // null: the server's defaults
  const [changeProf, setChangeProf] = useState(false)

  useEffect(() => {
    api('/api/setup/providers')
      .then((r) => setProviders(r.providers?.length ? r.providers : SEED))
      .catch(() => setProviders(SEED))
    api('/api/setup/profile')
      .then((r) => {
        setProfState(r)
        // an existing profile may name a place this host cannot run
        const c = r.current?.choices || r.defaults
        const runs = c && r.options?.[c.placement]?.available !== false
        setProf(c ? { ...c, placement: runs ? c.placement : r.defaults.placement } : null)
      })
      .catch(() => setProfState(null))      // the server picks its own defaults
    if (token) {
      api('/api/setup/local', { method: 'POST', body: JSON.stringify({ token }) })
        .then((r) => setLocal(r.local || []))
        .catch(() => {})
    }
  }, [token])

  const whereOk = (w) => profState?.options?.[w]?.available ?? (w === 'shared')
  const whereOptions = WHERE.filter((w) => whereOk(w.value))
  const whereMissing = WHERE.filter((w) => !whereOk(w.value) && profState?.options?.[w.value])
  const editingProf = prof && changeProf

  const isHere = (id) => local.some((x) => x.id === id)
  const providerOptions = [
    { value: '', label: 'Skip, I will add one later' },
    ...local.map((x) => ({ value: x.id, label: `${x.label}, running on this machine` })),
    ...(providers || []).filter((p) => !isHere(p.id)).map((p) => ({ value: p.id, label: p.label })),
  ]
  const entry = providers?.find((p) => p.id === provider)
  const showBase = entry && (!entry.needs_key || entry.needs_base_url)
  const hint = strength(password)
  const mismatch = confirm && confirm !== password

  // another provider, key or address: what the last check said is void
  function forget() {
    checking.current += 1
    setTest(null)
    setModels([])
    setModel('')
  }

  function pick(id) {
    setProvider(id)
    setApiKey('')
    setBaseUrl('')
    forget()
    const p = providers?.find((x) => x.id === id)
    if (p && !p.needs_key && !p.needs_base_url) check(id, '', '')
  }

  // Resolves to the model to save ('' = the server's pick), or null when the
  // provider did not take it.
  async function check(id = provider, key = apiKey, base = baseUrl) {
    const n = ++checking.current
    setTest({ busy: true })
    try {
      const r = await api('/api/setup/test', {
        method: 'POST',
        body: JSON.stringify({ provider: id, api_key: key, base_url: base, token }),
      })
      if (checking.current !== n) return null          // something changed meanwhile
      const list = r.models || []
      const usable = r.ok && (list.length > 0 || !!key)
      const pickId = r.recommended || list[0]?.id || ''
      setModels(list)
      setModel(pickId)
      setTest({ ok: usable, note: usable ? r.note : null, text: !r.ok ? (r.detail || 'test failed')
        : usable ? `Works. ${list.length} model${list.length === 1 ? '' : 's'} to choose from.`
          : r.note })
      return usable ? pickId : null
    } catch (err) {
      if (checking.current === n) setTest({ ok: false, text: err.detail || 'test failed' })
      return null
    }
  }

  async function finish(e) {
    e.preventDefault()
    setError(null)
    if (password !== confirm) { setError('the passwords do not match'); return }
    setBusy(true)
    let useModel = model
    if (provider && !test?.ok && !saveAnyway) {
      useModel = await check()
      if (useModel === null) { setBusy(false); return }
    }
    try {
      const body = { username, password, token }
      if (provider) Object.assign(body, { provider, api_key: apiKey, base_url: baseUrl })
      if (provider && useModel) body.model = useModel
      if (editingProf) Object.assign(body, { profile: prof, change_profile: true })
      const r = await api('/api/setup', { method: 'POST', body: JSON.stringify(body) })
      onDone({ username: r.username })
      navigate('/', { replace: true })
    } catch (err) {
      setBusy(false)
      if (err.status === 409) { onDone(null); navigate('/login', { replace: true }); return }
      setError(err.detail || 'setup failed')
    }
  }

  const needsKey = entry?.needs_key && !apiKey.trim()
  const needsBase = entry?.needs_base_url && !baseUrl.trim()
  // a refused key can still be saved (the provider may be down); a local server
  // without a model cannot: the server would be left with nothing to run on
  const saveAnyway = !!(entry?.needs_key && test && !test.busy && !test.ok)
  const ready = username.trim() && password.length >= MIN_PASSWORD && !mismatch
    && confirm && !needsKey && !needsBase

  return (
    <div className="setup-wrap">
      <form className="login setup" onSubmit={finish}>
        <h1><Wordmark big /></h1>
        <p className="login-lede">Choose a login and a model provider. Everything can be changed later in Settings.</p>
        {!token && (
          <div className="error" role="alert">
            Open the one-time setup link the installer printed (it ends in
            /setup?token=…). On the server, <code>.venv/bin/python -m backend.cli
            setup --status</code> prints it again.
          </div>
        )}

        <section className="setup-step">
          <h2><span className="setup-num">1</span>Create your login</h2>
          <Input label="Username" value={username} autoFocus
                 autoComplete="username" autoCapitalize="none" spellCheck={false}
                 onChange={(e) => setUsername(e.target.value)} />
          <Input label="Password" type="password" value={password}
                 autoComplete="new-password"
                 onChange={(e) => setPassword(e.target.value)}
                 hint={hint && <span className={`setup-strength ${hint.tone}`}>{hint.label}</span>} />
          <Input label="Confirm password" type="password" value={confirm}
                 autoComplete="new-password"
                 onChange={(e) => setConfirm(e.target.value)}
                 error={mismatch ? 'does not match' : null} />
        </section>

        <section className="setup-step">
          <h2><span className="setup-num">2</span>Connect a model provider</h2>
          <Select label="Provider" value={provider} disabled={!providers}
                  onChange={(e) => pick(e.target.value)}
                  options={providerOptions} />
          {entry?.needs_key && (
            <Input label="API key" type="password" value={apiKey}
                   autoComplete="off" spellCheck={false} placeholder="Paste the key"
                   onChange={(e) => { setApiKey(e.target.value); forget() }} />
          )}
          {showBase && (
            <Input label={entry.needs_base_url ? 'Base URL' : 'Base URL (optional)'}
                   value={baseUrl} placeholder={entry.base_url || ''}
                   autoComplete="off" spellCheck={false} inputMode="url"
                   onChange={(e) => { setBaseUrl(e.target.value); forget() }} />
          )}
          {entry && (
            <div className="setup-test">
              <Button variant="ghost" onClick={() => check()}
                      disabled={test?.busy || needsKey || needsBase}>
                {test?.busy ? 'Checking…' : entry.needs_key ? 'Check the key' : 'Check again'}</Button>
              {test && !test.busy && (
                <span className={`setup-result ${test.ok ? 'setup-ok' : 'error'}`}
                      role="status">{test.text}</span>
              )}
            </div>
          )}
          {models.length > 0 && (
            <Select label="Model for new chats" value={model}
                    onChange={(e) => setModel(e.target.value)}
                    hint={test?.note}
                    options={models.map((x) => {
                      const cap = modelCaption(x)
                      return { value: x.id, label: cap ? `${x.label}, ${cap}` : x.label }
                    })} />
          )}
          <p className="field-hint setup-where">
            Keys are stored on this server, never in the sandbox VM.</p>
        </section>

        <section className="setup-step">
          <h2><span className="setup-num">3</span>Security for new projects</h2>
          <p className="field-hint">
            {profState?.current?.summary || profState?.defaults_summary || 'The server\u2019s defaults.'}</p>
          {prof && (
            <Checkbox label="Change it" checked={changeProf}
                      onChange={(e) => setChangeProf(e.target.checked)} />
          )}
          {editingProf && (
            <>
              <Select label="When an agent reaches a new site" value={prof.network}
                      onChange={(e) => setProf({ ...prof, network: e.target.value })}
                      options={NETWORK} />
              <Select label="Where projects run" value={prof.placement}
                      onChange={(e) => setProf({ ...prof, placement: e.target.value })}
                      options={whereOptions}
                      hint={whereMissing.length ? whereMissing.map((w) => (
                        <span key={w.value} className="setup-miss">
                          {MISSING[w.value]}: {profState.options[w.value].reason || 'not available here'}
                        </span>)) : null} />
              <Checkbox label="Agents may request services" checked={!!prof.services}
                        onChange={(e) => setProf({ ...prof, services: e.target.checked })} />
              <Checkbox label="Agents may request packages" checked={!!prof.packages}
                        onChange={(e) => setProf({ ...prof, packages: e.target.checked })} />
            </>
          )}
          <p className="field-hint setup-where">
            This becomes the default profile; change it or add others later under
            Security &gt; Profiles.</p>
        </section>

        {error && <div className="error" role="alert">{error}</div>}
        <Button type="submit" disabled={!ready || busy}>
          {busy ? 'Setting up…' : saveAnyway ? 'Finish and save the key unchecked' : 'Finish setup'}</Button>
      </form>
    </div>
  )
}
