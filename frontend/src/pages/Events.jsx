import { useState } from 'preact/hooks'
import { useApi } from '../api'
import { Card, Segmented, Empty } from '../components/ui'
import { dateTime } from '../format'

const LEVELS = { info: 'Info', warning: 'Warnung', error: 'Fehler' }

export function Events() {
  const [level, setLevel] = useState('')
  const [rows] = useApi(`/api/events?limit=300${level ? `&level=${level}` : ''}`, [level], 30000)
  return (
    <div class="stack">
      <div class="toolbar">
        <Segmented value={level} onChange={setLevel} options={[['', 'Alle'], ['info', 'Info'], ['warning', 'Warnungen'], ['error', 'Fehler']]} />
      </div>
      <Card>
        {rows && !rows.length && <Empty>Keine Ereignisse.</Empty>}
        <ul class="events">
          {(rows || []).map((e) => (
            <li class={`event ${e.level}`}>
              <span class="event-level">{LEVELS[e.level] || e.level}</span>
              <span class="event-msg">{e.message}{e.source === 'sim' && <span class="tag">sim</span>}</span>
              <span class="event-time muted">{dateTime(e.ts)}</span>
            </li>
          ))}
        </ul>
      </Card>
    </div>
  )
}
