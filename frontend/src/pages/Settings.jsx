import { useEffect, useState } from 'preact/hooks'
import { api, useApi } from '../api'
import { Card, Field, Toggle, Notice, Segmented, Stat } from '../components/ui'
import { num, dateTime, ago, bytes } from '../format'

const SECTIONS = [['geraete', 'Geräte'], ['tarif', 'Tarif'], ['benachrichtigungen', 'Benachrichtigungen'], ['import', 'Import'], ['system', 'System']]

export function SettingsPage({ live, params }) {
  const [section, setSection] = useState(params.get('s') || 'geraete')
  const [data, error, reload, setData] = useApi('/api/settings')
  const [msg, setMsg] = useState(null)
  const save = async (key, value) => {
    try {
      const res = await api(`/api/settings/${key}`, { method: 'PUT', body: value })
      setData(res)
      setMsg({ kind: 'ok', text: 'Gespeichert.' })
      setTimeout(() => setMsg(null), 2500)
    } catch (e) {
      setMsg({ kind: 'error', text: e.message })
    }
  }
  if (!data) return error ? <Notice kind="error">{error}</Notice> : <div class="skeleton" style={{ height: 400 }} />
  const s = data.settings
  return (
    <div class="stack">
      <div class="toolbar scroll-x"><Segmented value={section} onChange={setSection} options={SECTIONS} /></div>
      <a class="btn ghost small mobile-only" href="#/ereignisse">Ereignisse ansehen</a>
      {msg && <Notice kind={msg.kind === 'ok' ? 'ok' : 'error'}>{msg.text}</Notice>}
      {section === 'geraete' && <Devices devices={s.devices} meta={data.meta} live={live} save={save} />}
      {section === 'tarif' && <Tariff tariff={s.tariff} save={save} meta={data.meta} />}
      {section === 'benachrichtigungen' && <Notifications conf={s.notifications} meta={data.meta} save={save} />}
      {section === 'import' && <Import />}
      {section === 'system' && <System settings={s} meta={data.meta} save={save} />}
    </div>
  )
}

function Devices({ devices, meta, live, save }) {
  const [rows, setRows] = useState(devices)
  useEffect(() => setRows(devices), [devices])
  const states = Object.fromEntries((live?.devices || []).map((d) => [d.id, d]))
  const upd = (i, patch) => setRows(rows.map((r, j) => (i === j ? { ...r, ...patch } : r)))
  return (
    <Card title="Geräte (Modbus TCP)" subtitle="SMA: Port 502, Unit-ID 3. ABB Terra AC über das Modbus-TCP-Gateway.">
      {meta.simulation && <Notice>Simulationsmodus: Die Adressen zeigen auf den Simulator. Für die echten Geräte die IP-Adressen eintragen (z. B. 192.0.2.10) und den Simulationsmodus in der Konfiguration abschalten.</Notice>}
      <div class="device-edit">
        {rows.map((d, i) => {
          const st = states[d.id]
          return (
            <div class="device-row">
              <div class="device-row-head">
                <span class={`dot ${st?.online ? 'ok' : 'off'}`} />
                <input class="inline-input" value={d.name} onInput={(e) => upd(i, { name: e.currentTarget.value })} />
                <span class="muted small">{meta.device_kinds[d.kind]}</span>
                <Toggle checked={d.enabled} onChange={(v) => upd(i, { enabled: v })} label="aktiv" />
              </div>
              <div class="form-grid">
                <Field label="IP-Adresse / Host"><input value={d.host} placeholder="192.0.2.x" onInput={(e) => upd(i, { host: e.currentTarget.value.trim() })} /></Field>
                <Field label="Port"><input type="number" value={d.port} onInput={(e) => upd(i, { port: Number(e.currentTarget.value) })} /></Field>
                <Field label="Unit-ID"><input type="number" value={d.unit} onInput={(e) => upd(i, { unit: Number(e.currentTarget.value) })} /></Field>
              </div>
              {st && !st.online && st.last_error && <div class="muted small">Letzter Fehler: {st.last_error}</div>}
              {st?.online && <div class="muted small">Erreichbar, zuletzt {ago(st.last_ok)}</div>}
            </div>
          )
        })}
      </div>
      <div class="btn-row">
        <button class="btn primary" onClick={() => save('devices', rows)}>Geräte speichern</button>
        <button class="btn ghost" onClick={() => setRows([...rows, { id: `inv${rows.length + 1}`, name: 'Neuer Wechselrichter', kind: 'sma_inverter', host: '', port: 502, unit: 3, enabled: false }])}>Wechselrichter hinzufügen</button>
      </div>
      <p class="muted small">Netzbezug und Einspeisung liest Sonnenwerk vom Sunny Boy Storage, der sie vom Sunny Home Manager 2.0 bekommt (Register 30865/30867).</p>
    </Card>
  )
}

function Tariff({ tariff, save, meta }) {
  const [t, setT] = useState(tariff)
  useEffect(() => setT(tariff), [tariff])
  return (
    <Card title="Strompreis und Einspeisevergütung" subtitle={tariff.user_set ? 'Eigene Werte' : 'Noch Schätzwerte, bitte eintragen'}>
      <Segmented value={t.import_mode} onChange={(v) => setT({ ...t, import_mode: v })} options={[['dynamic', 'Börsenpreis + Aufschlag'], ['fixed', 'Fester Preis']]} />
      <div class="form-grid">
        {t.import_mode === 'fixed' ? (
          <Field label="Strompreis (ct/kWh, brutto)"><input type="number" step="0.01" value={t.import_ct} onInput={(e) => setT({ ...t, import_ct: Number(e.currentTarget.value) })} /></Field>
        ) : (
          <>
            <Field label="Aufschlag (ct/kWh, netto)" hint="Netzentgelte, Umlagen, Stromsteuer, Marge"><input type="number" step="0.01" value={t.dynamic_surcharge_ct} onInput={(e) => setT({ ...t, dynamic_surcharge_ct: Number(e.currentTarget.value) })} /></Field>
            <Field label="MwSt. (%)"><input type="number" step="1" value={t.vat_percent} onInput={(e) => setT({ ...t, vat_percent: Number(e.currentTarget.value) })} /></Field>
            <Field label="Ersatzpreis ohne Börsendaten (ct/kWh)"><input type="number" step="0.01" value={t.import_ct} onInput={(e) => setT({ ...t, import_ct: Number(e.currentTarget.value) })} /></Field>
          </>
        )}
        <Field label="Einspeisevergütung (ct/kWh)"><input type="number" step="0.01" value={t.feedin_ct} onInput={(e) => setT({ ...t, feedin_ct: Number(e.currentTarget.value) })} /></Field>
        <Field label="Grundpreis (€/Monat)" hint="nur zur Information"><input type="number" step="0.01" value={t.monthly_base_eur} onInput={(e) => setT({ ...t, monthly_base_eur: Number(e.currentTarget.value) })} /></Field>
      </div>
      <div class="muted small">Börsenpreise: {meta.price_status?.last ? `zuletzt ${ago(meta.price_status.last)}${meta.price_status.error ? `, Fehler: ${meta.price_status.error}` : `, ${meta.price_status.count} Werte`}` : 'noch nicht abgerufen'}.</div>
      <div class="btn-row"><button class="btn primary" onClick={() => save('tariff', t)}>Tarif speichern</button></div>
    </Card>
  )
}

function Notifications({ conf, meta, save }) {
  const [c, setC] = useState(conf)
  const [test, setTest] = useState(null)
  useEffect(() => setC(conf), [conf])
  const setCh = (name, patch) => setC({ ...c, [name]: { ...c[name], ...patch } })
  const runTest = async () => {
    setTest('…')
    try {
      await save('notifications', c)
      const r = await api('/api/notify/test', { method: 'POST' })
      setTest(Object.entries(r).map(([k, v]) => `${meta.channels[k]}: ${v}`).join(', '))
    } catch (e) { setTest(e.message) }
  }
  return (
    <>
      <Card title="Kanäle">
        <div class="channel">
          <Toggle checked={c.email.enabled} onChange={(v) => setCh('email', { enabled: v })} label="E-Mail über das SMTP-Relay" />
          <Field label="Empfänger (kommagetrennt)" hint={meta.smtp_configured ? `Absender ${meta.smtp_from}` : 'SMTP_HOST ist nicht konfiguriert'}>
            <input value={(c.email.to || []).join(', ')} onInput={(e) => setCh('email', { to: e.currentTarget.value.split(',').map((x) => x.trim()).filter(Boolean) })} />
          </Field>
        </div>
        <div class="channel">
          <Toggle checked={c.discord.enabled} onChange={(v) => setCh('discord', { enabled: v })} label="Discord (Webhook)" />
          <Field label="Webhook-URL"><input value={c.discord.webhook} onInput={(e) => setCh('discord', { webhook: e.currentTarget.value })} /></Field>
        </div>
        <div class="channel">
          <Toggle checked={c.telegram.enabled} onChange={(v) => setCh('telegram', { enabled: v })} label="Telegram (Bot)" />
          <div class="form-grid">
            <Field label="Bot-Token"><input value={c.telegram.token} onInput={(e) => setCh('telegram', { token: e.currentTarget.value })} /></Field>
            <Field label="Chat-ID"><input value={c.telegram.chat_id} onInput={(e) => setCh('telegram', { chat_id: e.currentTarget.value })} /></Field>
          </div>
        </div>
      </Card>
      <Card title="Wann benachrichtigen?">
        <div class="rules">
          {Object.entries(meta.rules).map(([key, label]) => (
            <Toggle checked={!!c.rules[key]} onChange={(v) => setC({ ...c, rules: { ...c.rules, [key]: v } })} label={label} />
          ))}
        </div>
        <div class="btn-row">
          <button class="btn primary" onClick={() => save('notifications', c)}>Speichern</button>
          <button class="btn" onClick={runTest}>Speichern und Testnachricht senden</button>
        </div>
        {test && <div class="muted small">{test}</div>}
      </Card>
    </>
  )
}

function Import() {
  const [file, setFile] = useState(null)
  const [preview, setPreview] = useState(null)
  const [result, setResult] = useState(null)
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(false)
  const [history, , reloadHistory] = useApi('/api/imports')
  const send = async (commit) => {
    if (!file) return
    setBusy(true); setErr(null)
    const fd = new FormData()
    fd.append('file', file)
    try {
      const r = await api(`/api/import/${commit ? 'commit' : 'preview'}`, { method: 'POST', body: fd })
      if (commit) { setResult(r); setPreview(null); reloadHistory() } else setPreview(r)
    } catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  const KIND = { interval: 'Intervallwerte', day: 'Tageswerte', month: 'Monatswerte' }
  return (
    <>
      <Card title="Sunny-Portal-Export importieren" subtitle="CSV aus dem Sunny Portal (Energie und Leistung / Analyse), Tag, Monat oder Jahr">
        <p class="muted small">Zuerst zeigt Sonnenwerk, welche Spalten erkannt wurden. Eine Datei lässt sich nur einmal importieren, und von Sonnenwerk selbst gemessene Werte werden nie überschrieben.</p>
        <input type="file" accept=".csv,text/csv,text/plain" onChange={(e) => { setFile(e.currentTarget.files[0]); setPreview(null); setResult(null) }} />
        <div class="btn-row">
          <button class="btn" disabled={!file || busy} onClick={() => send(false)}>Vorschau</button>
          <button class="btn primary" disabled={!preview || preview.already_imported || busy} onClick={() => send(true)}>Importieren</button>
        </div>
        {err && <Notice kind="error">{err}</Notice>}
        {preview && (
          <div class="preview">
            {preview.already_imported && <Notice kind="warn">Diese Datei wurde bereits importiert.</Notice>}
            <div>{preview.rows} Zeilen, {KIND[preview.kind]}, {preview.first} bis {preview.last}</div>
            <table><thead><tr><th>Spalte</th><th>wird zu</th><th>Einheit</th></tr></thead>
              <tbody>{preview.columns.map((c) => <tr><td>{c.header}</td><td>{FIELD_LABELS[c.field]}</td><td>{c.unit}</td></tr>)}</tbody></table>
          </div>
        )}
        {result && <Notice kind="ok">{result.written} Zeilen importiert.</Notice>}
      </Card>
      <Card title="Bisherige Importe">
        <div class="table-wrap"><table>
          <thead><tr><th>Datei</th><th>Art</th><th>Zeilen</th><th>Zeitraum</th><th>Importiert</th></tr></thead>
          <tbody>
            {(history || []).map((h) => <tr><td>{h.filename}</td><td>{KIND[h.kind]}</td><td>{h.rows}</td><td>{h.first} – {h.last}</td><td>{dateTime(h.ts)}</td></tr>)}
            {history && !history.length && <tr><td colspan="5" class="muted">Noch nichts importiert.</td></tr>}
          </tbody>
        </table></div>
      </Card>
    </>
  )
}

const FIELD_LABELS = { pv: 'Erzeugung', load: 'Verbrauch', import: 'Netzbezug', export: 'Einspeisung', bat_charge: 'Batterieladung', bat_discharge: 'Batterieentladung', ev: 'Auto', self: 'Eigenverbrauch', soc: 'Ladezustand' }

function System({ settings, meta, save }) {
  const [sys, , reload] = useApi('/api/system')
  const [ret, setRet] = useState(settings.retention)
  const [site, setSite] = useState(settings.site)
  const [purged, setPurged] = useState(null)
  const purge = async () => {
    if (!confirm('Alle simulierten Werte, Tage, Ladevorgänge und Ereignisse löschen?')) return
    setPurged(await api('/api/system/purge-sim', { method: 'POST' }))
    reload()
  }
  const st = sys?.storage
  return (
    <>
      <Card title="Speicherbedarf" subtitle="Grundlage für die spätere Festlegung der Aufbewahrung">
        {st && (
          <div class="stat-grid wide">
            <Stat label="Datenbank" value={bytes(st.db_bytes)} />
            <Stat label="pro Tag" value={st.bytes_per_day ? `${num(st.bytes_per_day / 1024)} KB` : '–'} />
            <Stat label="pro Jahr (Hochrechnung)" value={bytes(st.projected_bytes_per_year)} />
            <Stat label="Fünf-Minuten-Werte" value={num(st.rows.samples)} />
            <Stat label="Tage" value={num(st.rows.daily)} />
            <Stat label="Ereignisse" value={num(st.rows.events)} />
          </div>
        )}
      </Card>
      <Card title="Aufbewahrung">
        <div class="form-grid">
          <Field label="Fünf-Minuten-Werte (Tage)" hint="0 = unbegrenzt; Tageswerte bleiben immer"><input type="number" min="0" value={ret.samples_days} onInput={(e) => setRet({ ...ret, samples_days: Number(e.currentTarget.value) })} /></Field>
          <Field label="Ereignisse (Tage)" hint="0 = unbegrenzt"><input type="number" min="0" value={ret.events_days} onInput={(e) => setRet({ ...ret, events_days: Number(e.currentTarget.value) })} /></Field>
        </div>
        <div class="btn-row"><button class="btn primary" onClick={() => save('retention', ret)}>Speichern</button></div>
      </Card>
      <Card title="Anlage">
        <div class="form-grid">
          <Field label="Name"><input value={site.name} onInput={(e) => setSite({ ...site, name: e.currentTarget.value })} /></Field>
          <Field label="PV-Leistung (kWp)"><input type="number" step="0.1" value={site.pv_kwp} onInput={(e) => setSite({ ...site, pv_kwp: Number(e.currentTarget.value) })} /></Field>
        </div>
        <div class="btn-row"><button class="btn primary" onClick={() => save('site', site)}>Speichern</button></div>
      </Card>
      <Card title="Simulationsdaten">
        <p class="muted small">Werte aus dem Simulator sind markiert und lassen sich löschen, sobald die echten Geräte angebunden sind.</p>
        <button class="btn danger" onClick={purge}>Simulierte Daten löschen</button>
        {purged && <div class="muted small">Gelöscht: {Object.entries(purged).map(([k, v]) => `${k} ${v}`).join(', ')}</div>}
      </Card>
      <Card title="Info">
        <div class="muted small">Sonnenwerk {meta.version} · Anmeldung: {meta.auth === 'oidc' ? 'authentik (OIDC)' : 'keine (lokal)'} · {meta.simulation ? 'Simulationsmodus' : 'Echte Geräte'}</div>
      </Card>
    </>
  )
}
