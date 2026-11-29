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

/** Stretches of a day that Helio estimated from the device counters after a recording gap,
 *  as [start, end] in unix seconds. */
export function estimatedRanges(pts) {
  const out = []
  for (const p of pts || []) {
    if (p.source !== 'estimate') continue
    const last = out[out.length - 1]
    // consecutive five-minute rows form one stretch
    if (last && p.ts <= last[1]) last[1] = p.ts + 300
    else out.push([p.ts, p.ts + 300])
  }
  return out
}

/** Start of the next local day in ms (23 or 25 hours on daylight-saving days). */
export function nextMidnight(day) {
  const m = new Date(day + 'T00:00:00')
  m.setDate(m.getDate() + 1)
  return m.getTime()
}

/** Quiet band behind a day chart for the estimated stretches; the label only where the
 *  band is wide enough to hold it. */
function estimatedArea(ranges, t, compact, text = 'geschätzt') {
  const narrow = compact || window.innerWidth < 720
  const minLabel = (narrow ? 3 : 1.5) * 3600
  return {
    silent: true,
    itemStyle: { color: t.estimate, borderColor: t.estimateLine, borderWidth: 1, borderType: 'dashed', opacity: 1 },
    data: ranges.map(([a, b]) => [
      { xAxis: a * 1000, label: { show: b - a >= minLabel, position: 'insideTop', color: t.text, fontSize: compact ? 10 : 11, formatter: text } },
      { xAxis: b * 1000 },
    ]),
  }
}

const inRanges = (ranges, ms) => ranges.some(([a, b]) => ms >= a * 1000 && ms < b * 1000)

/** Splits each line into its measured part and a dotted, fainter estimated part (same name,
 *  so the legend switches both), so an estimate never looks like a measurement. */
function splitEstimated(series, ranges) {
  if (!ranges.length) return series
  const near = (ms) => ranges.some(([a, b]) => ms >= a * 1000 - 300000 && ms <= b * 1000)
  const out = []
  for (const s of series) {
    out.push({ ...s, data: s.data.map(([x, v]) => [x, inRanges(ranges, x) ? null : v]) })
    out.push({
      ...s,
      lineStyle: { ...s.lineStyle, type: 'dotted', opacity: 0.8 },
      ...(s.areaStyle ? { areaStyle: { ...s.areaStyle, opacity: s.areaStyle.opacity / 2 } } : {}),
      data: s.data.map(([x, v]) => [x, near(x) ? v : null]),
    })
  }
  return out
}

/** Tooltip lines: one per series name, empty values left out. */
function tooltipLines(items, fmt) {
  const seen = new Set()
  return items.filter((i) => i.value[1] != null && !seen.has(i.seriesName) && seen.add(i.seriesName))
    .map((i) => `${i.marker} ${i.seriesName}: ${fmt(i)}`).join('<br/>')
}

/** Day chart in the style of the Sunny Portal: PV area, consumption line, battery and grid, SoC. */
export function dayOption(day, { compact = false, simple = false } = {}) {
  const o = baseOption()
  const t = o._theme
  const pts = day?.points || []
  const x = (p) => p.ts * 1000
  const hasEv = pts.some((p) => (p.ev_w || 0) > 50)
  let series = [
    { name: 'Erzeugung', type: 'line', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.35 }, lineStyle: { width: 1.5 }, color: COLORS.pv, data: gapped(pts, (p) => kw(p.pv_w)) },
    { name: 'Verbrauch', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 2 }, color: t.load, data: gapped(pts, (p) => kw(p.load_w)) },
    { name: 'Netzbezug', type: 'line', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.18 }, lineStyle: { width: 1 }, color: COLORS.import, data: gapped(pts, (p) => kw(p.import_w)) },
    { name: 'Einspeisung', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5, type: 'dashed' }, color: COLORS.export, data: gapped(pts, (p) => kw(p.export_w)) },
    { name: 'Batterie laden', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5 }, color: COLORS.charge, data: gapped(pts, (p) => kw(p.bat_charge_w || 0)) },
    { name: 'Batterie entladen', type: 'line', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.15 }, lineStyle: { width: 1.5 }, color: COLORS.discharge, data: gapped(pts, (p) => kw(p.bat_discharge_w || 0)) },
    ...(hasEv ? [{ name: 'Auto', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5 }, color: COLORS.ev, data: gapped(pts, (p) => kw(p.ev_w)) }] : []),
    { name: 'Ladezustand', type: 'line', yAxisIndex: 1, smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5, type: 'dotted' }, color: t.soc, data: gapped(pts, (p) => p.soc) },
  ]
  // overview: only what the family reads at a glance; the history page shows every flow
  if (simple) series = series.filter((s) => ['Erzeugung', 'Verbrauch', 'Netzbezug', 'Ladezustand'].includes(s.name))
  // estimated stretches: a quiet band behind the lines, named in the tooltip
  const estimated = estimatedRanges(pts)
  const isEstimated = (ms) => inRanges(estimated, ms)
  const names = series.map((s) => s.name)
  const drawn = splitEstimated(series, estimated)
  if (estimated.length) drawn[0].markArea = estimatedArea(estimated, t, compact)
  const gaps = (day?.gaps || []).filter(([a, b]) => b - a >= 900)
  if (gaps.length) drawn[drawn.length - 1] = { ...drawn[drawn.length - 1], markArea: { silent: true, itemStyle: { color: t.grid, opacity: 1 }, label: { show: true, position: 'insideTop', color: t.text, fontSize: 11, formatter: 'keine Daten' }, data: gaps.map(([a, b]) => [{ xAxis: a * 1000 }, { xAxis: b * 1000 }]) } }
  const start = day?.key ? new Date(day.key + 'T00:00:00').getTime() : undefined
  return {
    ...o,
    // every series in its energy colour; the car only when it charged that day
    legend: { ...o.legend, data: names.filter((n) => n !== 'Auto' || hasEv), textStyle: { ...o.legend.textStyle, fontSize: compact && window.innerWidth < 520 ? 11 : 12 } },
    tooltip: {
      ...o.tooltip,
      valueFormatter: undefined,
      formatter: (items) => {
        if (!items.length) return ''
        const ts = new Date(items[0].value[0])
        const head = ts.toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
        const note = isEstimated(items[0].value[0]) ? ' – geschätzt' : ''
        return `<b>${head} Uhr</b>${note}<br/>` + tooltipLines(items, (i) => (i.seriesName === 'Ladezustand' ? `${num(i.value[1])} %` : `${num(i.value[1], 2)} kW`))
      },
    },
    xAxis: { type: 'time', min: start, max: start ? nextMidnight(day.key) : undefined, ...axisStyle(t), splitLine: { show: false },
      axisLabel: { ...axisStyle(t).axisLabel, formatter: (v) => new Date(v).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) } },
    yAxis: [
      { type: 'value', name: unitName('kW'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kW') },
      { type: 'value', name: unitName('%'), min: 0, max: 100, nameTextStyle: { color: t.text }, ...axisStyle(t, '%'), splitLine: { show: false } },
    ],
    series: drawn,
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

export function inverterDayOption(day, names, { perInput = false } = {}) {
  const o = baseOption()
  const t = o._theme
  const inv = day?.inverters || {}
  const series = Object.entries(inv).map(([id, rows], i) => ({
    name: names[id] || id, type: 'line', stack: 'inv', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.5 }, lineStyle: { width: 1 },
    // a break where no row exists (outage; per input there are no estimates), so the line
    // does not bridge it
    color: COLORS.inv[i % COLORS.inv.length], data: gapped(rows.map((r) => ({ ts: r[0], v: r[1] })), (p) => kw(p.v)),
  }))
  const estimated = estimatedRanges(day?.points)
  // per PV input nothing is estimated: the band says so instead of "geschätzt"
  if (estimated.length && series.length) series[0].markArea = estimatedArea(estimated, t, false, perInput ? 'keine Werte je Eingang' : 'geschätzt')
  // estimated stretches fainter and dotted, so they do not read as measured; both parts
  // stay in the same stack (the other part is null there)
  const drawn = estimated.length ? series.flatMap((sr) => [
    { ...sr, data: sr.data.map(([x, v]) => [x, inRanges(estimated, x) ? null : v]) },
    { ...sr, areaStyle: { opacity: 0.2 }, lineStyle: { width: 1, type: 'dotted' }, data: sr.data.map(([x, v]) => [x, inRanges(estimated, x) ? v : null]) },
  ]) : series
  const start = day?.key ? new Date(day.key + 'T00:00:00').getTime() : undefined
  return {
    ...o,
    tooltip: {
      ...o.tooltip,
      valueFormatter: (v) => `${num(v, 2)} kW`,
      formatter: estimated.length ? (items) => {
        if (!items.length) return ''
        const ms = items[0].value[0]
        const head = new Date(ms).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
        const note = inRanges(estimated, ms) ? ' – geschätzt' : ''
        return `<b>${head} Uhr</b>${note}<br/>` + tooltipLines(items, (i) => `${num(i.value[1], 2)} kW`)
      } : undefined,
    },
    xAxis: { type: 'time', min: start, max: start ? nextMidnight(day.key) : undefined, ...axisStyle(t), splitLine: { show: false },
      axisLabel: { ...axisStyle(t).axisLabel, formatter: (v) => new Date(v).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) } },
    yAxis: { type: 'value', name: unitName('kW'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kW') },
    series: drawn,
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
