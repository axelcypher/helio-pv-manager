import { baseOption, axisStyle, unitName, COLORS } from './Chart'
import { num, kwh } from '../format'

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
export const escapeHtml = (s) => String(s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c])

function tooltipLines(items, fmt) {
  const seen = new Set()
  return items.filter((i) => i.value[1] != null && !seen.has(i.seriesName) && seen.add(i.seriesName))
    .map((i) => `${i.marker} ${escapeHtml(i.seriesName)}: ${fmt(i)}`).join('<br/>')
}

/** Day chart in the style of the Sunny Portal: PV area, consumption line, battery and grid, SoC. */
export function dayOption(day, { compact = false, simple = false, forecast = null } = {}) {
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
  // the expected generation for the day (hourly means, drawn at the middle of each hour)
  const start0 = day?.key ? new Date(day.key + 'T00:00:00').getTime() : null
  const fc = start0 && forecast ? forecast.filter(([ts]) => ts * 1000 >= start0 && ts * 1000 < nextMidnight(day.key)) : []
  if (fc.length) {
    drawn.push({ name: 'Prognose', type: 'line', smooth: 0.3, showSymbol: false, lineStyle: { width: 1.5, type: 'dashed' }, color: shade(COLORS.pv, 2, 3), data: fc.map(([ts, w]) => [ts * 1000 + 1800000, kw(w)]) })
    names.push('Prognose')
  }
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
    tooltip: { ...o.tooltip, valueFormatter: (v) => kwh(v * 1000) },
    xAxis: { type: 'category', data: labels, ...axisStyle(t), splitLine: { show: false } },
    yAxis: { type: 'value', name: unitName('kWh'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kWh') },
    series: series.map((s) => (s.type === 'bar' ? { ...s, barMaxWidth: 26, itemStyle: { borderRadius: s.stack === 'pv' && s.name === 'Einspeisung' || s.name === 'Netzbezug' ? [4, 4, 0, 0] : 0 } } : s)),
  }
}

/** Stretches of a day with generation in the totals but no rows per PV input (recording
 *  gaps filled from the counters, Sunny Portal imports), as [start, end] in epoch seconds. */
export function missingInputRanges(day, field = 'inputs') {
  const have = new Set()
  for (const rows of Object.values(day?.[field] || {})) for (const r of rows) have.add(r[0])
  const out = []
  for (const p of day?.points || []) {
    if ((p.pv_w || 0) < 20 || have.has(p.ts)) continue
    const last = out[out.length - 1]
    if (last && p.ts <= last[1]) last[1] = p.ts + 300
    else out.push([p.ts, p.ts + 300])
  }
  return out.filter(([a, b]) => b - a >= 600)
}

/** Shade j of n of a hex colour: the first is the colour itself, the others alternate
 *  lighter and darker, so the roof areas of one building read as one family. */
export function shade(hex, j, n) {
  if (j === 0 || n < 2) return hex
  const step = Math.ceil(j / 2) * (0.5 / Math.ceil((n - 1) / 2))
  const mix = j % 2 ? 255 : 0
  const c = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16))
  return '#' + c.map((v) => Math.round(v + (mix - v) * step).toString(16).padStart(2, '0')).join('')
}

// without a legend (the figures above the chart name the series) the plot starts higher
/** Series in the order of the colour map (configured order), others by id: the stack keeps
 *  its order however the server lists them. */
function ordered(obj, colors) {
  const order = Object.keys(colors || {})
  const rank = (id) => { const i = order.indexOf(id); return i < 0 ? 1e9 : i }
  return Object.entries(obj).sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b))
}

const gridTop = (n, legend = true) => (!legend ? (window.innerWidth < 520 ? 12 : 28) : window.innerWidth < 520 ? (n > 3 ? 92 : 64) : 56)

export function inverterDayOption(day, names, { perInput = false, colors = {}, legend = true, missingLabel = 'keine Werte je Dachfläche' } = {}) {
  const o = baseOption()
  const t = o._theme
  const inv = day?.inverters || {}
  const series = ordered(inv, colors).map(([id, rows], i) => ({
    name: names[id] || id, type: 'line', stack: 'inv', smooth: 0.3, showSymbol: false, areaStyle: { opacity: 0.5 }, lineStyle: { width: 1 },
    // a break where no row exists (outage; per input there are no estimates), so the line
    // does not bridge it
    color: colors[id] || COLORS.inv[i % COLORS.inv.length], data: gapped(rows.map((r) => ({ ts: r[0], v: r[1] })), (p) => kw(p.v)),
  }))
  const estimated = estimatedRanges(day?.points)
  // per PV input nothing is estimated, and imports carry no values per input: the band
  // marks every such stretch instead of "geschätzt"
  // per inverter, imported stretches can lack values too: those are marked as well
  const missing = perInput ? missingInputRanges(day) : [...estimated, ...missingInputRanges(day, 'inverters').filter(([a]) => !inRanges(estimated, a * 1000))]
  if (missing.length && series.length) series[0].markArea = estimatedArea(mergeRanges(missing), t, false, perInput ? missingLabel : 'geschätzt oder ohne Werte je Wechselrichter')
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
        const note = inRanges(estimated, ms) ? (perInput ? ' – keine Werte je Dachfläche' : ' – geschätzt') : ''
        return `<b>${head} Uhr</b>${note}<br/>` + tooltipLines(items, (i) => `${num(i.value[1], 2)} kW`)
      } : undefined,
    },
    xAxis: { type: 'time', min: start, max: start ? nextMidnight(day.key) : undefined, ...axisStyle(t), splitLine: { show: false },
      axisLabel: { ...axisStyle(t).axisLabel, formatter: (v) => new Date(v).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' }) } },
    grid: { ...o.grid, top: gridTop(series.length, legend) },
    legend: { ...o.legend, show: legend },
    yAxis: { type: 'value', name: unitName('kW'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kW') },
    series: drawn,
  }
}

/** Overlapping or touching stretches as one, so a band shows no seam where they meet. */
function mergeRanges(ranges) {
  const out = []
  for (const r of [...ranges].sort((a, b) => a[0] - b[0])) {
    const last = out[out.length - 1]
    if (last && r[0] <= last[1]) last[1] = Math.max(last[1], r[1])
    else out.push([...r])
  }
  return out
}

/** coverage: bucket key -> share of the generation the parts cover, only for buckets that
 *  are clearly incomplete; their bars are the fainter the more is missing, and the tooltip
 *  says how much was recorded. */
export function inverterPeriodOption(data, names, { colors = {}, legend = true, coverage = new Map() } = {}) {
  const o = baseOption()
  const t = o._theme
  const keys = (data?.buckets || []).map((b) => b.key)
  const labels = (data?.buckets || []).map((b) => b.label)
  const series = ordered(data?.inverters || {}, colors).map(([id, map], i) => ({
    name: names[id] || id, type: 'bar', stack: 'inv', barMaxWidth: 26, color: colors[id] || COLORS.inv[i % COLORS.inv.length],
    data: keys.map((k) => ({ value: Math.round((map[k] || 0) / 100) / 10, itemStyle: coverage.has(k) ? { opacity: 0.2 + 0.5 * coverage.get(k) } : undefined })),
  }))
  return {
    ...o,
    tooltip: {
      ...o.tooltip,
      valueFormatter: (v) => kwh(v * 1000),
      formatter: coverage.size ? (items) => {
        if (!items.length) return ''
        const key = keys[items[0].dataIndex]
        return `<b>${escapeHtml(items[0].axisValueLabel)}</b>${coverage.has(key) ? ` – nur ${num(coverage.get(key) * 100)} % erfasst` : ''}<br/>` + items.map((i) => `${i.marker} ${escapeHtml(i.seriesName)}: ${kwh(i.value * 1000)}`).join('<br/>')
      } : undefined,
    },
    grid: { ...o.grid, top: gridTop(series.length, legend) },
    legend: { ...o.legend, show: legend },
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
