#!/usr/bin/env python3
"""Generate deterministic dark-theme SVG UI mockups for the Cross-Review README showcase.

Usage:
    python3 scripts/generate_showcase.py
    python3 scripts/generate_showcase.py --check
    python3 scripts/generate_showcase.py --out-dir /tmp/showcase
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from xml.sax.saxutils import escape


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = REPO_ROOT / "docs" / "assets"

FONT_SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Inter, Roboto, Helvetica, Arial, sans-serif"
FONT_MONO = "ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, monospace"

# Exact color tokens aligned with `xreview/ui.py` dark dashboard stylesheet:
COLORS = {
    "canvas": "#0b0f17",
    "topbar": "#0e1420",
    "card": "#121824",
    "subcard": "#0d131f",
    "deep": "#090e17",
    "border": "#232f42",
    "border_soft": "#1e293b",
    "text": "#e6edf3",
    "text_bright": "#f0f6fc",
    "muted": "#8b9bb0",
    "sub": "#c9d4e4",
    "blue": "#58a6ff",
    "blue_bg": "#11223a",
    "blue_border": "#1f4b82",
    "purple": "#d2a8ff",
    "purple_bg": "#211738",
    "purple_border": "#5b3b98",
    "green": "#3fb950",
    "green_bg": "#10261a",
    "green_border": "#236836",
    "teal": "#2dd4bf",
    "teal_bg": "#0e2729",
    "teal_border": "#1e5e5e",
    "amber": "#e3b341",
    "amber_text": "#f6dc9f",
    "amber_bg": "#221c12",
    "amber_border": "#8b6a1e",
    "slate": "#64748b",
}


def _esc(text: str) -> str:
    return escape(text, {'"': "&quot;", "'": "&apos;"})


def _svg_open(width: int, height: int, title: str, desc: str) -> list[str]:
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-label="{_esc(title)}">',
        f"  <title>{_esc(title)}</title>",
        f"  <desc>{_esc(desc)}</desc>",
        "  <style>",
        f"    .sans {{ font-family: {FONT_SANS}; }}",
        f"    .mono {{ font-family: {FONT_MONO}; }}",
        "  </style>",
        f'  <rect x="0" y="0" width="{width}" height="{height}" rx="16" fill="{COLORS["canvas"]}" stroke="{COLORS["border"]}" stroke-width="1.5"/>',
    ]


def _topbar(lines: list[str], width: int, active_screen: str, breadcrumb: str) -> None:
    lines.append(
        f'  <rect x="1" y="1" width="{width - 2}" height="52" rx="15" fill="{COLORS["topbar"]}"/>'
    )
    lines.append(
        f'  <line x1="1" y1="53" x2="{width - 1}" y2="53" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    for idx, col in enumerate(("#ff5f57", "#febc2e", "#28c840")):
        cx = 24 + idx * 18
        lines.append(f'  <circle cx="{cx}" cy="27" r="5" fill="{col}" opacity="0.85"/>')
    lines.append(f'  <circle cx="92" cy="27" r="5" fill="{COLORS["blue"]}"/>')
    lines.append(
        f'  <text x="105" y="32" class="sans" font-size="14.5" font-weight="700" fill="{COLORS["text_bright"]}">Cross-Review</text>'
    )

    proj_fill = "#1a2639" if active_screen == "projects" else "none"
    proj_stroke = COLORS["blue_border"] if active_screen == "projects" else COLORS["border"]
    proj_txt = COLORS["text_bright"] if active_screen == "projects" else COLORS["muted"]
    lines.append(
        f'  <rect x="222" y="13" width="92" height="28" rx="8" fill="{proj_fill}" stroke="{proj_stroke}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="268" y="31" text-anchor="middle" class="sans" font-size="12.5" font-weight="600" fill="{proj_txt}">Проекты</text>'
    )

    sess_fill = "#1a2639" if active_screen == "sessions" else "none"
    sess_stroke = COLORS["blue_border"] if active_screen == "sessions" else COLORS["border"]
    sess_txt = COLORS["text_bright"] if active_screen == "sessions" else COLORS["muted"]
    lines.append(
        f'  <rect x="322" y="13" width="128" height="28" rx="8" fill="{sess_fill}" stroke="{sess_stroke}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="386" y="31" text-anchor="middle" class="sans" font-size="12.5" font-weight="600" fill="{sess_txt}">Разовые сессии</text>'
    )

    if breadcrumb:
        lines.append(
            f'  <text x="466" y="31" class="mono" font-size="12" fill="{COLORS["muted"]}">{_esc(breadcrumb)}</text>'
        )

    lines.append(
        f'  <rect x="{width - 332}" y="14" width="194" height="26" rx="13" fill="#141d2c" stroke="{COLORS["border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="{width - 235}" y="31" text-anchor="middle" class="sans" font-size="11.5" font-weight="600" fill="{COLORS["muted"]}">UI Mockup · Макет панели</text>'
    )
    lines.append(
        f'  <rect x="{width - 128}" y="14" width="104" height="26" rx="13" fill="{COLORS["green_bg"]}" stroke="{COLORS["green_border"]}" stroke-width="1"/>'
    )
    lines.append(f'  <circle cx="{width - 111}" cy="27" r="4" fill="{COLORS["green"]}"/>')
    lines.append(
        f'  <text x="{width - 68}" y="31" text-anchor="middle" class="sans" font-size="12" font-weight="600" fill="#8ce99a">На связи</text>'
    )


def _pill(
    lines: list[str],
    x: int,
    y: int,
    w: int,
    h: int,
    text: str,
    *,
    bg: str,
    border: str,
    fg: str,
    font_size: float = 11.5,
    mono: bool = False,
    dot_color: str | None = None,
    hollow_dot: bool = False,
) -> None:
    rx = h // 2
    lines.append(
        f'  <rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{bg}" stroke="{border}" stroke-width="1"/>'
    )
    cls = "mono" if mono else "sans"
    if dot_color:
        cx = x + 14
        cy = y + h // 2
        if hollow_dot:
            lines.append(
                f'  <circle cx="{cx}" cy="{cy}" r="4" fill="none" stroke="{dot_color}" stroke-width="1.8"/>'
            )
        else:
            lines.append(f'  <circle cx="{cx}" cy="{cy}" r="4" fill="{dot_color}"/>')
        lines.append(
            f'  <text x="{x + 25}" y="{y + int(h * 0.67)}" class="{cls}" font-size="{font_size}" font-weight="600" fill="{fg}">{_esc(text)}</text>'
        )
    else:
        lines.append(
            f'  <text x="{x + w // 2}" y="{y + int(h * 0.67)}" text-anchor="middle" class="{cls}" font-size="{font_size}" font-weight="600" fill="{fg}">{_esc(text)}</text>'
        )


def build_mockup_1_projects_overview() -> str:
    width, height = 1120, 684
    lines = _svg_open(
        width,
        height,
        "Cross-Review UI Mockup 1 — Projects Overview",
        "Dark-theme UI mockup of the Projects screen (/) showing active multi-stage projects, segmented outcome milestones, parallel readiness, who holds the ball, SSE badges, artifact counters, and checkpoint pause controls.",
    )
    _topbar(lines, width, "projects", "http://127.0.0.1:8765/")

    lines.append(
        f'  <text x="28" y="92" class="sans" font-size="20" font-weight="700" fill="{COLORS["text_bright"]}">Активные проекты</text>'
    )
    _pill(
        lines,
        238,
        72,
        102,
        26,
        "На паузе: 1",
        bg=COLORS["amber_bg"],
        border=COLORS["amber_border"],
        fg=COLORS["amber_text"],
    )
    _pill(
        lines,
        348,
        72,
        242,
        26,
        "В работе: 1 · ожидает подхвата: 0",
        bg="#141d2c",
        border=COLORS["border"],
        fg=COLORS["sub"],
    )
    _pill(
        lines,
        598,
        70,
        126,
        30,
        "+ Новый проект",
        bg=COLORS["blue_bg"],
        border=COLORS["blue"],
        fg=COLORS["text_bright"],
        font_size=12.5,
    )
    lines.append(
        f'  <rect x="732" y="70" width="360" height="30" rx="9" fill="{COLORS["subcard"]}" stroke="{COLORS["border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="735" y="73" width="138" height="24" rx="7" fill="#1c2940"/>'
    )
    lines.append(
        f'  <text x="804" y="89" text-anchor="middle" class="sans" font-size="11" font-weight="600" fill="{COLORS["text_bright"]}">Только активные (2)</text>'
    )
    lines.append(
        f'  <text x="951" y="89" text-anchor="middle" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Только завершённые (4)</text>'
    )
    lines.append(
        f'  <text x="1058" y="89" text-anchor="middle" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Все (6)</text>'
    )

    # Card 1: Active in-review project with structured Outcome Milestones & parallel readiness
    lines.append(
        f'  <rect x="28" y="118" width="1064" height="292" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <text x="48" y="150" class="sans" font-size="16" font-weight="700" fill="{COLORS["text_bright"]}">Платёжный шлюз: идемпотентные списания</text>'
    )
    _pill(
        lines,
        444,
        133,
        92,
        22,
        "/p/bill-v2",
        bg="#141d2c",
        border="#26354d",
        fg="#9fb0c7",
        mono=True,
    )
    _pill(
        lines,
        48,
        164,
        186,
        23,
        "Автор: Antigravity · SSE",
        bg=COLORS["blue_bg"],
        border=COLORS["blue_border"],
        fg="#9ecbff",
    )
    _pill(
        lines,
        242,
        164,
        168,
        23,
        "Ревьюер: Codex · SSE",
        bg=COLORS["purple_bg"],
        border=COLORS["purple_border"],
        fg=COLORS["purple"],
    )
    _pill(
        lines,
        680,
        136,
        392,
        28,
        "Ревью № 2 · В работе у ревьюера: Codex (03:18)",
        bg=COLORS["purple_bg"],
        border=COLORS["purple_border"],
        fg=COLORS["purple"],
        font_size=12,
        dot_color="#bc8cff",
    )

    lines.append(
        f'  <rect x="48" y="198" width="1024" height="106" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="216" class="sans" font-size="11" font-weight="600" fill="{COLORS["sub"]}">Цели по результатам: 1 из 3 достигнуто</text>'
    )
    lines.append(
        f'  <text x="1056" y="216" text-anchor="end" class="sans" font-size="11" fill="{COLORS["muted"]}">Шагов готово: 2 из 6 (33%)</text>'
    )

    lines.append(
        f'  <rect x="64" y="226" width="324" height="44" rx="8" fill="{COLORS["green_bg"]}" stroke="{COLORS["green_border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="76" y="244" class="sans" font-size="11.5" font-weight="600" fill="#b2f2bb">✓ 1. Схема и ключи SQLite</text>'
    )
    lines.append(
        f'  <text x="76" y="261" class="sans" font-size="11" fill="#8ce99a">2 / 2 · достигнута ✓</text>'
    )

    lines.append(
        f'  <rect x="398" y="226" width="324" height="44" rx="8" fill="{COLORS["blue_bg"]}" stroke="{COLORS["blue_border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="410" y="244" class="sans" font-size="11.5" font-weight="600" fill="#d2e8ff">▶ 2. Идемпотентный POST /charge</text>'
    )
    lines.append(
        f'  <text x="410" y="261" class="sans" font-size="11" fill="#9ecbff">0 / 2 (0%) · 1 в работе · +1 паралл.</text>'
    )

    lines.append(
        f'  <rect x="732" y="226" width="324" height="44" rx="8" fill="{COLORS["amber_bg"]}" stroke="{COLORS["amber_border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="744" y="244" class="sans" font-size="11.5" font-weight="600" fill="{COLORS["amber_text"]}">✎ 3. Наблюдаемость и выкатка</text>'
    )
    lines.append(
        f'  <text x="744" y="261" class="sans" font-size="11" fill="{COLORS["amber"]}">0 / 2 · набросок (2)</text>'
    )

    lines.append(
        f'  <text x="64" y="292" class="sans" font-size="11.5" fill="{COLORS["text"]}">Сейчас в работе: #03 Обработчик POST /charge</text>'
    )
    _pill(
        lines,
        824,
        277,
        232,
        21,
        "⇉ Параллельно доступно: 1",
        bg=COLORS["teal_bg"],
        border=COLORS["teal_border"],
        fg="#5eead4",
        font_size=11,
    )

    lines.append(
        f'  <rect x="48" y="314" width="1024" height="54" rx="10" fill="{COLORS["deep"]}" stroke="#1b273a" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="333" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Связанные сессии кросс-ревью (2)</text>'
    )
    _pill(
        lines,
        64,
        340,
        304,
        22,
        "Сессия № 2 · В работе у ревьюера · 1 пер.",
        bg=COLORS["purple_bg"],
        border=COLORS["purple_border"],
        fg=COLORS["purple"],
        font_size=11,
        dot_color="#bc8cff",
    )
    _pill(
        lines,
        378,
        340,
        252,
        22,
        "Сессия № 1 · Одобрено ✓ · 4 пер.",
        bg=COLORS["green_bg"],
        border=COLORS["green_border"],
        fg="#8ce99a",
        font_size=11,
        dot_color=COLORS["green"],
    )

    lines.append(
        f'  <text x="48" y="392" class="sans" font-size="12" fill="{COLORS["muted"]}">Обновлено в 19:14 · связанных сессий: 2 · артефакты: 2/3 готово (1 пров.)</text>'
    )
    _pill(
        lines,
        856,
        376,
        88,
        24,
        "⏸ Пауза",
        bg="#141d2c",
        border=COLORS["border"],
        fg=COLORS["sub"],
        font_size=11.5,
    )
    lines.append(
        f'  <text x="958" y="392" class="sans" font-size="12.5" font-weight="600" fill="{COLORS["blue"]}">Открыть проект →</text>'
    )

    # Card 2: Checkpoint-paused small project using compact Done / Remaining summary
    lines.append(
        f'  <rect x="28" y="426" width="1064" height="232" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <text x="48" y="458" class="sans" font-size="16" font-weight="700" fill="{COLORS["text_bright"]}">Индексация полнотекстового поиска</text>'
    )
    _pill(
        lines,
        392,
        441,
        110,
        22,
        "/p/search-idx",
        bg="#141d2c",
        border="#26354d",
        fg="#9fb0c7",
        mono=True,
    )
    _pill(
        lines,
        48,
        472,
        156,
        23,
        "Автор: Codex · SSE",
        bg=COLORS["blue_bg"],
        border=COLORS["blue_border"],
        fg="#9ecbff",
    )
    _pill(
        lines,
        212,
        472,
        198,
        23,
        "Ревьюер: Antigravity · SSE",
        bg=COLORS["purple_bg"],
        border=COLORS["purple_border"],
        fg=COLORS["purple"],
    )
    _pill(
        lines,
        640,
        444,
        432,
        28,
        "На паузе у контрольной точки · после ревью № 1 (14:05)",
        bg=COLORS["amber_bg"],
        border=COLORS["amber_border"],
        fg=COLORS["amber_text"],
        font_size=12,
        dot_color=COLORS["amber"],
        hollow_dot=True,
    )

    lines.append(
        f'  <rect x="48" y="508" width="1024" height="76" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="560" y1="516" x2="560" y2="576" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="528" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Сделано по проекту (1 из 2)</text>'
    )
    lines.append(
        f'  <text x="64" y="549" class="sans" font-size="12.5" fill="{COLORS["text"]}">✓ Сессия № 1: согласована схема FTS5 и 2 артефакта.</text>'
    )
    lines.append(
        f'  <text x="64" y="569" class="sans" font-size="12" fill="{COLORS["sub"]}">Сессия № 1 закрыта, обе модели ждут возобновления на SSE.</text>'
    )
    lines.append(
        f'  <text x="578" y="528" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Осталось сделать (1)</text>'
    )
    lines.append(
        f'  <text x="578" y="549" class="sans" font-size="12.5" fill="{COLORS["text"]}">→ Этап 2: выкатить фоновый пересчёт поискового индекса.</text>'
    )
    lines.append(
        f'  <text x="578" y="569" class="sans" font-size="12" fill="{COLORS["sub"]}">Пройти финальное Ревью № 2 после снятия паузы.</text>'
    )

    lines.append(
        f'  <text x="48" y="634" class="sans" font-size="12" fill="{COLORS["muted"]}">Обновлено в 18:50 · связанных сессий: 1 · артефакты: 1/2 готово (1 пров.)</text>'
    )
    _pill(
        lines,
        818,
        618,
        126,
        24,
        "▶ Продолжить",
        bg=COLORS["amber_bg"],
        border=COLORS["amber_border"],
        fg=COLORS["amber_text"],
        font_size=11.5,
    )
    lines.append(
        f'  <text x="958" y="634" class="sans" font-size="12.5" font-weight="600" fill="{COLORS["blue"]}">Открыть проект →</text>'
    )

    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def build_mockup_2_project_passport() -> str:
    width, height = 1120, 936
    lines = _svg_open(
        width,
        height,
        "Cross-Review UI Mockup 2 — Project Passport, Outcome Roadmap, and Live Artifacts",
        "Dark-theme UI mockup of a project page (/p/bill-v2) showing the formal goal_spec, outcome milestones, parallel step readiness with project value and verification criteria, checkpoint pause button, and expandable verified/ready/in-progress artifacts.",
    )
    _topbar(lines, width, "projects", "http://127.0.0.1:8765/p/bill-v2")

    lines.append(
        f'  <rect x="28" y="70" width="1064" height="148" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <text x="48" y="101" class="sans" font-size="18" font-weight="700" fill="{COLORS["text_bright"]}">Платёжный шлюз: идемпотентные списания</text>'
    )
    _pill(
        lines,
        482,
        83,
        92,
        22,
        "/p/bill-v2",
        bg="#141d2c",
        border="#26354d",
        fg="#9fb0c7",
        mono=True,
    )
    _pill(
        lines,
        698,
        82,
        184,
        24,
        "Автор: Antigravity · SSE",
        bg=COLORS["blue_bg"],
        border=COLORS["blue_border"],
        fg="#9ecbff",
    )
    _pill(
        lines,
        890,
        82,
        182,
        24,
        "Ревьюер: Codex · SSE",
        bg=COLORS["purple_bg"],
        border=COLORS["purple_border"],
        fg=COLORS["purple"],
    )

    lines.append(
        f'  <rect x="48" y="114" width="1024" height="52" rx="10" fill="{COLORS["blue_bg"]}" stroke="{COLORS["blue_border"]}" stroke-width="1"/>'
    )
    lines.append(f'  <circle cx="66" cy="133" r="4.5" fill="{COLORS["blue"]}"/>')
    lines.append(
        f'  <text x="80" y="137" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Автор в разработке · Antigravity · после ревью № 2</text>'
    )
    lines.append(
        f'  <text x="80" y="156" class="sans" font-size="12" fill="#b6d7ff">Открыто SSE-соединение CLI (Codex). На следующей контрольной точке автор сам откроет связанное ревью.</text>'
    )
    lines.append(
        f'  <text x="1054" y="144" text-anchor="end" class="mono" font-size="13" font-weight="600" fill="#9ecbff">12:40</text>'
    )

    lines.append(
        f'  <rect x="48" y="177" width="248" height="28" rx="8" fill="{COLORS["canvas"]}" stroke="#273549" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="60" y="195" class="sans" font-size="12" fill="{COLORS["muted"]}">Причина паузы (необязательно)</text>'
    )
    _pill(
        lines,
        306,
        177,
        234,
        28,
        "⏸ Пауза у контрольной точки",
        bg="#162032",
        border=COLORS["border"],
        fg=COLORS["sub"],
        font_size=12,
    )

    # Card 2: Formal Goal (`goal_spec`) + Outcome-Driven Roadmap (`outcomes` + `steps`)
    lines.append(
        f'  <rect x="28" y="232" width="1064" height="386" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <rect x="48" y="248" width="1024" height="108" rx="11" fill="{COLORS["subcard"]}" stroke="#1f2d42" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="267" class="sans" font-size="11.5" font-weight="700" fill="{COLORS["muted"]}">Цель проекта и ожидаемый результат</text>'
    )
    lines.append(
        f'  <text x="64" y="287" class="sans" font-size="13" font-weight="600" fill="{COLORS["text_bright"]}">Исключить повторные списания при обрывах сети и таймаутах клиента с гарантией идемпотентности по ключу запроса.</text>'
    )
    lines.append(
        f'  <rect x="64" y="297" width="992" height="50" rx="8" fill="{COLORS["deep"]}" stroke="#1b273a" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="78" y="314" class="sans" font-size="11.5" font-weight="600" fill="#dbe7f5">▾ Формальное описание цели и критерии завершения</text>'
    )
    lines.append(
        f'  <text x="78" y="334" class="sans" font-size="12" fill="{COLORS["sub"]}">• Повтор POST /charge с тем же Idempotency-Key возвращает исходную квитанцию без второго списания; конфликт тела даёт 409.</text>'
    )

    lines.append(
        f'  <text x="48" y="381" class="sans" font-size="14" font-weight="700" fill="{COLORS["text_bright"]}">Карта проекта · Цели по результатам (3) и шаги (6)</text>'
    )
    _pill(
        lines,
        512,
        364,
        152,
        23,
        "✓ Вех закрыто: 1 / 3",
        bg=COLORS["green_bg"],
        border=COLORS["green_border"],
        fg="#8ce99a",
        font_size=11,
    )
    _pill(
        lines,
        672,
        364,
        194,
        23,
        "✓ Шагов готово: 2 / 6 (33%)",
        bg="#141d2c",
        border=COLORS["border"],
        fg=COLORS["sub"],
        font_size=11,
    )
    _pill(
        lines,
        874,
        364,
        198,
        23,
        "⇉ Можно параллельно: 1",
        bg=COLORS["teal_bg"],
        border=COLORS["teal_border"],
        fg="#5eead4",
        font_size=11,
    )
    lines.append(
        f'  <rect x="48" y="395" width="1024" height="6" rx="3" fill="{COLORS["deep"]}"/>'
    )
    lines.append(
        f'  <rect x="48" y="395" width="341" height="6" rx="3" fill="{COLORS["green"]}"/>'
    )

    # 3 Outcome milestone cards
    lines.append(
        f'  <rect x="48" y="410" width="332" height="84" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["green_border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="62" y="429" class="sans" font-size="10.8" font-weight="700" fill="#8ce99a">ЦЕЛЬ 1 · ✓ ДОСТИГНУТА</text>'
    )
    lines.append(
        f'  <text x="62" y="448" class="sans" font-size="12.5" font-weight="700" fill="{COLORS["text_bright"]}">Схема и ключи SQLite</text>'
    )
    lines.append(
        f'  <text x="62" y="466" class="sans" font-size="11" fill="{COLORS["sub"]}">Повтор ключа отдаёт сохранённую квитанцию.</text>'
    )
    lines.append(
        f'  <text x="62" y="484" class="sans" font-size="10.8" fill="#8ce99a">2 / 2 готово (100%) · 📄 idempotency-sql ✓</text>'
    )

    lines.append(
        f'  <rect x="394" y="410" width="332" height="84" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["blue_border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="408" y="429" class="sans" font-size="10.8" font-weight="700" fill="#9ecbff">ЦЕЛЬ 2 · ▶ В РАБОТЕ</text>'
    )
    lines.append(
        f'  <text x="408" y="448" class="sans" font-size="12.5" font-weight="700" fill="{COLORS["text_bright"]}">Идемпотентный POST /charge</text>'
    )
    lines.append(
        f'  <text x="408" y="466" class="sans" font-size="11" fill="{COLORS["sub"]}">Повтор POST /charge не списывает дважды.</text>'
    )
    lines.append(
        f'  <text x="408" y="484" class="sans" font-size="10.8" fill="#5eead4">0 / 2 готово (0%) · 1 в работе · ⇉ +1 паралл.</text>'
    )

    lines.append(
        f'  <rect x="740" y="410" width="332" height="84" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["amber_border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="754" y="429" class="sans" font-size="10.8" font-weight="700" fill="{COLORS["amber_text"]}">ЦЕЛЬ 3 · ✎ НАБРОСОК (2)</text>'
    )
    lines.append(
        f'  <text x="754" y="448" class="sans" font-size="12.5" font-weight="700" fill="{COLORS["text_bright"]}">Наблюдаемость и выкатка</text>'
    )
    lines.append(
        f'  <text x="754" y="466" class="sans" font-size="11" fill="{COLORS["sub"]}">Метрики ретраев и автодеплой без простоя.</text>'
    )
    lines.append(
        f'  <text x="754" y="484" class="sans" font-size="10.8" fill="{COLORS["amber"]}">0 / 2 готово · уточнить перед стартом</text>'
    )

    # Parallel-ready Step Card showing `value` and `check`
    lines.append(
        f'  <rect x="48" y="504" width="1024" height="100" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["teal_border"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="48" y="504" width="4" height="100" rx="2" fill="{COLORS["teal"]}"/>'
    )
    lines.append(
        f'  <text x="64" y="525" class="sans" font-size="12.5" font-weight="700" fill="{COLORS["text_bright"]}">#04 · race-tests — Нагрузочный тест параллельных повторов</text>'
    )
    _pill(lines, 514, 510, 178, 21, "Цель 2 · Поток: Тесты", bg="#141d2c", border="#26354d", fg="#9fb0c7", font_size=10.5)
    _pill(lines, 832, 510, 224, 21, "⇉ Можно параллельно сейчас", bg=COLORS["teal_bg"], border=COLORS["teal_border"], fg="#5eead4", font_size=10.5)

    lines.append(
        f'  <rect x="64" y="537" width="992" height="56" rx="8" fill="{COLORS["deep"]}" stroke="#1b273a" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="560" y1="543" x2="560" y2="587" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="78" y="555" class="sans" font-size="10.8" font-weight="600" fill="{COLORS["muted"]}">Ценность для проекта (зачем делаем)</text>'
    )
    lines.append(
        f'  <text x="78" y="576" class="sans" font-size="11.5" fill="{COLORS["text"]}">Доказывает отсутствие двойных списаний при гонке 50 клиентов.</text>'
    )
    lines.append(
        f'  <text x="576" y="555" class="sans" font-size="10.8" font-weight="600" fill="#5eead4">Что можно оценить по итогам шага</text>'
    )
    lines.append(
        f'  <text x="576" y="576" class="sans" font-size="11.5" fill="{COLORS["text"]}">pytest tests/test_race_charge.py: 1 списание и 49 повторов 200.</text>'
    )

    # Card 3: Live Project Artifacts (`Актуальные артефакты проекта (3)`)
    lines.append(
        f'  <rect x="28" y="632" width="1064" height="278" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <text x="48" y="662" class="sans" font-size="15" font-weight="700" fill="{COLORS["text_bright"]}">Актуальные артефакты проекта (3)</text>'
    )
    _pill(
        lines,
        540,
        644,
        332,
        25,
        "Готово: 2 из 3 (проверено: 1) · осталось: 1",
        bg="#141d2c",
        border=COLORS["border"],
        fg=COLORS["sub"],
    )
    _pill(
        lines,
        880,
        644,
        192,
        25,
        "Свернуть все артефакты",
        bg="#162032",
        border=COLORS["border"],
        fg=COLORS["sub"],
    )

    # Artifact 1: Verified (green left accent)
    lines.append(
        f'  <rect x="48" y="680" width="1024" height="52" rx="10" fill="{COLORS["subcard"]}" stroke="#1e2a3d" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="48" y="680" width="4" height="52" rx="2" fill="{COLORS["green"]}"/>'
    )
    lines.append(
        f'  <text x="64" y="702" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Схема и миграция ключей идемпотентности</text>'
    )
    _pill(lines, 404, 687, 122, 20, "idempotency-sql", bg="#141d2c", border="#26354d", fg="#9fb0c7", mono=True, font_size=11)
    _pill(lines, 534, 687, 206, 20, "db/migrations/004_keys.sql", bg="#101d30", border="#1f3d66", fg="#79c0ff", mono=True, font_size=11)
    _pill(lines, 870, 686, 188, 22, "Проверено ревьюером ✓", bg=COLORS["green_bg"], border=COLORS["green_border"], fg="#8ce99a", font_size=11)
    lines.append(
        f'  <text x="64" y="721" class="sans" font-size="12" fill="{COLORS["sub"]}">Уникальный индекс (merchant_id, idempotency_key) с сохранением SHA-256 отпечатка параметров и кода ответа.</text>'
    )

    # Artifact 2: Ready + Expanded Markdown content (teal left accent)
    lines.append(
        f'  <rect x="48" y="742" width="1024" height="102" rx="10" fill="{COLORS["subcard"]}" stroke="#1e2a3d" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="48" y="742" width="4" height="102" rx="2" fill="{COLORS["teal"]}"/>'
    )
    lines.append(
        f'  <text x="64" y="764" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Обработчик идемпотентного POST /charge</text>'
    )
    _pill(lines, 392, 749, 116, 20, "charge-handler", bg="#141d2c", border="#26354d", fg="#9fb0c7", mono=True, font_size=11)
    _pill(lines, 516, 749, 158, 20, "payments/handler.py", bg="#101d30", border="#1f3d66", fg="#79c0ff", mono=True, font_size=11)
    _pill(lines, 898, 748, 160, 22, "Готово к проверке", bg=COLORS["teal_bg"], border=COLORS["teal_border"], fg="#5eead4", font_size=11)
    lines.append(
        f'  <rect x="64" y="776" width="992" height="58" rx="8" fill="{COLORS["deep"]}" stroke="#1b273a" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="78" y="794" class="sans" font-size="11.5" font-weight="600" fill="#dbe7f5">▾ Читать актуальный артефакт</text>'
    )
    _pill(lines, 890, 781, 154, 20, "Копировать артефакт", bg="#141d2c", border=COLORS["border"], fg=COLORS["sub"], font_size=10.5)
    lines.append(
        f'  <text x="78" y="818" class="mono" font-size="11.5" fill="{COLORS["sub"]}">BEGIN IMMEDIATE -&gt; проверка ключа -&gt; списание один раз -&gt; сохранение квитанции 200/409 (28 тестов OK).</text>'
    )

    # Artifact 3: In progress (blue left accent — blocks premature final completion!)
    lines.append(
        f'  <rect x="48" y="854" width="1024" height="42" rx="10" fill="{COLORS["subcard"]}" stroke="#1e2a3d" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="48" y="854" width="4" height="42" rx="2" fill="{COLORS["blue"]}"/>'
    )
    lines.append(
        f'  <text x="64" y="880" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Нагрузочный тест параллельных повторов</text>'
    )
    _pill(lines, 392, 865, 96, 20, "race-tests", bg="#141d2c", border="#26354d", fg="#9fb0c7", mono=True, font_size=11)
    _pill(lines, 496, 865, 194, 20, "tests/test_race_charge.py", bg="#101d30", border="#1f3d66", fg="#79c0ff", mono=True, font_size=11)
    _pill(lines, 964, 864, 94, 22, "В работе", bg=COLORS["blue_bg"], border=COLORS["blue_border"], fg="#9ecbff", font_size=11)

    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def build_mockup_3_unified_review_feed() -> str:
    width, height = 1120, 680
    lines = _svg_open(
        width,
        height,
        "Cross-Review UI Mockup 3 — Unified Communication Feed and Verified Goal Completion",
        "Dark-theme UI mockup of the unified project feed (Всё общение) showing human @ steering, automatic model handoffs, and verified project completion.",
    )
    _topbar(lines, width, "projects", "http://127.0.0.1:8765/p/bill-v2")

    lines.append(
        f'  <rect x="28" y="70" width="1064" height="58" rx="12" fill="{COLORS["green_bg"]}" stroke="{COLORS["green_border"]}" stroke-width="1.2"/>'
    )
    lines.append(f'  <circle cx="50" cy="99" r="5" fill="{COLORS["green"]}"/>')
    lines.append(
        f'  <text x="66" y="95" class="sans" font-size="14.5" font-weight="700" fill="#b2f2bb">Проект завершён · одобрено ревьюером</text>'
    )
    lines.append(
        f'  <text x="66" y="114" class="sans" font-size="12" fill="#8ce99a">Все 3 целевых артефакта переведены в «Проверено ревьюером ✓» · открытых пунктов плана: 0 · сессий ревью: 3</text>'
    )

    _pill(lines, 28, 142, 162, 28, "Всё общение (9)", bg="#1c2940", border=COLORS["blue"], fg=COLORS["text_bright"], font_size=12)
    _pill(lines, 198, 142, 166, 28, "Ревью № 3 (финал) ✓", bg=COLORS["subcard"], border=COLORS["border"], fg=COLORS["sub"], font_size=12)
    _pill(lines, 372, 142, 118, 28, "Ревью № 2 ✓", bg=COLORS["subcard"], border=COLORS["border"], fg=COLORS["sub"], font_size=12)
    _pill(lines, 498, 142, 118, 28, "Ревью № 1 ✓", bg=COLORS["subcard"], border=COLORS["border"], fg=COLORS["sub"], font_size=12)
    lines.append(
        f'  <text x="1092" y="160" text-anchor="end" class="sans" font-size="12" fill="{COLORS["muted"]}">Свежие записи сверху</text>'
    )

    # Feed Entry 1 (Latest): Reviewer approves Final Review #3 -> Project Completed!
    lines.append(
        f'  <rect x="28" y="186" width="1064" height="148" rx="13" fill="{COLORS["card"]}" stroke="{COLORS["green_border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <rect x="28" y="186" width="4" height="148" rx="2" fill="{COLORS["green"]}"/>'
    )
    _pill(lines, 48, 202, 148, 22, "Ревью № 3 (финал)", bg=COLORS["green_bg"], border=COLORS["green_border"], fg="#8ce99a", font_size=11)
    lines.append(
        f'  <text x="208" y="217" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">#2 · Codex → Завершение</text>'
    )
    _pill(lines, 412, 202, 222, 22, "Ревью закрыто без замечаний", bg=COLORS["green_bg"], border=COLORS["green_border"], fg="#8ce99a", font_size=11)
    lines.append(
        f'  <text x="1072" y="217" text-anchor="end" class="mono" font-size="12" fill="{COLORS["muted"]}">19:42</text>'
    )

    lines.append(
        f'  <rect x="48" y="236" width="1024" height="82" rx="9" fill="{COLORS["subcard"]}" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(f'  <line x1="560" y1="244" x2="560" y2="310" stroke="{COLORS["border_soft"]}" stroke-width="1"/>')
    lines.append(f'  <text x="64" y="256" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Что пересмотрено (Codex)</text>')
    lines.append(f'  <text x="64" y="278" class="sans" font-size="12.4" fill="{COLORS["text"]}">Проверил стресс-тест 50 параллельных запросов и метрику.</text>')
    lines.append(f'  <text x="64" y="298" class="sans" font-size="12" fill="{COLORS["sub"]}">Все 3 артефакта подтверждены, расхождений с goal_spec нет.</text>')
    lines.append(f'  <text x="578" y="256" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Итог</text>')
    lines.append(f'  <text x="578" y="278" class="sans" font-size="12.4" fill="#8ce99a">Цель проекта достигнута, все критерии и тесты пройдены.</text>')
    lines.append(f'  <text x="578" y="298" class="sans" font-size="12" fill="{COLORS["sub"]}">Закрываю финальное ревью и завершаю проект.</text>')

    # Feed Entry 2: Author opens Final Review #3 after incorporating operator's message
    lines.append(
        f'  <rect x="28" y="348" width="1064" height="148" rx="13" fill="{COLORS["card"]}" stroke="{COLORS["blue_border"]}" stroke-width="1.1"/>'
    )
    lines.append(
        f'  <rect x="28" y="348" width="4" height="148" rx="2" fill="{COLORS["blue"]}"/>'
    )
    _pill(lines, 48, 364, 148, 22, "Ревью № 3 (финал)", bg=COLORS["blue_bg"], border=COLORS["blue_border"], fg="#9ecbff", font_size=11)
    lines.append(
        f'  <text x="208" y="379" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">#1 · Antigravity → Codex</text>'
    )
    _pill(lines, 418, 364, 168, 22, "Передал на проверку", bg=COLORS["blue_bg"], border=COLORS["blue_border"], fg="#9ecbff", font_size=11)
    lines.append(
        f'  <text x="1072" y="379" text-anchor="end" class="mono" font-size="12" fill="{COLORS["muted"]}">19:36</text>'
    )

    lines.append(
        f'  <rect x="48" y="398" width="1024" height="82" rx="9" fill="{COLORS["subcard"]}" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(f'  <line x1="560" y1="406" x2="560" y2="472" stroke="{COLORS["border_soft"]}" stroke-width="1"/>')
    lines.append(f'  <text x="64" y="418" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Что сделано (Antigravity)</text>')
    lines.append(f'  <text x="64" y="440" class="sans" font-size="12.4" fill="{COLORS["text"]}">Добавил стресс-тест гонок и метрику по сообщению #2.</text>')
    lines.append(f'  <text x="64" y="460" class="sans" font-size="12" fill="{COLORS["sub"]}">Все 3 артефакта переведены в ready, план выполнен.</text>')
    lines.append(f'  <text x="578" y="418" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Что осталось</text>')
    lines.append(f'  <text x="578" y="440" class="sans" font-size="12.4" fill="{COLORS["text"]}">Финальная проверка достижения goal_spec от Codex.</text>')
    lines.append(f'  <text x="578" y="460" class="sans" font-size="12" fill="{COLORS["sub"]}">Подтверждение всех трёх целевых артефактов проекта.</text>')

    # Feed Entry 3: Human shared message posted between reviews (`Оператор → Обеим моделям`)
    lines.append(
        f'  <rect x="28" y="510" width="1064" height="142" rx="13" fill="{COLORS["card"]}" stroke="{COLORS["teal_border"]}" stroke-width="1.1"/>'
    )
    lines.append(
        f'  <rect x="28" y="510" width="4" height="142" rx="2" fill="{COLORS["teal"]}"/>'
    )
    _pill(lines, 48, 526, 174, 22, "Между ревью № 2 и № 3", bg=COLORS["teal_bg"], border=COLORS["teal_border"], fg="#5eead4", font_size=11)
    lines.append(
        f'  <text x="234" y="541" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Оператор → Обеим моделям</text>'
    )
    _pill(lines, 446, 526, 178, 22, "Сообщение человека #2", bg=COLORS["teal_bg"], border=COLORS["teal_border"], fg="#5eead4", font_size=11)
    lines.append(
        f'  <text x="1072" y="541" text-anchor="end" class="mono" font-size="12" fill="{COLORS["muted"]}">19:22</text>'
    )
    lines.append(
        f'  <rect x="48" y="560" width="1024" height="74" rx="9" fill="{COLORS["subcard"]}" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="586" class="sans" font-size="12.8" fill="{COLORS["text"]}">Добавьте к третьему этапу метрику повторных запросов idempotent_replay_total, чтобы видеть всплески ретраев на графике.</text>'
    )
    lines.append(
        f'  <text x="64" y="614" class="sans" font-size="11.5" fill="{COLORS["muted"]}">Без прочтения этого сообщения (seen_operator_msg_id &gt;= 2) сервер не позволит закрыть финальное ревью или проект.</text>'
    )

    lines.append("</svg>")
    return "\n".join(lines) + "\n"


SHOWCASE_BUILDERS = {
    "mockup-1-projects-overview.svg": build_mockup_1_projects_overview,
    "mockup-2-project-passport.svg": build_mockup_2_project_passport,
    "mockup-3-unified-review-feed.svg": build_mockup_3_unified_review_feed,
}


def render_all() -> dict[str, str]:
    return {name: builder() for name, builder in SHOWCASE_BUILDERS.items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate deterministic SVG UI mockups for Cross-Review docs.")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for generated SVG files (default: docs/assets)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify existing SVG files match generator output without modifying files",
    )
    args = parser.parse_args(argv)

    rendered = render_all()
    out_dir: Path = args.out_dir

    if args.check:
        stale: list[str] = []
        for filename, expected_svg in rendered.items():
            target = out_dir / filename
            if not target.is_file() or target.read_text(encoding="utf-8") != expected_svg:
                stale.append(str(target))
        if stale:
            print(
                "Showcase SVG mockups are missing or out of date (run 'python3 scripts/generate_showcase.py'):\n  "
                + "\n  ".join(stale),
                file=sys.stderr,
            )
            return 1
        print(f"OK: {len(rendered)} showcase SVG mockups are up to date in {out_dir}")
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    for filename, svg_text in rendered.items():
        (out_dir / filename).write_text(svg_text, encoding="utf-8")
    print(f"Generated {len(rendered)} showcase SVG mockups in {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
