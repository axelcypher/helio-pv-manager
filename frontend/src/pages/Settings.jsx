import { useEffect, useState } from 'preact/hooks'
import { api, useApi } from '../api'
import { Card, Field, Toggle, Notice, Segmented, Stat, DecimalInput } from '../components/ui'
import { num, kwh, dateTime, ago, bytes } from '../format'
import { ThemeSwitch } from '../theme'

const SECTIONS = [['geraete', 'Geräte'], ['daecher', 'Dachflächen'], ['tarif', 'Tarif'], ['benachrichtigungen', 'Benachrichtigungen'], ['import', 'Import'], ['system', 'System']]

export function SettingsPage({ live, params }) {
  const [section, setSection] = useState(params.get('s') || params.get('abschnitt') || 'geraete')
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
      {msg && <Notice kind={msg.kind === 'ok' ? 'ok' : 'error'}>{msg.text}</Notice>}
      {section === 'geraete' && <Devices devices={s.devices} meta={data.meta} live={live} save={save} />}
      {section === 'daecher' && <><FlowView flow={s.flow} save={save} /><Roofs roofs={s.roofs || []} buildings={Array.isArray(s.flow?.buildings) ? s.flow.buildings : []} save={save} /></>}
      {section === 'tarif' && <Tariff tariff={s.tariff} save={save} meta={data.meta} />}
      {section === 'benachrichtigungen' && <Notifications conf={s.notifications} meta={data.meta} save={save} />}
      {section === 'import' && <Import />}
      {section === 'system' && <System settings={s} meta={data.meta} save={save} />}
    </div>
  )
}

const ORIENTATIONS = ['', 'Nordost', 'Ost', 'Südost', 'Süd', 'Südwest', 'West', 'Nordwest', 'Nord']

function slug(name, taken) {
  const base = (name || 'dach').toLowerCase().replace(/ä/g, 'ae').replace(/ö/g, 'oe').replace(/ü/g, 'ue').replace(/ß/g, 'ss').replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 24).replace(/-$/, '') || 'dach'
  let id = base
  for (let n = 2; taken.has(id); n++) id = `${base}-${n}`
  return id
}

function fmtInput(i) {
  if (!i.online || i.power_w == null) return 'offline'
  const parts = [`${num(i.power_w / 1000, 2)} kW`]
  if (i.voltage_v != null) parts.push(`${num(i.voltage_v, 0)} V`)
  if (i.current_a != null) parts.push(`${num(i.current_a, 1)} A`)
  return parts.join(' · ')
}

/** Named roof areas: which inverter inputs feed which roof. */
/** Coordinates for the forecast (Open-Meteo) and the expected yield (PVGIS); a postcode or
 *  place name is enough, nothing more precise is needed. */
function Location({ site, setSite }) {
  const [q, setQ] = useState('')
  const [hits, setHits] = useState(null)
  const [err, setErr] = useState(null)
  const search = (e) => {
    e.preventDefault()
    setErr(null)
    api(`/api/geocode?q=${encodeURIComponent(q.trim())}`).then((r) => setHits(r.results)).catch((x) => setErr(x.message))
  }
  return (
    <div class="location">
      <div class="form-grid">
        <Field label="Breitengrad" hint="für Wetterprognose und Ertragserwartung"><DecimalInput optional min={-90} max={90} value={site.lat} onValue={(v) => setSite((x) => ({ ...x, lat: v }))} /></Field>
        <Field label="Längengrad"><DecimalInput optional min={-180} max={180} value={site.lon} onValue={(v) => setSite((x) => ({ ...x, lon: v }))} /></Field>
      </div>
      <form class="inline-search" onSubmit={search}>
        <input value={q} placeholder="Postleitzahl oder Ort suchen" aria-label="Postleitzahl oder Ort" maxLength={80} onInput={(e) => setQ(e.currentTarget.value)} />
        <button class="btn small" disabled={q.trim().length < 2}>Suchen</button>
      </form>
      {err && <div class="notice error small">{err}</div>}
      {hits && (hits.length ? (
        <ul class="plain-list">
          {hits.map((h) => <li><button type="button" class="link" onClick={() => { setSite((x) => ({ ...x, lat: h.lat, lon: h.lon })); setHits(null) }}>{h.name}</button> <span class="faint small">{num(h.lat, 2)}, {num(h.lon, 2)}</span></li>)}
        </ul>
      ) : <p class="muted small">Nichts gefunden.</p>)}
      <p class="faint small">Die Suche schickt den eingegebenen Text an den kostenlosen Dienst Open-Meteo; die Postleitzahl reicht. Für Prognose und Ertragserwartung gehen die Koordinaten und je Dachfläche Neigung und Ausrichtung an Open-Meteo und PVGIS (EU-Kommission), an PVGIS zusätzlich die kWp; keine Adresse.</p>
    </div>
  )
}

function Roofs({ roofs, buildings, save }) {
  const [ov] = useApi('/api/roofs', [], 15000)
  const [rows, setRows] = useState(roofs)
  useEffect(() => setRows(roofs), [roofs])
  const inputs = ov?.inputs || []
  const owner = {}
  rows.forEach((r, idx) => r.inputs.forEach((k) => { owner[k] = idx }))
  const upd = (idx, patch) => setRows((rs) => rs.map((r, j) => (j === idx ? { ...r, ...patch } : r)))
  const toggle = (idx, key) => upd(idx, { inputs: rows[idx].inputs.includes(key) ? rows[idx].inputs.filter((k) => k !== key) : [...rows[idx].inputs, key] })
  const add = () => setRows((rs) => {
    const name = `Dach ${rs.length + 1}`
    return [...rs, { id: slug(name, new Set(rs.map((r) => r.id))), name, inputs: [], kwp: null, orientation: '' }]
  })
  /** One area per guessed direction; inputs without a guess stay on their own. */
  const suggest = () => {
    const ids = new Set()
    const groups = new Map()
    for (const i of inputs) {
      const key = i.suggestion || i.id
      if (!groups.has(key)) groups.set(key, { name: i.suggestion ? `Dach ${i.suggestion}` : i.label, orientation: i.suggestion || '', inputs: [] })
      groups.get(key).inputs.push(i.id)
    }
    setRows([...groups.values()].map((g) => {
      const id = slug(g.name, ids); ids.add(id)
      return { id, name: g.name.slice(0, 40), inputs: g.inputs, kwp: null, orientation: g.orientation }
    }))
  }
  return (
    <>
      <Card title="Eingänge der Wechselrichter" subtitle="Jeder Eingang (MPP-Tracker) hängt an einer Modulgruppe. Die Himmelsrichtung schätzt Helio aus dem Tagesverlauf der letzten 14 Tage.">
        {!ov ? <div class="skeleton" style={{ height: 120 }} /> : inputs.length === 0 ? <p class="muted">Noch keine Eingangsdaten. Sie erscheinen, sobald die Wechselrichter erreichbar sind.</p> : (
          <div class="table-wrap">
            <table class="stack-table">
              <thead><tr><th>Eingang</th><th>Jetzt</th><th class="num">Heute</th><th>Vermutete Richtung</th><th>Dachfläche</th></tr></thead>
              <tbody>
                {inputs.map((i) => (
                  <tr key={i.id}>
                    <td class="st-title">{i.label}</td>
                    <td data-label="Jetzt" class="muted">{fmtInput(i)}</td>
                    <td data-label="Heute" class="num">{kwh(i.today_wh)}</td>
                    <td data-label="Vermutete Richtung">{i.suggestion ? <span class="chip" title={i.shift_h != null ? `Schwerpunkt ${i.shift_h > 0 ? '+' : ''}${num(i.shift_h, 1)} h gegenüber der Gesamtanlage (relativ geschätzt)` : ''}>{i.suggestion}</span> : <span class="muted">noch unklar</span>}</td>
                    <td data-label="Dachfläche">{owner[i.id] != null ? rows[owner[i.id]].name : <span class="muted">nicht zugeordnet</span>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
      <Card title="Dachflächen" subtitle="Ohne eigene Einteilung zeigt das Dashboard jeden Eingang als eigene Fläche." actions={inputs.length > 0 && <button class="btn small" onClick={suggest}>Vorschlag übernehmen</button>}>
        {rows.length === 0 && <p class="muted">Noch keine Dachflächen angelegt.</p>}
        {rows.map((r, idx) => (
          <div class="roof-edit" key={r.id}>
            <div class="form-grid">
              <Field label="Name"><input maxLength={40} value={r.name} onInput={(e) => upd(idx, { name: e.currentTarget.value })} /></Field>
              <Field label="Ausrichtung">
                <select value={r.orientation || ''} onChange={(e) => upd(idx, { orientation: e.currentTarget.value })}>
                  {ORIENTATIONS.map((o) => <option key={o} value={o}>{o || 'keine Angabe'}</option>)}
                </select>
              </Field>
              <Field label="Leistung (kWp)" hint="für Ertrag je kWp, Erwartung und Prognose"><DecimalInput optional min={0} max={100} value={r.kwp} onValue={(v) => upd(idx, { kwp: v })} /></Field>
              <Field label="Neigung (Grad)" hint="leer = 30°"><DecimalInput optional min={0} max={90} value={r.tilt} onValue={(v) => upd(idx, { tilt: v })} /></Field>
              <Field label="Gebäude" hint="für die Hausansicht">
                <select value={r.building || ''} onChange={(e) => upd(idx, { building: e.currentTarget.value })}>
                  <option value="">keinem Gebäude</option>
                  {buildings.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}
                </select>
              </Field>
            </div>
            <div class="input-picks" role="group" aria-label={`Eingänge für ${r.name}`}>
              {inputs.map((i) => {
                const taken = owner[i.id] != null && owner[i.id] !== idx
                return (
                  <label key={i.id} class={`input-pick${taken ? ' taken' : ''}`} title={taken ? `gehört zu ${rows[owner[i.id]].name}` : ''}>
                    <input type="checkbox" checked={r.inputs.includes(i.id)} disabled={taken} onChange={() => toggle(idx, i.id)} />
                    {i.label}
                  </label>
                )
              })}
              {r.inputs.filter((k) => !inputs.some((i) => i.id === k)).map((k) => (
                <label key={k} class="input-pick"><input type="checkbox" checked onChange={() => toggle(idx, k)} />{k}</label>
              ))}
            </div>
            <div class="btn-row"><button class="btn ghost small" onClick={() => setRows((rs) => rs.filter((_, j) => j !== idx))}>Entfernen</button></div>
          </div>
        ))}
        <div class="btn-row">
          <button class="btn" onClick={add} disabled={rows.length >= 12}>Dachfläche hinzufügen</button>
          <button class="btn primary" onClick={() => save('roofs', rows.map((r) => ({ ...r, name: r.name.trim(), kwp: r.kwp || null, tilt: r.tilt ?? null, orientation: r.orientation || null, building: r.building || null })))}>Dachflächen speichern</button>
        </div>
      </Card>
    </>
  )
}

const TILES = [['modul', 'PV-Modul'], ['haupthaus', 'Haupthaus'], ['gartenhaus', 'Gartenhaus'], ['schuppen', 'Schuppen']]
const TILE_KINDS = TILES.map(([k]) => k)
const VIEWS = [['icons', 'Symbole'], ['house', 'Hausansicht']]

/** How the energy flow on the overview looks, and which buildings the house view shows. */
function FlowView({ flow, save }) {
  const norm = (x) => ({ view: x?.view === 'house' ? 'house' : 'icons', buildings: Array.isArray(x?.buildings) ? x.buildings.filter((b, i, all) => b && typeof b.id === 'string' && all.findIndex((o) => o?.id === b.id) === i).map((b) => ({ ...b, name: typeof b.name === 'string' ? b.name : '' })) : [] })
  const [f, setF] = useState(() => norm(flow))
  useEffect(() => setF(norm(flow)), [flow])
  const upd = (idx, patch) => setF((x) => ({ ...x, buildings: x.buildings.map((b, j) => (j === idx ? { ...b, ...patch } : b)) }))
  const move = (idx, d) => setF((x) => { const bs = [...x.buildings]; [bs[idx + d], bs[idx]] = [bs[idx], bs[idx + d]]; return { ...x, buildings: bs } })
  const add = () => setF((x) => {
    // a fresh id, so roof areas of a removed building never attach to the new one
    const name = `Gebäude ${x.buildings.length + 1}`
    return { ...x, buildings: [...x.buildings, { id: slug(`g-${Date.now().toString(36)}`, new Set(x.buildings.map((b) => b.id))), name, tile: 'modul' }] }
  })
  return (
    <Card title="Energiefluss" subtitle="Die Symbolansicht zeigt die Anlage als Ganzes. Die Hausansicht zeigt jedes Gebäude als eigene Kachel, mit einer Leitung je Dachfläche.">
      <Field label="Ansicht auf der Übersicht"><div class="fit"><Segmented value={f.view} onChange={(v) => setF((x) => ({ ...x, view: v }))} options={VIEWS} /></div></Field>
      {f.view === 'house' && (
        <>
          <p class="muted small">Bis zu 4 Gebäude mit Photovoltaik, von links nach rechts. Welche Dachfläche zu welchem Gebäude gehört, stellst du unten bei den Dachflächen ein. Dachflächen eines entfernten Gebäudes erscheinen als „Weitere Flächen“.</p>
          {f.buildings.map((b, idx) => (
            <div class="roof-edit flow-building" key={b.id}>
              <img src={`tiles/${TILE_KINDS.includes(b.tile) ? b.tile : 'modul'}-light.svg`} class="tile-preview tile-light" alt="" />
              <img src={`tiles/${TILE_KINDS.includes(b.tile) ? b.tile : 'modul'}-dark.svg`} class="tile-preview tile-dark" alt="" />
              <div class="form-grid grow">
                <Field label="Name"><input maxLength={40} value={b.name} onInput={(e) => upd(idx, { name: e.currentTarget.value })} /></Field>
                <Field label="Kachel">
                  <select value={b.tile} onChange={(e) => upd(idx, { tile: e.currentTarget.value })}>
                    {TILES.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                  </select>
                </Field>
              </div>
              <div class="btn-row">
                <button class="btn ghost small" disabled={idx === 0} onClick={() => move(idx, -1)} aria-label={`${b.name} weiter nach links`} title="weiter nach links">← links</button>
                <button class="btn ghost small" disabled={idx === f.buildings.length - 1} onClick={() => move(idx, 1)} aria-label={`${b.name} weiter nach rechts`} title="weiter nach rechts">rechts →</button>
                <button class="btn danger small" onClick={() => setF((x) => ({ ...x, buildings: x.buildings.filter((_, j) => j !== idx) }))}>Entfernen</button>
              </div>
            </div>
          ))}
        </>
      )}
      <div class="btn-row">
        {f.view === 'house' && <button class="btn" onClick={add} disabled={f.buildings.length >= 4}>Gebäude hinzufügen</button>}
        <button class="btn primary" disabled={f.buildings.some((b) => !b.name.trim())} onClick={() => save('flow', { view: f.view, buildings: f.buildings.map((b) => ({ ...b, name: b.name.trim() })) })}>Ansicht speichern</button>
      </div>
    </Card>
  )
}

const NEW_DEVICE = {
  sma_inverter: { name: 'Neuer Wechselrichter', port: 502, unit: 3, function: 4, transport: 'tcp' },
  sma_hybrid: { name: 'Hybrid-Wechselrichter', port: 502, unit: 3, function: 4, transport: 'tcp', grid_meter: true },
  sma_storage: { name: 'Batteriespeicher', port: 502, unit: 3, function: 4, transport: 'tcp' },
  sma_energy_meter: { name: 'Home Manager', port: 9522, serial: '', multicast: true },
  abb_terra_ac: { name: 'Wallbox', port: 8080, unit: 1, function: 3, transport: 'rtu_over_tcp', register_map: 'abb_v1.7' },
  helio_obd: { name: 'Auto', port: 8080 },
}

// standard state-of-charge request; other requests are entered by the name the adapter reports
const DEFAULT_FORMULA = { probe: 'obd_015b', byte_index: 2, byte_count: 1, scale: 100 / 255, offset: 0 }

/** Formula with which Helio computes the state of charge from the adapter's discovery answers
 * while the adapter has no formula of its own; empty = standard PID 015B (A × 100 / 255). */
function SocFormula({ dev, onChange }) {
  const f = dev.soc_formula || null
  const set = (patch) => onChange({ ...DEFAULT_FORMULA, ...(f || {}), ...patch })
  return (
    <div class="form-grid">
      <Field label="Akkustand aus Anfrage" hint="solange der Adapter keine eigene Formel hat; Helio zeigt den Wert dann mit „ca.“">
        <input value={f?.probe || ''} maxLength={32} placeholder="Standard (obd_015b)" onChange={(e) => { const probe = e.currentTarget.value.trim().toLowerCase(); onChange(probe ? { ...DEFAULT_FORMULA, ...(f || {}), probe } : null) }} />
      </Field>
      {f && <Field label="Byte (ab 0)"><DecimalInput min={0} max={63} value={f.byte_index} onValue={(v) => set({ byte_index: Math.trunc(v) })} /></Field>}
      {f && (
        <Field label="Länge">
          <select value={f.byte_count || 1} onChange={(e) => set({ byte_count: Number(e.currentTarget.value) })}><option value="1">1 Byte</option><option value="2">2 Bytes</option></select>
        </Field>
      )}
      {f && <Field label="Faktor"><DecimalInput min={-1000} max={1000} value={f.scale} onValue={(v) => set({ scale: v })} /></Field>}
      {f && <Field label="Versatz"><DecimalInput min={-1000} max={1000} value={f.offset} onValue={(v) => set({ offset: v })} /></Field>}
    </div>
  )
}

function Devices({ devices, meta, live, save }) {
  const [rows, setRows] = useState(devices)
  const [kind, setKind] = useState('sma_inverter')
  useEffect(() => setRows(devices), [devices])
  const states = Object.fromEntries((live?.devices || []).map((d) => [d.id, d]))
  const upd = (i, patch) => setRows(rows.map((r, j) => (i === j ? { ...r, ...patch } : r)))
  const int = (v) => (v === '' ? '' : Math.trunc(Number(v)))
  const add = () => {
    let n = rows.length + 1
    while (rows.some((r) => r.id === `${kind.split('_')[1]}${n}`)) n++
    setRows([...rows, { id: `${kind.split('_')[1]}${n}`, kind, host: '', enabled: false, allow_writes: false, ...NEW_DEVICE[kind] }])
  }
  return (
    <Card title="Geräte" subtitle="SMA per Modbus TCP (Port 502, Unit 3). Wallbox über das Gateway (RTU über TCP).">
      {meta.simulation && <Notice>Simulationsmodus: Die Adressen zeigen auf den Simulator. Für die echten Geräte den Simulationsmodus in der Konfiguration abschalten.</Notice>}
      <div class="device-edit">
        {rows.map((d, i) => {
          const st = states[d.id]
          const speedwire = d.kind === 'sma_energy_meter'
          // the car adapter (helio-obd) sleeps while the car rests: unreachable is normal there
          const sleepy = d.kind === 'helio_obd'
          const modbus = !speedwire && !sleepy
          const writable = ['abb_terra_ac', 'sma_storage', 'sma_hybrid'].includes(d.kind)
          return (
            <div class="device-row">
              <div class="device-row-head">
                <span class={`dot ${!d.enabled ? '' : st?.online ? 'ok' : 'off'}`} title={!d.enabled ? 'ausgeschaltet' : st?.online ? 'erreichbar' : 'nicht erreichbar'} />
                <input class="inline-input" value={d.name} aria-label="Name" onInput={(e) => upd(i, { name: e.currentTarget.value })} />
                <span class="muted small">{meta.device_kinds[d.kind]}</span>
                <Toggle checked={d.enabled} onChange={(v) => upd(i, { enabled: v })} label={d.enabled ? 'an' : 'aus'} />
              </div>
              {st?.online && <div class="muted small">Erreichbar, zuletzt {ago(st.last_ok)}</div>}
              {st && !st.online && sleepy && <div class="muted small">Schläft, solange das Auto ruht (normal). Zuletzt erreichbar: {ago(st.last_ok)}</div>}
              {st && !st.online && !sleepy && st.last_error && <div class="muted small">Nicht erreichbar. Letzter Fehler: {st.last_error}</div>}
              {sleepy && <div class="muted small">Nur Anzeige: Helio liest den Akkustand, die Ladesteuerung nutzt ihn nicht.</div>}
              <details class="expert">
              <summary>Verbindung und Rechte (für Fachleute)</summary>
              <div class="form-grid">
                <Field label={speedwire ? 'Absender (optional)' : 'IP-Adresse / Host'}><input value={d.host} placeholder="z. B. 192.0.2.10" onInput={(e) => upd(i, { host: e.currentTarget.value.trim() })} /></Field>
                <Field label={speedwire ? 'UDP-Port' : sleepy ? 'HTTP-Port' : 'Port'}><input type="number" value={d.port} onInput={(e) => upd(i, { port: int(e.currentTarget.value) })} /></Field>
                {modbus && <Field label="Unit-ID"><input type="number" value={d.unit} onInput={(e) => upd(i, { unit: int(e.currentTarget.value) })} /></Field>}
                {modbus && (
                  <Field label="Verbindung">
                    <select value={d.transport || 'tcp'} onChange={(e) => upd(i, { transport: e.currentTarget.value })}>
                      <option value="tcp">Modbus TCP</option><option value="rtu_over_tcp">RTU über TCP</option>
                    </select>
                  </Field>
                )}
                {modbus && (
                  <Field label="Lesefunktion">
                    <select value={d.function || (d.kind.startsWith('sma') ? 4 : 3)} onChange={(e) => upd(i, { function: Number(e.currentTarget.value) })}>
                      <option value="4">FC 4 (Input)</option><option value="3">FC 3 (Holding)</option>
                    </select>
                  </Field>
                )}
                {speedwire && <Field label="Seriennummer" hint="leer = jede"><input value={d.serial || ''} onInput={(e) => upd(i, { serial: e.currentTarget.value.trim() })} /></Field>}
              </div>
              {sleepy && <SocFormula dev={d} onChange={(f) => upd(i, { soc_formula: f })} />}
              {(d.kind === 'sma_inverter' || d.kind === 'sma_hybrid') && <Toggle checked={!!d.grid_meter} onChange={(v) => upd(i, { grid_meter: v })} label="liefert Netzbezug und Einspeisung (vom Home Manager)" />}
              {writable && (
                <Toggle checked={!!d.allow_writes} onChange={(v) => upd(i, { allow_writes: v })} label="Helio darf an dieses Gerät schreiben (steuern)" />
              )}
              <button class="btn link small" onClick={() => confirm(`${d.name} entfernen?`) && setRows(rows.filter((_, j) => j !== i))}>Gerät entfernen</button>
              </details>
            </div>
          )
        })}
      </div>
      <div class="btn-row">
        <select value={kind} onChange={(e) => setKind(e.currentTarget.value)} aria-label="Gerätetyp" style={{ width: 'auto' }}>
          {Object.entries(meta.device_kinds).map(([k, label]) => <option value={k}>{label}</option>)}
        </select>
        <button class="btn ghost" onClick={add}>Gerät hinzufügen</button>
      </div>
      <div class="btn-row">
        <button class="btn primary" onClick={() => save('devices', rows)}>Geräte speichern</button>
      </div>
      <p class="muted small">Steuern darf Helio ein Gerät nur, wenn es hier freigegeben ist.</p>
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
          <Field label="Strompreis (ct/kWh, brutto)" hint="1 bis 150"><DecimalInput min={1} max={150} value={t.import_ct} onValue={(v) => setT((x) => ({ ...x, import_ct: v }))} /></Field>
        ) : (
          <>
            <Field label="Aufschlag (ct/kWh, netto)" hint="Netzentgelte, Umlagen, Stromsteuer, Marge"><DecimalInput min={0} max={100} value={t.dynamic_surcharge_ct} onValue={(v) => setT((x) => ({ ...x, dynamic_surcharge_ct: v }))} /></Field>
            <Field label="MwSt. (%)"><DecimalInput min={0} max={100} value={t.vat_percent} onValue={(v) => setT((x) => ({ ...x, vat_percent: v }))} /></Field>
            <Field label="Ersatzpreis ohne Börsendaten (ct/kWh)" hint="1 bis 150"><DecimalInput min={1} max={150} value={t.import_ct} onValue={(v) => setT((x) => ({ ...x, import_ct: v }))} /></Field>
          </>
        )}
        <Field label="Einspeisevergütung (ct/kWh)" hint="0 bis 100"><DecimalInput min={0} max={100} value={t.feedin_ct} onValue={(v) => setT((x) => ({ ...x, feedin_ct: v }))} /></Field>
        <Field label="Grundpreis (€/Monat)" hint="wird in den Finanzen anteilig ausgewiesen"><DecimalInput min={0} max={200} value={t.monthly_base_eur} onValue={(v) => setT((x) => ({ ...x, monthly_base_eur: v }))} /></Field>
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
  const runWeekly = async () => {
    setTest('…')
    try {
      await save('notifications', c)
      const r = await api('/api/notify/weekly', { method: 'POST' })
      setTest(Object.entries(r).map(([k, v]) => `${meta.channels[k]}: ${v}`).join(', '))
    } catch (e) { setTest(e.message) }
  }
  return (
    <>
      <Card title="Kanäle">
        <div class="channel">
          <Toggle checked={c.email.enabled && meta.smtp_configured} disabled={!meta.smtp_configured} onChange={(v) => setCh('email', { enabled: v })} label="E-Mail über das SMTP-Relay" />
          <Field label="Empfänger (kommagetrennt)" hint={meta.smtp_configured ? `Absender ${meta.smtp_from}` : 'Noch nicht verfügbar: der Mailserver ist für Helio noch nicht eingerichtet'}>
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
          <button class="btn" onClick={runWeekly}>Wochenbericht jetzt senden</button>
        </div>
        {test && <div class="muted small">{test}</div>}
      </Card>
    </>
  )
}

function Import() {
  const [files, setFiles] = useState([])
  const [previews, setPreviews] = useState(null)
  const [results, setResults] = useState(null)
  const [err, setErr] = useState(null)
  const [busy, setBusy] = useState(false)
  const [history, , reloadHistory] = useApi('/api/imports')
  // one file after the other (a week export each); a failed file does not stop the rest
  const send = async (commit) => {
    if (!files.length) return
    setBusy(true); setErr(null)
    const out = []
    for (const file of files) {
      const fd = new FormData()
      fd.append('file', file)
      try {
        out.push({ name: file.name, ...(await api(`/api/import/${commit ? 'commit' : 'preview'}`, { method: 'POST', body: fd })) })
      } catch (e) { out.push({ name: file.name, error: e.message }) }
      if (commit) setResults([...out])
    }
    if (commit) { setResults(out); setPreviews(null); reloadHistory() } else setPreviews(out)
    setBusy(false)
  }
  const preview = previews && previews.find((p) => !p.error)
  const importable = previews && previews.some((p) => !p.error && !p.already_imported)
  const KIND = { interval: 'Intervallwerte', day: 'Tageswerte', month: 'Monatswerte' }
  return (
    <>
      <Card title="Sunny-Portal-Export importieren" subtitle="CSV aus dem Sunny Portal (Energie und Leistung / Analyse), Tag, Monat oder Jahr">
        <p class="muted small">Im Sunny Portal unter „Analyse Pro“ Wochen als CSV exportieren und hier auswählen, auch mehrere auf einmal. Helio zeigt vorher, was erkannt wurde, und überschreibt nie eigene Messwerte.</p>
        <input type="file" multiple accept=".csv,text/csv,text/plain" onChange={(e) => { setFiles([...e.currentTarget.files]); setPreviews(null); setResults(null); setErr(null) }} />
        <div class="btn-row">
          <button class="btn" disabled={!files.length || busy} onClick={() => send(false)}>Vorschau</button>
          <button class="btn primary" disabled={!importable || busy} onClick={() => send(true)}>{files.length > 1 ? `${files.length} Dateien importieren` : 'Importieren'}</button>
          {busy && <span class="muted small">Bitte warten …</span>}
        </div>
        {err && <Notice kind="error">{err}</Notice>}
        {previews && (
          <div class="preview">
            <div class="table-wrap"><table><thead><tr><th>Datei</th><th>Zeitraum</th><th>Zeilen</th><th>Stand</th></tr></thead>
              <tbody>{previews.map((p) => <tr><td>{p.name}</td><td>{p.error ? '–' : `${fmtWhen(p.first)} – ${fmtWhen(p.last)}`}</td><td>{p.error ? '–' : `${p.rows} (${KIND[p.kind]})`}</td><td>{p.error ? <span class="tag bad">{p.error}</span> : p.already_imported ? <span class="tag">bereits importiert</span> : <span class="tag ok">bereit</span>}</td></tr>)}</tbody></table></div>
            {preview && (
              <>
                <div class="muted small">Erkannte Spalten{preview.plant ? ` (Anlage ${preview.plant})` : ''}:</div>
                <div class="table-wrap"><table><thead><tr><th>Spalte</th><th>wird zu</th><th>Einheit</th></tr></thead>
                  <tbody>{preview.columns.map((c) => <tr><td>{c.header}</td><td>{c.field === 'inverter' ? `Wechselrichter ${c.device}` : FIELD_LABELS[c.field]}</td><td>{c.unit}</td></tr>)}</tbody></table></div>
                {preview.ignored?.length > 0 && <div class="muted small">Nicht übernommen: {preview.ignored.join(' · ')}</div>}
              </>
            )}
          </div>
        )}
        {results && <Notice kind={results.some((r) => r.error) ? 'warn' : 'ok'}>{results.filter((r) => !r.error).reduce((a, r) => a + (r.written || 0), 0)} Zeilen aus {results.filter((r) => !r.error).length} Datei(en) importiert.{results.filter((r) => r.error).map((r) => ` ${r.name}: ${r.error}.`).join('')}</Notice>}
      </Card>
      <Card title="Bisherige Importe">
        <div class="table-wrap"><table>
          <thead><tr><th>Datei</th><th>Art</th><th>Zeilen</th><th>Zeitraum</th><th>Importiert</th></tr></thead>
          <tbody>
            {(history || []).map((h) => <tr><td>{h.filename}</td><td>{KIND[h.kind]}</td><td>{h.rows}</td><td>{fmtWhen(h.first)} – {fmtWhen(h.last)}</td><td>{dateTime(h.ts)}</td></tr>)}
            {history && !history.length && <tr><td colspan="5" class="muted">Noch nichts importiert.</td></tr>}
          </tbody>
        </table></div>
      </Card>
    </>
  )
}

function fmtWhen(v) {
  if (!v) return '–'
  const m = String(v).match(/^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2}))?/)
  if (!m) return v
  return `${m[3]}.${m[2]}.${m[1]}${m[4] ? ` ${m[4]}:${m[5]}` : ''}`
}

const PURGE_LABELS = { samples: 'Fünf-Minuten-Werte', inverter_samples: 'Wechselrichter-Werte', daily: 'Tage', inverter_daily: 'Wechselrichter-Tage', events: 'Ereignisse', ev_sessions: 'Ladevorgänge' }

const FIELD_LABELS = { pv: 'Erzeugung', load: 'Verbrauch', import: 'Netzbezug', export: 'Einspeisung', bat_charge: 'Batterieladung', bat_discharge: 'Batterieentladung', ev: 'Auto', self: 'Direkt-/Eigenverbrauch', soc: 'Ladezustand' }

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
          <Field label="Fünf-Minuten-Werte (Tage)" hint="0 = unbegrenzt; Tageswerte bleiben immer"><DecimalInput min={0} value={ret.samples_days} onValue={(v) => setRet((x) => ({ ...x, samples_days: v }))} /></Field>
          <Field label="Ereignisse (Tage)" hint="0 = unbegrenzt"><DecimalInput min={0} value={ret.events_days} onValue={(v) => setRet((x) => ({ ...x, events_days: v }))} /></Field>
        </div>
        <div class="btn-row"><button class="btn primary" onClick={() => save('retention', ret)}>Speichern</button></div>
      </Card>
      <Card title="Anlage">
        <div class="form-grid">
          <Field label="Name"><input value={site.name} onInput={(e) => setSite({ ...site, name: e.currentTarget.value })} /></Field>
          <Field label="PV-Leistung (kWp)" hint="für den spezifischen Ertrag"><DecimalInput value={site.pv_kwp} onValue={(v) => setSite((x) => ({ ...x, pv_kwp: v }))} /></Field>
          <Field label="Batteriekapazität (kWh)"><DecimalInput min={0} value={site.battery_kwh} onValue={(v) => setSite((x) => ({ ...x, battery_kwh: v }))} /></Field>
          <Field label="Inbetriebnahme"><input type="date" value={site.commissioned || ''} onInput={(e) => setSite({ ...site, commissioned: e.currentTarget.value })} /></Field>
          <Field label="CO₂ je kWh Netzstrom (g)" hint="Umweltbundesamt, Strommix 2023: 380 g"><DecimalInput value={site.co2_g_per_kwh} onValue={(v) => setSite((x) => ({ ...x, co2_g_per_kwh: v }))} /></Field>
        </div>
        <Location site={site} setSite={setSite} />
        <div class="btn-row"><button class="btn primary" onClick={() => save('site', site)}>Speichern</button></div>
      </Card>
      {meta.simulation && <Card title="Simulationsdaten">
        <p class="muted small">Werte aus dem Simulator sind markiert und lassen sich löschen, sobald die echten Geräte angebunden sind.</p>
        <button class="btn danger" onClick={purge}>Simulierte Daten löschen</button>
        {purged && <div class="muted small">Gelöscht: {Object.entries(purged).map(([k, v]) => `${PURGE_LABELS[k] || k}: ${num(v)}`).join(', ')}</div>}
      </Card>}
      <Card title="Darstellung">
        <ThemeSwitch />
      </Card>
      <Card title="Info">
        <div class="muted small">Helio {meta.version} · Anmeldung: {meta.auth === 'oidc' ? 'authentik (OIDC)' : 'keine (lokal)'} · {meta.simulation ? 'Simulationsmodus' : 'Echte Geräte'}</div>
      </Card>
    </>
  )
}
