import { useEffect, useRef } from 'preact/hooks'
import * as echarts from 'echarts/core'
import { LineChart, BarChart, PieChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent, DataZoomComponent, MarkLineComponent, MarkAreaComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([LineChart, BarChart, PieChart, GridComponent, TooltipComponent, LegendComponent, DataZoomComponent, MarkLineComponent, MarkAreaComponent, CanvasRenderer])

// energy colours of the design system (style.css), for canvas charts
export const COLORS = {
  pv: '#f2b632',
  load: '#c5ccd8',
  import: '#e8596e',
  export: '#3cc491',
  charge: '#3fa7e0',
  discharge: '#2fb8a6',
  soc: '#9a9a9a',
  ev: '#a084ee',
  price: '#e98f4f',
  inv: ['#f2b632', '#2fb8a6', '#9b7cf0', '#ef7f5a', '#58a6f0', '#9fcf4a', '#e46aa7', '#c9a35a'],
}

function themeVars() {
  const s = getComputedStyle(document.documentElement)
  return {
    text: s.getPropertyValue('--text-dim').trim() || '#9aa3b2',
    grid: s.getPropertyValue('--grid').trim() || 'rgba(255,255,255,0.06)',
    tooltipBg: s.getPropertyValue('--surface-2').trim() || '#1c2028',
    tooltipText: s.getPropertyValue('--text').trim() || '#e6e9ef',
    load: s.getPropertyValue('--load').trim() || COLORS.load,
    soc: s.getPropertyValue('--soc-line').trim() || COLORS.soc,
    brand: s.getPropertyValue('--brand').trim() || '#4a95e0',
    pv: s.getPropertyValue('--c-pv').trim() || COLORS.pv,
    surface3: s.getPropertyValue('--surface-3').trim() || '#262c37',
    estimate: s.getPropertyValue('--estimate-band').trim() || 'rgba(128,128,128,0.14)',
    estimateLine: s.getPropertyValue('--line-strong').trim() || 'rgba(128,128,128,0.3)',
  }
}

export { themeVars }

export function baseOption(extra = {}) {
  const t = themeVars()
  return {
    animationDuration: 400,
    textStyle: { fontFamily: "'Jost Variable', system-ui, sans-serif", color: t.text },
    // the legend wraps instead of paging, so no series hides behind "1/3" on a phone
    grid: { left: 8, right: 12, top: window.innerWidth < 520 ? 92 : 56, bottom: 8, containLabel: true },
    legend: { top: 0, left: 0, right: 0, textStyle: { color: t.text, fontSize: 12 }, itemWidth: 12, itemHeight: 8, icon: 'roundRect', type: 'plain', inactiveColor: t.surface3 },
    tooltip: {
      trigger: 'axis',
      backgroundColor: t.tooltipBg,
      borderWidth: 0,
      textStyle: { color: t.tooltipText, fontSize: 12 },
      extraCssText: 'border-radius:12px;box-shadow:0 12px 32px rgba(0,0,0,.28);padding:10px 12px;',
    },
    ...extra,
    _theme: t,
  }
}

/** Axis unit name; on a phone the wrapped legend would sit on it, so the unit moves into the axis labels (axisStyle). */
export function unitName(u) {
  return window.innerWidth < 520 ? '' : u
}

export function axisStyle(t, unit) {
  const phone = unit && window.innerWidth < 520
  return {
    axisLine: { lineStyle: { color: t.grid } },
    axisTick: { show: false },
    // German number format on value axes ("0,5"); category and time labels pass through
    axisLabel: { color: t.text, fontSize: 11, formatter: (v) => (typeof v === 'number' ? v.toLocaleString('de-DE') + (phone ? ` ${unit}` : '') : v) },
    splitLine: { lineStyle: { color: t.grid } },
  }
}

export function Chart({ option, height = 320, className = '' }) {
  const el = useRef(null)
  const inst = useRef(null)
  useEffect(() => {
    inst.current = echarts.init(el.current, null, { renderer: 'canvas' })
    const ro = new ResizeObserver(() => inst.current && inst.current.resize())
    ro.observe(el.current)
    return () => { ro.disconnect(); inst.current.dispose(); inst.current = null }
  }, [])
  useEffect(() => {
    if (inst.current && option) {
      const { _theme, ...opt } = option
      inst.current.setOption(opt, true)
    }
  }, [option])
  return <div ref={el} class={`chart ${className}`} style={{ height: typeof height === 'number' ? `${height}px` : height }} />
}
