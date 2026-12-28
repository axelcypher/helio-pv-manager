import { useMemo } from 'preact/hooks'
import { useApi } from '../api'
import { EnergyFlow } from '../components/EnergyFlow'
import { HouseFlow } from '../components/HouseFlow'
import { carBattery, carNotes, socText, wallboxState } from '../vehicles'
import { Chart, COLORS, themeVars } from '../components/Chart'
import { dayOption, estimatedRanges } from '../components/options'
import { rangeText } from './History'

import { Card, Kpi, Tile, Num, SplitBar, DataGapNotice } from '../components/ui'
import { power, kwh, energy, num, ago, eur, pct, specific, co2 as co2Text } from '../format'


const MODE_SHORT = { off: 'Aus', pv: 'Nur Sonne', minpv: 'Sonne + Netz', now: 'Schnell' }
const PRICE_KIND = { exchange: 'Börsenpreis + Aufschläge', fixed: 'eigener Tarif', fallback: 'Ersatzpreis, noch kein Börsenpreis' }

export function Overview({ live, site }) {
  const [day] = useApi('/api/history/day', [], 60000)
  const [month] = useApi('/api/history/month', [], 300000)
  const [year] = useApi('/api/history/year', [], 900000)
  const [total] = useApi('/api/history/total', [], 900000)
  const [bounds] = useApi('/api/history/bounds', [], 3600000)
  // "gesamt" means since Helio has data, not since the plant was built
  const since = bounds?.first ? `seit ${new Date(bounds.first + 'T12:00:00').toLocaleDateString('de-DE', { day: 'numeric', month: 'numeric', year: '2-digit' })}` : 'gesamt'
  const yearSince = bounds?.first && bounds.first.slice(0, 4) === String(new Date().getFullYear()) && bounds.first.slice(5) !== '01-01' ? `Dieses Jahr, ${since}` : 'Aktuelles Jahr'
  const [roofs] = useApi('/api/roofs', [], 15000)
  const [fc] = useApi('/api/forecast', [], 900000)
  const option = useMemo(() => (day ? dayOption(day, { compact: true, simple: true, forecast: fc?.available ? fc.hourly : null }) : null), [day, fc])
  const t = live?.today || {}
  const directPv = Math.max(0, (t.pv_wh || 0) - (t.export_wh || 0) - (t.bat_charge_wh || 0))
  const kwp = site?.pv_kwp || 0
  const co2 = site?.co2_g_per_kwh ?? 380
  const totalPv = total?.totals?.pv_wh
  const devices = live?.devices || []
  return (
    <div class="dash">
      <Card title="Jetzt" class="c-12 hero" href="#/verlauf" subtitle={live ? undefined : 'Warte auf Daten …'}>
        <DataGapNotice day={day} />
        <div class="flow-wrap">
          <div>
            {roofs?.flow?.view === 'house' ? <HouseFlow live={live} roofs={roofs} /> : <EnergyFlow live={live} />}
            <CarNotes live={live} />
          </div>
          <dl class="metric-list">
            <Metric label="Autarkie heute" value={t.autarky_rate != null && t.autarky_rate > 0.99 && t.autarky_rate < 1 && (t.import_wh || 0) > 0 ? 'über 99 %' : pct(t.autarky_rate)} sub="Verbrauch ohne Netzstrom" />
            <Metric label="Eigenverbrauch heute" value={pct(t.self_consumption_rate)} sub="Erzeugung selbst genutzt" />
            <Metric label="Erzeugung heute" value={kwh(t.pv_wh)} color={COLORS.pv} />
            <Metric label="Verbrauch heute" value={kwh(t.load_wh)} color="var(--load)" sub={t.ev_wh ? `davon Auto ${kwh(t.ev_wh)}` : undefined} />
          </dl>
        </div>
      </Card>

      <Card title="Erzeugung" class="c-6" href="#/verlauf" subtitle="Strom, den die Wechselrichter ins Haus liefern">
        <div class="gen-grid">
          <Gauge watts={live?.pv_w} kwp={kwp} />
          <div class="minis">
            <Mini label="Heute" total={energy(t.pv_wh)} data={day ? (day.points || []).map((p) => p.pv_w || 0) : null} kind="area" />
            {fc?.available && (
              <dl class="forecast-row">
                <div><dt>Prognose heute</dt><dd><Num text={kwh(fc.today_wh)} /></dd></div>
                <div><dt>morgen</dt><dd><Num text={kwh(fc.tomorrow_wh)} /></dd></div>
              </dl>
            )}
            {month && (month.buckets || []).filter((b) => b.pv_wh > 0).length > 1 && <Mini label="Aktueller Monat" total={energy(month?.totals?.pv_wh)} data={(month.buckets || []).map((b) => b.pv_wh || 0)} />}
            {year && (year.buckets || []).filter((b) => b.pv_wh > 0).length > 1 && <Mini label={yearSince} total={energy(year?.totals?.pv_wh)} data={(year.buckets || []).map((b) => b.pv_wh || 0)} plain={(year.buckets || []).filter((b) => b.pv_wh > 0).length < 3} />}
            {month && year && (month.buckets || []).filter((b) => b.pv_wh > 0).length <= 1 && (year.buckets || []).filter((b) => b.pv_wh > 0).length <= 1 && <p class="faint small">Monats- und Jahresvergleich erscheinen, sobald Helio mehr als einen Tag aufgezeichnet hat.</p>}
          </div>
        </div>
      </Card>

      <RoofsCard data={roofs} pvWh={t?.pv_wh} />

      <Card title="Status" class="c-3" href="#/ereignisse">
        <ul class="status-list">
          {devices.map((d) => (
            <li>
              <StatusIcon state={!d.online ? 'err' : d.values?.status && d.values.status !== 'Ok' ? 'warn' : 'ok'} />
              <span class="grow" title={d.online ? d.name : `${d.name}: nicht erreichbar, zuletzt ${ago(d.last_ok)}`}>{d.name}</span>
              <span class="value">{d.online ? deviceValue(d) : 'offline'}</span>
            </li>
          ))}
          {!devices.length && <li class="muted">Keine Geräte eingerichtet.</li>}
        </ul>
        {devices.some((d) => (d.kind === 'sma_inverter' || d.kind === 'sma_hybrid') && d.online) && (
          <details class="expert" style={{ marginTop: 'var(--s3)' }}>
            <summary class="small">Messwerte der Wechselrichter</summary>
            {devices.filter((d) => (d.kind === 'sma_inverter' || d.kind === 'sma_hybrid') && d.online).map((d) => <InverterDetails name={d.name} v={d.values} />)}
          </details>
        )}
      </Card>

      <Card title="Tagesverlauf" class="c-12" href="#/verlauf">
        <div class="chart-fill">{option ? <Chart option={option} height="100%" /> : <div class="skeleton" style={{ flex: 1 }} />}</div>
        {estimatedRanges(day?.points).length > 0 && <div class="faint small">{(() => { const r = rangeText(estimatedRanges(day.points), day.key); return r[0].toUpperCase() + r.slice(1) })()} geschätzt (grau hinterlegt), weil Helio nicht mit den Geräten verbunden war. Details im Verlauf.</div>}
      </Card>

      <BatteryCard live={live} site={site} />
      <WallboxCard live={live} />
      <Card title="Nutzen" class="c-3" href="#/finanzen">
          <div class="kpi-row">
            <Kpi value={eur(day?.finance?.benefit_eur)} label="gespart und vergütet heute" />
            <Kpi value={eur(total?.finance?.benefit_eur)} label={since} size="sm" align="right" />
          </div>
          <div class="kpi-row" style={{ marginTop: 'var(--s4)' }}>
            <Kpi value={t.pv_wh != null ? co2Text((t.pv_wh / 1000) * co2) : '–'} label="CO₂ vermieden heute" />
            <Kpi value={totalPv == null ? '–' : co2Text((totalPv / 1000) * co2)} label={since} size="sm" align="right" />
          </div>
          <div class="faint small" style={{ marginTop: 'var(--s3)' }}>Gespart wird, wenn eigener Strom statt Netzstrom genutzt wird; dazu kommt die Vergütung für eingespeisten Strom{day?.finance?.estimated ? ' (geschätzt)' : ''}. CO₂: {num(co2)} g je kWh Netzstrom</div>
        </Card>
      <Card title="Anlage" class="c-3" href="#/einstellungen">
        <dl class="metric-list compact">
          <Metric label="PV-Nennleistung" value={kwp ? `${num(kwp, 2)} kWp` : '–'} />
          <Metric label="Batteriekapazität" value={site?.battery_kwh ? `${num(site.battery_kwh, 1)} kWh` : '–'} />
          <Metric label="Inbetriebnahme" value={site?.commissioned ? new Date(site.commissioned + 'T12:00:00').toLocaleDateString('de-DE') : '–'} />
          <Metric label="Geräte erreichbar" value={`${devices.filter((d) => d.online).length} von ${devices.length}`} />
        </dl>
      </Card>

      <Card title="Heute" class="c-12">
        <div class="dash" style={{ '--gap': 'var(--s6)' }}>
          <div class="c-6">
            <div class="split-title">Erzeugung {kwh(t.pv_wh)}</div>
            <SplitBar format={(v) => kwh(v)} parts={[
              { label: 'direkt genutzt', value: directPv, color: COLORS.pv },
              { label: 'in Batterie', value: t.bat_charge_wh, color: COLORS.charge },
              { label: 'eingespeist', value: Math.min(t.export_wh || 0, t.pv_wh || 0), color: COLORS.export },
            ]} />
          </div>
          <div class="c-6">
            <div class="split-title">Verbrauch {kwh(t.load_wh)}</div>
            <SplitBar format={(v) => kwh(v)} parts={[
              // what the meters do not explain otherwise came from the panels, so the parts add up to the total
              { label: 'aus PV', value: Math.max(0, (t.load_wh || 0) - (t.bat_discharge_wh || 0) - (t.import_wh || 0)), color: COLORS.pv },
              { label: 'aus Batterie', value: t.bat_discharge_wh, color: COLORS.discharge },
              { label: 'aus Netz', value: t.import_wh, color: COLORS.import },
            ]} />
          </div>
        </div>
        {Math.abs(directPv - Math.max(0, (t.load_wh || 0) - (t.bat_discharge_wh || 0) - (t.import_wh || 0))) > Math.max(200, (t.load_wh || 0) * 0.03) && (
          <div class="faint small" style={{ marginTop: 'var(--s4)' }}>„Direkt genutzt“ und „aus PV“ weichen heute voneinander ab, weil für einen Teil des Tages Messwerte fehlen oder geschätzt sind.</div>
        )}
        {live?.price_ct != null && <div class="faint small" style={{ marginTop: 'var(--s4)' }}>Strompreis jetzt: {num(live.price_ct, 1)} ct/kWh ({PRICE_KIND[live.price_kind] || 'geschätzt'})</div>}
      </Card>
    </div>
  )
}

/** Label and value on one line, separated by hairlines instead of boxes. */
function Metric({ label, value, sub, color }) {
  return (
    <div class="metric">
      <dt>{label}{sub && <span class="metric-sub">{sub}</span>}</dt>
      <dd><Num text={value} /></dd>
    </div>
  )
}

function deviceValue(d) {
  const v = d.values || {}
  if (d.kind === 'sma_inverter') return power(v.power_w)
  if (d.kind === 'sma_storage') return `${num(v.soc)} %`
  if (d.kind === 'sma_hybrid') return `${power(v.power_w)} · ${num(v.soc)} %`
  if (d.kind === 'abb_terra_ac') return v.state_text || power(v.power_w)
  if (d.kind === 'sma_energy_meter') return power((v.grid_import_w || 0) - (v.grid_export_w || 0))
  return 'erreichbar'
}

function StatusIcon({ state }) {
  const p = { width: 18, height: 18, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true' }
  if (state === 'ok') return <svg {...p} class="st-ok"><circle cx="12" cy="12" r="9" /><path d="M8 12.5l2.8 2.8L16 10" /></svg>
  if (state === 'warn') return <svg {...p} class="st-warn"><path d="M12 4l9 16H3z" /><path d="M12 10v4M12 17v.5" /></svg>
  return <svg {...p} class="st-err"><circle cx="12" cy="12" r="9" /><path d="M9 9l6 6M15 9l-6 6" /></svg>
}

/** Half-circle gauge: current PV power against the plant's nominal power. */
function Gauge({ watts, kwp }) {
  const max = Math.max(1000, (kwp || 0) * 1000)
  const v = Math.max(0, Math.min(1, (watts || 0) / max))
  const r = 92, len = Math.PI * r
  const [n, u] = splitPower(watts)
  return (
    <svg viewBox="0 0 240 150" class="gauge" role="img" aria-label={`Erzeugung jetzt ${power(watts)} von ${power(max)}`}>
      <path d={`M${120 - r},128 A${r},${r} 0 0 1 ${120 + r},128`} class="gauge-track" stroke-width="20" />
      <path d={`M${120 - r},128 A${r},${r} 0 0 1 ${120 + r},128`} class="gauge-value" stroke-width="20" style={{ strokeDasharray: `${v * len} ${len}` }} />
      <text x="120" y="112" class="gauge-num">{num(v * 100)}<tspan class="gauge-unit" dx="4">%</tspan></text>
      <text x="120" y="146" class="gauge-caption">der Nennleistung</text>
      <text x={120 - r} y="146" class="gauge-scale" text-anchor="middle">0</text>
      <text x={120 + r} y="146" class="gauge-scale" text-anchor="middle">{num(max / 1000, 1)} kWp</text>
    </svg>
  )
}

function splitPower(w) {
  const s = power(w)
  const i = s.lastIndexOf(' ')
  return i > 0 ? [s.slice(0, i), s.slice(i + 1)] : [s, '']
}

/** Tiny chart without axes: area for a day, bars for month and year. Bars need at least
 *  two periods to compare; before that a short note stands in their place. */
// plain: label and total only, while a chart of one or two bars would mean nothing
function Mini({ label, total, data, kind = 'bar', unit, plain = false }) {
  const sparse = data && (kind === 'bar' ? data.length < 2 : !data.some((v) => v > 0))
  const option = useMemo(() => {
    if (!data) return null
    const t = themeVars()
    const max = Math.max(1, ...data)
    const today = data.length - 1
    return {
      animation: false,
      grid: { left: 0, right: 0, top: 4, bottom: 0 },
      xAxis: { type: 'category', show: false, data: data.map((_, i) => i), boundaryGap: kind === 'bar' },
      yAxis: { type: 'value', show: false, max },
      series: [kind === 'area'
        ? { type: 'line', data, showSymbol: false, smooth: 0.3, lineStyle: { width: 1.5, color: t.pv }, areaStyle: { color: t.pv, opacity: 0.25 } }
        : { type: 'bar', data: data.map((v, i) => ({ value: v, itemStyle: { color: i === today ? t.pv : t.surface3, borderRadius: [2, 2, 0, 0] } })), barCategoryGap: '25%' }],
    }
  }, [JSON.stringify(data), kind])
  return (
    <div class="mini">
      <div>
        {plain ? null : !data ? <div class="skeleton" style={{ height: 46 }} />
          : sparse ? <div class="mini-empty faint small">{kind === 'bar' ? `Vergleich ab dem zweiten ${unit}` : 'noch keine Erzeugung'}</div>
          : <Chart option={option} height={46} />}
        <div class="mini-label">{label}</div>
      </div>
      <div class="mini-total"><Num text={total} /></div>
    </div>
  )
}

function BatteryCard({ live, site }) {
  const soc = live?.soc
  const known = live ? live.battery_known !== false : true
  const h = 70 * Math.max(0, Math.min(100, soc || 0)) / 100
  const state = live?.bat_charge_w > 15 ? 'lädt' : live?.bat_discharge_w > 15 ? 'entlädt' : 'in Ruhe'
  const flowW = live?.bat_charge_w > 15 ? live.bat_charge_w : live?.bat_discharge_w > 15 ? live.bat_discharge_w : 0
  const stored = soc != null && site?.battery_kwh ? (soc / 100) * site.battery_kwh * 1000 : null
  return (
    <Card title="Batterie" class="c-3" href="#/verlauf">
      {!known ? <div class="muted">Speicher nicht erreichbar.</div> : (
        <div class="battery-card">
          <svg viewBox="0 0 46 86" class="battery-glyph" preserveAspectRatio="xMidYMid meet" role="img" aria-label={`Ladezustand ${num(soc)} %`}>
            <rect x="15" y="1" width="16" height="6" rx="2" class="battery-shell" />
            <rect x="2" y="7" width="42" height="77" rx="7" class="battery-shell" />
            <rect x="7" y={80 - h} width="32" height={h} rx="4" class={`battery-fill ${soc != null && soc < 15 ? 'empty' : soc != null && soc < 35 ? 'low' : ''}`} />
          </svg>
          <div class="battery-side">
            <Kpi value={soc != null ? `${num(soc)} %` : '–'} label="Ladezustand" align="right" />
            <Kpi value={power(flowW)} label={state === 'in Ruhe' ? 'in Ruhe' : state === 'lädt' ? 'Ladeleistung' : 'Entladeleistung'} size="sm" align="right" />
            {stored != null && <Kpi value={kwh(stored)} label="gespeichert" size="sm" align="right" />}
          </div>
        </div>
      )}
    </Card>
  )
}

function RoofsCard({ data, pvWh }) {
  const areas = data?.areas || []
  if (data && !data.configured && areas.length) {
    const now = areas.reduce((x, a) => x + (a.power_w || 0), 0)
    const today = areas.reduce((x, a) => x + (a.today_wh || 0), 0)
    return (
      <Card title="Dachflächen" class="c-3" href="#/einstellungen?s=daecher">
        <div class="kpi-row">
          <Kpi value={power(now)} label="an den Modulen jetzt" />
          <Kpi value={kwh(today)} label="heute" size="sm" align="right" />
        </div>
        <p class="faint small" style={{ marginTop: 'var(--s3)' }}>Gemessen am Dach, vor den Wechselrichtern. Etwas mehr als die Erzeugung, weil beim Umwandeln in Haushaltsstrom rund 5 % verloren gehen.</p>
        <p class="faint small"><a href="#/einstellungen?s=daecher">Eingänge den Dächern zuordnen</a></p>
      </Card>
    )
  }
  const sum = Math.max(1, areas.reduce((x, a) => x + (a.power_w || 0), 0))
  const named = (a, dir) => dir && a.name.toLowerCase().includes(dir.toLowerCase())
  return (
    <Card title="Dachflächen" class="c-3" href="#/einstellungen?s=daecher" subtitle={data && !data.configured ? 'je Wechselrichter-Eingang, noch nicht zugeordnet' : 'am Dach gemessen, vor den Wechselrichtern'}>
      {!data ? <div class="skeleton" style={{ height: 160 }} /> : !areas.length ? <div class="muted">Keine Eingänge erkannt.</div> : (
        <ul class="roofs">
          {areas.map((a) => (
            <li>
              <div class="roof-head">
                <span class="roof-name" title={a.name}>{a.name}</span>
                <span class="roof-power"><Num text={a.power_w == null ? '–' : power(a.power_w)} /></span>
              </div>
              <div class="roof-bar" aria-hidden="true"><span style={{ width: `${((a.power_w || 0) / sum) * 100}%` }} title="Anteil an der aktuellen Erzeugung" /></div>
              <div class="roof-meta">
                <span>heute {kwh(a.today_wh)}</span>
                {a.kwp > 0 && <span>{specific(a.today_wh, a.kwp)}</span>}
                {(a.orientation || a.suggestion) && !named(a, a.orientation || a.suggestion) && <span class="chip">{a.orientation || `vermutlich ${a.suggestion}`}</span>}
              </div>
            </li>
          ))}
        </ul>
      )}
      {areas.length > 0 && pvWh > 0 && areas.reduce((x, a) => x + (a.today_wh || 0), 0) < pvWh * 0.98 && (
        <p class="faint small" style={{ marginTop: 'var(--s3)' }}>Zusammen {kwh(areas.reduce((x, a) => x + (a.today_wh || 0), 0))} von {kwh(pvWh)} Erzeugung: für einen Teil des Tages gibt es keine Werte je Dachfläche (Lücke oder Import).</p>
      )}
    </Card>
  )
}

/** The cars' batteries in words under the energy flow (helio-obd): which car charges, the
 * other cars' last values with their age. Nothing without an adapter. */
function CarNotes({ live }) {
  const notes = carNotes(live, carBattery(live))
  if (!notes.length) return null
  return <ul class="car-notes">{notes.map((n, i) => <li key={i} class={n.older ? 'older' : undefined}>{n.text}</li>)}</ul>
}

function WallboxCard({ live }) {
  const wb = live?.wallbox
  const ctl = live?.control
  // the car at the wallbox and its battery (helio-obd), when Helio can tell which car it is
  const car = carBattery(live)
  return (
    <Card title="Wallbox" class="c-3" href="#/laden">
      {wb ? (
        <>
          <div class={`state-pill ${wb.charging ? 'charging' : wb.plugged ? 'plugged' : ''}`}>{wb.state_text}</div>
          {car.current && <div class="muted small car-soc" title={car.titles[0]}>{car.current.name}: {car.current.soc != null ? `Akkustand ${socText(car.current)}` : 'Akkustand noch unbekannt'}</div>}
          <div class="tiles two">
            <Tile label="Leistung" value={power(wb.power_w)} />
            <Tile label="Diese Ladung" value={kwh(wb.session_wh)} />
            <div style={{ gridColumn: '1 / -1' }}><Tile label="Lademodus" value={MODE_SHORT[ctl?.mode] || ctl?.mode_text || '–'} /></div>
          </div>
          {wb.plugged && ctl?.reason && <div class="faint small" style={{ marginTop: 'var(--s3)' }}>{ctl.reason}</div>}
        </>
      ) : wallboxState(live) !== 'none' ? (
        <div class="muted small">{{ offline: 'Nicht erreichbar. Helio kann sie gerade nicht steuern.', test: 'Test läuft.' }[wallboxState(live)] || 'Warte auf Daten …'}</div>
      ) : (
        <div class="muted small">Noch nicht eingerichtet. Sobald die Wallbox verbunden ist, stehen hier Ladeleistung und Lademodus.</div>
      )}
    </Card>
  )
}

function InverterDetails({ name, v }) {
  const row = (label, value) => value == null ? null : <tr><td class="muted">{label}</td><td>{value}</td></tr>
  const input = (l) => v[`dc_voltage_${l}_v`] != null
    ? `${power(v[`dc_power_${l}_w`])} · ${num(v[`dc_voltage_${l}_v`])} V${v[`dc_current_${l}_a`] != null ? ` · ${num(v[`dc_current_${l}_a`], 2)} A` : ''}`
    : null
  return (
    <div class="table-wrap" style={{ marginTop: 'var(--s3)' }}>
      <div class="small" style={{ fontWeight: 600 }}>{name}</div>
      <table>
        <tbody>
          {row('Gesamtertrag', energy(v.total_wh))}
          {row('Ertrag heute', kwh(v.day_wh))}
          {row('Eingang A', input('a'))}
          {row('Eingang B', input('b'))}
          {row('Netzspannung', v.grid_voltage_v != null ? `${num(v.grid_voltage_v, 1)} V` : null)}
          {row('Frequenz', v.frequency_hz != null ? `${num(v.frequency_hz, 2)} Hz` : null)}
          {row('Temperatur', v.temperature_c != null ? `${num(v.temperature_c, 1)} °C` : null)}
          {row('Batterie', v.soc != null ? `${num(v.soc)} %${v.battery_status ? `, ${v.battery_status}` : ''}` : null)}
          {row('Batterie laden / entladen', v.soc != null ? `${power(v.charge_w)} / ${power(v.discharge_w)}` : null)}
          {row('Batteriespannung', v.battery_voltage_v != null ? `${num(v.battery_voltage_v, 1)} V` : null)}
          {row('Batterietemperatur', v.battery_temperature_c != null ? `${num(v.battery_temperature_c, 1)} °C` : null)}
          {row('AC-Leistung (mit Batterie)', v.ac_power_w != null ? power(v.ac_power_w) : null)}
        </tbody>
      </table>
    </div>
  )
}

