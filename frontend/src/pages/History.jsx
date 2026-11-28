import { useMemo, useState } from 'preact/hooks'
import { useApi } from '../api'
import { Chart, COLORS } from '../components/Chart'
import { dayOption, periodOption, inverterDayOption, inverterPeriodOption } from '../components/options'
import { Card, Stat, Segmented, Ring, Empty } from '../components/ui'
import { kwh, energy, power, num, eur, dateLong, monthLong, todayIso, shiftDay, shiftMonth } from '../format'

const PERIODS = [['day', 'Tag'], ['month', 'Monat'], ['year', 'Jahr'], ['total', 'Gesamt']]

export function History({ live, params }) {
  const [period, setPeriod] = useState(params.get('p') || 'day')
  const [day, setDay] = useState(params.get('d') || todayIso())
  const [month, setMonth] = useState(todayIso().slice(0, 7))
  const [year, setYear] = useState(Number(todayIso().slice(0, 4)))
  const path = period === 'day' ? `/api/history/day?date=${day}` : period === 'month' ? `/api/history/month?month=${month}` : period === 'year' ? `/api/history/year?year=${year}` : '/api/history/total'
  const [data, error] = useApi(path, [], period === 'day' && day === todayIso() ? 60000 : 0)
  const names = useMemo(() => Object.fromEntries((live?.devices || []).map((d) => [d.id, d.name])), [live?.devices?.length])
  const main = useMemo(() => (data && data.period === period ? (period === 'day' ? dayOption(data) : periodOption(data)) : null), [data, period])
  const inv = useMemo(() => (data && data.period === period ? (period === 'day' ? inverterDayOption(data, names) : inverterPeriodOption(data, names)) : null), [data, period, names])

  const title = period === 'day' ? dateLong(day) : period === 'month' ? monthLong(month) : period === 'year' ? String(year) : 'Seit Beginn der Aufzeichnung'
  const step = (dir) => {
    if (period === 'day') setDay(shiftDay(day, dir))
    if (period === 'month') setMonth(shiftMonth(month, dir))
    if (period === 'year') setYear(year + dir)
  }
  const atEnd = period === 'day' ? day >= todayIso() : period === 'month' ? month >= todayIso().slice(0, 7) : period === 'year' ? year >= Number(todayIso().slice(0, 4)) : true
  const t = data?.totals || {}
  const k = data?.kpi || {}
  const f = data?.finance
  const hasData = (t.pv_wh || 0) + (t.load_wh || 0) > 0

  return (
    <div class="stack">
      <div class="toolbar">
        <Segmented value={period} options={PERIODS} onChange={setPeriod} />
        {period !== 'total' && (
          <div class="date-nav">
            <button class="btn icon" onClick={() => step(-1)} aria-label="zurück">‹</button>
            {period === 'day' ? (
              <input type="date" value={day} max={todayIso()} onChange={(e) => e.currentTarget.value && setDay(e.currentTarget.value)} />
            ) : period === 'month' ? (
              <input type="month" value={month} max={todayIso().slice(0, 7)} onChange={(e) => e.currentTarget.value && setMonth(e.currentTarget.value)} />
            ) : (
              <span class="date-label">{year}</span>
            )}
            <button class="btn icon" onClick={() => step(1)} disabled={atEnd} aria-label="weiter">›</button>
          </div>
        )}
      </div>
      <h2 class="page-title">{title}{data?.source === 'import' && <span class="tag">importiert</span>}{data?.source === 'sim' && <span class="tag">simuliert</span>}</h2>
      {error && <div class="notice error">{error}</div>}

      <div class="stat-grid wide">
        <Stat label="Erzeugung" color={COLORS.pv} value={energy(t.pv_wh)} sub={data?.peak_w ? `Spitze ${power(data.peak_w)}` : ''} />
        <Stat label="Verbrauch" color="var(--load)" value={energy(t.load_wh)} sub={t.ev_wh ? `davon Auto ${kwh(t.ev_wh)}` : ''} />
        <Stat label="Netzbezug" color={COLORS.import} value={energy(t.import_wh)} />
        <Stat label="Einspeisung" color={COLORS.export} value={energy(t.export_wh)} />
        <Stat label="Batterie geladen" color={COLORS.charge} value={energy(t.bat_charge_wh)} sub={`entladen ${energy(t.bat_discharge_wh)}`} />
        <Stat label="Eigenverbrauch" color={COLORS.pv} value={energy(k.self_consumption_wh)} />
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

      <Card title="Wechselrichter" subtitle={Object.entries(data?.inverter_totals || {}).map(([id, wh]) => `${names[id] || id}: ${kwh(wh)}`).join(' · ')}>
        {data && hasData && Object.keys(data.inverters || {}).length ? <Chart option={inv} height={260} /> : <Empty>Keine Wechselrichter-Daten für diesen Zeitraum.</Empty>}
      </Card>

      {period !== 'day' && data?.buckets?.length > 0 && (
        <Card title="Tabelle">
          <div class="table-wrap">
            <table>
              <thead><tr><th>{period === 'month' ? 'Tag' : period === 'year' ? 'Monat' : 'Jahr'}</th><th>Erzeugung</th><th>Verbrauch</th><th>Bezug</th><th>Einspeisung</th><th>Auto</th><th>Autarkie</th></tr></thead>
              <tbody>
                {data.buckets.map((b) => (
                  <tr>
                    <td>{period === 'month' ? <a href="#" onClick={(e) => { e.preventDefault(); setDay(b.key); setPeriod('day') }}>{b.label}.</a> : period === 'year' ? <a href="#" onClick={(e) => { e.preventDefault(); setMonth(b.key); setPeriod('month') }}>{b.label}</a> : <a href="#" onClick={(e) => { e.preventDefault(); setYear(Number(b.key)); setPeriod('year') }}>{b.label}</a>}</td>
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
