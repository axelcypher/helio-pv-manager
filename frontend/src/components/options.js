import { baseOption, axisStyle, unitName, COLORS } from './Chart'
import { num } from '../format'

const kw = (v) => (v == null ? null : Math.round(v) / 1000)

/** Points with a break wherever Helio did not record (more than 15 minutes between rows),
 *  so a line does not bridge an outage. */
function gapped(pts, get) {
  const out = []
  pts.forEach((p, i) => {
    if (i && p.ts - pts[i - 1].ts > 900) out.push([(pts[i - 1].ts + 300) * 1000, null])
    out.push([p.ts * 1000, get(p)])
  })
  return out
}

/** Day chart in the style of the Sunny Portal: PV area, consumption line, battery and grid, SoC. */
export function dayOption(day, { compact = false } = {}) {
  const o = baseOption()
  const t = o._theme
  const pts = day?.points || []
  const x = (p) => p.ts * 1000
  const hasEv = pts.some((p) => (p.ev_w || 0) > 50)
  const series = [
    { name: 'Erzeugung', type: 'line', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.35 }, lineStyle: { width: 1.5 }, color: COLORS.pv, data: gapped(pts, (p) => kw(p.pv_w)) },
    { name: 'Verbrauch', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 2 }, color: t.load, data: gapped(pts, (p) => kw(p.load_w)) },
    { name: 'Netzbezug', type: 'line', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.18 }, lineStyle: { width: 1 }, color: COLORS.import, data: gapped(pts, (p) => kw(p.import_w)) },
    { name: 'Einspeisung', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5, type: 'dashed' }, color: COLORS.export, data: gapped(pts, (p) => kw(p.export_w)) },
    { name: 'Batterie laden', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5 }, color: COLORS.charge, data: gapped(pts, (p) => kw(p.bat_charge_w || 0)) },
    { name: 'Batterie entladen', type: 'line', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.15 }, lineStyle: { width: 1.5 }, color: COLORS.discharge, data: gapped(pts, (p) => kw(p.bat_discharge_w || 0)) },
    ...(hasEv ? [{ name: 'Auto', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5 }, color: COLORS.ev, data: gapped(pts, (p) => kw(p.ev_w)) }] : []),
    { name: 'Ladezustand', type: 'line', yAxisIndex: 1, smooth: 0.3, showSymbol: false, lineStyle: { width: 2, type: 'dashed' }, color: t.soc, data: gapped(pts, (p) => p.soc) },
  ]
  const start = day?.key ? new Date(day.key + 'T00:00:00').getTime() : undefined
  return {
    ...o,
    // every series in its energy colour; the car only when it charged that day
    legend: { ...o.legend, data: series.filter((s) => s.name !== 'Auto' || hasEv).map((s) => s.name), textStyle: { ...o.legend.textStyle, fontSize: compact && window.innerWidth < 520 ? 11 : 12 } },
    tooltip: {
      ...o.tooltip,
      valueFormatter: undefined,
      formatter: (items) => {
        if (!items.length) return ''
        const ts = new Date(items[0].value[0])
        const head = ts.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
        return `<b>${head} Uhr</b><br/>` + items.map((i) => {
          const v = i.value[1]
          const txt = i.seriesName === 'Ladezustand' ? `${num(v)} %` : `${num(v, 2)} kW`
          return `${i.marker} ${i.seriesName}: ${txt}`
        }).join('<br/>')
      },
    },
    xAxis: { type: 'time', min: start, max: start ? start + 86400000 : undefined, ...axisStyle(t), splitLine: { show: false },
      axisLabel: { ...axisStyle(t).axisLabel, formatter: (v) => new Date(v).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) } },
    yAxis: [
      { type: 'value', name: unitName('kW'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kW') },
      { type: 'value', name: unitName('%'), min: 0, max: 100, nameTextStyle: { color: t.text }, ...axisStyle(t, '%'), splitLine: { show: false } },
    ],
    series,
  }
}

/** Bars per day/month/year: generation vs. consumption with their sources. */
export function periodOption(data) {
  const o = baseOption()
  const t = o._theme
  const b = data?.buckets || []
  const labels = b.map((r) => r.label)
  const k = (v) => (v == null ? 0 : Math.round(v / 100) / 10)
  const series = [
    { name: 'Eigenverbrauch PV', type: 'bar', stack: 'pv', color: COLORS.pv, data: b.map((r) => k((r.pv_wh || 0) - (r.export_wh || 0))) },
    { name: 'Einspeisung', type: 'bar', stack: 'pv', color: COLORS.export, data: b.map((r) => k(r.export_wh)) },
    { name: 'Verbrauch aus PV/Batterie', type: 'bar', stack: 'load', color: '#e9c46a', data: b.map((r) => k((r.load_wh || 0) - (r.import_wh || 0))) },
    { name: 'Netzbezug', type: 'bar', stack: 'load', color: COLORS.import, data: b.map((r) => k(r.import_wh)) },
    { name: 'davon Auto', type: 'line', color: COLORS.ev, symbolSize: 5, data: b.map((r) => k(r.ev_wh)) },
  ]
  return {
    ...o,
    tooltip: { ...o.tooltip, valueFormatter: (v) => `${num(v, 1)} kWh` },
    xAxis: { type: 'category', data: labels, ...axisStyle(t), splitLine: { show: false } },
    yAxis: { type: 'value', name: unitName('kWh'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kWh') },
    series: series.map((s) => (s.type === 'bar' ? { ...s, barMaxWidth: 26, itemStyle: { borderRadius: s.stack === 'pv' && s.name === 'Einspeisung' || s.name === 'Netzbezug' ? [4, 4, 0, 0] : 0 } } : s)),
  }
}

export function inverterDayOption(day, names) {
  const o = baseOption()
  const t = o._theme
  const inv = day?.inverters || {}
  const series = Object.entries(inv).map(([id, rows], i) => ({
    name: names[id] || id, type: 'line', stack: 'inv', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.5 }, lineStyle: { width: 1 },
    color: COLORS.inv[i % COLORS.inv.length], data: rows.map((r) => [r[0] * 1000, kw(r[1])]),
  }))
  const start = day?.key ? new Date(day.key + 'T00:00:00').getTime() : undefined
  return {
    ...o,
    tooltip: { ...o.tooltip, valueFormatter: (v) => `${num(v, 2)} kW` },
    xAxis: { type: 'time', min: start, max: start ? start + 86400000 : undefined, ...axisStyle(t), splitLine: { show: false },
      axisLabel: { ...axisStyle(t).axisLabel, formatter: (v) => new Date(v).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) } },
    yAxis: { type: 'value', name: unitName('kW'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kW') },
    series,
  }
}

export function inverterPeriodOption(data, names) {
  const o = baseOption()
  const t = o._theme
  const keys = (data?.buckets || []).map((b) => b.key)
  const labels = (data?.buckets || []).map((b) => b.label)
  const series = Object.entries(data?.inverters || {}).map(([id, map], i) => ({
    name: names[id] || id, type: 'bar', stack: 'inv', barMaxWidth: 26, color: COLORS.inv[i % COLORS.inv.length],
    data: keys.map((k) => Math.round((map[k] || 0) / 100) / 10),
  }))
  return {
    ...o,
    tooltip: { ...o.tooltip, valueFormatter: (v) => `${num(v, 1)} kWh` },
    xAxis: { type: 'category', data: labels, ...axisStyle(t), splitLine: { show: false } },
    yAxis: { type: 'value', name: unitName('kWh'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kWh') },
    series,
  }
}

export function priceOption(prices, tariffCt) {
  const o = baseOption()
  const t = o._theme
  return {
    ...o,
    legend: { show: false },
    tooltip: { ...o.tooltip, valueFormatter: (v) => `${num(v, 2)} ct/kWh` },
    xAxis: { type: 'time', ...axisStyle(t), splitLine: { show: false },
      axisLabel: { ...axisStyle(t).axisLabel, formatter: (v) => new Date(v).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) } },
    yAxis: { type: 'value', name: unitName('ct/kWh'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'ct/kWh') },
    series: [{ name: 'Börsenpreis', type: 'line', step: 'start', showSymbol: false, color: COLORS.price, areaStyle: { opacity: 0.15 },
      data: (prices || []).map(([ts, eur]) => [ts * 1000, Math.round(eur) / 10]) }],
  }
}

/** Sums per-input series into roof areas, in the shape the inverter charts take. */
export function roofSeries(data, areas) {
  const inputs = data?.inputs || {}
  const out = {}
  const totals = {}
  for (const a of areas || []) {
    const members = a.inputs.filter((k) => inputs[k])
    if (!members.length) continue
    totals[a.id] = a.inputs.reduce((s, k) => s + (data?.input_totals?.[k] || 0), 0)
    if (data.period === 'day') {
      const byTs = new Map()
      for (const k of members) for (const r of inputs[k]) byTs.set(r[0], (byTs.get(r[0]) || 0) + (r[1] || 0))
      out[a.id] = [...byTs.entries()].sort((x, y) => x[0] - y[0])
    } else {
      const m = {}
      for (const k of members) for (const [key, wh] of Object.entries(inputs[k])) m[key] = (m[key] || 0) + wh
      out[a.id] = m
    }
  }
  return { ...data, inverters: out, inverter_totals: totals }
}
