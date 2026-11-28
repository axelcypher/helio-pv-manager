import { useMemo } from 'preact/hooks'
import { useApi } from '../api'
import { EnergyFlow } from '../components/EnergyFlow'
import { Chart, COLORS } from '../components/Chart'
import { dayOption } from '../components/options'
import { Card, Stat, Ring, SplitBar } from '../components/ui'
import { power, kwh, energy, num, ago, eur } from '../format'

const MODE_SHORT = { off: 'Aus', pv: 'Nur Sonne', minpv: 'Sonne + Netz', now: 'Schnell' }
const PRICE_KIND = { exchange: 'Börsenpreis + Aufschläge', fixed: 'eigener Tarif', fallback: 'Ersatzpreis, noch kein Börsenpreis' }

export function Overview({ live }) {
  const [day] = useApi('/api/history/day', [], 60000)
  const option = useMemo(() => (day ? dayOption(day, { compact: true }) : null), [day])
  const t = live?.today || {}
  const directPv = Math.max(0, (t.pv_wh || 0) - (t.export_wh || 0) - (t.bat_charge_wh || 0))
  const fromBattery = t.bat_discharge_wh || 0
  const wb = live?.wallbox
  const ctl = live?.control
  return (
    <div class="grid overview">
      <Card title="Energiefluss" class="flow-card" subtitle={live ? `Stand ${new Date(live.ts * 1000).toLocaleTimeString('de-DE')}` : 'Warte auf Daten …'}>
        <EnergyFlow live={live} />
      </Card>

      <div class="stats-col">
        <div class="stat-grid">
          <Stat big label="Erzeugung" color={COLORS.pv} value={power(live?.pv_w)} sub={`heute ${kwh(t.pv_wh)}`} />
          <Stat big label="Verbrauch" color="var(--load)" value={power(live?.load_w)} sub={live?.load_estimated ? 'geschätzt, Batterie- oder Netzwerte fehlen' : `heute ${kwh(t.load_wh)}`} />
          <Stat big label={live?.export_w > live?.import_w ? 'Einspeisung' : 'Netzbezug'} color={live?.export_w > live?.import_w ? COLORS.export : COLORS.import}
            value={live?.grid_known === false ? 'nicht verfügbar' : power(Math.max(live?.import_w || 0, live?.export_w || 0))} sub={`heute bezogen ${kwh(t.import_wh)}, eingespeist ${kwh(t.export_wh)}`} />
          <Stat big label="Batterie" color={COLORS.charge} value={live?.battery_known === false ? 'nicht verfügbar' : live?.soc != null ? `${num(live.soc)} %` : '–'}
            sub={live?.battery_known === false ? 'Speicher nicht erreichbar' : live?.bat_charge_w > 15 ? `lädt mit ${power(live.bat_charge_w)}` : live?.bat_discharge_w > 15 ? `entlädt mit ${power(live.bat_discharge_w)}` : 'in Ruhe'} />
        </div>
        <Card title="Heute" class="today-card">
          <div class="rings">
            <Ring value={t.autarky_rate} label="Autarkie" color={COLORS.export} />
            <Ring value={t.self_consumption_rate} label="Eigenverbrauch" color={COLORS.pv} />
          </div>
          <div class="split-title">Erzeugung {kwh(t.pv_wh)}</div>
          <SplitBar format={(v) => kwh(v)} parts={[
            { label: 'direkt genutzt', value: directPv, color: COLORS.pv },
            { label: 'in Batterie', value: t.bat_charge_wh, color: COLORS.charge },
            { label: 'eingespeist', value: t.export_wh, color: COLORS.export },
          ]} />
          <div class="split-title">Verbrauch {kwh(t.load_wh)}</div>
          <SplitBar format={(v) => kwh(v)} parts={[
            { label: 'aus PV', value: directPv, color: COLORS.pv },
            { label: 'aus Batterie', value: fromBattery, color: COLORS.discharge },
            { label: 'aus Netz', value: t.import_wh, color: COLORS.import },
          ]} />
          {live?.price_ct != null && <div class="muted small">Strompreis jetzt: {num(live.price_ct, 1)} ct/kWh ({PRICE_KIND[live.price_kind] || 'geschätzt'})</div>}
        </Card>
      </div>

      <Card title="Tagesverlauf" class="span-2" actions={<a class="btn ghost small" href="#/verlauf">Mehr</a>}>
        {option ? <Chart option={option} height={300} /> : <div class="skeleton" style={{ height: 300 }} />}
      </Card>

      <Card title="Wallbox" actions={<a class="btn ghost small" href="#/laden">Steuern</a>}>
        {wb ? (
          <div class="wallbox-mini">
            <div class={`state-pill ${wb.charging ? 'charging' : wb.plugged ? 'plugged' : ''}`}>{wb.state_text}</div>
            <div class="stat-grid two">
              <Stat label="Leistung" value={power(wb.power_w)} />
              <Stat label="Sitzung" value={kwh(wb.session_wh)} />
              <Stat label="Modus" value={MODE_SHORT[ctl?.mode] || ctl?.mode_text || '–'} />
              <Stat label="Vorgabe" value={ctl?.target_a != null ? `${num(ctl.target_a)} A` : '–'} />
            </div>
            {ctl?.reason && <div class="muted small">{ctl.reason}</div>}
          </div>
        ) : (
          <div class="muted">Wallbox nicht verbunden.</div>
        )}
      </Card>

      <Card title="Geräte">
        <ul class="device-list">
          {(live?.devices || []).map((d) => (
            <li>
              <span class={`dot ${d.online ? 'ok' : 'off'}`} />
              <div>
                <div>{d.name}</div>
                <div class="muted small">
                  {d.online ? (d.values?.status ? `Zustand ${d.values.status}` : d.values?.state_text || 'erreichbar') : `nicht erreichbar, zuletzt ${ago(d.last_ok)}`}
                </div>
              </div>
              <div class="device-value">
                {d.kind === 'sma_inverter' && d.online && power(d.values.power_w)}
                {d.kind === 'sma_storage' && d.online && `${num(d.values.soc)} %`}
                {d.kind === 'sma_hybrid' && d.online && `${power(d.values.power_w)} · ${num(d.values.soc)} %`}
                {d.kind === 'abb_terra_ac' && d.online && power(d.values.power_w)}
                {d.kind === 'sma_energy_meter' && d.online && power(d.values.grid_import_w - d.values.grid_export_w)}
              </div>
              {(d.kind === 'sma_inverter' || d.kind === 'sma_hybrid') && d.online && <InverterDetails v={d.values} />}
            </li>
          ))}
          {!live?.devices?.length && <li class="muted">Keine Geräte eingerichtet.</li>}
        </ul>
      </Card>

      <Card title="Heute in Euro" actions={<a class="btn ghost small" href="#/finanzen">Details</a>}>
        {day?.finance ? (
          <div class="stat-grid two">
            <Stat label="Ersparnis" value={eur(day.finance.savings_eur)} sub="durch Eigenverbrauch" />
            <Stat label="Einspeisung" value={eur(day.finance.feedin_revenue_eur)} sub={`${num(day.finance.feedin_ct, 2)} ct/kWh`} />
            <Stat label="Netzbezug" value={eur(day.finance.import_cost_eur)} sub={day.finance.avg_import_ct ? `Ø ${num(day.finance.avg_import_ct, 1)} ct/kWh` : ''} />
            <Stat label="Auto" value={eur(day.finance.ev_cost_eur)} sub="Kosten inkl. entgangener Vergütung" />
          </div>
        ) : <div class="skeleton" style={{ height: 120 }} />}
      </Card>
    </div>
  )
}

function InverterDetails({ v }) {
  const row = (label, value) => value == null ? null : <tr><td class="muted">{label}</td><td>{value}</td></tr>
  return (
    <details class="device-details">
      <summary>Details</summary>
      <table>
        <tbody>
          {row('Gesamtertrag', energy(v.total_wh))}
          {row('Ertrag heute', kwh(v.day_wh))}
          {row('String A', v.dc_voltage_a_v != null ? `${power(v.dc_power_a_w)} bei ${num(v.dc_voltage_a_v)} V` : null)}
          {row('String B', v.dc_voltage_b_v != null ? `${power(v.dc_power_b_w)} bei ${num(v.dc_voltage_b_v)} V` : null)}
          {row('Netzspannung', v.grid_voltage_v != null ? `${num(v.grid_voltage_v, 1)} V` : null)}
          {row('Frequenz', v.frequency_hz != null ? `${num(v.frequency_hz, 2)} Hz` : null)}
          {row('Temperatur', v.temperature_c != null ? `${num(v.temperature_c, 1)} °C` : null)}
          {row('Batterie', v.soc != null ? `${num(v.soc)} %${v.battery_status ? `, ${v.battery_status}` : ''}` : null)}
          {row('Batterie laden / entladen', v.soc != null ? `${power(v.charge_w)} / ${power(v.discharge_w)}` : null)}
          {row('Batteriespannung', v.battery_voltage_v != null ? `${num(v.battery_voltage_v, 1)} V` : null)}
          {row('Batterietemperatur', v.battery_temperature_c != null ? `${num(v.battery_temperature_c, 1)} °C` : null)}
          {row('AC-Leistung (mit Batterie)', v.ac_power_w != null ? power(v.ac_power_w) : null)}
        </tbody>
      </table>
    </details>
  )
}
