import { useEffect, useState } from 'preact/hooks'
import { power } from '../format'
import { particles } from './EnergyFlow'
import { carBattery, carNode } from '../vehicles'

// House view of the energy flow: every building, the battery, the grid and the car sit on
// their own isometric tile. Each roof area gets its own line into the house; all lines run
// at right angles, behind the tiles, and never cross.
const TILE = {
  // natural size of the tile images (px); the plate centre sits about 104 px above the bottom per 320 px width
  haupthaus: [295, 192], modul: [320, 234], gartenhaus: [320, 205], schuppen: [320, 201],
  batterie: [320, 231], netz: [320, 409], auto: [287, 180],
}
// phones get a narrower drawing with smaller tiles, so the text keeps its size on screen
export function useNarrow() {
  const q = typeof window !== 'undefined' && window.matchMedia ? window.matchMedia('(max-width: 760px)') : null
  const [narrow, setNarrow] = useState(q ? q.matches : false)
  useEffect(() => {
    if (!q) return undefined
    const on = () => setNarrow(q.matches)
    q.addEventListener('change', on)
    return () => q.removeEventListener('change', on)
  }, [])
  return narrow
}
const BUILDING_TILES = ['modul', 'haupthaus', 'gartenhaus', 'schuppen']
const LANE = 10 // spacing between parallel lines, the same vertically and horizontally

function Tile({ kind, x, y, w, dim = false }) {
  const [tw, th] = TILE[kind]
  const h = (w * th) / tw
  return (
    <g class={dim ? 'tile-dim' : undefined}>
      <image href={`tiles/${kind}-light.svg`} class="tile-img tile-light" x={x} y={y} width={w} height={h} />
      <image href={`tiles/${kind}-dark.svg`} class="tile-img tile-dark" x={x} y={y} width={w} height={h} />
    </g>
  )
}

const tileH = (kind, w) => (w * TILE[kind][1]) / TILE[kind][0]
/** Centre of the plate's top face, relative to the tile's top-left corner. */
const plateY = (kind, w) => tileH(kind, w) - 104 * (w / 320)

function Line({ d, watts, color, scale = 1, cap = Infinity }) {
  const active = watts > 15
  return (
    <g>
      <path d={d} class={active ? "flow-track on" : "flow-track"} style={active ? { stroke: color } : undefined} />
      {active && <path d={d} class="flow-dash" style={particles(watts, scale, cap).style(color)} />}
    </g>
  )
}

function Label({ x, y, name, value, color, sub = [], anchor = 'start' }) {
  const [v, u] = value.split(' ')
  return (
    <g class="hf-label" text-anchor={anchor}>
      <text x={x} y={y} class="hf-name">
        {anchor === 'start' && <tspan class="hf-dot" style={{ fill: color }}>● </tspan>}
        {name}
        {anchor !== 'start' && <tspan class="hf-dot" style={{ fill: color }}> ●</tspan>}
      </text>
      <text x={x} y={y + 26} class="hf-value">{v}{u && <tspan class="hf-unit" dx="3">{u}</tspan>}</text>
      {sub.map((s, i) => <text key={i} x={x} y={y + 44 + i * 16} class="hf-sub">{s}</text>)}
    </g>
  )
}

const fit = (s, width) => { const m = Math.max(6, Math.floor(width / 8)); return s.length > m ? `${s.slice(0, m - 1)}…` : s }
const shortName = (a) => { const s = a.orientation || String(a.name || ''); return s.length > 16 ? `${s.slice(0, 15)}…` : s }

/** Group the roof areas by building; areas without a building go to an extra module tile. */
export function groupBuildings(roofs) {
  const raw = roofs?.flow?.buildings
  const conf = (Array.isArray(raw) ? raw : []).filter((b) => b && typeof b.id === 'string')
    .filter((b, i, all) => all.findIndex((o) => o.id === b.id) === i)
    .map((b) => ({ ...b, name: typeof b.name === 'string' ? b.name : '' }))
  const areas = Array.isArray(roofs?.areas) ? roofs.areas : []
  const known = new Set(conf.map((b) => b.id))
  const out = conf.map((b) => ({ ...b, areas: areas.filter((a) => a.building === b.id) }))
  const rest = areas.filter((a) => !a.building || !known.has(a.building))
  if (rest.length) out.push({ id: 'rest:auto', name: conf.length ? 'Weitere Flächen' : 'Photovoltaik', tile: 'modul', areas: rest })
  // at most four tiles where possible: buildings without a roof area make room first;
  // a fifth tile stays rather than hiding a roof area's power
  while (out.length > 4) {
    const empty = out.findIndex((b) => !b.areas.length)
    if (empty < 0) break
    out.splice(empty, 1)
  }
  return out.slice(0, 5)
}

export function HouseFlow({ live, roofs }) {
  const narrow = useNarrow()
  const W = narrow ? 440 : 680
  const CX = W / 2
  const f = W / 760
  // the tiles are drawn smaller than the text needs room for, so the drawing stays low on
  // the overview; labels keep their size
  const k = narrow ? 0.74 : 0.78
  const ps = Math.max(f, 0.8) // particle scale: the phone drawing is shown nearly 1:1, so dots shrink less
  const buildings = groupBuildings(roofs)
  const n = Math.max(1, buildings.length)
  const house = live?.house_w || 0
  const ev = live?.ev_w || 0
  const charge = live?.bat_charge_w || 0
  const discharge = live?.bat_discharge_w || 0
  const imp = live?.import_w || 0
  const exp = live?.export_w || 0
  const soc = live?.soc
  const batKnown = live ? live.battery_known !== false : true

  // ---- top row: buildings with their label above
  // the outer buildings sit inside the grid and battery tiles, so their lines never pass the pylon
  const sw = 124 * f * k
  // (the outer building's own lines spread around its centre by up to half their count in lanes)
  const spread = n > 1 ? Math.max(buildings[0].areas.length, buildings[n - 1].areas.length, 1) - 1 : 0
  const edge = n > 1 ? Math.max(0, (sw + LANE + (spread / 2) * LANE - W / (2 * n)) / (1 - 1 / n)) : 0
  const slot = (W - 2 * edge) / n
  const tw = Math.min(170 * f * k, slot - 22)
  const maxSub = Math.max(0, ...buildings.map((b) => (b.areas.length > 1 ? b.areas.length : 0)))
  const tileTop = 16 + 36 + 16 * maxSub + 6
  const top = buildings.map((b, i) => {
    const cx = edge + slot * (i + 0.5)
    const kind = BUILDING_TILES.includes(b.tile) ? b.tile : 'modul'
    const watts = b.areas.reduce((s, a) => s + (a.power_w || 0), 0)
    return { ...b, kind, cx, x: cx - tw / 2, py: tileTop + plateY(kind, tw), h: tileH(kind, tw), watts }
  })
  const rowBottom = tileTop + Math.max(...top.map((t) => t.h), 80 * f * k)

  // ---- middle: the house as the hub
  const hw = 270 * f * k
  const houseTop = rowBottom + 10
  const hy = houseTop + plateY('haupthaus', hw)
  const houseBottom = houseTop + tileH('haupthaus', hw)

  // closest spacing of a building's own lines, so their particles never merge
  const minLane = Math.min(LANE, ...top.filter((t) => t.areas.length > 1).map((t) => (tw * 0.6) / (t.areas.length - 1)))
  // ---- PV lines: one per roof area. The middle building (odd count) feeds straight down;
  // the others turn towards the house on their own lane, outer lines lowest, and stop short
  // of the middle building's lines and the car line, so nothing crosses or joins.
  const midIdx = n % 2 === 1 ? (n - 1) / 2 : -1
  const left = [], right = [], mid = []
  top.forEach((t, i) => t.areas.forEach((a, j) => {
    // the lines of one building stay within its tile, however many roof areas it has
    const lane = Math.min(LANE, (tw * 0.6) / Math.max(1, t.areas.length - 1))
    const v = { x: t.cx + (j - (t.areas.length - 1) / 2) * lane, y0: t.py, watts: a.power_w || 0 }
    ;(i === midIdx ? mid : t.cx < CX ? left : right).push(v)
  }))
  left.sort((a, b) => a.x - b.x)
  right.sort((a, b) => b.x - a.x)
  const midHalf = Math.max(0, ...mid.map((v) => Math.abs(v.x - CX)))
  const stop = mid.length ? midHalf + LANE : LANE
  // both sides start at the same lowest lane, so the outer feed points line up; with many
  // roof areas the lanes pack tighter and always stay above the grid and battery line
  const deep = Math.max(left.length, right.length) - 1
  const lowest = hy + 40 * f * k - LANE // gridY - LANE
  const pvLane = deep > 0 ? Math.min(LANE, (lowest - (hy - 60 * f * k)) / deep) : LANE
  const base = Math.min(hy - 34 * f * k, lowest - deep * pvLane)
  const pvLines = [
    ...left.map((v, i) => ({ d: `M${v.x},${v.y0} V${base + (deep - i) * pvLane} H${CX - stop}`, watts: v.watts })),
    ...right.map((v, i) => ({ d: `M${v.x},${v.y0} V${base + (deep - i) * pvLane} H${CX + stop}`, watts: v.watts })),
    ...mid.map((v) => ({ d: `M${v.x},${v.y0} V${hy - 12 * f * k}`, watts: v.watts })),
  ]

  // ---- grid left, battery right, car below
  const gridY = hy + 40 * f * k, batY = gridY // grid and battery on one height
  const gridTop = gridY - plateY('netz', sw)
  const batTop = batY - plateY('batterie', sw)
  const cw = 190 * f * k
  const carTop = houseBottom + 56
  const carY = carTop + plateY('auto', cw)
  // car label right of the car tile: the charging car's battery as the big value, like the
  // house battery's, with the car's name (helio-obd); other cars are named under the graphic
  const carX = CX + cw / 2 + 10
  const room = W - carX - 6
  const car = carBattery(live)
  const node = carNode(live, car, true)
  const carSub = [node ? node.status : ev > 15 ? 'lädt' : live?.wallbox?.plugged ? 'verbunden' : live?.wallbox ? 'kein Auto' : 'nicht eingerichtet', ...(node?.age ? [node.age] : [])].map((l) => fit(l, room))
  // with an adapter the label sits a little lower, clear of the battery's text on phones
  const carLabelY = node ? carY + 4 : carY - 6
  const H = Math.max(carTop + tileH('auto', cw), carLabelY + 44 + (carSub.length - 1) * 16 + 6, gridTop + tileH('netz', sw) + 70, batTop + tileH('batterie', sw) + 70) + 12

  // grid and battery end under the hub tile, short of its centre, so they never look joined
  const gx = CX - hw * 0.22, bx = CX + hw * 0.22
  const gridPath = imp > exp ? `M${sw / 2},${gridY} H${gx}` : `M${gx},${gridY} H${sw / 2}`
  const batPath = discharge > charge ? `M${W - sw / 2},${batY} H${bx}` : `M${bx},${batY} H${W - sw / 2}`

  const roofText = (a) => { const p = power(a.power_w || 0); return `${fit(shortName(a), slot - p.length * 8 - 8)} ${p}` }
  return (
    <svg viewBox={`0 0 ${W} ${Math.round(H)}`} class="house-flow" role="img"
      aria-label={`Energiefluss: ${top.map((t) => `${t.name} ${power(t.watts)}`).join(', ')}, Haus ${power(house)}, Netz ${power(Math.max(imp, exp))}, Batterie ${soc != null ? `${Math.round(soc)} %` : '–'}, Auto ${power(ev)}${car.titles.length ? `, ${car.titles.join(', ')}` : ''}`}>
      {pvLines.map((l, i) => <Line key={i} d={l.d} watts={l.watts} color="var(--c-pv)" scale={ps} cap={Math.min(pvLane, minLane) * 0.8} />)}
      <Line d={gridPath} scale={ps} cap={LANE * 0.8} watts={Math.max(imp, exp)} color={imp > exp ? 'var(--c-grid)' : 'var(--c-export)'} />
      <Line d={batPath} scale={ps} cap={LANE * 0.8} watts={Math.max(charge, discharge)} color="var(--c-bat)" />
      <Line d={`M${CX},${hy + 12 * f * k} V${carY}`} watts={ev} color="var(--c-ev)" scale={ps} />

      {top.map((t) => (
        <g key={t.id}>
          <Tile kind={t.kind} x={t.x} y={tileTop} w={tw} dim={!t.areas.length} />
          <title>{t.name}</title>
          <Label x={t.cx} y={16} anchor="middle" name={fit(t.name, slot)} color={t.areas.length ? 'var(--c-pv)' : 'var(--text-3)'} value={t.areas.length ? power(t.watts) : '–'}
            sub={t.areas.length > 1 ? t.areas.map(roofText) : t.areas.length ? [] : ['keine Dachfläche']} />
        </g>
      ))}
      <Tile kind="haupthaus" x={CX - hw / 2} y={houseTop} w={hw} />
      <Tile kind="netz" x={0} y={gridTop} w={sw} />
      <Tile kind="batterie" x={W - sw} y={batTop} w={sw} />
      <Tile kind="auto" x={CX - cw / 2} y={carTop} w={cw} />

      <Label x={6} y={gridTop + tileH('netz', sw) + 20} name="Netz" color={imp > exp ? 'var(--c-grid)' : 'var(--c-export)'} value={power(Math.max(imp, exp))}
        sub={[imp > exp && imp > 15 ? 'Bezug' : exp > 15 ? 'Einspeisung' : 'kein Austausch']} />
      <Label x={W - 6} anchor="end" y={batTop + tileH('batterie', sw) + 20} name="Batterie" color="var(--c-bat)" value={soc != null ? `${Math.round(soc)} %` : '–'}
        sub={[!batKnown ? 'nicht verfügbar' : charge > 15 ? `lädt ${power(charge)}` : discharge > 15 ? `entlädt ${power(discharge)}` : 'Ruhe']} />
      <Label x={CX + 16} y={houseBottom + 6} name="Haus" color="var(--c-home)" value={power(house)} sub={[live?.load_estimated ? 'geschätzt' : 'ohne Auto']} />
      <g>
        {car.titles.length > 0 && <title>{car.titles.join('\n')}</title>}
        <Label x={carX} y={carLabelY} name={node ? fit(node.name, room) : 'Auto'} color="var(--c-ev)"
          value={node ? node.value : ev > 15 ? power(ev) : '–'} sub={carSub} />
      </g>
    </svg>
  )
}
