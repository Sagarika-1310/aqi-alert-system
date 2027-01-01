# src/reports.py
import io
import json
import logging
from datetime import datetime

from src.utils import get_health_recommendation

logger = logging.getLogger(__name__)

# AQI level -> (hex color, text color) for report rendering
AQI_COLORS = {
    'Good': ('#00e400', '#ffffff'),
    'Moderate': ('#ffff00', '#1a1a1a'),
    'Unhealthy for Sensitive Groups': ('#ff7e00', '#ffffff'),
    'Unhealthy': ('#ff0000', '#ffffff'),
    'Very Unhealthy': ('#8f3f97', '#ffffff'),
    'Hazardous': ('#750787', '#ffffff'),
}

# AQI value -> hex color (used when category is unavailable)
AQI_VALUE_COLORS = [
    (50, '#00e400'),
    (100, '#ffff00'),
    (150, '#ff7e00'),
    (200, '#ff0000'),
    (300, '#8f3f97'),
    (float('inf'), '#750787'),
]


def _aqi_hex(reading: dict) -> str:
    """Return the hex color for a reading based on its category or AQI value."""
    category = reading.get('category') or ''
    if category in AQI_COLORS:
        return AQI_COLORS[category][0]
    aqi = reading.get('aqi', 0)
    for limit, color in AQI_VALUE_COLORS:
        if aqi <= limit:
            return color
    return AQI_VALUE_COLORS[-1][1]


def _aqi_text_color(reading: dict) -> str:
    """Return a readable text color for the reading's AQI background."""
    category = reading.get('category') or ''
    if category in AQI_COLORS:
        return AQI_COLORS[category][1]
    return '#1a1a1a' if _aqi_hex(reading) in ('#ffff00', '#00e400') else '#ffffff'


def _sorted_readings(readings: list) -> list:
    """Return readings sorted by timestamp."""
    return sorted(readings, key=lambda r: r['timestamp'])


def build_daily_report_data(readings: list) -> dict:
    """Build daily report data from a list of reading dicts.

    Returns None when no readings are available.
    """
    if not readings:
        return None

    readings = _sorted_readings(readings)
    latest = readings[-1]
    aqi_values = [r['aqi'] for r in readings]

    stats = {
        'current_aqi': latest['aqi'],
        'current_category': latest.get('category', 'N/A'),
        'avg_aqi': round(sum(aqi_values) / len(aqi_values), 1),
        'max_aqi': max(aqi_values),
        'min_aqi': min(aqi_values),
        'total_readings': len(readings),
        'health_recommendation': get_health_recommendation(latest['aqi'])
    }

    recent_readings = [
        {
            'time': r['timestamp'].strftime('%I:%M %p'),
            'aqi': r['aqi'],
            'category': r.get('category', '-')
        }
        for r in readings[-10:]  # Last 10 readings
    ]

    return {
        'date': datetime.now().strftime('%B %d, %Y'),
        'statistics': stats,
        'recent_readings': recent_readings
    }


def _format_reading_location(location) -> str:
    """Format the stored location JSON for the report table."""
    if not location:
        return '-'
    try:
        data = json.loads(location) if isinstance(location, str) else location
    except (ValueError, TypeError):
        return str(location)
    if isinstance(data, dict):
        if data.get('name'):
            return str(data['name'])
        lat, lon = data.get('latitude'), data.get('longitude')
        if lat is not None and lon is not None:
            return f"{lat}, {lon}"
    return str(data)


def reading_location_name(readings: list) -> str:
    """Return the location name from the latest reading, if available."""
    if not readings:
        return ''
    location = readings[-1].get('location')
    if isinstance(location, dict):
        return str(location.get('name') or '').strip()
    if isinstance(location, str):
        return location.strip()
    return ''


def _render_aqi_graph(readings: list) -> io.BytesIO:
    """Render a line graph of AQI over time, color-coded by severity."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D

    times = [r['timestamp'] for r in readings]
    aqi_values = [r['aqi'] for r in readings]

    fig, ax = plt.subplots(figsize=(7.5, 4))
    fig.patch.set_facecolor('#ffffff')
    ax.set_facecolor('#fafafa')

    # Draw each segment colored by the AQI severity band it belongs to
    for i in range(len(times) - 1):
        color = _aqi_hex(readings[i])
        ax.plot(times[i:i + 2], aqi_values[i:i + 2], color=color,
                linewidth=2.5, solid_capstyle='round', zorder=3)
    if len(times) == 1:
        ax.plot(times, aqi_values, 'o', color=_aqi_hex(readings[0]),
                markersize=8, zorder=3)

    # Markers colored per-point by severity
    for t, v, r in zip(times, aqi_values, readings):
        ax.plot(t, v, 'o', color=_aqi_hex(r), markersize=5,
                markeredgecolor='white', markeredgewidth=1, zorder=4)

    # Severity threshold lines
    for threshold, label in [(50, 'Good'), (100, 'Moderate'), (150, 'USG'),
                             (200, 'Unhealthy'), (300, 'Very Unhealthy')]:
        ax.axhline(threshold, color='#cccccc', linestyle='--', linewidth=0.8,
                   alpha=0.8, zorder=1)
        ax.text(times[-1], threshold, f' {label}', fontsize=6.5,
                color='#888888', va='center', ha='left')

    ax.set_title('AQI Trend - Last 24 Hours', fontsize=13, fontweight='bold',
                 color='#263238', pad=12)
    ax.set_xlabel('Date & Time', fontsize=9, color='#455a64')
    ax.set_ylabel('AQI', fontsize=9, color='#455a64')
    ax.tick_params(colors='#455a64', labelsize=8)
    ax.grid(True, alpha=0.25, color='#b0bec5')
    for spine in ax.spines.values():
        spine.set_color('#cfd8dc')

    # 12-hour AM/PM x-axis labels
    ax.xaxis.set_major_formatter(mdates.DateFormatter('%d %b %I:%M %p'))
    ax.xaxis.set_major_locator(mdates.AutoDateLocator(maxticks=8))
    fig.autofmt_xdate(rotation=30, ha='right')

    # Legend showing severity colors
    legend_items = [
        Line2D([0], [0], color=AQI_COLORS[name][0], linewidth=3, label=name)
        for name in ['Good', 'Moderate', 'Unhealthy for Sensitive Groups',
                     'Unhealthy', 'Very Unhealthy', 'Hazardous']
    ]
    ax.legend(handles=legend_items, loc='upper left', fontsize=7,
              framealpha=0.9, edgecolor='#cfd8dc')

    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=150, facecolor=fig.get_facecolor())
    plt.close(fig)
    buf.seek(0)
    return buf


def build_daily_report_pdf(readings: list) -> bytes:
    """Build a PDF report from a list of reading dicts.

    The PDF contains a table of readings followed by a line graph.
    Returns PDF bytes, or None when no readings are available.
    """
    if not readings:
        return None

    readings = _sorted_readings(readings)

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import (
        Image as RLImage,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    from reportlab.lib.styles import ParagraphStyle

    def _cell_style(text_color: str) -> ParagraphStyle:
        return ParagraphStyle(
            'CellText', fontName='Helvetica-Bold', fontSize=8,
            textColor=colors.HexColor(text_color), alignment=1,
        )

    location_name = reading_location_name(readings)
    location_label = _format_reading_location(readings[-1].get('location'))

    styles = getSampleStyleSheet()
    elements = [
        Paragraph('Daily AQI Report', styles['Title']),
        Paragraph(
            f"Last 24 hours - {datetime.now().strftime('%B %d, %Y at %I:%M %p')}",
            styles['Normal']
        ),
    ]
    if location_name or location_label != '-':
        elements.append(Paragraph(f"Location: {location_name or location_label}", styles['Normal']))
    elements.append(Spacer(1, 6 * mm))

    # Summary statistics table
    aqi_values = [r['aqi'] for r in readings]
    latest = readings[-1]
    stats_data = [
        ['Location', location_name or location_label, '', ''],
        ['Current AQI', str(latest['aqi']),
         latest.get('category') or '-',
         _format_reading_location(latest.get('location'))],
        ['Average AQI', str(round(sum(aqi_values) / len(aqi_values), 1)),
         'Min: ' + str(min(aqi_values)),
         'Max: ' + str(max(aqi_values))],
        ['Total Readings', str(len(readings)), '', ''],
    ]
    stats_table = Table(stats_data, colWidths=[30 * mm, 25 * mm, 55 * mm, 60 * mm])
    stats_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#37474f')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#b0bec5')),
        ('BACKGROUND', (0, 1), (-1, -1), colors.HexColor('#eceff1')),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(stats_table)
    elements.append(Spacer(1, 6 * mm))

    header = ['Time', 'AQI', 'Category', 'Color', 'Location', 'Source']
    rows = [header]
    for reading in readings:
        rows.append([
            reading['timestamp'].strftime('%Y-%m-%d %I:%M %p'),
            Paragraph(
                f'<b>{reading["aqi"]}</b>',
                _cell_style(_aqi_text_color(reading))
            ),
            reading.get('category') or '-',
            reading.get('color') or '-',
            _format_reading_location(reading.get('location')),
            reading.get('source') or '-',
        ])

    table = Table(rows, repeatRows=1)
    table_style = [
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#37474f')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 8),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#b0bec5')),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f5f7fa')]),
        ('ALIGN', (1, 0), (1, -1), 'CENTER'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
    ]
    # Color-code the AQI column cells by severity
    for row_idx, reading in enumerate(readings, start=1):
        table_style.append(('BACKGROUND', (1, row_idx), (1, row_idx),
                            colors.HexColor(_aqi_hex(reading))))
    table.setStyle(TableStyle(table_style))
    elements.append(table)

    elements.append(Spacer(1, 8 * mm))
    elements.append(RLImage(_render_aqi_graph(readings), width=175 * mm, height=93 * mm))

    pdf_buf = io.BytesIO()
    doc = SimpleDocTemplate(
        pdf_buf,
        pagesize=A4,
        leftMargin=15 * mm,
        rightMargin=15 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    )
    doc.build(elements)
    return pdf_buf.getvalue()
