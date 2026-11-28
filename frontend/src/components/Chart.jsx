import { useEffect, useRef } from 'preact/hooks'
import * as echarts from 'echarts/core'
import { LineChart, BarChart, PieChart } from 'echarts/charts'
import { GridComponent, TooltipComponent, LegendComponent, DataZoomComponent, MarkLineComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([LineChart, BarChart, PieChart, GridComponent, TooltipComponent, LegendComponent, DataZoomComponent, MarkLineComponent, CanvasRenderer])

export const COLORS = {
  pv: '#ffb703',
  load: '#c9ced8',
  import: '#ef476f',
  export: '#06d6a0',
  charge: '#4cc9f0',
  discharge: '#4895ef',
  soc: '#90e0ef',
  ev: '#b388ff',
  price: '#f4a261',
  inv: ['#ffb703', '#fb8500', '#ffd166', '#e9c46a'],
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
  }
}

export function baseOption(extra = {}) {
  const t = themeVars()
  return {
    animationDuration: 400,
    textStyle: { fontFamily: 'inherit', color: t.text },
    // the legend wraps instead of paging, so no series hides behind "1/3" on a phone
    grid: { left: 8, right: 12, top: window.innerWidth < 520 ? 92 : 56, bottom: 8, containLabel: true },
    legend: { top: 0, left: 0, right: 0, textStyle: { color: t.text, fontSize: 12 }, itemWidth: 12, itemHeight: 8, icon: 'roundRect', type: 'plain' },
    tooltip: {
      trigger: 'axis',
      backgroundColor: t.tooltipBg,
      borderWidth: 0,
      textStyle: { color: t.tooltipText, fontSize: 12 },
      extraCssText: 'border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.35);',
    },
    ...extra,
    _theme: t,
  }
}

export function axisStyle(t) {
  return {
    axisLine: { lineStyle: { color: t.grid } },
    axisTick: { show: false },
    axisLabel: { color: t.text, fontSize: 11 },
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
