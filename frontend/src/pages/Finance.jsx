import { useMemo, useState } from 'preact/hooks'
import { useApi } from '../api'
import { Chart, baseOption, axisStyle, COLORS } from '../components/Chart'
import { priceOption } from '../components/options'
import { Card, Stat, Segmented, Notice } from '../components/ui'
import { eur, num, kwh, todayIso } from '../format'

export function Finance() {
  const [period, setPeriod] = useState('month')
  const path = period === 'day' ? '/api/history/day' : period === 'month' ? '/api/history/month' : period === 'year' ? '/api/history/year' : '/api/history/total'
  const [data] = useApi(path, [period])
  const [today] = useApi('/api/history/day')
  const [settings] = useApi('/api/settings')
  const f = data?.finance
  const tariff = settings?.settings?.tariff
  const prices = useMemo(() => (today?.prices?.length ? priceOption(today.prices) : null), [today])
  const bars = useMemo(() => {
    if (!data?.buckets?.length) return null
    const o = baseOption()
    const t = o._theme
    const ct = (tariff?.import_mode === 'fixed' ? tariff.import_ct : (f?.avg_import_ct || tariff?.import_ct || 35)) / 100
    const feed = (tariff?.feedin_ct || 8) / 100
    return {
      ...o,
      tooltip: { ...o.tooltip, valueFormatter: (v) => eur(v) },
      xAxis: { type: 'category', data: data.buckets.map((b) => b.label), ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: 'value', name: '€', nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t) },
      series: [
        { name: 'Ersparnis', type: 'bar', stack: 'n', color: COLORS.pv, barMaxWidth: 26, data: data.buckets.map((b) => +(Math.max(0, b.pv_wh - b.export_wh) / 1000 * ct).toFixed(2)) },
        { name: 'Einspeisevergütung', type: 'bar', stack: 'n', color: COLORS.export, barMaxWidth: 26, data: data.buckets.map((b) => +(b.export_wh / 1000 * feed).toFixed(2)) },
        { name: 'Netzbezug', type: 'bar', color: COLORS.import, barMaxWidth: 26, data: data.buckets.map((b) => +(-b.import_wh / 1000 * ct).toFixed(2)) },
      ],
    }
  }, [data, tariff])

  return (
    <div class="stack">
      <div class="toolbar">
        <Segmented value={period} onChange={setPeriod} options={[['day', 'Heute'], ['month', 'Dieser Monat'], ['year', 'Dieses Jahr'], ['total', 'Gesamt']]} />
      </div>
      {f?.estimated && (
        <Notice>Die Beträge nutzen Schätzwerte: Börsenstrompreis von energy-charts.info plus {num(tariff?.dynamic_surcharge_ct, 1)} ct Aufschlag und {num(tariff?.vat_percent)} % MwSt., Einspeisung {num(tariff?.feedin_ct, 2)} ct/kWh. <a href="#/einstellungen?s=tarif">Eigenen Tarif eintragen</a></Notice>
      )}
      <div class="stat-grid wide">
        <Stat big label="Nutzen der Anlage" value={eur(f?.benefit_eur)} sub="Ersparnis + Vergütung" color={COLORS.pv} />
        <Stat big label="Ersparnis Eigenverbrauch" value={eur(f?.savings_eur)} sub={kwh(data?.kpi?.self_consumption_wh)} />
        <Stat big label="Einspeisevergütung" value={eur(f?.feedin_revenue_eur)} sub={kwh(data?.totals?.export_wh)} color={COLORS.export} />
        <Stat big label="Netzbezug" value={eur(f?.import_cost_eur)} sub={`${kwh(data?.totals?.import_wh)}${f?.avg_import_ct ? ` · Ø ${num(f.avg_import_ct, 1)} ct` : ''}`} color={COLORS.import} />
        <Stat big label="Auto laden" value={eur(f?.ev_cost_eur)} sub={`${kwh(data?.totals?.ev_wh)} · Netz + entgangene Vergütung`} color={COLORS.ev} />
      </div>
      {bars && <Card title="Verlauf"><Chart option={bars} height={300} /></Card>}
      <Card title="Börsenstrompreis heute" subtitle="Day-Ahead DE-LU, energy-charts.info (ohne Steuern und Abgaben)">
        {prices ? <Chart option={prices} height={220} /> : <div class="muted">Noch keine Preise abgerufen{settings?.meta?.price_status?.error ? ` (${settings.meta.price_status.error})` : ''}.</div>}
      </Card>
    </div>
  )
}
