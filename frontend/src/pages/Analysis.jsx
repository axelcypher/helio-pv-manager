import { useEffect, useMemo, useState } from 'preact/hooks'
import { useApi } from '../api'
import { Chart, COLORS, baseOption, axisStyle, unitName } from '../components/Chart'
import { usePeriod, PeriodNav } from '../components/Period'
import { Empty, Num, Segmented } from '../components/ui'
import { kwh, specific, num, power, todayIso, shiftDay } from '../format'
import { escapeHtml } from '../components/options'

const MONTHS = ['Jan', 'Feb', 'Mär', 'Apr', 'Mai', 'Jun', 'Jul', 'Aug', 'Sep', 'Okt', 'Nov', 'Dez']
const WEEKDAYS = ['Mo', 'Di', 'Mi', 'Do', 'Fr', 'Sa', 'So']
const LONG_PERIODS = [['month', 'Monat'], ['year', 'Jahr'], ['total', 'Gesamt']]

/** A row of figures with small labels, no boxes (like the totals above the charts). */
export function Figures({ items }) {
  return (
    <dl class="figures">
      {items.filter(Boolean).map((f) => (
        <div>
          <dt>{f.color && <i class="swatch" style={{ background: f.color }} />}{f.label}</dt>
          <dd><Num text={f.value} /></dd>
          {f.sub && <div class="figure-sub">{f.sub}</div>}
        </div>
      ))}
    </dl>
  )
}

function Section({ title, sub, children }) {
  return (
    <section class="a-section">
      <h2 class="a-title">{title}</h2>
      {sub && <p class="faint small a-sub">{sub}</p>}
      {children}
    </section>
  )
}

/** Battery and consumption work on months, years and the whole recording, not single days. */
function useLongPeriod(params) {
  const p = usePeriod(params, 'month')
  useEffect(() => { if (p.period === 'day') p.setPeriod('month') }, [p.period])
  const period = p.period === 'day' ? 'month' : p.period
  const key = period === 'month' ? p.month : period === 'year' ? String(p.year) : 'total'
  return { p: { ...p, period }, query: `period=${period}&key=${key}` }
}

const daysInMonth = (year, m) => new Date(Number(year), m + 1, 0).getDate()

// --- year comparison and expected yield -------------------------------------------------
export function Compare() {
  const [data, error] = useApi('/api/analysis/compare')
  const years = useMemo(() => Object.keys(data?.years || {}).sort(), [data])
  const [sel, setSel] = useState(null)
  const year = sel || years[years.length - 1]
  const exp = data?.expected?.monthly_kwh || []
  const thisYear = todayIso().slice(0, 4)
  const thisMonth = Number(todayIso().slice(5, 7)) - 1

  const option = useMemo(() => {
    if (!data || !years.length) return null
    const o = baseOption()
    const t = o._theme
    const shown = years.slice(-4)
    // older years recede, the selected year in the generation colour
    const tones = ['#7d8798', '#9aa4b4', '#58a6f0', '#2fb8a6']
    const series = shown.map((y, i) => ({
      name: y, type: 'bar', barMaxWidth: 18,
      color: y === year ? COLORS.pv : tones[(i + tones.length - shown.length) % tones.length],
      data: data.years[y].map((wh, m) => {
        const full = daysInMonth(y, m)
        const days = data.days[y][m]
        // months recorded only in part are faint
        return { value: Math.round(wh / 100) / 10, itemStyle: days && days < full && !(y === thisYear && m === thisMonth) ? { opacity: 0.25 + 0.6 * (days / full) } : undefined }
      }),
    }))
    series.push({ name: 'Erwartung', type: 'line', symbol: 'circle', symbolSize: 5, lineStyle: { type: 'dashed', width: 1.5 }, color: t.text, data: exp.map((v) => Math.round(v)) })
    // for months Helio recorded only in part: the expectation for those days, so the bar has something fair to compare with
    const sel = data.days[year] || []
    if (sel.some((d, m) => d && d < daysInMonth(year, m))) {
      series.push({ name: 'Erwartung für die erfassten Tage', type: 'line', showSymbol: true, symbol: 'diamond', symbolSize: 10, lineStyle: { width: 0 }, color: t.text,
        data: exp.map((v, m) => (sel[m] && sel[m] < daysInMonth(year, m) ? Math.round(v * sel[m] / daysInMonth(year, m)) : null)) })
    }
    return {
      ...o,
      tooltip: { ...o.tooltip, valueFormatter: (v) => kwh(v * 1000) },
      xAxis: { type: 'category', data: MONTHS, ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: 'value', name: unitName('kWh'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kWh') },
      series,
    }
  }, [data, years, year])

  if (error) return <div class="notice error">{error}</div>
  if (!data) return <div class="skeleton" style={{ height: 340 }} />
  if (!years.length) return <Empty>Noch keine Tageswerte. Ein Import aus dem Sunny Portal füllt frühere Jahre (Einstellungen → Import).</Empty>

  const actual = data.years[year] || []
  const days = data.days[year] || []
  // only the recorded days count: the expectation of a month is scaled to its recorded
  // days, and last year is compared over the same months
  const months = MONTHS.map((_, i) => i).filter((i) => days[i] > 0)
  const ist = months.reduce((s, i) => s + (actual[i] || 0), 0)
  const soll = months.reduce((s, i) => s + (exp[i] || 0) * Math.min(1, days[i] / daysInMonth(year, i)), 0) * 1000
  const prev = data.years[String(Number(year) - 1)]
  const prevSame = prev && months.every((i) => (data.days[String(Number(year) - 1)] || [])[i] >= days[i]) ? months.reduce((s, i) => s + prev[i] * Math.min(1, days[i] / daysInMonth(Number(year) - 1, i)), 0) : null
  const recordedDays = months.reduce((s, i) => s + days[i], 0)
  const complete = months.length && months.every((i) => days[i] >= daysInMonth(year, i) || (year === thisYear && i === thisMonth))
  const kwp = data.kwp
  const e = data.expected
  const source = e?.source === 'pvgis'
    ? 'Erwartung aus PVGIS (Gemeinsame Forschungsstelle der EU) für Standort, Neigung und Ausrichtung jeder Dachfläche, mit 14 % Verlusten.'
    : `Erwartung nach einer typischen Verteilung für Deutschland (950 kWh je kWp und Jahr)${e?.missing_location ? ', weil der Standort fehlt (Einstellungen → System → Anlage)' : e?.disabled ? ', weil der Abruf bei PVGIS abgeschaltet ist' : e?.error ? `, weil PVGIS gerade nicht antwortet (${e.error})` : ', bis PVGIS geantwortet hat'}.`

  return (
    <div class="stack">
      <Section title="Jahresvergleich" sub="Erzeugung je Monat. Blasse Balken: Monate, die Helio nur teilweise erfasst hat; der laufende Monat ist noch nicht vorbei.">
        {years.length > 1 && <div class="toolbar"><Segmented value={year} options={years.slice(-6).map((y) => [y, y])} onChange={setSel} /></div>}
        <Figures items={[
          { label: complete ? (year === thisYear ? `Erzeugung ${year} bis jetzt` : `Erzeugung ${year}`) : `Erzeugung ${year}, ${recordedDays} erfasste Tage`, value: kwh(ist), color: COLORS.pv },
          { label: 'Erwartung für dieselben Tage', value: kwh(soll), sub: soll ? `${num(ist / soll * 100)} % davon erreicht` : undefined },
          prevSame != null && { label: `${Number(year) - 1}, dieselben Monate`, value: kwh(prevSame), sub: prevSame ? `${ist >= prevSame ? '+' : ''}${num((ist / prevSame - 1) * 100)} %` : undefined },
          kwp && { label: 'Spezifischer Ertrag', value: specific(ist, kwp), sub: complete ? `bei ${num(kwp, 1)} kWp` : `bei ${num(kwp, 1)} kWp, über ${recordedDays} Tage` },
        ]} />
        <Chart option={option} height={340} />
        <p class="faint small">{source}</p>
      </Section>

      <Section title={`Soll und Ist ${year}`}>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Monat</th><th>Erzeugung</th><th>Erwartung</th><th>erreicht</th>{prev && <th>{Number(year) - 1}</th>}</tr></thead>
            <tbody>
              {MONTHS.map((m, i) => {
                const a = actual[i] || 0
                const partial = days[i] && days[i] < daysInMonth(year, i)
                return (
                  <tr class={!a ? 'faint' : ''}>
                    <td>{m}</td>
                    <td>{a ? kwh(a) : '–'}{partial ? <span class="faint small"> ({days[i]} {days[i] === 1 ? 'Tag' : 'Tage'})</span> : null}</td>
                    <td>{exp[i] != null ? kwh(exp[i] * 1000) : '–'}</td>
                    <td>{a && exp[i] ? (partial ? (days[i] >= 7 ? `${num(a / 10 / (exp[i] * days[i] / daysInMonth(year, i)))} %*` : '–') : `${num(a / 10 / exp[i])} %`) : '–'}</td>
                    {prev && <td>{prev[i] ? kwh(prev[i]) : '–'}</td>}
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        <p class="faint small">* Monat nur teilweise erfasst: bezogen auf die erfassten Tage, ab sieben Tagen.</p>
      </Section>
    </div>
  )
}

// --- battery ------------------------------------------------------------------------------
export function Battery({ params }) {
  const { p, query } = useLongPeriod(params)
  const [data, error] = useApi(`/api/analysis/battery?${query}`)
  const label = (k) => (p.period === 'month' ? String(Number(k.slice(8, 10))) : p.period === 'year' ? MONTHS[Number(k.slice(5, 7)) - 1] : k.length === 7 ? `${MONTHS[Number(k.slice(5, 7)) - 1]} ${k.slice(2, 4)}` : k)
  const option = useMemo(() => {
    if (!data?.buckets?.length) return null
    const o = baseOption()
    const t = o._theme
    const b = data.buckets
    return {
      ...o,
      tooltip: { ...o.tooltip, formatter: (items) => `<b>${items[0].axisValueLabel}</b><br/>` + items.map((i) => `${i.marker} ${escapeHtml(i.seriesName)}: ${i.seriesName.startsWith('Ladezustand') ? `${num(i.value)} %` : `${kwh(i.value * 1000)}`}`).join('<br/>') },
      xAxis: { type: 'category', data: b.map((x) => label(x.key)), ...axisStyle(t), splitLine: { show: false } },
      yAxis: [
        { type: 'value', name: unitName('kWh'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kWh') },
        { type: 'value', min: 0, max: 100, name: unitName('%'), nameTextStyle: { color: t.text, align: 'left' }, ...axisStyle(t, '%'), splitLine: { show: false } },
      ],
      series: [
        { name: 'geladen', type: 'bar', barMaxWidth: 14, color: COLORS.charge, data: b.map((x) => Math.round(x.charge_wh / 100) / 10) },
        { name: 'entladen', type: 'bar', barMaxWidth: 14, color: COLORS.discharge, data: b.map((x) => Math.round(x.discharge_wh / 100) / 10) },
        { name: 'Ladezustand höchster', type: 'line', yAxisIndex: 1, symbol: b.length < 3 ? 'circle' : 'none', symbolSize: 9, lineStyle: { width: 1.5 }, color: t.soc, data: b.map((x) => x.soc_max) },
        { name: 'Ladezustand niedrigster', type: 'line', yAxisIndex: 1, symbol: b.length < 3 ? 'emptyCircle' : 'none', symbolSize: 9, lineStyle: { width: 1.5, type: 'dotted' }, color: t.soc, data: b.map((x) => x.soc_min) },
      ],
    }
  }, [data, p.period])
  return (
    <div class="stack">
      <PeriodNav p={p} periods={LONG_PERIODS} />
      <h2 class="page-title">{p.title}</h2>
      {error && <div class="notice error">{error}</div>}
      {!data ? <div class="skeleton" style={{ height: 340 }} /> : !data.days ? <Empty>Für diesen Zeitraum liegen keine Batteriewerte vor.</Empty> : (
        <>
          <Figures items={[
            { label: 'Vollzyklen', value: num(data.cycles, 1), sub: data.capacity_wh ? `entladen ÷ ${num(data.capacity_wh / 1000, 1)} kWh Kapazität` : 'Kapazität fehlt (Einstellungen → Anlage)' },
            { label: 'Wirkungsgrad', value: data.efficiency != null ? `${num(data.efficiency * 100)} %` : '–', sub: data.efficiency != null ? 'entladen ÷ geladen' : 'erst ab einer Woche aussagekräftig' },
            { label: 'Geladen', value: kwh(data.charge_wh, data.charge_wh < 100000 ? 1 : 0), color: COLORS.charge },
            { label: 'Entladen', value: kwh(data.discharge_wh, data.discharge_wh < 100000 ? 1 : 0), color: COLORS.discharge },
            { label: 'Tage voll geladen', value: `${data.full_days} von ${data.days_with_soc}`, sub: 'mindestens 98 %' },
            { label: 'Tage fast leer', value: `${data.empty_days} von ${data.days_with_soc}`, sub: 'höchstens 10 %' },
          ]} />
          <Chart option={option} height={320} />
          {data.days_with_soc < data.days && <p class="faint small">Den Ladezustand gibt es nur für Tage, die Helio selbst aufgezeichnet hat ({data.days_with_soc} von {data.days}); importierte Tage haben nur Energiewerte.</p>}
        </>
      )}
    </div>
  )
}

// --- consumption --------------------------------------------------------------------------
export function Consumption({ params }) {
  const { p, query } = useLongPeriod(params)
  const [data, error] = useApi(`/api/analysis/consumption?${query}`)
  const profile = useMemo(() => {
    if (!data?.profile?.some((h) => h.load_w != null)) return null
    const o = baseOption()
    const t = o._theme
    return {
      ...o,
      tooltip: { ...o.tooltip, valueFormatter: (v) => power(v) },
      xAxis: { type: 'category', data: data.profile.map((h) => `${String(h.hour).padStart(2, '0')}:00`), ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: 'value', name: unitName('W'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'W') },
      series: [
        { name: 'Verbrauch', type: 'line', smooth: 0.3, symbol: 'none', lineStyle: { width: 2 }, color: t.load, data: data.profile.map((h) => h.load_w) },
        { name: 'Erzeugung', type: 'line', smooth: 0.3, symbol: 'none', areaStyle: { opacity: 0.25 }, lineStyle: { width: 1 }, color: COLORS.pv, data: data.profile.map((h) => h.pv_w) },
      ],
    }
  }, [data])
  const weekdays = useMemo(() => {
    if (!data?.weekday_wh?.some((v) => v != null)) return null
    const o = baseOption()
    const t = o._theme
    return {
      ...o,
      legend: { show: false },
      grid: { ...o.grid, top: 28 },
      tooltip: { ...o.tooltip, formatter: (items) => `<b>${items[0].axisValueLabel}</b><br/>${kwh(items[0].value * 1000)} im Mittel (${data.weekday_days[items[0].dataIndex]} ${data.weekday_days[items[0].dataIndex] === 1 ? 'Tag' : 'Tage'})` },
      xAxis: { type: 'category', data: WEEKDAYS, ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: 'value', name: unitName('kWh'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'kWh') },
      series: [{ name: 'Verbrauch je Tag', type: 'bar', barMaxWidth: 28, color: t.load, data: data.weekday_wh.map((v) => (v == null ? null : Math.round(v / 100) / 10)) }],
    }
  }, [data])
  const nights = useMemo(() => {
    if (!data?.base_by_day || data.base_by_day.length < 4) return null
    // every night on the axis, so a night without values shows as a gap
    const byDay = new Map(data.base_by_day)
    const nightDays = []
    for (let d = data.base_by_day[0][0]; d <= data.base_by_day[data.base_by_day.length - 1][0]; d = shiftDay(d, 1)) nightDays.push(d)
    const o = baseOption()
    const t = o._theme
    return {
      ...o,
      legend: { show: false },
      grid: { ...o.grid, top: 28 },
      tooltip: { ...o.tooltip, valueFormatter: (v) => power(v) },
      xAxis: { type: 'category', data: nightDays.map((d) => new Date(d + 'T12:00:00').toLocaleDateString('de-DE', { day: '2-digit', month: '2-digit' })), ...axisStyle(t), splitLine: { show: false } },
      yAxis: { type: 'value', name: unitName('W'), nameTextStyle: { color: t.text, align: 'right' }, ...axisStyle(t, 'W') },
      series: [{ name: 'Grundlast', type: 'line', symbol: 'circle', symbolSize: 4, lineStyle: { width: 1.5 }, color: t.load, data: nightDays.map((d) => byDay.get(d) ?? null) }],
    }
  }, [data])
  const avgDay = data?.weekday_wh?.some((v) => v != null)
    ? data.weekday_wh.reduce((s, v, i) => s + (v || 0) * data.weekday_days[i], 0) / data.weekday_days.reduce((s, n) => s + n, 0)
    : null
  return (
    <div class="stack">
      <PeriodNav p={p} periods={LONG_PERIODS} />
      <h2 class="page-title">{p.title}</h2>
      {error && <div class="notice error">{error}</div>}
      {!data ? <div class="skeleton" style={{ height: 340 }} /> : (
        <>
          <Figures items={[
            { label: 'Grundlast', value: data.base_load_w != null ? power(data.base_load_w) : '–', sub: 'Verbrauch nachts zwischen 1 und 5 Uhr (Median)' },
            { label: 'Grundlast aufs Jahr', value: data.base_wh_per_year != null ? kwh(data.base_wh_per_year) : '–', sub: 'was rund um die Uhr läuft' },
            { label: 'Verbrauch je Tag', value: avgDay != null ? kwh(avgDay) : '–', sub: 'im Mittel, Auto eingeschlossen' },
          ]} />
          <Section title="Typischer Tag" sub={`Mittlere Leistung je Stunde${data.profile_days ? ` über ${data.profile_days === 1 ? 'einen Tag' : `${data.profile_days} Tage`}` : ''}${p.period === 'total' ? ', höchstens das letzte Jahr' : ''}. Der laufende Tag und geschätzte Zeiten zählen nicht mit.`}>
            {profile ? <Chart option={profile} height={280} /> : <Empty>{p.period === 'month' && p.month === todayIso().slice(0, 7) ? 'Der erste volle Tag dieses Monats fehlt noch; der laufende Tag zählt erst, wenn er vorbei ist.' : 'Für diesen Zeitraum hat Helio keinen Verlauf aufgezeichnet.'}</Empty>}
          </Section>
          <Section title="Wochentage" sub="Mittlerer Verbrauch je Wochentag.">
            {weekdays ? <Chart option={weekdays} height={220} /> : <Empty>Keine Tageswerte in diesem Zeitraum.</Empty>}
          </Section>
          {nights && (
            <Section title="Grundlast je Nacht" sub="Steigt sie dauerhaft, läuft etwas Neues rund um die Uhr; einzelne Spitzen sind meist Geräte, die nachts laufen. Lücken: Nächte ohne Messwerte.">
              <Chart option={nights} height={200} />
            </Section>
          )}
        </>
      )}
    </div>
  )
}

// --- free charts of recorded measurements --------------------------------------------------
const CHANNEL_LABELS = {
  power_w: 'AC-Leistung', ac_power_w: 'AC-Leistung',
  dc_power_a_w: 'DC-Leistung Eingang A', dc_power_b_w: 'DC-Leistung Eingang B',
  dc_voltage_a_v: 'DC-Spannung Eingang A', dc_voltage_b_v: 'DC-Spannung Eingang B',
  dc_current_a_a: 'DC-Strom Eingang A', dc_current_b_a: 'DC-Strom Eingang B',
  frequency_hz: 'Netzfrequenz', temperature_c: 'Gerätetemperatur', grid_voltage_v: 'Netzspannung',
  grid_import_w: 'Netzbezug', grid_export_w: 'Einspeisung',
  soc: 'Ladezustand', charge_w: 'Batterie laden', discharge_w: 'Batterie entladen',
  battery_voltage_v: 'Batteriespannung', battery_current_a: 'Batteriestrom', battery_temperature_c: 'Batterietemperatur',
  voltage_v: 'Spannung', current_a: 'Strom', current_limit_a: 'Stromgrenze', max_current_a: 'Höchster Strom',
}
const UNIT_OF = [['_hz', 'Hz'], ['_c', '°C'], ['_v', 'V'], ['_a', 'A'], ['_w', 'W']]
export function channelUnit(ch) {
  if (ch === 'soc') return '%'
  return (UNIT_OF.find(([s]) => ch.endsWith(s)) || [null, ''])[1]
}
// a hybrid inverter reports its PV (DC) power as power_w next to the AC power
const channelLabel = (ch, all = []) => (ch === 'power_w' && all.includes('ac_power_w') ? 'PV-Leistung (DC)' : CHANNEL_LABELS[ch] || ch.replace(/_/g, ' '))

export function Explore() {
  const [cat] = useApi('/api/analysis/channels')
  const devices = useMemo(() => [...new Set((cat?.channels || []).map((c) => c.device))], [cat])
  const [device, setDevice] = useState(null)
  const dev = device && devices.includes(device) ? device : devices[0]
  const chans = useMemo(() => (cat?.channels || []).filter((c) => c.device === dev).map((c) => c.channel), [cat, dev])
  const [picked, setPicked] = useState(['dc_voltage_a_v', 'dc_voltage_b_v'])
  const sel = picked.filter((c) => chans.includes(c))
  const [days, setDays] = useState(1)
  const [start, setStart] = useState(todayIso())
  const path = dev && sel.length ? `/api/analysis/series?device=${encodeURIComponent(dev)}&channels=${encodeURIComponent(sel.join(','))}&start=${start}&days=${days}` : null
  const [data, error] = useApi(path, [], start === todayIso() ? 300000 : 0)
  const units = [...new Set(sel.map(channelUnit))]
  const toggle = (ch) => {
    if (sel.includes(ch)) return setPicked(sel.filter((c) => c !== ch))
    // two axes at most: a third unit replaces the selection
    const next = units.length >= 2 && !units.includes(channelUnit(ch)) ? [ch] : [...sel, ch].slice(-6)
    setPicked(next)
  }
  const option = useMemo(() => {
    if (!data?.series) return null
    const o = baseOption()
    const t = o._theme
    const us = [...new Set(Object.keys(data.series).map(channelUnit))]
    // a short recording fills the chart instead of being a streak in a whole day
    const all = Object.values(data.series).flat().filter((r) => r[1] != null).map((r) => r[0] * 1000)
    const lo = all.length ? Math.min(...all) : data.start * 1000, hi = all.length ? Math.max(...all) : data.end * 1000
    const span = hi - lo < (data.end - data.start) * 250 ? [Math.max(data.start * 1000, lo - 1800000), Math.min(data.end * 1000, hi + 1800000)] : [data.start * 1000, data.end * 1000]
    return {
      ...o,
      tooltip: { ...o.tooltip, formatter: (items) => `<b>${new Date(items[0].value[0]).toLocaleString('de-DE', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' })}</b><br/>` + items.filter((i) => i.value[1] != null).map((i) => `${i.marker} ${escapeHtml(i.seriesName)}: ${num(i.value[1], 1)} ${channelUnit(Object.keys(data.series)[i.seriesIndex])}`).join('<br/>') },
      grid: { ...o.grid, right: 32 },
      xAxis: { type: 'time', min: span[0], max: span[1], ...axisStyle(t), splitLine: { show: false },
        axisLabel: { ...axisStyle(t).axisLabel, formatter: (v) => new Date(v).toLocaleString('de-DE', days > 1 ? { day: '2-digit', month: '2-digit' } : { hour: '2-digit', minute: '2-digit' }) } },
      yAxis: us.map((u, i) => ({ type: 'value', scale: true, name: unitName(u), nameTextStyle: { color: t.text, align: i ? 'left' : 'right' }, ...axisStyle(t, u), splitLine: i ? { show: false } : axisStyle(t).splitLine })),
      series: Object.entries(data.series).map(([ch, rows], i) => ({
        name: channelLabel(ch, chans), type: 'line', showSymbol: rows.length < 30, symbolSize: 4, lineStyle: { width: 1.5 }, color: COLORS.inv[i % COLORS.inv.length],
        yAxisIndex: us.indexOf(channelUnit(ch)),
        // a break where no value was recorded, so the line does not bridge an outage
        data: rows.flatMap(([ts, v], j) => (j && ts - rows[j - 1][0] > 450 ? [[ts * 1000 - 1, null], [ts * 1000, v]] : [[ts * 1000, v]])),
      })),
    }
  }, [data, days, chans])
  const name = (id) => cat?.devices?.[id] || id
  if (!cat) return <div class="skeleton" style={{ height: 340 }} />
  if (!devices.length) return <Empty>Helio speichert die Messwerte der Geräte (Spannungen, Ströme, Temperaturen …) ab dieser Version alle fünf Minuten. Sobald die ersten Werte da sind, lassen sie sich hier frei kombinieren.</Empty>
  return (
    <div class="stack">
      <div class="toolbar">
        <Segmented value={days} options={[[1, 'Tag'], [7, '7 Tage'], [31, '31 Tage']]} onChange={setDays} />
        <div class="toolbar-right">
          <div class="date-nav">
            <button class="btn icon" onClick={() => setStart(shiftDay(start, -days))} aria-label="früher" title="früher">‹</button>
            <input type="date" value={start} max={todayIso()} aria-label="Beginn" onChange={(e) => e.currentTarget.value && setStart(e.currentTarget.value)} />
            <button class="btn icon" onClick={() => setStart(shiftDay(start, days) > todayIso() ? todayIso() : shiftDay(start, days))} disabled={start >= todayIso()} aria-label="später" title="später">›</button>
          </div>
        </div>
      </div>
      <div class="explore-pick">
        <label class="field-inline">Gerät
          <select value={dev} onChange={(e) => setDevice(e.currentTarget.value)}>
            {devices.map((d) => <option value={d}>{name(d)}</option>)}
          </select>
        </label>
        <div class="chips" role="group" aria-label="Messwerte">
          {chans.map((ch) => (
            <button type="button" class={`pick-chip ${sel.includes(ch) ? 'on' : ''}`} aria-pressed={sel.includes(ch)} onClick={() => toggle(ch)}>
              {channelLabel(ch, chans)}{channelUnit(ch) && <span class="faint"> ({channelUnit(ch)})</span>}
            </button>
          ))}
        </div>
      </div>
      {error && <div class="notice error">{error}</div>}
      {!sel.length ? <Empty>Messwerte oben antippen, um sie anzuzeigen (bis zu sechs, zwei Einheiten).</Empty>
        : !data ? <div class="skeleton" style={{ height: 340 }} />
        : Object.values(data.series).every((r) => !r.length) ? <Empty>Für diesen Zeitraum gibt es keine gespeicherten Werte.</Empty>
        : <Chart option={option} height={360} />}
      <p class="faint small">Mittelwerte über fünf Minuten, so wie Helio sie gespeichert hat. Ältere Zeiträume und importierte Tage haben keine Messwerte.</p>
    </div>
  )
}
