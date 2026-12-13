"""HTML body of the weekly report mail. Table layout with inline styles so it holds up in
Outlook and Gmail; clients that honour prefers-color-scheme (Apple Mail, Outlook app,
Thunderbird) switch to the dark Graphit tokens through the classes in <style>."""

from __future__ import annotations

from datetime import date
from html import escape
from typing import Any

MONTHS = ("Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember")

# Graphit, light first (the default where a client ignores the media query)
L = {"bg": "#f0f0f0", "surface": "#ffffff", "text": "#141414", "text2": "#5c5c5c", "text3": "#666666", "line": "#e6e6e6", "track": "#ececec"}
D = {"bg": "#111111", "surface": "#1b1b1b", "text": "#ededed", "text2": "#a8a8a8", "text3": "#8c8c8c", "line": "#2a2a2a", "track": "#2a2a2a"}
C = {"pv": "#e9a40f", "grid": "#e8596e", "export": "#3cc491", "bat": "#3fa7e0", "ev": "#a084ee", "self": "#8c8c8c"}
FONT = "'Jost','Segoe UI',-apple-system,Roboto,Helvetica,Arial,sans-serif"

STYLE = f"""
:root {{ color-scheme: light dark; supported-color-schemes: light dark; }}
@media (prefers-color-scheme: dark) {{
  .h-bg {{ background:{D['bg']} !important; }}
  .h-surface {{ background:{D['surface']} !important; }}
  .h-text {{ color:{D['text']} !important; }}
  .h-text2 {{ color:{D['text2']} !important; }}
  .h-text3 {{ color:{D['text3']} !important; }}
  .h-line {{ border-color:{D['line']} !important; }}
  .h-gap {{ border-color:{D['surface']} !important; }}
  .h-track {{ background:{D['track']} !important; }}
}}
@media (max-width: 520px) {{
  .h-pad {{ padding-left:20px !important; padding-right:20px !important; }}
  .h-hero {{ font-size:44px !important; }}
}}
"""


def de(value: float, digits: int = 1) -> str:
    s = f"{value:,.{digits}f}"
    return s.replace(",", " ").replace(".", ",")


def _kwh(wh: float | None) -> float:
    return max(0.0, (wh or 0.0) / 1000)


def _bar(parts: list[tuple[str, float, str]]) -> str:
    total = sum(v for _, v, _ in parts)
    if total <= 0:
        return (
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td class="h-track" height="8" style="background:{L["track"]};border-radius:4px;font-size:0;line-height:0">&nbsp;</td>'
            f"</tr></table>"
        )
    cells = []
    shown = [(label, v, color) for label, v, color in parts if v / total >= 0.005]
    for i, (_, v, color) in enumerate(shown):
        radius = "border-radius:4px" if len(shown) == 1 else "border-radius:4px 0 0 4px" if i == 0 else "border-radius:0 4px 4px 0" if i == len(shown) - 1 else ""
        gap = f"border-left:2px solid {L['surface']};" if i else ""
        cells.append(
            f'<td class="h-gap" width="{max(1, round(v / total * 100))}%" height="8" '
            f'style="background:{color};{gap}{radius};font-size:0;line-height:0">&nbsp;</td>'
        )
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{"".join(cells)}</tr></table>'


def _legend(parts: list[tuple[str, float, str]]) -> str:
    total = sum(v for _, v, _ in parts) or 1
    items = []
    for label, v, color in parts:
        items.append(
            f'<td style="padding:10px 18px 0 0;vertical-align:top;white-space:nowrap;font-family:{FONT}">'
            f'<span style="display:inline-block;width:8px;height:8px;border-radius:4px;background:{color};margin-right:6px"></span>'
            f'<span class="h-text2" style="font-size:13px;color:{L["text2"]}">{escape(label)}</span><br>'
            f'<span class="h-text" style="font-size:15px;color:{L["text"]};padding-left:14px">{de(v)}&nbsp;<span class="h-text3" style="font-size:12px;color:{L["text3"]}">kWh</span></span>'
            f'<span class="h-text3" style="font-size:12px;color:{L["text3"]}">&nbsp;·&nbsp;{round(v / total * 100)}&nbsp;%</span>'
            f"</td>"
        )
    return f'<table role="presentation" cellpadding="0" cellspacing="0"><tr>{"".join(items)}</tr></table>'


def _section(title: str, body: str, first: bool = False) -> str:
    border = "" if first else f"border-top:1px solid {L['line']};"
    return (
        f'<tr><td class="h-pad h-line" style="{border}padding:26px 40px 28px 40px">'
        f'<div class="h-text3" style="font-family:{FONT};font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:{L["text3"]};padding-bottom:14px">{escape(title)}</div>'
        f"{body}</td></tr>"
    )


def _rows(rows: list[tuple[str, str, str, str | None]]) -> str:
    out = []
    for i, (label, value, unit, color) in enumerate(rows):
        border = f"border-top:1px solid {L['line']};" if i else ""
        dot = f'<span style="display:inline-block;width:8px;height:8px;border-radius:4px;background:{color};margin-right:10px"></span>' if color else ""
        out.append(
            f'<tr><td class="h-line h-text2" style="{border}padding:11px 0;font-family:{FONT};font-size:15px;color:{L["text2"]}">{dot}{escape(label)}</td>'
            f'<td class="h-line h-text" align="right" style="{border}padding:11px 0;font-family:{FONT};font-size:17px;color:{L["text"]};white-space:nowrap">'
            f'{value}&nbsp;<span class="h-text3" style="font-size:13px;color:{L["text3"]}">{unit}</span></td></tr>'
        )
    return f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{"".join(out)}</table>'


def week_label(monday: str) -> str:
    a = date.fromisoformat(monday)
    b = date.fromordinal(a.toordinal() + 6)
    if a.month == b.month:
        return f"{a.day}.–{b.day}. {MONTHS[b.month - 1]} {b.year}"
    if a.year == b.year:
        return f"{a.day}. {MONTHS[a.month - 1]} – {b.day}. {MONTHS[b.month - 1]} {b.year}"
    return f"{a.day}. {MONTHS[a.month - 1]} {a.year} – {b.day}. {MONTHS[b.month - 1]} {b.year}"


def _days_chart(days: list[tuple[str, float]]) -> str:
    """Generation per day as bottom-aligned columns: plain table cells, so Outlook draws them too."""
    top = max((v for _, v in days), default=0) or 1
    cols, labels = [], []
    for label, v in days:
        h = max(2, round(v / top * 96)) if v > 0 else 2
        color = C["pv"] if v > 0 else L["track"]
        cls = "" if v > 0 else ' class="h-track"'
        cols.append(
            f'<td align="center" valign="bottom" width="14%" style="padding:0 6px;font-family:{FONT}">'
            f'<div class="h-text2" style="font-size:12px;color:{L["text2"]};padding-bottom:6px">{de(v)}</div>'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td{cls} height="{h}" style="background:{color};border-radius:3px 3px 0 0;font-size:0;line-height:0">&nbsp;</td>'
            f"</tr></table></td>"
        )
        labels.append(
            f'<td align="center" class="h-text3 h-line" style="border-top:1px solid {L["line"]};padding-top:8px;font-family:{FONT};font-size:12px;color:{L["text3"]}">{escape(label)}</td>'
        )
    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="height:120px">'
        f'<tr style="height:120px">{"".join(cols)}</tr><tr>{"".join(labels)}</tr></table>'
    )


def report_html(
    period: str,
    t: dict[str, Any],
    money: dict[str, Any] | None = None,
    url: str = "",
    days: list[tuple[str, float]] | None = None,
) -> str:
    """Weekly report. t holds the energy totals in Wh plus the kpis of stats.kpis."""
    pv, load = _kwh(t.get("pv_wh")), _kwh(t.get("load_wh"))
    imp, exp = _kwh(t.get("import_wh")), _kwh(t.get("export_wh"))
    charge, discharge = _kwh(t.get("bat_charge_wh")), _kwh(t.get("bat_discharge_wh"))
    ev = _kwh(t.get("ev_wh"))
    direct = _kwh(t.get("direct_use_wh"))
    autarky = t.get("autarky_rate")
    own = t.get("self_consumption_rate")
    peak = t.get("pv_peak_w")

    hero_side = []
    if autarky is not None:
        hero_side.append(("Autarkie", f"{round(autarky * 100)}", "%"))
    if own is not None:
        hero_side.append(("Eigenverbrauch", f"{round(own * 100)}", "%"))
    side = "".join(
        f'<td style="padding-left:28px;vertical-align:bottom;font-family:{FONT}">'
        f'<div class="h-text3" style="font-size:13px;color:{L["text3"]}">{label}</div>'
        f'<div class="h-text" style="font-size:28px;line-height:1.1;color:{L["text"]}">{value}<span class="h-text3" style="font-size:15px;color:{L["text3"]}">&nbsp;{unit}</span></div></td>'
        for label, value, unit in hero_side
    )
    peak_line = (
        f'<div class="h-text3" style="font-family:{FONT};font-size:13px;color:{L["text3"]};padding-top:6px">Spitze {de(peak / 1000)} kW</div>'
        if peak
        else ""
    )
    hero = (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td style="vertical-align:bottom;font-family:{FONT}">'
        f'<div class="h-text3" style="font-size:13px;color:{L["text3"]}">Erzeugt</div>'
        f'<div class="h-text h-hero" style="font-size:56px;line-height:1;font-weight:500;color:{L["text"]};letter-spacing:-.01em">{de(pv)}'
        f'<span class="h-text3" style="font-size:20px;font-weight:400;color:{L["text3"]}">&nbsp;kWh</span></div>{peak_line}</td>'
        f'<td align="right" style="vertical-align:bottom"><table role="presentation" cellpadding="0" cellspacing="0"><tr>{side}</tr></table></td>'
        f"</tr></table>"
    )

    pv_parts = [("Direkt genutzt", direct, C["pv"]), ("Batterie", charge, C["bat"]), ("Eingespeist", exp, C["export"])]
    load_parts = [("Sonne direkt", direct, C["pv"]), ("Batterie", discharge, C["bat"]), ("Netz", imp, C["grid"])]

    rows = [
        ("Verbrauch", de(load), "kWh", None),
        ("Netzbezug", de(imp), "kWh", C["grid"]),
        ("Einspeisung", de(exp), "kWh", C["export"]),
        ("Batterie geladen / entladen", f"{de(charge)} / {de(discharge)}", "kWh", C["bat"]),
    ]
    if ev > 0:
        rows.append(("Auto geladen", de(ev), "kWh", C["ev"]))

    sections = [
        _section("Wochenbilanz", hero, first=True),
        *([_section("Erzeugung pro Tag", _days_chart(days))] if days else []),
        _section("Wohin der Solarstrom ging", _bar(pv_parts) + _legend(pv_parts)),
        _section("Woher der Strom kam", _bar(load_parts) + _legend(load_parts)),
        _section("Im Einzelnen", _rows(rows)),
    ]
    if money:
        mrows = [
            ("Ersparnis durch Eigenverbrauch", de(money.get("savings_eur") or 0, 2), "€", None),
            ("Einspeisevergütung", de(money.get("feedin_revenue_eur") or 0, 2), "€", None),
            ("Kosten Netzbezug", de(money.get("import_cost_eur") or 0, 2), "€", None),
        ]
        sections.append(_section("In Euro", _rows(mrows)))

    link = (
        f'<a href="{escape(url, quote=True)}" class="h-text" style="font-family:{FONT};font-size:15px;color:{L["text"]};text-decoration:none;border-bottom:1px solid {C["pv"]};padding-bottom:2px">In Helio öffnen&nbsp;→</a>'
        if url
        else ""
    )
    footer = (
        f'<tr><td class="h-pad h-line" style="border-top:1px solid {L["line"]};padding:24px 40px 32px 40px;font-family:{FONT}">'
        f"{link}"
        f'<div class="h-text3" style="font-size:12px;color:{L["text3"]};padding-top:{18 if url else 0}px">'
        f"Wochenbericht von Helio. Abschalten unter Einstellungen → Benachrichtigungen.</div></td></tr>"
    )
    header = (
        f'<tr><td class="h-pad" style="padding:30px 40px 4px 40px;font-family:{FONT}">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td class="h-text" style="font-size:17px;font-weight:600;letter-spacing:.02em;color:{L["text"]}">'
        f'<span style="display:inline-block;width:12px;height:12px;border-radius:6px;border:2px solid {C["pv"]};vertical-align:-1px;margin-right:8px"></span>Helio</td>'
        f'<td class="h-text2" align="right" style="font-size:14px;color:{L["text2"]}">{escape(period)}</td>'
        f"</tr></table></td></tr>"
    )
    preheader = f"{de(pv)} kWh erzeugt" + (f", Autarkie {round(autarky * 100)} %" if autarky is not None else "")
    return (
        '<!DOCTYPE html><html lang="de"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">'
        f"<title>Helio Wochenbericht</title><style>{STYLE}</style></head>"
        f'<body class="h-bg" style="margin:0;padding:0;background:{L["bg"]}">'
        f'<div style="display:none;max-height:0;overflow:hidden">{escape(preheader)}</div>'
        f'<table role="presentation" class="h-bg" width="100%" cellpadding="0" cellspacing="0" style="background:{L["bg"]}"><tr><td align="center" style="padding:24px 12px">'
        f'<table role="presentation" class="h-surface" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;background:{L["surface"]};border-radius:16px 0 0 0">'
        f"{header}{''.join(sections)}{footer}</table></td></tr></table></body></html>"
    )
