import { useMemo, useState } from 'preact/hooks'
import { useApi } from '../api'
import { Chart, COLORS } from '../components/Chart'
import { dayOption, estimatedRanges, nextMidnight, periodOption, inverterDayOption, inverterPeriodOption, roofSeries } from '../components/options'
import { Card, Stat, Ring, Empty, DataGapNotice } from '../components/ui'
import { usePeriod, PeriodNav } from '../components/Period'
import { kwh, energy, power, num, eur, todayIso } from '../format'

const SOURCE_TAG = { import: 'importiert', import_month: 'Monatswert importiert', sim: 'simuliert', mixed: 'teils importiert', estimate: 'geschätzt', partly_estimated: 'teils geschätzt' }
const hm = (ts) => new Date(ts * 1000).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
/** "von 06:10 bis 07:00 Uhr und von 09:00 bis 10:30 Uhr"; a stretch up to midnight ends at 24:00. */
export function rangeText(ranges, day) {
  const midnight = nextMidnight(day) / 1000
  const parts = ranges.map(([a, b]) => `von ${hm(a)} bis ${b >= midnight ? '24:00' : hm(b)} Uhr`)
  return parts.length > 1 ? parts.slice(0, -1).join(', ') + ' und ' + parts[parts.length - 1] : parts[0]
}

export function History({ live, params }) {
  const p = usePeriod(params)
  const { period, day } = p
  const [data, error] = useApi(p.path, [], period === 'day' && day === todayIso() ? 60000 : 0)
  const [settings] = useApi('/api/settings')
  const site = settings?.settings?.site
  const names = useMemo(() => Object.fromEntries((live?.devices || []).map((d) => [d.id, d.name])), [live?.devices?.length])
  const main = useMemo(() => (data && data.period === period ? (period === 'day' ? dayOption(data) : periodOption(data)) : null), [data, period])
  const [roofs] = useApi('/api/roofs')
  const areaNames = useMemo(() => Object.fromEntries((roofs?.areas || []).map((a) => [a.id, a.name])), [roofs])
  const roofData = useMemo(() => (data && data.period === period && roofs ? roofSeries(data, roofs.areas) : null), [data, period, roofs])
  const roof = useMemo(() => (roofData ? (period === 'day' ? inverterDayOption(roofData, areaNames, { perInput: true }) : inverterPeriodOption(roofData, areaNames)) : null), [roofData, period, areaNames])
  const inv = useMemo(() => (data && data.period === period ? (period === 'day' ? inverterDayOption(data, names) : inverterPeriodOption(data, names)) : null), [data, period, names])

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
        {site?.pv_kwp > 0 && <Stat label="Spezifischer Ertrag" value={`${num((t.pv_wh || 0) / 1000 / site.pv_kwp, 2)} kWh/kWp`} sub={`bei ${num(site.pv_kwp, 1)} kWp`} />}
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
            <div class="muted small center">Batterie zwischen {num(data.soc_min)} % und {num(data.soc_max)} %</div>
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

      <Card title="Dachflächen" href="#/einstellungen?s=daecher" subtitle={`Am Dach gemessen, vor den Wechselrichtern: etwa 5 % mehr als die Erzeugung${roofs && !roofs.configured ? '. Noch je Wechselrichter-Eingang, nicht nach Dach' : ''}`}>
        {data && !hasPv ? <Empty>In diesem Zeitraum noch keine Erzeugung.</Empty> : roofData && Object.keys(roofData.inverters).length ? <Chart option={roof} height={260} /> : <Empty>Für diesen Zeitraum liegen keine Werte je Dachfläche vor.</Empty>}
      </Card>

      <Card title="Wechselrichter" subtitle={Object.keys(data?.inverter_totals || {}).length ? `${Object.entries(data.inverter_totals).map(([id, wh]) => `${names[id] || id}: ${kwh(wh)}`).join(' · ')}. Jeder Wert ist einzeln gerundet.` : undefined}>
        {data && !hasPv ? <Empty>In diesem Zeitraum noch keine Erzeugung.</Empty> : data && Object.keys(data.inverters || {}).length ? <Chart option={inv} height={260} /> : <Empty>Keine Wechselrichter-Daten für diesen Zeitraum.</Empty>}
      </Card>

      {period !== 'day' && data?.buckets?.length > 0 && (
        <Card title="Tabelle">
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

function co2(grams) {
  if (grams >= 1e6) return `${num(grams / 1e6, 1)} t`
  return `${num(grams / 1000)} kg`
}
