import { useMemo } from 'preact/hooks'
import { useApi } from '../api'
import { Chart, baseOption, axisStyle, COLORS } from '../components/Chart'
import { priceOption } from '../components/options'
import { Card, Stat, Notice } from '../components/ui'
import { usePeriod, PeriodNav } from '../components/Period'
import { eur, num, kwh } from '../format'

export function Finance({ params }) {
  const p = usePeriod(params, 'month')
  const [data, error] = useApi(p.path)
  const [settings] = useApi('/api/settings')
  const f = data?.finance
  const tariff = settings?.settings?.tariff
  const prices = useMemo(() => (p.period === 'day' && data?.prices?.length ? priceOption(data.prices) : null), [data, p.period])
  const bars = useMemo(() => {
    if (!data?.buckets?.length) return null
    const o = baseOption()
    const t = o._theme
    const fin = (b, k) => b.finance?.[k] ?? 0
    // a month shows every day 1..N, so a short recording does not look like a full month
    let buckets = data.buckets
    if (p.period === 'month') {
      const [y, m] = p.month.split('-').map(Number)
      const byDay = Object.fromEntries(buckets.map((b) => [Number(b.key.slice(8, 10)), b]))
      buckets = Array.from({ length: new Date(y, m, 0).getDate() }, (_, i) => byDay[i + 1] || { label: String(i + 1) })
    }
    return {
      ...o,
      tooltip: { ...o.tooltip, valueFormatter: (v) => eur(v) },
      xAxis: { type: 'category', data: buckets.map((b) => b.label), ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: 'value', name: '€', nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t) },
      series: [
        { name: 'Ersparnis', type: 'bar', stack: 'n', color: COLORS.pv, barMaxWidth: 26, data: buckets.map((b) => fin(b, 'savings_eur')) },
        { name: 'Einspeisevergütung', type: 'bar', stack: 'n', color: COLORS.export, barMaxWidth: 26, data: buckets.map((b) => fin(b, 'feedin_revenue_eur')) },
        { name: 'Kosten Netzbezug', type: 'bar', color: COLORS.import, barMaxWidth: 26, data: buckets.map((b) => fin(b, 'import_cost_eur')) },
      ],
    }
  }, [data, p.period, p.month])

  let priceNote = null
  if (tariff && f) {
    if (tariff.import_mode === 'fixed') priceNote = `Eigener Tarif: ${num(tariff.import_ct, 2)} ct/kWh Bezug, ${num(tariff.feedin_ct, 2)} ct/kWh Einspeisung.`
    else if (f.prices_available) priceNote = `Börsenstrompreis (energy-charts.info) plus ${num(tariff.dynamic_surcharge_ct, 1)} ct Aufschlag und ${num(tariff.vat_percent)} % MwSt.; Stunden ohne Börsenpreis mit dem Ersatzpreis ${num(tariff.import_ct, 1)} ct/kWh.`
    else priceNote = `Für diesen Zeitraum gibt es keine Börsenpreise, gerechnet wird mit dem Ersatzpreis ${num(tariff.import_ct, 1)} ct/kWh.`
  }

  return (
    <div class="stack">
      <PeriodNav p={p} />
      <h2 class="page-title">{p.title}</h2>
      {error && <Notice kind="error">{error}</Notice>}
      {priceNote && (
        <Notice kind="info">
          {f?.estimated ? <>Die Euro-Werte sind geschätzt. <a href="#/einstellungen?s=tarif">Eigenen Tarif eintragen</a></> : 'Gerechnet mit Ihrem Tarif.'}
          <details class="plain-details"><summary>Wie gerechnet wird</summary>{priceNote}</details>
        </Notice>
      )}
      <div class="stat-grid wide">
        <Stat big label="Nutzen der Anlage" value={eur(f?.benefit_eur)} sub="Ersparnis + Vergütung" color={COLORS.pv} />
        <Stat big label="Ersparnis Eigenverbrauch" value={eur(f?.savings_eur)} sub={kwh(data?.kpi?.self_consumption_wh)} />
        <Stat big label="Einspeisevergütung" value={eur(f?.feedin_revenue_eur)} sub={kwh(data?.totals?.export_wh)} color={COLORS.export} />
        <Stat big label="Kosten Netzbezug" value={eur(f?.import_cost_eur)} sub={`${kwh(data?.totals?.import_wh)}${f?.avg_import_ct ? ` · Ø ${num(f.avg_import_ct, 1)} ct` : ''}`} color={COLORS.import} />
        <Stat big label="Auto laden" value={eur(f?.ev_cost_eur)} sub={`${kwh(data?.totals?.ev_wh)} · Netzstrom + entgangene Vergütung`} color={COLORS.ev} />
        {f?.base_cost_eur > 0 && <Stat big label="Grundpreis" value={eur(f.base_cost_eur)} sub="anteilig für den Zeitraum" />}
      </div>
      {bars && <Card title="Verlauf" subtitle={(data?.buckets || []).filter((b) => b.finance || b.pv_wh).length <= 1 ? 'Helio zeichnet erst seit kurzem auf; ältere Tage lassen sich aus dem Sunny Portal importieren (Einstellungen → Import).' : undefined}><Chart option={bars} height={300} /></Card>}
      {p.period === 'day' && (
        <Card title="Börsenstrompreis" subtitle="Day-Ahead DE-LU, energy-charts.info (ohne Steuern und Abgaben)">
          {prices ? <Chart option={prices} height={220} /> : <div class="muted">Für diesen Tag liegen keine Börsenpreise vor{settings?.meta?.price_status?.error ? ` (Abruf fehlgeschlagen: ${settings.meta.price_status.error})` : ''}.</div>}
        </Card>
      )}
    </div>
  )
}
