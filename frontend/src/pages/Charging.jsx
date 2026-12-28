import { useEffect, useRef, useState } from 'preact/hooks'
import { api, useApi } from '../api'
import { Card, Stat, Toggle, Field, Notice, DecimalInput } from '../components/ui'
import { power, kwh, num, eur, dateTime, duration, ago } from '../format'
import { cars, socText, wallboxDevice, wallboxState } from '../vehicles'

const MODE_INFO = {
  pv: { title: 'Nur Sonnenstrom', text: 'Lädt nur, wenn die Sonne mehr liefert als das Haus braucht.' },
  minpv: { title: 'Sonne + etwas Netz', text: 'Lädt immer langsam, bei Sonne schneller.' },
  now: { title: 'Schnell laden', text: 'Volle Leistung, auch mit Netzstrom.' },
  off: { title: 'Aus', text: 'Das Auto lädt nicht.' },
}

export function Charging({ live }) {
  const [data, error, reload, setData] = useApi('/api/charging', [], 10000)
  const [sessions] = useApi('/api/ev/sessions?limit=30', [], 60000)
  const [fc] = useApi('/api/forecast', [], 900000)
  // what the sun should still deliver today: the forecast hours from now on
  const now = Date.now() / 1000
  const restToday = fc?.available ? fc.hourly.filter(([ts]) => ts + 3600 > now && new Date(ts * 1000).toDateString() === new Date().toDateString()).reduce((s, [ts, w]) => s + w * Math.min(1, (ts + 3600 - now) / 3600), 0) : null
  const [msg, setMsg] = useState(null)
  // only while a slider moves or a change is being saved; otherwise the server's state counts,
  // which another device or Helio itself may have changed
  const [draft, setDraft] = useState(null)
  const saving = useRef(0)
  const s = draft || data?.settings
  const wb = live?.wallbox
  // car batteries from the helio-obd adapters: display only; the last value stays while one sleeps
  const carList = cars(live)
  const ctl = live?.control || data?.state

  useEffect(() => { if (msg) { const t = setTimeout(() => setMsg(null), 6000); return () => clearTimeout(t) } }, [msg])
  const save = async (patch) => {
    const id = ++saving.current
    setDraft({ ...s, ...patch })
    try {
      const res = await api('/api/charging', { method: 'PUT', body: patch })
      setData(res)
      setMsg(null)
    } catch (e) {
      setMsg(e.message)
    }
    if (id === saving.current) setDraft(null) // a later change is still on its way
  }
  // number fields: an emptied field is not saved as 0
  const saveNum = (key) => (v) => save({ [key]: v })

  if (!s) return error ? <Notice kind="error">{error}</Notice> : <div class="skeleton" style={{ height: 400 }} />
  const perAmp = s.voltage * s.phases
  // nothing to steer: no wallbox set up, or control switched off for this installation
  const wbState = wallboxState(live)
  const locked = wbState === 'none' || !data?.control_enabled
  // pausing and "Aus": after a passed fallback test, or with the owner's deliberate override
  const pauseOk = data?.pause_allowed ?? (s.fallback_verified || s.safety_override)
  const toggleOverride = (v) => {
    if (v && !window.confirm('Sicherheitsmodus aufheben?\n\nHelio darf das Auto dann pausieren, und „Aus“ ist wählbar. Stürzt Helio während einer Pause ab, bleibt das Auto pausiert, bis Helio wieder läuft.')) return
    save({ safety_override: v })
  }
  const lockText = wbState === 'none' ? 'Die Wallbox ist noch nicht eingerichtet.' : 'Die Ladesteuerung ist abgeschaltet.'
  return (
    <div class="grid charging">
      <Card title="Wallbox" class="span-2">
        <div class="wallbox-head">
          <div class={`state-pill big ${wb?.charging ? 'charging' : wb?.plugged ? 'plugged' : ''}`}>{wb ? wb.state_text : { none: 'Noch nicht eingerichtet', offline: 'Nicht erreichbar', test: 'Test läuft' }[wbState] || 'Warte auf Daten …'}</div>
          <div class="muted">{ctl?.reason}</div>
        </div>
        {carList.map((c) => <CarBattery key={c.id || c.name} car={c} />)}
        {wbState === 'offline' && <Notice kind="warn">Die Wallbox antwortet nicht{wallboxDevice(live).last_ok ? ` (zuletzt ${ago(wallboxDevice(live).last_ok)})` : ''}. Helio kann sie gerade nicht steuern, sie kann noch auf der letzten Vorgabe stehen, auch auf Pause.</Notice>}
        {locked && <Notice>{lockText} Helio zeigt nur an, die Wallbox lädt wie bisher von selbst.</Notice>}
        {!locked && <div class="stat-grid wide">
          <Stat big label="Ladeleistung" value={power(wb?.power_w)} sub={wb ? `${wb.current_a.map((a) => num(a, 1)).join(' / ')} A` : ''} />
          <Stat big label="Diese Sitzung" value={kwh(wb?.session_wh)} sub={data?.session ? `${num(data.session.energy_wh ? ((data.session.pv_wh + data.session.bat_wh) / data.session.energy_wh) * 100 : 0)} % aus PV/Batterie` : ''} />
          <Stat big label="Vorgabe" value={ctl?.phase === 'test' ? 'Test läuft' : ctl?.target_a != null ? (ctl.target_a >= 6 ? `${num(ctl.target_a)} A` : 'Pause') : '–'} sub={wb ? `Wallbox nutzt ${num(wb.current_limit_a, 1)} A` : ''} />
          <Stat big label="Verfügbar fürs Auto" value={power(Math.max(0, ctl?.available_w ?? 0))} sub={`Start ab ${power(s.min_a * perAmp)}`} />
        </div>}
        {ctl?.fallback_detected && <Notice kind="warn">Die Wallbox lädt gerade nach ihrer eigenen Einstellung (Rückfallbetrieb) und folgt der App nicht. Das ist sicher: das Auto lädt wie ohne Helio.</Notice>}
        {ctl?.storage_hold && !ctl?.storage_error && <Notice>Die Batterie ist gerade gesperrt, damit sie nicht ins Auto entlädt.</Notice>}
        {ctl?.storage_error && <Notice kind="warn">{ctl.storage_error}. Die App versucht es weiter.</Notice>}
        {data?.control_enabled && !s.fallback_verified && !s.safety_override && (
          <Notice kind="warn">Sicherheitsmodus: Solange nicht geprüft ist, dass die Wallbox ohne Helio von selbst weiterlädt, pausiert die App das Auto nie, sondern lädt mindestens langsam. „Aus“ ist bis dahin gesperrt. Prüfen unter „Ausfallsicherheit → Für Fachleute → Tests an der Wallbox → Rückfallverhalten testen“.</Notice>
        )}
        {data?.control_enabled && !s.fallback_verified && s.safety_override && (
          <Notice kind="warn">Sicherheitsmodus bewusst aufgehoben: Helio pausiert das Auto und „Aus“ ist wählbar. Stürzt Helio während einer Pause ab, bleibt das Auto pausiert, bis Helio wieder läuft. Beim normalen Beenden stellt Helio den Rückfallstrom ein. Der Schalter steht unter „Ausfallsicherheit → Für Fachleute“.</Notice>
        )}
      </Card>

      <Card title="Lademodus" class="span-2" subtitle={locked ? `Voreingestellt: ${MODE_INFO[s.mode]?.title || s.mode}. Wirkt erst, wenn die Wallbox eingerichtet ist.` : undefined}>
        {fc?.available && <p class="muted small">{restToday >= 50 ? <>Sonne laut Prognose heute noch etwa {kwh(restToday)}, morgen {kwh(fc.tomorrow_wh)}</> : <>Heute kommt laut Prognose keine Sonne mehr, morgen etwa {kwh(fc.tomorrow_wh)}</>} (Open-Meteo).</p>}
        <fieldset class="plain" disabled={locked}>
        <div class="modes">
          {Object.entries(MODE_INFO).map(([key, m]) => (
            <button type="button" class={`mode ${s.mode === key ? (locked ? 'preset' : 'active') : ''} mode-${key}`} disabled={key === 'off' && !pauseOk && s.mode !== 'off'}
              title={key === 'off' && !pauseOk ? 'Erst nach bestandenem Rückfalltest oder mit aufgehobenem Sicherheitsmodus' : undefined} aria-pressed={s.mode === key} onClick={() => save({ mode: key })}>
              <span class="mode-title">{m.title}</span>
              <span class="mode-text">{m.text}</span>
            </button>
          ))}
        </div>
        </fieldset>
      </Card>
      {msg && <div class="toast" role="alert">{msg}</div>}

      <CarLimits s={s} setDraft={setDraft} save={save} locked={locked} pauseOk={pauseOk} carList={carList} ctl={ctl} plugged={!!wb?.plugged} />

      <Card title="Batterie und Auto">
        {data?.storage_control_supported === false && (
          <p class="lead-note">Helio stellt den Ladestrom so ein, dass er zur Sonne passt. Sperren kann Helio die Batterie an diesem Wechselrichter nicht: Lädt das Auto, kann der Wechselrichter auch Batteriestrom dazugeben.</p>
        )}
        <fieldset class="plain" disabled={locked}>
        <Field label={`Sonnen-Überschuss geht erst ins Auto, wenn die Batterie über ${s.battery_priority_soc} % ist`} hint="Bis dahin lädt der Überschuss zuerst die Batterie.">
          <input type="range" min="0" max="100" step="5" value={s.battery_priority_soc}
            onInput={(e) => setDraft({ ...s, battery_priority_soc: Number(e.currentTarget.value) })}
            onChange={(e) => save({ battery_priority_soc: Number(e.currentTarget.value) })} />
        </Field>
        <Toggle checked={s.battery_for_car} onChange={(v) => save({ battery_for_car: v })} label="Helio darf den Ladestrom auch mit Batteriestrom erhöhen" />
        {s.battery_for_car && (
          <Field label={`… aber nur, solange die Batterie über ${s.battery_min_soc} % hat`} hint="Darunter bleibt der Rest fürs Haus (Abend, Nacht).">
            <input type="range" min="10" max="100" step="5" value={s.battery_min_soc}
              onInput={(e) => setDraft({ ...s, battery_min_soc: Number(e.currentTarget.value) })}
              onChange={(e) => save({ battery_min_soc: Number(e.currentTarget.value) })} />
          </Field>
        )}
        {data?.storage_control_supported === false ? (
          <details class="expert"><summary>Für Fachleute</summary>
            <p class="muted small">Die Batterie hängt am Hybrid-Wechselrichter (Sunny Tripower SE). Eine Sperre über die externe Sollwertvorgabe würde auch dessen Solarstrom begrenzen, deshalb nutzt Helio sie dort nicht.</p>
          </details>
        ) : (
          <>
            <Toggle checked={s.storage_control} onChange={(v) => save({ storage_control: v })} label="Batterie aktiv sperren, wenn sie nicht ins Auto entladen darf" />
            <div class="muted small">Am echten Gerät erst nach einem kurzen Test einschalten.</div>
          </>
        )}
        </fieldset>
      </Card>

      <Card title="Ladestrom">
        <fieldset class="plain" disabled={locked}>
        <div class="muted small">Das Auto lädt mit mindestens {power(s.min_a * perAmp)} und höchstens {power(s.max_a * perAmp)}.</div>
        <details class="expert">
        <summary>Für Fachleute</summary>
        <div class="form-grid">
          <Field label="Phasen">
            <select value={s.phases} onChange={(e) => save({ phases: Number(e.currentTarget.value) })}>
              <option value="1">1-phasig</option><option value="3">3-phasig</option>
            </select>
          </Field>
          <Field label="Mindeststrom (A)" hint="6 bis 32"><DecimalInput min={6} max={32} value={s.min_a} onCommit={saveNum('min_a')} /></Field>
          <Field label="Höchststrom (A)" hint="6 bis 32"><DecimalInput min={6} max={32} value={s.max_a} onCommit={saveNum('max_a')} /></Field>
          <Field label="Wartezeit vor dem Start (s)" hint="gegen kurze Sonnenlücken"><DecimalInput min={0} max={3600} value={s.start_delay_s} onCommit={saveNum('start_delay_s')} /></Field>
          <Field label="Wartezeit vor der Pause (s)" hint="gegen kurze Wolken"><DecimalInput min={0} max={3600} value={s.stop_delay_s} onCommit={saveNum('stop_delay_s')} /></Field>
        </div>
        </details>
        </fieldset>
      </Card>

      <Card title="Ausfallsicherheit" class="span-2">
        <p class="lead-note">Fällt Helio aus, lädt das Auto weiter wie bisher. {s.fallback_verified && s.timeout_safe ? 'An dieser Wallbox geprüft.' : s.safety_override ? 'Noch nicht an der Wallbox geprüft, und der Sicherheitsmodus ist bewusst aufgehoben: Helio pausiert trotzdem, ein Absturz während einer Pause lässt das Auto stehen.' : 'Noch nicht an der Wallbox geprüft. Bis dahin hält Helio das Auto nie an.'}</p>
        <details class="expert">
          <summary>Für Fachleute</summary>
        <ul class="checks small">
          <li class={s.timeout_safe === true ? 'ok' : s.timeout_safe === false ? 'bad' : ''}>Lädt nach einem Verbindungsabbruch weiter: {s.timeout_safe === true ? 'ja' : s.timeout_safe === false ? 'nein, deshalb wartet die Wallbox so lange wie möglich (rund 18 Stunden) auf die App' : 'noch nicht geprüft; bis dahin wartet die Wallbox rund 18 Stunden auf die App, bevor sie ihr eigenes Verhalten nutzt'}</li>
          <li class={s.fallback_verified ? 'ok' : ''}>Lädt aus einer Pause von selbst wieder: {s.fallback_verified ? 'ja' : 'noch nicht bestätigt'}</li>
          <FallbackLimit wb={wb} fallbackA={s.fallback_a} />
        </ul>
          <p class="muted small">Die App stoppt nie eine Ladesitzung, sie pausiert nur mit einer Stromgrenze unter 6 A (und das erst nach bestandenem Rückfalltest). Ohne Auto und bei jedem Beenden schreibt sie den Rückfallstrom, ab Wallbox-Firmware 1.8 außerdem als Rückfallgrenze in die Wallbox. Sie setzt den Kommunikations-Timeout der Wallbox und schreibt die Vorgabe regelmäßig neu.</p>
          <div class="form-grid">
            <Field label="Rückfallstrom (A)" hint="Was die Wallbox ohne App nutzt (ab Firmware 1.8 auch ihre Rückfallgrenze), 6 bis 32"><DecimalInput min={6} max={32} value={s.fallback_a} onCommit={saveNum('fallback_a')} /></Field>
            <Field label="Kommunikations-Timeout (s)" hint="10 bis 65535"><DecimalInput min={10} max={65535} value={s.comm_timeout_s} onCommit={saveNum('comm_timeout_s')} /></Field>
            <Field label="Vorgabe erneuern alle (s)" hint="höchstens der halbe Timeout"><DecimalInput min={5} max={600} value={s.heartbeat_s} onCommit={saveNum('heartbeat_s')} /></Field>
          </div>
          {data?.control_enabled && !s.fallback_verified && (
            <Toggle checked={!!s.safety_override} onChange={toggleOverride} label="Sicherheitsmodus aufheben (Pause und „Aus“ ohne bestandenen Rückfalltest)" />
          )}
          <Tests data={data} reload={reload} />
        </details>
      </Card>

      <Sessions sessions={sessions} />
    </div>
  )
}

/** "Laden bis" and "mindestens" by the car's state of charge (helio-obd, controller.car_rule). */
function CarLimits({ s, setDraft, save, locked, pauseOk, carList, ctl, plugged }) {
  const target = s.car_target_soc ?? 100
  const minimum = s.car_min_soc ?? 0
  const car = ctl?.car
  const active = target < 100 || minimum > 0
  const noCar = !carList.length
  const socOf = (c) => c.soc == null ? '' : ` (${c.estimated ? 'ca. ' : ''}${Math.round(c.soc)} %)`
  let status = null
  // the thresholds the controller used, not the slider's value after a change
  if (car?.rule === 'target') status = `${car.name}${socOf(car)} hat das Ziel von ${car.target_soc ?? target} % erreicht. ${pauseOk ? 'Helio pausiert, bis das Auto abgesteckt wird.' : 'Vorerst lädt das Auto langsam weiter (siehe Ausfallsicherheit).'}`
  else if (car?.rule === 'min') status = `${car.name}${socOf(car)} hat weniger als ${car.min_soc ?? minimum} % und lädt bis dahin mit voller Leistung, auch mit Netzstrom.`
  else if (plugged && car && !car.valid && active) status = `Helio wartet auf den ersten Akkustand von ${car.name} seit dem Einstecken (kann einige Minuten dauern). Bis dahin entscheidet der Lademodus.`
  else if (plugged && !car && carList.length > 1 && active) status = 'Helio erkennt erst, welches Auto an der Wallbox hängt, wenn es lädt. Bis dahin entscheidet der Lademodus.'
  // both sliders on the same 0 to 100 % scale; a value past the other limit is clamped
  const setTarget = (v) => Math.max(20, minimum > 0 ? minimum + 5 : 0, v)
  const setMin = (v) => (v <= 0 ? 0 : Math.min(90, target - 5, v))
  const safety = 'wenn die Prüfung unter „Ausfallsicherheit“ bestanden ist'
  return (
    <Card title="Akku des Autos" class="span-2" subtitle={locked && !noCar ? 'Einstellbar, sobald die Wallbox eingerichtet und die Ladesteuerung an ist.' : carList.length > 1 ? 'Gilt für alle Autos.' : undefined}>
      {noCar && <p class="lead-note">Dafür braucht Helio den Akkustand vom OBD-Adapter im Auto (Einstellungen → Geräte). Ohne ihn entscheidet nur der Lademodus.</p>}
      {status && <p class="lead-note">{status}</p>}
      {!noCar && <fieldset class="plain" disabled={locked}>
        <div class="form-grid">
          <Field label={target >= 100 ? 'Laden bis: voll' : `Laden bis ${target} %`}
            hint={pauseOk ? 'Ist der Wert erreicht, pausiert Helio, bis das Auto abgesteckt wird. Ganz rechts: voll.' : `Ist der Wert erreicht, lädt das Auto vorerst nur noch langsam weiter. Erst ${safety}, pausiert Helio bis zum Abstecken. Ganz rechts: voll.`}>
            <input type="range" min="20" max="100" step="5" value={target} aria-valuetext={target >= 100 ? 'voll' : `${target} %`}
              onInput={(e) => setDraft({ ...s, car_target_soc: setTarget(Number(e.currentTarget.value)) })}
              onChange={(e) => save({ car_target_soc: setTarget(Number(e.currentTarget.value)) })} />
          </Field>
          <Field label={minimum <= 0 ? 'Mindestens: aus' : `Mindestens ${minimum} %, auch mit Netzstrom`}
            hint="Darunter lädt Helio mit voller Leistung, in jedem Lademodus außer „Aus“. Ganz links: aus. Bleibt mindestens 5 % unter „Laden bis“.">
            <input type="range" min="0" max="100" step="5" value={minimum} aria-valuetext={minimum <= 0 ? 'aus' : `${minimum} %`}
              onInput={(e) => setDraft({ ...s, car_min_soc: setMin(Number(e.currentTarget.value)) })}
              onChange={(e) => save({ car_min_soc: setMin(Number(e.currentTarget.value)) })} />
          </Field>
        </div>
        {carList.some((c) => c.soc_estimated) && <p class="muted small">Der Akkustand ist noch geschätzt („ca.“), die Grenzen damit auch.</p>}
        <details class="expert"><summary>Für Fachleute</summary>
          <p class="muted small">Helio nimmt nur einen Akkustand, der nach dem Einstecken gemessen wurde. Der kommt meist gleich, solange das Auto noch wach ist; schläft es schon, entscheidet bis dahin der Lademodus.</p>
          <p class="muted small">Pausiert wird (nach bestandener Prüfung) nur ein Auto, dessen Akkustand beim Laden um mindestens 2 % gestiegen ist, während die Wallbox Energie abgab; so hält ein wach danebenstehendes Auto kein anderes an. „Laden bis“ liegt zwischen 20 und 100 %, „Mindestens“ immer mindestens 5 % darunter. Nach einem Neustart von Helio oder einer längeren Störung der Wallbox entscheidet Helio neu und lädt bis zum nächsten Messwert.</p>
        </details>
      </fieldset>}
    </Card>
  )
}

/** State of charge of the car from the helio-obd adapter. The adapter sleeps while the car
 * rests, so the value can be old: its measurement time is always shown. */
function CarBattery({ car }) {
  const when = car.soc_time ? ago(car.soc_time) : 'zu unbekannter Zeit'
  let text
  if (car.soc != null) text = socText(car)
  else if (car.discovery) text = 'wird noch eingerichtet'
  else text = 'noch kein Wert'
  const sub = car.soc != null
    ? (car.online && car.car_awake ? `gemessen ${when}` : `Stand ${when}, der Adapter schläft, solange das Auto ruht`)
    : car.last_ok ? `Adapter zuletzt erreichbar ${ago(car.last_ok)}` : 'Adapter noch nie erreicht'
  return (
    <div class="car-battery muted">
      <b>Akku {car.name}:</b> {text}<span class="small"> · {car.at_wallbox ? 'an der Wallbox, ' : ''}{sub}</span>
    </div>
  )
}

/** The charger's own fallback limit (firmware 1.8+): the current it uses after the timeout. */
function FallbackLimit({ wb, fallbackA }) {
  if (!wb) return null
  const fw = wb.firmware ? `Firmware ${wb.firmware}` : 'Firmware unbekannt'
  if (wb.fallback_supported === false) {
    return <li class="bad">Eigene Rückfallgrenze der Wallbox: von dieser Firmware nicht unterstützt ({fw}). Ab Firmware 1.8 lädt die Wallbox nach einem Verbindungsabbruch mit dem Rückfallstrom weiter.</li>
  }
  if (wb.fallback_limit_a == null) return <li>Eigene Rückfallgrenze der Wallbox: noch nicht gelesen ({fw})</li>
  const ok = Math.trunc(fallbackA) === wb.fallback_limit_a
  return (
    <li class={ok ? 'ok' : ''}>Eigene Rückfallgrenze der Wallbox: {num(wb.fallback_limit_a)} A{ok ? ' (= Rückfallstrom), gilt nach einem Verbindungsabbruch' : `, Helio stellt sie auf ${num(Math.trunc(fallbackA))} A`} ({fw})</li>
  )
}

/** Charging sessions: newest first, sessions without energy hidden, ten at a time. */
function Sessions({ sessions }) {
  const [shown, setShown] = useState(10)
  const real = (sessions || []).filter((x) => !x.end_ts || x.energy_wh >= 50)
  return (
      <Card title="Ladevorgänge" class="span-2" subtitle="Angesteckt = wie lange das Auto an der Wallbox hing">
        {sessions && !real.length ? <p class="muted">Noch keine Ladevorgänge.</p> : (
        <div class="table-wrap">
          <table class="stack-table">
            <thead><tr><th>Beginn</th><th>Angesteckt</th><th>Energie</th><th>aus PV</th><th>aus Batterie</th><th>max.</th><th>Kosten</th></tr></thead>
            <tbody>
              {real.slice(0, shown).map((x) => (
                <tr key={x.start_ts}>
                  <td class="st-title">{dateTime(x.start_ts)}{!x.end_ts && <span class="tag live">läuft</span>}</td>
                  <td data-label="Angesteckt">{duration((x.end_ts || Date.now() / 1000) - x.start_ts)}</td>
                  <td data-label="Energie">{kwh(x.energy_wh)}</td>
                  <td data-label="aus PV">{x.energy_wh ? `${num((x.pv_wh / x.energy_wh) * 100)} %` : '–'}</td>
                  <td data-label="aus Batterie">{x.energy_wh ? `${num((x.bat_wh / x.energy_wh) * 100)} %` : '–'}</td>
                  <td data-label="max.">{power(x.max_power_w)}</td>
                  <td data-label="Kosten">{eur(x.cost_eur)}</td>
                </tr>
              ))}

            </tbody>
          </table>
        </div>)}
        {real.length > shown && <div class="btn-row"><button class="btn small" onClick={() => setShown((n) => n + 20)}>Ältere anzeigen ({real.length - shown})</button></div>}
      </Card>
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
      const poll = setInterval(async () => {
        const d = await api('/api/charging').catch(() => null)
        if (d) { reload(); if (!d.state.test) clearInterval(poll) }
      }, 3000)
    } catch (e) { setErr(e.message) }
  }
  return (
    <details class="tests">
      <summary>Tests an der Wallbox (kurz, mit Rückstellung)</summary>
      <p class="muted small">Für die Inbetriebnahme an den echten Geräten: Jeder Test liest vorher den Zustand, schreibt kurz und stellt danach den vorherigen Stand wieder her. Der Rückfalltest schweigt zweimal bis zum Timeout: einmal während das Auto langsam lädt (lädt es danach weiter?) und einmal aus einer kurzen Pause (lädt es danach von selbst wieder?).</p>
      <div class="form-grid">
        <Field label="Teststrom (A)"><DecimalInput min={0} max={data?.settings?.max_a || 16} value={amps} onValue={setAmps} /></Field>
        <Field label="Dauer (s)"><DecimalInput min={10} max={600} value={dur} onValue={setDur} /></Field>
      </div>
      <div class="btn-row">
        <button class="btn" disabled={!!running} onClick={() => start('current')}>Stromgrenze testen</button>
        <button class="btn" disabled={!!running} onClick={() => start('fallback')}>Rückfallverhalten testen</button>
      </div>
      {err && <Notice kind="error">{err}</Notice>}
      {[running, ...(data?.tests || [])].filter(Boolean).slice(0, 3).map((t) => (
        <div class="test-log">
          <b>{t.kind === 'fallback' ? 'Rückfalltest' : `Stromtest ${num(t.amps, 1)} A`}</b> {t.result ? `– ${t.result}` : `– läuft … (${t.kind === 'fallback' ? `etwa ${Math.ceil((2 * (Math.min(60, data?.settings?.comm_timeout_s || 60) + 25)) / 60)} Minuten` : `${t.duration} s`})`}
          <ul>{t.log.map((l) => <li><span class="muted">{new Date(l.ts * 1000).toLocaleTimeString('de-DE')}</span> {l.text}</li>)}</ul>
        </div>
      ))}
    </details>
  )
}
