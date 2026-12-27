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
    width, height = 1120, 656
    lines = _svg_open(
        width,
        height,
        "Cross-Review UI Mockup 1 — Projects Overview",
        "Dark-theme UI mockup of the Projects screen (/) showing active multi-stage projects, who holds the ball, SSE badges, artifact counters, and checkpoint pause controls.",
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

    # Card 1: Active in-review project with Codex holding the ball
    lines.append(
        f'  <rect x="28" y="118" width="1064" height="264" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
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
        f'  <rect x="48" y="200" width="1024" height="76" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="560" y1="208" x2="560" y2="268" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="220" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Текущий этап и что сделано (Antigravity)</text>'
    )
    lines.append(
        f'  <text x="64" y="241" class="sans" font-size="12.5" fill="{COLORS["text"]}">Готова схема ключей и обработчик идемпотентных списаний.</text>'
    )
    lines.append(
        f'  <text x="64" y="261" class="sans" font-size="12" fill="{COLORS["sub"]}">Выполнено этапов: 2 из 3 (67%) · открыто Ревью № 2</text>'
    )
    lines.append(
        f'  <text x="578" y="220" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Что осталось до цели</text>'
    )
    lines.append(
        f'  <text x="578" y="241" class="sans" font-size="12.5" fill="{COLORS["text"]}">Проверить блокировки SQLite и дописать стресс-тест гонок.</text>'
    )
    lines.append(
        f'  <text x="578" y="261" class="sans" font-size="12" fill="{COLORS["sub"]}">После одобрения автор сам поведёт этап 3 без ручных отчётов.</text>'
    )

    lines.append(
        f'  <rect x="48" y="286" width="1024" height="54" rx="10" fill="{COLORS["deep"]}" stroke="#1b273a" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="305" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Связанные сессии кросс-ревью (2)</text>'
    )
    _pill(
        lines,
        64,
        312,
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
        312,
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
        f'  <text x="48" y="364" class="sans" font-size="12" fill="{COLORS["muted"]}">Обновлено в 19:14 · связанных сессий: 2 · артефакты: 2/3 готово (1 пров.)</text>'
    )
    _pill(
        lines,
        856,
        348,
        88,
        24,
        "⏸ Пауза",
        bg="#141d2c",
        border=COLORS["border"],
        fg=COLORS["sub"],
        font_size=11.5,
    )
    lines.append(
        f'  <text x="958" y="364" class="sans" font-size="12.5" font-weight="600" fill="{COLORS["blue"]}">Открыть проект →</text>'
    )

    # Card 2: Checkpoint-paused project
    lines.append(
        f'  <rect x="28" y="398" width="1064" height="232" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <text x="48" y="430" class="sans" font-size="16" font-weight="700" fill="{COLORS["text_bright"]}">Индексация полнотекстового поиска</text>'
    )
    _pill(
        lines,
        392,
        413,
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
        444,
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
        444,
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
        416,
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
        f'  <rect x="48" y="480" width="1024" height="76" rx="10" fill="{COLORS["subcard"]}" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <line x1="560" y1="488" x2="560" y2="548" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="64" y="500" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Контрольная точка паузы</text>'
    )
    lines.append(
        f'  <text x="64" y="521" class="sans" font-size="12.5" fill="{COLORS["text"]}">Причина: «Ждём окно миграции БД».</text>'
    )
    lines.append(
        f'  <text x="64" y="541" class="sans" font-size="12" fill="{COLORS["sub"]}">Сессия № 1 закрыта, обе модели ждут возобновления на SSE.</text>'
    )
    lines.append(
        f'  <text x="578" y="500" class="sans" font-size="11" font-weight="600" fill="{COLORS["muted"]}">Что осталось после снятия паузы</text>'
    )
    lines.append(
        f'  <text x="578" y="521" class="sans" font-size="12.5" fill="{COLORS["text"]}">Выкатить фоновый пересчёт поискового индекса.</text>'
    )
    lines.append(
        f'  <text x="578" y="541" class="sans" font-size="12" fill="{COLORS["sub"]}">Пройти финальное Ревью № 2 и подтвердить 2 артефакта.</text>'
    )

    lines.append(
        f'  <text x="48" y="606" class="sans" font-size="12" fill="{COLORS["muted"]}">Обновлено в 18:50 · связанных сессий: 1 · артефакты: 1/2 готово (1 пров.)</text>'
    )
    _pill(
        lines,
        818,
        590,
        126,
        24,
        "▶ Продолжить",
        bg=COLORS["amber_bg"],
        border=COLORS["amber_border"],
        fg=COLORS["amber_text"],
        font_size=11.5,
    )
    lines.append(
        f'  <text x="958" y="606" class="sans" font-size="12.5" font-weight="600" fill="{COLORS["blue"]}">Открыть проект →</text>'
    )

    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def build_mockup_2_project_passport() -> str:
    width, height = 1120, 815
    lines = _svg_open(
        width,
        height,
        "Cross-Review UI Mockup 2 — Project Passport, Formal Goal, and Live Artifacts",
        "Dark-theme UI mockup of a project page (/p/bill-v2) showing the formal goal_spec, Done/Remaining progress bar, checkpoint pause button, and expandable verified/ready/in-progress artifacts.",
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

    # Card 2: Formal Goal (`goal_spec`) + Project Roadmap (`Сделано / Осталось`)
    lines.append(
        f'  <rect x="28" y="232" width="1064" height="266" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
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
        f'  <text x="48" y="380" class="sans" font-size="14.5" font-weight="700" fill="{COLORS["text_bright"]}">Карта проекта · Сделано и осталось</text>'
    )
    _pill(
        lines,
        822,
        363,
        250,
        24,
        "Выполнено 2 из 3 (67%) · версия v4",
        bg="#141d2c",
        border=COLORS["border"],
        fg=COLORS["sub"],
    )
    lines.append(
        f'  <rect x="48" y="394" width="1024" height="7" rx="3.5" fill="{COLORS["deep"]}"/>'
    )
    lines.append(
        f'  <rect x="48" y="394" width="686" height="7" rx="3.5" fill="{COLORS["green"]}"/>'
    )

    lines.append(
        f'  <text x="48" y="422" class="sans" font-size="11.5" font-weight="600" fill="{COLORS["muted"]}">Сделано по проекту (2)</text>'
    )
    lines.append(
        f'  <text x="48" y="444" class="sans" font-size="12.2" fill="#8ce99a">✓ Сессия № 1: согласованы goal_spec и 3 целевых артефакта</text>'
    )
    lines.append(
        f'  <text x="48" y="466" class="sans" font-size="12.2" fill="#8ce99a">✓ Этап 2 (Ревью № 2): миграция SQLite и POST /charge</text>'
    )
    lines.append(
        f'  <line x1="560" y1="412" x2="560" y2="482" stroke="{COLORS["border_soft"]}" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="578" y="422" class="sans" font-size="11.5" font-weight="600" fill="{COLORS["muted"]}">Осталось до цели (1)</text>'
    )
    lines.append(
        f'  <text x="578" y="444" class="sans" font-size="12.2" fill="{COLORS["text"]}">→ Этап 3 (Финал № 3): стресс-тест гонок и выкатка сервиса</text>'
    )

    # Card 3: Live Project Artifacts (`Актуальные артефакты проекта (3)`)
    lines.append(
        f'  <rect x="28" y="512" width="1064" height="278" rx="14" fill="{COLORS["card"]}" stroke="{COLORS["border"]}" stroke-width="1.2"/>'
    )
    lines.append(
        f'  <text x="48" y="542" class="sans" font-size="15" font-weight="700" fill="{COLORS["text_bright"]}">Актуальные артефакты проекта (3)</text>'
    )
    _pill(
        lines,
        540,
        524,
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
        524,
        192,
        25,
        "Развернуть все артефакты",
        bg="#162032",
        border=COLORS["border"],
        fg=COLORS["sub"],
    )

    # Artifact 1: Verified (green left accent)
    lines.append(
        f'  <rect x="48" y="560" width="1024" height="52" rx="10" fill="{COLORS["subcard"]}" stroke="#1e2a3d" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="48" y="560" width="4" height="52" rx="2" fill="{COLORS["green"]}"/>'
    )
    lines.append(
        f'  <text x="64" y="582" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Схема и миграция ключей идемпотентности</text>'
    )
    _pill(lines, 404, 567, 122, 20, "idempotency-sql", bg="#141d2c", border="#26354d", fg="#9fb0c7", mono=True, font_size=11)
    _pill(lines, 534, 567, 206, 20, "db/migrations/004_keys.sql", bg="#101d30", border="#1f3d66", fg="#79c0ff", mono=True, font_size=11)
    _pill(lines, 870, 566, 188, 22, "Проверено ревьюером ✓", bg=COLORS["green_bg"], border=COLORS["green_border"], fg="#8ce99a", font_size=11)
    lines.append(
        f'  <text x="64" y="601" class="sans" font-size="12" fill="{COLORS["sub"]}">Уникальный индекс (merchant_id, idempotency_key) с сохранением SHA-256 отпечатка параметров и кода ответа.</text>'
    )

    # Artifact 2: Ready + Expanded Markdown content (teal left accent)
    lines.append(
        f'  <rect x="48" y="622" width="1024" height="102" rx="10" fill="{COLORS["subcard"]}" stroke="#1e2a3d" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="48" y="622" width="4" height="102" rx="2" fill="{COLORS["teal"]}"/>'
    )
    lines.append(
        f'  <text x="64" y="644" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Обработчик идемпотентного POST /charge</text>'
    )
    _pill(lines, 392, 629, 116, 20, "charge-handler", bg="#141d2c", border="#26354d", fg="#9fb0c7", mono=True, font_size=11)
    _pill(lines, 516, 629, 158, 20, "payments/handler.py", bg="#101d30", border="#1f3d66", fg="#79c0ff", mono=True, font_size=11)
    _pill(lines, 898, 628, 160, 22, "Готово к проверке", bg=COLORS["teal_bg"], border=COLORS["teal_border"], fg="#5eead4", font_size=11)
    lines.append(
        f'  <rect x="64" y="656" width="992" height="58" rx="8" fill="{COLORS["deep"]}" stroke="#1b273a" stroke-width="1"/>'
    )
    lines.append(
        f'  <text x="78" y="674" class="sans" font-size="11.5" font-weight="600" fill="#dbe7f5">▾ Читать актуальный артефакт</text>'
    )
    _pill(lines, 890, 661, 154, 20, "Копировать артефакт", bg="#141d2c", border=COLORS["border"], fg=COLORS["sub"], font_size=10.5)
    lines.append(
        f'  <text x="78" y="698" class="mono" font-size="11.5" fill="{COLORS["sub"]}">BEGIN IMMEDIATE -&gt; проверка ключа -&gt; списание один раз -&gt; сохранение квитанции 200/409 (28 тестов OK).</text>'
    )

    # Artifact 3: In progress (blue left accent — blocks premature final completion!)
    lines.append(
        f'  <rect x="48" y="734" width="1024" height="42" rx="10" fill="{COLORS["subcard"]}" stroke="#1e2a3d" stroke-width="1"/>'
    )
    lines.append(
        f'  <rect x="48" y="734" width="4" height="42" rx="2" fill="{COLORS["blue"]}"/>'
    )
    lines.append(
        f'  <text x="64" y="760" class="sans" font-size="13.5" font-weight="700" fill="{COLORS["text_bright"]}">Нагрузочный тест параллельных повторов</text>'
    )
    _pill(lines, 392, 745, 96, 20, "race-tests", bg="#141d2c", border="#26354d", fg="#9fb0c7", mono=True, font_size=11)
    _pill(lines, 496, 745, 194, 20, "tests/test_race_charge.py", bg="#101d30", border="#1f3d66", fg="#79c0ff", mono=True, font_size=11)
    _pill(lines, 964, 744, 94, 22, "В работе", bg=COLORS["blue_bg"], border=COLORS["blue_border"], fg="#9ecbff", font_size=11)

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

    _pill(lines, 28, 142, 238, 28, "Всё общение (3 ревью · 8 зап.)", bg="#1c2940", border=COLORS["blue"], fg=COLORS["text_bright"], font_size=12)
    _pill(lines, 274, 142, 166, 28, "Ревью № 3 (финал) ✓", bg=COLORS["subcard"], border=COLORS["border"], fg=COLORS["sub"], font_size=12)
    _pill(lines, 448, 142, 118, 28, "Ревью № 2 ✓", bg=COLORS["subcard"], border=COLORS["border"], fg=COLORS["sub"], font_size=12)
    _pill(lines, 574, 142, 118, 28, "Ревью № 1 ✓", bg=COLORS["subcard"], border=COLORS["border"], fg=COLORS["sub"], font_size=12)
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
