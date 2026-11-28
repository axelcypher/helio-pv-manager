import { useEffect, useState } from 'preact/hooks'
import { api, useApi } from '../api'
import { Card, Stat, Toggle, Field, Notice } from '../components/ui'
import { power, kwh, num, eur, dateTime, duration } from '../format'

const MODE_INFO = {
  off: { title: 'Aus', text: 'Die Wallbox pausiert, bis ein anderer Modus gewählt wird.' },
  pv: { title: 'Nur PV', text: 'Lädt nur mit Sonnenüberschuss, startet und stoppt mit Verzögerung.' },
  minpv: { title: 'Min + PV', text: 'Lädt immer mit Mindeststrom, Überschuss obendrauf.' },
  now: { title: 'Sofort', text: 'Volle Leistung, egal woher der Strom kommt.' },
}

export function Charging({ live }) {
  const [data, error, reload, setData] = useApi('/api/charging', [], 10000)
  const [sessions] = useApi('/api/ev/sessions?limit=30', [], 60000)
  const [msg, setMsg] = useState(null)
  const [draft, setDraft] = useState(null)
  useEffect(() => { if (data && !draft) setDraft(data.settings) }, [data])
  const s = draft || data?.settings
  const wb = live?.wallbox
  const ctl = live?.control || data?.state

  const save = async (patch) => {
    setDraft({ ...s, ...patch })
    try {
      const res = await api('/api/charging', { method: 'PUT', body: patch })
      setData(res)
      setDraft(res.settings)
      setMsg(null)
    } catch (e) {
      setMsg(e.message)
      setDraft(data.settings)
    }
  }

  if (!s) return error ? <Notice kind="error">{error}</Notice> : <div class="skeleton" style={{ height: 400 }} />
  const perAmp = s.voltage * s.phases
  return (
    <div class="grid charging">
      <Card title="Wallbox" class="span-2">
        <div class="wallbox-head">
          <div class={`state-pill big ${wb?.charging ? 'charging' : wb?.plugged ? 'plugged' : ''}`}>{wb ? wb.state_text : 'Nicht erreichbar'}</div>
          <div class="muted">{ctl?.reason}</div>
        </div>
        <div class="stat-grid wide">
          <Stat big label="Ladeleistung" value={power(wb?.power_w)} sub={wb ? `${wb.current_a.map((a) => num(a, 1)).join(' / ')} A` : ''} />
          <Stat big label="Diese Sitzung" value={kwh(wb?.session_wh)} sub={data?.session ? `${num(data.session.energy_wh ? ((data.session.pv_wh + data.session.bat_wh) / data.session.energy_wh) * 100 : 0)} % aus PV/Batterie` : ''} />
          <Stat big label="Vorgabe" value={ctl?.target_a != null ? (ctl.target_a >= 6 ? `${num(ctl.target_a)} A` : 'Pause') : '–'} sub={wb ? `Wallbox meldet ${num(wb.current_limit_a, 1)} A` : ''} />
          <Stat big label="Verfügbar fürs Auto" value={power(ctl?.available_w)} sub={`Start ab ${power(s.min_a * perAmp)}`} />
        </div>
        {ctl?.fallback_detected && <Notice kind="warn">Die Wallbox folgt der Vorgabe nicht (Rückfallbetrieb?).</Notice>}
        {ctl?.storage_hold && <Notice>Die Batterie ist gerade gesperrt, damit sie nicht ins Auto entlädt.</Notice>}
        {!data?.control_enabled && <Notice kind="warn">Die Ladesteuerung ist per Konfiguration abgeschaltet (nur Anzeige).</Notice>}
      </Card>

      <Card title="Lademodus" class="span-2">
        <div class="modes">
          {Object.entries(MODE_INFO).map(([key, m]) => (
            <button type="button" class={`mode ${s.mode === key ? 'active' : ''} mode-${key}`} onClick={() => save({ mode: key })}>
              <span class="mode-title">{m.title}</span>
              <span class="mode-text">{m.text}</span>
            </button>
          ))}
        </div>
        {msg && <Notice kind="error">{msg}</Notice>}
      </Card>

      <Card title="Batterie und Auto">
        <Toggle checked={s.battery_for_car} onChange={(v) => save({ battery_for_car: v })} label="Batterie darf das Auto mitladen" />
        <Field label={`Batterie nur bis ${s.battery_min_soc} % entladen`} hint="Darunter bleibt der Rest fürs Haus (Abend, Nacht).">
          <input type="range" min="10" max="100" step="5" value={s.battery_min_soc} disabled={!s.battery_for_car}
            onInput={(e) => setDraft({ ...s, battery_min_soc: Number(e.currentTarget.value) })}
            onChange={(e) => save({ battery_min_soc: Number(e.currentTarget.value) })} />
        </Field>
        <Field label={`Batterie zuerst bis ${s.battery_priority_soc} % laden`} hint="Bis dahin geht der Überschuss erst in die Batterie, dann ins Auto.">
          <input type="range" min="0" max="100" step="5" value={s.battery_priority_soc}
            onInput={(e) => setDraft({ ...s, battery_priority_soc: Number(e.currentTarget.value) })}
            onChange={(e) => save({ battery_priority_soc: Number(e.currentTarget.value) })} />
        </Field>
        <Toggle checked={s.storage_control} onChange={(v) => save({ storage_control: v })} label="Batterie aktiv sperren, wenn sie nicht ins Auto entladen darf" />
        <div class="muted small">Schreibt dafür die externe Leistungsvorgabe des Sunny Boy Storage (40151/40149). Am echten Gerät erst nach einem Test einschalten.</div>
      </Card>

      <Card title="Ladestrom">
        <div class="form-grid">
          <Field label="Phasen">
            <select value={s.phases} onChange={(e) => save({ phases: Number(e.currentTarget.value) })}>
              <option value="1">1-phasig</option><option value="3">3-phasig</option>
            </select>
          </Field>
          <Field label="Mindeststrom (A)"><input type="number" min="6" max="32" value={s.min_a} onChange={(e) => save({ min_a: Number(e.currentTarget.value) })} /></Field>
          <Field label="Höchststrom (A)"><input type="number" min="6" max="32" value={s.max_a} onChange={(e) => save({ max_a: Number(e.currentTarget.value) })} /></Field>
          <Field label="Start-Verzögerung (s)"><input type="number" min="0" max="1800" value={s.start_delay_s} onChange={(e) => save({ start_delay_s: Number(e.currentTarget.value) })} /></Field>
          <Field label="Stopp-Verzögerung (s)"><input type="number" min="0" max="3600" value={s.stop_delay_s} onChange={(e) => save({ stop_delay_s: Number(e.currentTarget.value) })} /></Field>
        </div>
        <div class="muted small">{num(s.min_a)} A × {s.phases} Phase{s.phases > 1 ? 'n' : ''} = {power(s.min_a * perAmp)} Mindestleistung, höchstens {power(s.max_a * perAmp)}.</div>
      </Card>

      <Card title="Ausfallsicherheit" class="span-2">
        <p class="muted">Fällt Sonnenwerk aus, soll die Wallbox weiterladen wie bisher. Dafür setzt die App bei jedem Beenden und ohne angestecktes Auto den Rückfallstrom, stoppt nie eine Ladesitzung (pausiert nur mit Strom unter 6 A) und setzt den Kommunikations-Timeout der Wallbox.</p>
        <div class="form-grid">
          <Field label="Rückfallstrom (A)" hint="Was die Wallbox ohne App nutzt"><input type="number" min="6" max="32" value={s.fallback_a} onChange={(e) => save({ fallback_a: Number(e.currentTarget.value) })} /></Field>
          <Field label="Kommunikations-Timeout (s)" hint="ABB-Register 4106h, 10 bis 65535"><input type="number" min="10" max="65535" value={s.comm_timeout_s} onChange={(e) => save({ comm_timeout_s: Number(e.currentTarget.value) })} /></Field>
          <Field label="Wiederholung (s)" hint="Vorgabe regelmäßig neu schreiben"><input type="number" min="5" max="600" value={s.heartbeat_s} onChange={(e) => save({ heartbeat_s: Number(e.currentTarget.value) })} /></Field>
        </div>
        <Tests data={data} reload={reload} />
      </Card>

      <Card title="Ladevorgänge" class="span-2">
        <div class="table-wrap">
          <table>
            <thead><tr><th>Beginn</th><th>Dauer</th><th>Energie</th><th>aus PV</th><th>aus Batterie</th><th>max.</th><th>Kosten</th></tr></thead>
            <tbody>
              {(sessions || []).map((x) => (
                <tr>
                  <td>{dateTime(x.start_ts)}{!x.end_ts && <span class="tag live">läuft</span>}</td>
                  <td>{duration((x.end_ts || Date.now() / 1000) - x.start_ts)}</td>
                  <td>{kwh(x.energy_wh)}</td>
                  <td>{x.energy_wh ? `${num((x.pv_wh / x.energy_wh) * 100)} %` : '–'}</td>
                  <td>{x.energy_wh ? `${num((x.bat_wh / x.energy_wh) * 100)} %` : '–'}</td>
                  <td>{power(x.max_power_w)}</td>
                  <td>{eur(x.cost_eur)}</td>
                </tr>
              ))}
              {sessions && !sessions.length && <tr><td colspan="7" class="muted">Noch keine Ladevorgänge.</td></tr>}
            </tbody>
          </table>
        </div>
      </Card>
    </div>
  )
}

function Tests({ data, reload }) {
  const [amps, setAmps] = useState(8)
  const [dur, setDur] = useState(60)
  const [err, setErr] = useState(null)
  const running = data?.state?.test
  const start = async (kind) => {
    setErr(null)
    try {
      await api('/api/charging/test', { method: 'POST', body: { kind, amps: kind === 'current' ? amps : null, duration: dur } })
      reload()
    } catch (e) { setErr(e.message) }
  }
  return (
    <details class="tests">
      <summary>Tests an der Wallbox (kurz, mit Rückstellung)</summary>
      <p class="muted small">Für die Inbetriebnahme an den echten Geräten: Jeder Test liest vorher den Zustand, schreibt kurz und stellt danach den vorherigen Stand wieder her.</p>
      <div class="form-grid">
        <Field label="Teststrom (A)"><input type="number" min="0" max="32" value={amps} onInput={(e) => setAmps(Number(e.currentTarget.value))} /></Field>
        <Field label="Dauer (s)"><input type="number" min="10" max="600" value={dur} onInput={(e) => setDur(Number(e.currentTarget.value))} /></Field>
      </div>
      <div class="btn-row">
        <button class="btn" disabled={!!running} onClick={() => start('current')}>Stromgrenze testen</button>
        <button class="btn" disabled={!!running} onClick={() => start('fallback')}>Rückfallverhalten testen</button>
      </div>
      {err && <Notice kind="error">{err}</Notice>}
      {[running, ...(data?.tests || [])].filter(Boolean).slice(0, 3).map((t) => (
        <div class="test-log">
          <b>{t.kind === 'fallback' ? 'Rückfalltest' : `Stromtest ${num(t.amps, 1)} A`}</b> {t.result ? `– ${t.result}` : '– läuft …'}
          <ul>{t.log.map((l) => <li><span class="muted">{new Date(l.ts * 1000).toLocaleTimeString('de-DE')}</span> {l.text}</li>)}</ul>
        </div>
      ))}
    </details>
  )
}
