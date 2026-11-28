import { useEffect, useState } from 'preact/hooks'
import { useApi } from '../api'
import { Segmented } from './ui'
import { dateLong, monthLong, todayIso, shiftDay, shiftMonth } from '../format'

export const PERIODS = [['day', 'Tag'], ['month', 'Monat'], ['year', 'Jahr'], ['total', 'Gesamt']]

/** Selected period and date, limited to the range that has data. */
export function usePeriod(params, initial = 'day') {
  const [period, setPeriod] = useState(params?.get('p') || initial)
  const [day, setDay] = useState(params?.get('d') || todayIso())
  const [month, setMonth] = useState(params?.get('m') || todayIso().slice(0, 7))
  const [year, setYear] = useState(Number(params?.get('y') || todayIso().slice(0, 4)))
  // a deep link opened while the page is already shown (e.g. #/verlauf?p=month&m=2025-09)
  const query = params ? params.toString() : ''
  useEffect(() => {
    if (!params) return
    if (params.get('d')) setDay(params.get('d'))
    if (params.get('m')) setMonth(params.get('m'))
    if (params.get('y')) setYear(Number(params.get('y')))
    if (params.get('p')) setPeriod(params.get('p'))
  }, [query])
  const [bounds] = useApi('/api/history/bounds')
  const first = bounds?.first || null
  const key = period === 'day' ? day : period === 'month' ? month : period === 'year' ? String(year) : 'total'
  const path = period === 'day' ? `/api/history/day?date=${day}` : period === 'month' ? `/api/history/month?month=${month}` : period === 'year' ? `/api/history/year?year=${year}` : '/api/history/total'
  const title = period === 'day' ? dateLong(day) : period === 'month' ? monthLong(month) : period === 'year' ? String(year) : 'Seit Beginn der Aufzeichnung'
  const step = (dir) => {
    if (period === 'day') setDay(shiftDay(day, dir))
    if (period === 'month') setMonth(shiftMonth(month, dir))
    if (period === 'year') setYear(year + dir)
  }
  const today = todayIso()
  const atEnd = period === 'day' ? day >= today : period === 'month' ? month >= today.slice(0, 7) : period === 'year' ? year >= Number(today.slice(0, 4)) : true
  const atStart = !first ? false : period === 'day' ? day <= first : period === 'month' ? month <= first.slice(0, 7) : period === 'year' ? year <= Number(first.slice(0, 4)) : true
  const open = (p, k) => {
    if (p === 'day') setDay(k)
    if (p === 'month') setMonth(k)
    if (p === 'year') setYear(Number(k))
    setPeriod(p)
  }
  return { period, setPeriod, day, setDay, month, setMonth, year, key, path, title, step, atEnd, atStart, first, open }
}

export function PeriodNav({ p, periods = PERIODS, extra }) {
  const today = todayIso()
  return (
    <div class="toolbar">
      <Segmented value={p.period} options={periods} onChange={p.setPeriod} />
      <div class="toolbar-right">
        {p.period !== 'total' && (
          <div class="date-nav">
            <button class="btn icon" onClick={() => p.step(-1)} disabled={p.atStart} aria-label="früher" title="früher">‹</button>
            {p.period === 'day' ? (
              <label class="date-pick">
                <span aria-hidden="true">{new Date(p.day + 'T12:00:00').toLocaleDateString('de-DE', { weekday: 'short', day: '2-digit', month: '2-digit', year: 'numeric' })}</span>
                <input type="date" value={p.day} min={p.first || undefined} max={today} aria-label="Tag" onClick={(e) => { try { e.currentTarget.showPicker() } catch { /* older browsers */ } }} onChange={(e) => e.currentTarget.value && p.setDay(e.currentTarget.value)} />
              </label>
            ) : p.period === 'month' ? (
              <input type="month" value={p.month} min={p.first ? p.first.slice(0, 7) : undefined} max={today.slice(0, 7)} aria-label="Monat" onChange={(e) => e.currentTarget.value && p.setMonth(e.currentTarget.value)} />
            ) : (
              <span class="date-label">{p.year}</span>
            )}
            <button class="btn icon" onClick={() => p.step(1)} disabled={p.atEnd} aria-label="später" title="später">›</button>
          </div>
        )}
        {extra}
      </div>
    </div>
  )
}
