import { useMemo, useState } from 'preact/hooks'
import { useApi } from '../api'
import { Chart, COLORS } from '../components/Chart'
import { dayOption, estimatedRanges, missingInputRanges, nextMidnight, periodOption, inverterDayOption, inverterPeriodOption, roofSeries, shade } from '../components/options'
import { Card, Stat, Ring, Empty, DataGapNotice, Num } from '../components/ui'
import { usePeriod, PeriodNav } from '../components/Period'
import { groupBuildings, useNarrow } from '../components/HouseFlow'
import { Compare, Battery, Consumption, Explore } from './Analysis'
import { kwh, energy, power, num, eur, todayIso, co2, specific } from '../format'

const SOURCE_TAG = { import: 'importiert', import_month: 'Monatswert importiert', sim: 'simuliert', mixed: 'teils importiert', estimate: 'geschätzt', partly_estimated: 'teils geschätzt' }
const hm = (ts) => new Date(ts * 1000).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
/** "von 06:10 bis 07:00 Uhr und von 09:00 bis 10:30 Uhr"; a stretch up to midnight ends at 24:00. */
export function rangeText(ranges, day) {
  const midnight = nextMidnight(day) / 1000
  const parts = ranges.map(([a, b]) => `von ${hm(a)} bis ${b >= midnight ? '24:00' : hm(b)} Uhr`)
  return parts.length > 1 ? parts.slice(0, -1).join(', ') + ' und ' + parts[parts.length - 1] : parts[0]
}

const VIEWS = [['', 'Energie'], ['vergleich', 'Vergleich'], ['batterie', 'Batterie'], ['verbrauch', 'Verbrauch'], ['analyse', 'Analyse']]

export function History({ live, params }) {
  const view = VIEWS.some(([v]) => v && v === params?.get('v')) ? params.get('v') : ''
  return (
    <div class="stack">
      <nav class="subnav" aria-label="Auswertungen">
        {VIEWS.map(([v, label]) => <a href={v ? `#/verlauf?v=${v}` : '#/verlauf'} class={v === view ? 'active' : ''} aria-current={v === view ? 'page' : undefined}>{label}</a>)}
      </nav>
      {view === '' && <EnergyView live={live} params={params} />}
      {view === 'vergleich' && <Compare />}
      {view === 'batterie' && <Battery params={params} />}
      {view === 'verbrauch' && <Consumption params={params} />}
      {view === 'analyse' && <Explore />}
    </div>
  )
}

function EnergyView({ live, params }) {
  const p = usePeriod(params)
  const { period, day } = p
  const [data, error] = useApi(p.path, [], period === 'day' && day === todayIso() ? 60000 : 0)
  const [settings] = useApi('/api/settings')
  const site = settings?.settings?.site
  const names = useMemo(() => Object.fromEntries((live?.devices || []).map((d) => [d.id, d.name])), [live?.devices?.length])
  // on a phone the day chart shows only the four main lines; seven do not fit in 390 px
  const narrow = useNarrow()
  const main = useMemo(() => (data && data.period === period ? (period === 'day' ? dayOption(data, { simple: narrow }) : periodOption(data)) : null), [data, period, narrow])
  const [roofs] = useApi('/api/roofs')
  const areaNames = useMemo(() => Object.fromEntries((roofs?.areas || []).map((a) => [a.id, a.name])), [roofs])
  const roofData = useMemo(() => (data && data.period === period && roofs ? roofSeries(data, roofs.areas) : null), [data, period, roofs])
  // colours: each building keeps one colour, its roof areas are shades of it; the
  // inverters use the other end of the palette, so no colour means two different things
  const groups = useMemo(() => (roofs?.configured ? groupBuildings(roofs) : []), [roofs])
  const colorsFor = useMemo(() => {
    const building = {}, area = {}
    groups.forEach((b, i) => {
      building[b.id] = COLORS.inv[i % COLORS.inv.length]
      b.areas.forEach((a, j) => { area[a.id] = shade(building[b.id], j, b.areas.length) })
    })
    return { building, area }
  }, [groups])
  // sorted ids, so a device keeps its colour whatever order the server lists them in
  // installed kWp per roof area, building and inverter, for the specific yield (kWh/kWp);
  // an area spread over several inverters counts evenly per input
  const kwp = useMemo(() => {
    const area = {}, building = {}, inverter = {}
    const all = new Set((roofs?.inputs || []).map((i) => i.id))
    const covered = new Set()
    for (const a of roofs?.areas || []) {
      if (!a.kwp) continue
      area[a.id] = a.kwp
      for (const k of a.inputs) {
        covered.add(k)
        const dev = k.split(':')[0]
        inverter[dev] = (inverter[dev] || 0) + a.kwp / a.inputs.length
      }
    }
    // an inverter with an input of unknown size has no figure
    for (const k of all) if (!covered.has(k)) delete inverter[k.split(':')[0]]
    for (const b of groups) if (b.areas.length && b.areas.every((a) => a.kwp)) building[b.id] = b.areas.reduce((s, a) => s + a.kwp, 0)
    return { area, building, inverter }
  }, [roofs, groups])
  const invColors = useMemo(() => Object.fromEntries(Object.keys(data?.inverters || {}).sort().map((id, i) => [id, COLORS.inv[(COLORS.inv.length - 1 - i + COLORS.inv.length) % COLORS.inv.length]])), [data])
  // months or years whose roof values cover clearly less than the generation (before Helio
  // measured per input, imports): drawn faint, so they do not compare as complete
  // (roofs measure DC, a few per cent above the generation: below 90 % something is missing;
  // inverters deliver the generation itself: below 95 %)
  const coverageOf = (series, limit) => {
    const out = new Map()
    if (!series || period === 'day') return out
    for (const b of data?.buckets || []) {
      const parts = Object.values(series).reduce((s, m) => s + (m[b.key] || 0), 0)
      if ((b.pv_wh || 0) > 100 && parts < b.pv_wh * limit) out.set(b.key, Math.min(1, parts / b.pv_wh))
    }
    return out
  }
  const coverage = useMemo(() => coverageOf(roofData?.inverters, 0.9), [roofData, data, period])
  const invCoverage = useMemo(() => coverageOf(data?.period === period ? data?.inverters : null, 0.95), [data, period])
  const roof = useMemo(() => (roofData ? (period === 'day' ? inverterDayOption(roofData, areaNames, { perInput: true, colors: colorsFor.area, legend: false }) : inverterPeriodOption(roofData, areaNames, { colors: colorsFor.area, legend: false, coverage })) : null), [roofData, period, areaNames, colorsFor, coverage])
  // buildings: the roof areas assigned to each building in the settings, added up
  const buildings = useMemo(() => (groups.length ? groups.map((b, i) => ({ id: b.id, name: b.name || `Gebäude ${i + 1}`, areas: b.areas.length, inputs: b.areas.flatMap((a) => a.inputs || []) })).filter((b) => b.inputs.length) : []), [groups])
  // with one roof area per building the chart would repeat the Dachflächen chart below
  const showBuildings = buildings.length > 1 && buildings.some((b) => b.areas > 1)
  const buildingNames = useMemo(() => Object.fromEntries(buildings.map((b) => [b.id, b.name])), [buildings])
  const buildingData = useMemo(() => (data && data.period === period && showBuildings ? roofSeries(data, buildings) : null), [data, period, buildings])
  const building = useMemo(() => (buildingData ? (period === 'day' ? inverterDayOption(buildingData, buildingNames, { perInput: true, colors: colorsFor.building, legend: false }) : inverterPeriodOption(buildingData, buildingNames, { colors: colorsFor.building, legend: false, coverage })) : null), [buildingData, period, buildingNames, colorsFor, coverage])
  const inv = useMemo(() => (data && data.period === period ? (period === 'day' ? inverterDayOption(data, names, { colors: invColors, legend: false }) : inverterPeriodOption(data, names, { colors: invColors, legend: false, coverage: invCoverage })) : null), [data, period, names, invColors, invCoverage])

  const estimated = useMemo(() => (data && data.period === 'day' && period === 'day' ? estimatedRanges(data.points) : []), [data, period])
  const t = data?.totals || {}
  const k = data?.kpi || {}
  const f = data?.finance
  const hasData = (t.pv_wh || 0) + (t.load_wh || 0) > 0
  // flat zero lines at night say nothing; one quiet line instead
  const hasPv = (t.pv_wh || 0) >= 10

  return (
    <div class="stack">
      <PeriodNav p={p} extra={<a class="btn small" href={`/api/export.csv?period=${period}&key=${p.key}`} download>CSV</a>} />
      <h2 class="page-title">{p.title}{SOURCE_TAG[data?.source] && <span class="tag">{SOURCE_TAG[data.source]}</span>}</h2>
      {error && <div class="notice error">{error}</div>}
      {period === 'day' && data?.counting_since && <p class="notice small">Helio hat an diesem Tag erst ab {new Date(data.counting_since * 1000).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })} Uhr mitgezählt. Frühere Werte lassen sich aus dem Sunny Portal importieren (Einstellungen → Import).</p>}
      {estimated.length > 0 && <p class="notice small">{(() => { const r = rangeText(estimated, data.key); return r[0].toUpperCase() + r.slice(1) })()} war Helio nicht mit den Geräten verbunden. Die Werte für {estimated.length > 1 ? 'diese Zeiten' : 'diese Zeit'} sind aus den Zählerständen geschätzt{data.estimate_incomplete ? '. Weil nicht alle Werte der Wechselrichter vorlagen, sind Erzeugung und Verbrauch zu niedrig.' : ': Die Summen stimmen, nur der Verlauf ist angenähert.'} Ein Import aus dem Sunny Portal (Einstellungen → Import) ersetzt die geschätzten Werte.</p>}
      {period === 'day' && data?.period === 'day' && <DataGapNotice day={data} today={day === todayIso()} noStart />}

      <div class="stat-grid wide">
        <Stat label="Erzeugung" color={COLORS.pv} value={energy(t.pv_wh)} sub={data?.peak_w ? `höchster Momentwert ${power(data.peak_w)}` : ''} />
        <Stat label="Verbrauch" color="var(--load)" value={energy(t.load_wh)} sub={t.ev_wh ? `davon Auto ${energy(t.ev_wh)}` : ''} />
        <Stat label="Netzbezug" color={COLORS.import} value={energy(t.import_wh)} />
        <Stat label="Einspeisung" color={COLORS.export} value={energy(t.export_wh)} />
        <Stat label="Batterie geladen" color={COLORS.charge} value={energy(t.bat_charge_wh)} sub={`entladen ${energy(t.bat_discharge_wh)}`} />
        <Stat label="Selbst genutzt" color={COLORS.pv} value={energy(k.self_consumption_wh)} sub="direkt verbraucht + in die Batterie" />
        {site?.pv_kwp > 0 && <Stat label="Spezifischer Ertrag" value={specific(t.pv_wh, site.pv_kwp)} sub={`bei ${num(site.pv_kwp, 1)} kWp`} />}
        {site?.co2_g_per_kwh > 0 && <Stat label="CO₂ vermieden" value={co2((t.pv_wh || 0) / 1000 * site.co2_g_per_kwh)} sub={`${num(site.co2_g_per_kwh)} g je kWh`} />}
      </div>

      <Card title={period === 'day' ? 'Leistungsverlauf' : 'Energiebilanz'}>
        {!data ? <div class="skeleton" style={{ height: 340 }} /> : hasData ? <Chart option={main} height={360} /> : <Empty>Für diesen Zeitraum liegen keine Daten vor.</Empty>}
      </Card>

      <div class="grid two">
        <Card title="Quoten">
          <div class="rings">
            <Ring value={k.autarky_rate} label="Autarkiequote" color={COLORS.export} />
            <Ring value={k.self_consumption_rate} label="Eigenverbrauchsquote" color={COLORS.pv} />
          </div>
          {period === 'day' && data?.soc_min != null && (
            <div class="muted small center" style={{ marginTop: 'var(--s4)' }}>Ladezustand der Batterie: {num(data.soc_min)} bis {num(data.soc_max)} %</div>
          )}
        </Card>
        <Card title="In Euro" subtitle={f?.estimated ? 'Mit geschätzten Tarifen, in den Einstellungen anpassen' : ''}>
          {f && (
            <div class="stat-grid two">
              <Stat label="Nutzen gesamt" value={eur(f.benefit_eur)} sub="Ersparnis + Vergütung" />
              <Stat label="Ersparnis" value={eur(f.savings_eur)} />
              <Stat label="Einspeisevergütung" value={eur(f.feedin_revenue_eur)} />
              <Stat label="Netzbezug" value={eur(f.import_cost_eur)} />
            </div>
          )}
        </Card>
      </div>

      {showBuildings && (
        <Card title="Gebäude" href="#/einstellungen?s=daecher" subtitle="Summe der Dachflächen je Gebäude. Verbrauch je Gebäude lässt sich nicht messen, weil es nur einen Netzzähler gibt">
          {hasPv && buildingData && <SplitTotals totals={buildingData.inverter_totals} names={buildingNames} colors={colorsFor.building} kwp={kwp.building} pvWh={t.pv_wh} day={period === "day"} gaps={period === 'day' ? gapText(missingInputRanges(data)) : null} />}
          {data && !hasPv ? <Empty>In diesem Zeitraum noch keine Erzeugung.</Empty> : buildingData && Object.keys(buildingData.inverters).length ? <Chart option={building} height={260} /> : <Empty>Für diesen Zeitraum liegen keine Werte je Gebäude vor. Helio misst die Dachflächen erst seit es selbst aufzeichnet; die Importe aus dem Sunny Portal enthalten nur Werte je Wechselrichter.</Empty>}
        </Card>
      )}

      <Card title="Dachflächen" href="#/einstellungen?s=daecher" subtitle={`Am Dach gemessen, vor den Wechselrichtern${roofs && !roofs.configured ? '. Noch je Wechselrichter-Eingang, nicht nach Dach' : ''}`}>
        {hasPv && roofData && <SplitTotals totals={roofData.inverter_totals} names={areaNames} colors={colorsFor.area} kwp={kwp.area} pvWh={t.pv_wh} day={period === "day"} gaps={period === 'day' ? gapText(missingInputRanges(data)) : null} />}
        {data && !hasPv ? <Empty>In diesem Zeitraum noch keine Erzeugung.</Empty> : roofData && Object.keys(roofData.inverters).length ? <Chart option={roof} height={260} /> : <Empty>Für diesen Zeitraum liegen keine Werte je Dachfläche vor.</Empty>}
      </Card>

      <Card title="Wechselrichter" subtitle="Strom, den jeder Wechselrichter ins Haus liefert">
        {hasPv && <SplitTotals totals={data?.inverter_totals} names={names} colors={invColors} kwp={kwp.inverter} pvWh={t.pv_wh} day={period === "day"} gaps={period === 'day' ? gapText(missingInputRanges(data, 'inverters')) : null} ac />}
        {data && !hasPv ? <Empty>In diesem Zeitraum noch keine Erzeugung.</Empty> : data && Object.keys(data.inverters || {}).length ? <Chart option={inv} height={260} /> : <Empty>Keine Wechselrichter-Daten für diesen Zeitraum.</Empty>}
      </Card>

      {period !== 'day' && data?.buckets?.length > 0 && (
        <Card title="Tabelle">
          <p class="faint small mobile-only">Die Tabelle lässt sich seitlich wischen.</p>
          <div class="table-wrap">
            <table>
              <thead><tr><th>{period === 'month' ? 'Tag' : period === 'year' ? 'Monat' : 'Jahr'}</th><th>Erzeugung</th><th>Verbrauch</th><th>Bezug</th><th>Einspeisung</th><th>Auto</th><th>Autarkie</th></tr></thead>
              <tbody>
                {data.buckets.map((b) => (
                  <tr>
                    <td>{period === 'month' ? <a href="#" onClick={(e) => { e.preventDefault(); p.open('day', b.key) }}>{b.label}.</a> : period === 'year' ? <a href="#" onClick={(e) => { e.preventDefault(); p.open('month', b.key) }}>{b.label}</a> : <a href="#" onClick={(e) => { e.preventDefault(); p.open('year', b.key) }}>{b.label}</a>}</td>
                    <td>{kwh(b.pv_wh)}</td><td>{kwh(b.load_wh)}</td><td>{kwh(b.import_wh)}</td><td>{kwh(b.export_wh)}</td><td>{kwh(b.ev_wh)}</td>
                    <td>{b.autarky_rate == null ? '–' : `${num(b.autarky_rate * 100)} %`}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Card>
      )}
    </div>
  )
}

/** Energy per building or roof area as a row of figures, and an honest word when the parts
 *  do not add up to the generation: DC at the roof is normally a few per cent above it. */
// "12:30 bis 13:10 Uhr" for the stretches without per-roof or per-inverter values
const hhmm = (ts) => new Date(ts * 1000).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
function gapText(ranges) {
  if (!ranges?.length) return null
  return ranges.map(([a, b]) => `${hhmm(a)} bis ${hhmm(b)}`).join(', ') + ' Uhr'
}

function SplitTotals({ totals, names, colors, kwp = {}, pvWh, ac = false, day = false, gaps = null }) {
  // in the order of the colours: buildings and roofs as configured, inverters by id
  const order = Object.keys(colors)
  const entries = Object.entries(totals || {}).filter(([, wh]) => wh > 0).sort(([a], [b]) => (order.indexOf(a) + 1 || 1e9) - (order.indexOf(b) + 1 || 1e9) || a.localeCompare(b))
  if (!entries.length) return null
  const sum = entries.reduce((s, [, wh]) => s + wh, 0)
  // inverters deliver the generation itself (AC), roofs are measured before them (DC)
  const short = pvWh > 0 && sum < pvWh * (ac ? 0.97 : 0.98)
  if (ac && !short) return <div class="split-totals"><dl>{entries.map(([id, wh]) => <div><dt><i class="swatch" style={{ background: colors[id] }} />{names[id] || id}</dt><dd><Num text={kwh(wh)} /></dd>{kwp[id] ? <div class="figure-sub">{specific(wh, kwp[id])}</div> : null}</div>)}</dl></div>
  return (
    <div class="split-totals">
      <dl>
        {entries.map(([id, wh]) => (
          <div><dt><i class="swatch" style={{ background: colors[id] }} />{names[id] || id}</dt><dd><Num text={kwh(wh)} /></dd>{kwp[id] ? <div class="figure-sub">{specific(wh, kwp[id])}</div> : null}</div>
        ))}
      </dl>
      {pvWh != null && <p class="faint small">{short
        ? `Zusammen ${kwh(sum)} von ${kwh(pvWh)} Erzeugung. ${day ? (gaps ? `Von ${gaps}` : 'In den grau hinterlegten Zeiten') : 'In blassen Balken'} fehlen Werte je ${ac ? 'Wechselrichter' : 'Dachfläche'} (Lücke oder Import aus dem Sunny Portal).`
        : `Zusammen ${kwh(sum)}. Am Dach wird vor den Wechselrichtern gemessen, deshalb meist ein paar Prozent mehr als die Erzeugung (${kwh(pvWh)}).`}</p>}
    </div>
  )
}

