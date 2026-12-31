"""Telegram live status board, expandable operator questions, and bound reply worker via telegram.sh."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import html
import json
import logging
import os
from pathlib import Path
import re
import shlex
import socket
import subprocess
import threading
import time
from typing import Any, Callable, Mapping

from .store import ReviewStore

LOGGER = logging.getLogger("xreview.telegram")

DEFAULT_TELEGRAM_CONFIG_PATH = "/etc/cross-review/telegram.conf"
DEFAULT_TELEGRAM_BIN = "/usr/local/bin/telegram"
DEFAULT_TELEGRAM_REFRESH_SEC = 60.0
DEFAULT_TELEGRAM_MIN_EDIT_INTERVAL_SEC = 3.0
DEFAULT_TELEGRAM_POLL_TIMEOUT_SEC = 15
MAX_TELEGRAM_HTML_CHARS = 3950

MSGID_LINE_RE = re.compile(r"^msgid\s+(\S+)\s+(\d+)\s*$", re.MULTILINE)
RETRY_AFTER_RE = re.compile(r"retry[_ ]after[:=\s]+(\d+)", re.IGNORECASE)
BOT_ID_FROM_TOKEN_RE = re.compile(r"^([0-9]{3,20}):[A-Za-z0-9_-]{8,}$")
CHAT_ID_TOKEN_RE = re.compile(r"^(?:@[A-Za-z0-9_]{4,}|-?[0-9]{3,25})$")


@dataclass(frozen=True)
class TelegramConfigMeta:
    config_path: Path
    bot_id: str
    configured_chat_id: str


@dataclass(frozen=True)
class CliCallResult:
    returncode: int
    stdout: str
    stderr: str


def parse_telegram_config_file(config_path: str | Path) -> TelegramConfigMeta:
    """Extract non-secret `bot_id` prefix and optional `configured_chat_id` without logging or exposing the token."""
    path = Path(config_path)
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ValueError(f"Telegram config file is not readable: {path}")
    raw = path.read_text(encoding="utf-8", errors="replace")
    token_val = ""
    chat_val = ""

    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()

        m_arr = re.match(r"^CHATS=\((.*)\)\s*(?:#.*)?$", line)
        if m_arr is not None:
            try:
                parts = shlex.split(m_arr.group(1), comments=True)
            except ValueError:
                parts = m_arr.group(1).split()
            if parts:
                chat_val = parts[0].strip()
            continue

        if "=" not in line:
            continue
        key, rhs = line.split("=", 1)
        key = key.strip()
        if key not in ("TELEGRAM_TOKEN", "TOKEN", "TELEGRAM_CHAT"):
            continue
        try:
            tokens = shlex.split(rhs, comments=True)
            val = tokens[0] if tokens else ""
        except ValueError:
            val = rhs.strip().strip("\"'")
        if key in ("TELEGRAM_TOKEN", "TOKEN") and val:
            token_val = val.strip()
        elif key == "TELEGRAM_CHAT" and val:
            first_chat = val.strip().split()
            if first_chat:
                chat_val = first_chat[0]

    m_tok = BOT_ID_FROM_TOKEN_RE.match(token_val)
    if m_tok is None:
        raise ValueError(f"TELEGRAM_TOKEN is missing or malformed in {path}")
    bot_id = m_tok.group(1)
    if chat_val and not CHAT_ID_TOKEN_RE.match(chat_val):
        raise ValueError(f"TELEGRAM_CHAT has invalid format in {path}")
    return TelegramConfigMeta(
        config_path=path,
        bot_id=bot_id,
        configured_chat_id=chat_val,
    )


def discover_unambiguous_chat_from_updates(
    updates: list[Mapping[str, Any]],
) -> tuple[str | None, int, str]:
    """Inspect initial `getUpdates` batch when `TELEGRAM_CHAT` is omitted; return `(chat_id, max_update_id, reason)`."""
    max_upd_id = 0
    human_user_ids: set[int] = set()
    private_chats: list[str] = []
    group_or_channel_chats: list[str] = []
    removed_chats: set[str] = set()

    for upd in updates:
        if not isinstance(upd, Mapping):
            continue
        raw_uid = upd.get("update_id")
        if isinstance(raw_uid, int) and raw_uid > max_upd_id:
            max_upd_id = raw_uid

        mcm = upd.get("my_chat_member")
        if isinstance(mcm, Mapping):
            c_obj = mcm.get("chat")
            f_obj = mcm.get("from")
            ncm = mcm.get("new_chat_member")
            if isinstance(f_obj, Mapping) and not f_obj.get("is_bot") and isinstance(f_obj.get("id"), int):
                human_user_ids.add(int(f_obj["id"]))
            if isinstance(c_obj, Mapping) and c_obj.get("id") is not None and isinstance(ncm, Mapping):
                cid = str(c_obj["id"]).strip()
                ctype = str(c_obj.get("type") or "").lower()
                st = str(ncm.get("status") or "").lower()
                if st in ("left", "kicked"):
                    removed_chats.add(cid)
                elif st in ("administrator", "member"):
                    removed_chats.discard(cid)
                    if ctype == "private":
                        if cid not in private_chats:
                            private_chats.append(cid)
                    else:
                        if cid not in group_or_channel_chats:
                            group_or_channel_chats.append(cid)

        for key in ("message", "channel_post"):
            msg = upd.get(key)
            if not isinstance(msg, Mapping):
                continue
            c_obj = msg.get("chat")
            f_obj = msg.get("from")
            if isinstance(f_obj, Mapping) and not f_obj.get("is_bot") and isinstance(f_obj.get("id"), int):
                human_user_ids.add(int(f_obj["id"]))
            if isinstance(c_obj, Mapping) and c_obj.get("id") is not None:
                cid = str(c_obj["id"]).strip()
                ctype = str(c_obj.get("type") or "").lower()
                if ctype == "private":
                    if isinstance(c_obj.get("id"), int):
                        human_user_ids.add(int(c_obj["id"]))
                    if cid not in private_chats:
                        private_chats.append(cid)
                else:
                    if cid not in group_or_channel_chats:
                        group_or_channel_chats.append(cid)

    active_priv = [c for c in private_chats if c not in removed_chats]
    active_chan = [c for c in group_or_channel_chats if c not in removed_chats]

    if len(human_user_ids) > 1:
        return None, max_upd_id, "multiple_distinct_users_detected"
    if len(active_chan) > 1:
        return None, max_upd_id, "multiple_channels_detected"
    if len(active_chan) == 1:
        return active_chan[0], max_upd_id, "locked_channel"
    if len(active_priv) == 1:
        return active_priv[0], max_upd_id, "locked_private_chat"
    if len(active_priv) > 1:
        return None, max_upd_id, "multiple_private_chats_detected"
    return None, max_upd_id, "no_updates_yet"


def detect_lan_base_url(port: int) -> str:
    if port <= 0:
        return ""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        ip = sock.getsockname()[0]
        if ip and not ip.startswith("127."):
            return f"http://{ip}:{port}"
    except OSError:
        pass
    finally:
        sock.close()
    return ""


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _trim_plain(value: Any, max_chars: int) -> str:
    collapsed = " ".join(str(value or "").strip().split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max(1, max_chars - 1)].rstrip() + "…"


def _trim_multiline(value: Any, max_chars: int) -> str:
    text = str(value or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"


def format_age_ru(since_ts: float | None, now_ts: float) -> str:
    if not since_ts:
        return "только что"
    diff = max(0, int(round(now_ts - float(since_ts))))
    if diff < 45:
        return "только что"
    mins = diff // 60
    if mins < 1:
        mins = 1
    if mins < 60:
        return f"{mins} мин назад"
    hrs = mins // 60
    rem_m = mins % 60
    if hrs < 24:
        return f"{hrs} ч {rem_m} мин назад" if rem_m > 0 else f"{hrs} ч назад"
    days = hrs // 24
    rem_h = hrs % 24
    return f"{days} д {rem_h} ч назад" if rem_h > 0 else f"{days} д назад"


def format_silence_duration_ru(since_ts: float | None, now_ts: float) -> str:
    if not since_ts:
        return "0 мин"
    diff = max(0, int(round(now_ts - float(since_ts))))
    mins = max(1, diff // 60)
    if mins < 60:
        return f"{mins} мин"
    hrs = mins // 60
    rem_m = mins % 60
    return f"{hrs} ч {rem_m} мин" if rem_m > 0 else f"{hrs} ч"


def format_clock_ru(ts: float | None) -> str:
    if not ts:
        return ""
    return datetime.fromtimestamp(float(ts)).strftime("%H:%M")


def _link_html(base_url: str, path: str, label: str | None = None) -> str:
    disp = _esc(label if label is not None else path)
    clean_base = (base_url or "").strip().rstrip("/")
    if not clean_base:
        return f"<code>{disp}</code>"
    href = _esc(f"{clean_base}{path}")
    return f'<a href="{href}">{disp}</a>'


def _holder_client_name(item: Mapping[str, Any], role_key: str | None) -> str:
    if role_key == "author":
        return str(item.get("developer_client") or "Автор")
    if role_key == "reviewer":
        return str(item.get("reviewer_client") or "Ревьюер")
    return "Оператор"


def render_alert_header_html(
    *,
    alert_kind: str,
    base_url: str,
    now_ts: float,
    project: Mapping[str, Any] | None = None,
    room: Mapping[str, Any] | None = None,
    turn: Mapping[str, Any] | None = None,
) -> tuple[str, list[str], str]:
    """Render permanent event header HTML (kept on the message even after live board moves down)."""
    proj_id = (
        str(project.get("project_id"))
        if isinstance(project, Mapping) and project.get("project_id")
        else (str(room.get("project_id")) if isinstance(room, Mapping) and room.get("project_id") else "")
    )
    room_id = str(room.get("room_id")) if isinstance(room, Mapping) and room.get("room_id") else ""
    target_path = f"/p/{proj_id}" if proj_id else (f"/r/{room_id}" if room_id else "/")
    title = _trim_plain(
        (project.get("title") if isinstance(project, Mapping) else None)
        or (room.get("title") if isinstance(room, Mapping) else None)
        or target_path,
        110,
    )
    link_tag = _link_html(base_url, target_path, target_path)

    if alert_kind == "ask_operator":
        t_obj = turn if isinstance(turn, Mapping) else (room.get("latest_turn") if isinstance(room, Mapping) else None)
        ball = str(room.get("ball") or "operator_dev") if isinstance(room, Mapping) else "operator_dev"
        ask_role = "author" if ball == "operator_dev" else "reviewer"
        who_name = (
            str(t_obj.get("client_name") or "")
            if isinstance(t_obj, Mapping) and t_obj.get("client_name")
            else _holder_client_name(room or project or {}, ask_role)
        )
        turn_seq = (
            int(t_obj["seq"])
            if isinstance(t_obj, Mapping) and t_obj.get("seq") is not None
            else (int(room.get("turn_count") or 1) if isinstance(room, Mapping) else 1)
        )
        q_summary = _trim_plain(
            (t_obj.get("summary_primary") if isinstance(t_obj, Mapping) else "") or "Требуется решение оператора.",
            240,
        )
        raw_opts = t_obj.get("options") if isinstance(t_obj, Mapping) else None
        options = [
            _trim_plain(x, 200)
            for x in (raw_opts if isinstance(raw_opts, list) else [])
            if str(x or "").strip()
        ]
        recommendation = _trim_plain(
            (t_obj.get("recommendation") if isinstance(t_obj, Mapping) else "") or "",
            240,
        )
        next_hint = _trim_plain(
            (t_obj.get("summary_next") if isinstance(t_obj, Mapping) else "") or "",
            200,
        )
        raw_details = _trim_multiline(
            (t_obj.get("details") if isinstance(t_obj, Mapping) else "") or "",
            950,
        )

        lines = [
            f"🙋 <b>Нужен твой ответ</b> · {link_tag}",
            f"<b>Задача:</b> {_esc(title)}",
            f"<b>Ждёт:</b> {_esc(who_name)} (ход №{turn_seq})",
            f"<b>Суть:</b> {_esc(q_summary)}",
        ]
        if recommendation:
            lines.append(f"⭐ <b>Рекомендация:</b> {_esc(recommendation)}")
        elif next_hint:
            lines.append(f"<b>Что решить:</b> {_esc(next_hint)}")

        if options:
            lines.append(
                f"↩️ <i>Ответь реплаем (Reply) на это сообщение номером 1–{len(options)} или своим текстом.</i>"
            )
        else:
            lines.append("↩️ <i>Ответь реплаем (Reply) на это сообщение своим решением.</i>")

        expand_parts: list[str] = []
        if options:
            opt_lines = ["<b>Варианты решения:</b>"]
            for idx, opt in enumerate(options, start=1):
                opt_lines.append(f"{idx}) {_esc(opt)}")
            expand_parts.append("\n".join(opt_lines))
        if raw_details:
            expand_parts.append(f"<b>Контекст:</b>\n{_esc(raw_details)}")
        elif next_hint and recommendation:
            expand_parts.append(f"<b>После ответа:</b> {_esc(next_hint)}")
        if expand_parts:
            inner = "\n\n".join(expand_parts)
            lines.append(f"<blockquote expandable>{inner}</blockquote>")
        return "\n".join(lines), options, recommendation

    if alert_kind == "project_completed":
        approved = bool(project and project.get("approved_by_reviewer"))
        comp_sum = _trim_plain(
            (project.get("completion_summary") if isinstance(project, Mapping) else "")
            or (
                room.get("latest_turn", {}).get("summary_primary")
                if isinstance(room, Mapping) and isinstance(room.get("latest_turn"), Mapping)
                else ""
            ),
            260,
        )
        verdict = "одобрено ревьюером" if approved else "закрыто автором"
        lines = [
            f"✅ <b>Проект завершён</b> · {link_tag}",
            f"<b>{_esc(title)}</b> ({_esc(verdict)})",
        ]
        if comp_sum:
            lines.append(f"<b>Итог:</b> {_esc(comp_sum)}")
        return "\n".join(lines), [], ""

    if alert_kind == "room_completed":
        lt = room.get("latest_turn") if isinstance(room, Mapping) else None
        approved_r = bool(isinstance(lt, Mapping) and lt.get("actor") == "reviewer" and lt.get("action") == "done")
        sum_r = _trim_plain(lt.get("summary_primary") if isinstance(lt, Mapping) else "", 240)
        verdict_r = "одобрено ревьюером" if approved_r else "сессия закрыта"
        lines = [
            f"✅ <b>Сессия ревью завершена</b> · {link_tag}",
            f"<b>{_esc(title)}</b> ({_esc(verdict_r)})",
        ]
        if sum_r:
            lines.append(f"<b>Итог:</b> {_esc(sum_r)}")
        return "\n".join(lines), [], ""

    if alert_kind in ("pickup_timeout", "opponent_timeout", "stalled"):
        src = project if isinstance(project, Mapping) else (room or {})
        holder_role = str(src.get("ball_holder") or "")
        if not holder_role and isinstance(room, Mapping):
            holder_role = "reviewer" if room.get("ball") == "reviewer" else "author"
        who_silent = _holder_client_name(room or project or {}, holder_role or "author")
        last_act = (
            src.get("last_activity_at")
            or (room.get("ball_activity_at") if isinstance(room, Mapping) else None)
            or src.get("updated_at")
        )
        silent_for = format_silence_duration_ru(float(last_act) if last_act else None, now_ts)
        if alert_kind == "pickup_timeout":
            head_lbl = "⏳ <b>Задание не подхвачено</b>"
            reason_line = f"Нет подтверждения <code>progress</code> от <b>{_esc(who_silent)}</b> ({silent_for})."
        elif alert_kind == "opponent_timeout":
            head_lbl = "⚠️ <b>Тайм-аут ожидания ответа</b>"
            reason_line = f"Молчит <b>{_esc(who_silent)}</b> уже {silent_for}."
        else:
            head_lbl = "🥶 <b>Задача замерла без движения</b>"
            reason_line = f"Мяч у <b>{_esc(who_silent)}</b> · нет движения {silent_for} (с {format_clock_ru(float(last_act)) if last_act else '—'})."
        return (
            "\n".join(
                [
                    f"{head_lbl} · {link_tag}",
                    f"<b>{_esc(title)}</b>",
                    reason_line,
                ]
            ),
            [],
            "",
        )

    return f"📡 <b>Живое табло Cross-Review</b>", [], ""


def _describe_task_line(
    item: Mapping[str, Any],
    *,
    is_project: bool,
    base_url: str,
    now_ts: float,
    compact: bool = False,
) -> tuple[int, str]:
    act = str(item.get("activity_state") or "working")
    holder = str(item.get("ball_holder") or "author")
    ar = item.get("active_room") if is_project and isinstance(item.get("active_room"), Mapping) else None
    who = _holder_client_name(ar or item, holder)
    last_act = float(item.get("last_activity_at") or item.get("updated_at") or now_ts)
    path = f"/p/{item['project_id']}" if is_project else f"/r/{item['room_id']}"
    title_str = _trim_plain(item.get("title") or path, 56 if compact else 72)
    title_link = _link_html(base_url, path, title_str)

    sse_a = "✓" if item.get("cli_author_connected") else "✕"
    sse_r = "✓" if item.get("cli_reviewer_connected") else "✕"

    if act == "waiting_operator":
        prio = 0
        icon = "🙋"
        ask_who = _holder_client_name(
            ar or item,
            "author" if (ar or item).get("ball") == "operator_dev" else "reviewer",
        )
        state_txt = f"ждёт твоего ответа ({_esc(ask_who)}) · {format_silence_duration_ru(last_act, now_ts)}"
    elif act == "stalled":
        prio = 1
        icon = "🥶"
        state_txt = f"замерло {format_silence_duration_ru(last_act, now_ts)} · мяч у {_esc(who)}"
    elif act == "working":
        prio = 2
        icon = "🟢"
        phase_lbl = (
            "в разработке у "
            if (is_project and ar is None)
            else "в работе у "
        )
        state_txt = f"{phase_lbl}{_esc(who)} · движение {format_age_ru(last_act, now_ts)}"
    elif act == "waiting_operator_pickup":
        prio = 3
        icon = "🟡"
        state_txt = f"ответ дан → ждём {_esc(who)} · {format_age_ru(last_act, now_ts)}"
    elif act == "waiting_pickup":
        prio = 3
        icon = "🟡"
        state_txt = f"ждём подхвата {_esc(who)} · {format_age_ru(last_act, now_ts)}"
    elif act == "listening_idle":
        prio = 4
        icon = "🟡"
        dev_n = _holder_client_name(item, "author")
        state_txt = f"ждёт события на listen ({_esc(dev_n)})"
    else:
        prio = 5
        icon = "⏸"
        state_txt = f"на паузе · с {format_clock_ru(last_act)}"

    line1 = f"{icon} {title_link} — {state_txt}"
    if compact:
        return prio, line1

    meta_parts: list[str] = []
    if is_project:
        rm = item.get("roadmap_summary")
        if isinstance(rm, Mapping) and int(rm.get("outcomes_total") or 0) > 0:
            o_done = int(rm.get("outcomes_done") or 0)
            o_tot = int(rm.get("outcomes_total") or 0)
            s_done = int(rm.get("steps_done") or 0)
            s_act = int(rm.get("steps_active") or rm.get("steps_total") or 0)
            meta_parts.append(f"вехи {o_done}/{o_tot} · шаги {s_done}/{s_act}")
        else:
            d_cnt = len(item.get("done_items") or [])
            r_cnt = len(item.get("remaining_items") or [])
            if d_cnt or r_cnt:
                meta_parts.append(f"этапы {d_cnt}/{d_cnt + r_cnt}")
        if ar is not None:
            r_num = ar.get("review_number") or item.get("review_count") or 1
            meta_parts.append(f"ревью №{r_num}")
    else:
        tc = int(item.get("turn_count") or 0)
        if tc > 0:
            meta_parts.append(f"ход №{tc}")

    meta_parts.append(f"SSE А{sse_a} Р{sse_r}")
    sub = _trim_plain(
        (ar.get("subtask") if ar is not None else None)
        or item.get("subtask")
        or item.get("current_stage")
        or "",
        68,
    )
    if sub:
        meta_parts.append(f"<i>{_esc(sub)}</i>")
    line2 = "   └ " + " · ".join(meta_parts)
    return prio, f"{line1}\n{line2}"


def render_live_board_section_html(
    *,
    projects: list[dict[str, Any]],
    rooms: list[dict[str, Any]],
    base_url: str,
    now_ts: float,
    max_budget_chars: int,
    include_clock_footer: bool = True,
) -> tuple[str, str]:
    """Render live dashboard section + semantic hash (excluding wall-clock second when idle)."""
    active_projs = [p for p in projects if p.get("status") != "completed"]
    standalone_rooms = [r for r in rooms if not r.get("project_id")]
    active_rooms = [r for r in standalone_rooms if r.get("ball") != "done"]

    all_active: list[tuple[bool, dict[str, Any]]] = [(True, p) for p in active_projs] + [
        (False, r) for r in active_rooms
    ]

    counts = {
        "working": 0,
        "waiting": 0,
        "ask": 0,
        "stalled": 0,
        "paused": 0,
    }
    latest_move_ts: float | None = None
    for _, obj in all_active:
        st = str(obj.get("activity_state") or "working")
        ts = float(obj.get("last_activity_at") or obj.get("updated_at") or 0.0)
        if ts > 0 and (latest_move_ts is None or ts > latest_move_ts):
            latest_move_ts = ts
        if st == "working":
            counts["working"] += 1
        elif st == "waiting_operator":
            counts["ask"] += 1
        elif st == "stalled":
            counts["stalled"] += 1
        elif st == "paused":
            counts["paused"] += 1
        else:
            counts["waiting"] += 1

    if not all_active:
        done_ts: list[float] = [
            float(p.get("completed_at") or p.get("updated_at") or 0.0)
            for p in projects
            if p.get("status") == "completed"
        ] + [
            float(r.get("ball_updated_at") or r.get("updated_at") or 0.0)
            for r in standalone_rooms
            if r.get("ball") == "done"
        ]
        last_done = max(done_ts) if done_ts else None
        done_note = (
            f" · последнее завершение {format_age_ru(last_done, now_ts)} ({format_clock_ru(last_done)})"
            if last_done
            else ""
        )
        body = f"━━━━━━━━━━━━━━\n✨ <b>Активных задач сейчас нет</b>{done_note}"
        sem_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if include_clock_footer:
            clock_str = datetime.fromtimestamp(now_ts).strftime("%H:%M:%S")
            body += f"\n🕒 <i>Обновлено: {clock_str}</i>"
        return body, sem_hash

    move_age = format_age_ru(latest_move_ts, now_ts)
    move_clk = format_clock_ru(latest_move_ts)
    clk_part = f" ({move_clk})" if move_clk else ""

    if counts["working"] == 0 and counts["waiting"] == 0 and counts["stalled"] > 0 and counts["ask"] == 0:
        silence_dur = format_silence_duration_ru(latest_move_ts, now_ts)
        pulse_line = f"🥶 <b>Всё замерло:</b> нет движения {silence_dur}{clk_part} · замерло: {counts['stalled']}"
    elif counts["working"] == 0 and counts["waiting"] == 0 and counts["ask"] > 0:
        pulse_line = (
            f"🙋 <b>Ожидание твоего решения:</b> последнее движение {move_age}{clk_part}"
            f" · ждут ответа: {counts['ask']}"
        )
        if counts["stalled"] > 0:
            pulse_line += f" · 🥶 замерло: {counts['stalled']}"
    elif counts["working"] == 0 and counts["waiting"] == 0 and counts["paused"] > 0:
        pulse_line = f"⏸ <b>Все активные проекты на паузе</b> ({counts['paused']}) · движение {move_age}{clk_part}"
    else:
        parts_p = [f"движение {move_age}{clk_part}"]
        if counts["working"] > 0:
            parts_p.append(f"в работе: {counts['working']}")
        if counts["waiting"] > 0:
            parts_p.append(f"ждут подхвата: {counts['waiting']}")
        if counts["ask"] > 0:
            parts_p.append(f"🙋 вопрос: {counts['ask']}")
        if counts["stalled"] > 0:
            parts_p.append(f"🥶 замерло: {counts['stalled']}")
        if counts["paused"] > 0:
            parts_p.append(f"⏸ пауза: {counts['paused']}")
        pulse_line = "🟢 <b>Пульс:</b> " + " · ".join(parts_p)

    decorated_full: list[tuple[int, float, bool, dict[str, Any], str]] = []
    for is_p, obj in all_active:
        prio, rendered_item = _describe_task_line(
            obj,
            is_project=is_p,
            base_url=base_url,
            now_ts=now_ts,
            compact=False,
        )
        ts_sort = float(obj.get("last_activity_at") or obj.get("updated_at") or 0.0)
        decorated_full.append((prio, -ts_sort, is_p, obj, rendered_item))
    decorated_full.sort(key=lambda x: (x[0], x[1]))

    footer_line = (
        f"\n🕒 <i>Табло обновлено: {datetime.fromtimestamp(now_ts).strftime('%H:%M:%S')}</i>"
        if include_clock_footer
        else ""
    )
    prefix = f"━━━━━━━━━━━━━━\n{pulse_line}\n\n<b>Активные задачи ({len(decorated_full)}):</b>\n"

    primary_limit = 5
    primary_lines = [entry[4] for entry in decorated_full[:primary_limit]]
    rest_entries = decorated_full[primary_limit:]

    def _assemble(prim: list[str], sec: list[str], omitted: int) -> str:
        body_out = prefix + "\n".join(prim)
        if sec:
            sec_block = "\n".join(sec)
            if omitted > 0:
                sec_block += f"\n…и ещё {omitted} задач в веб-панели"
            body_out += f"\n<blockquote expandable>{sec_block}</blockquote>"
        elif omitted > 0:
            body_out += f"\n<i>…и ещё {omitted} задач в веб-панели</i>"
        return body_out

    sec_lines = [
        _describe_task_line(e[3], is_project=e[2], base_url=base_url, now_ts=now_ts, compact=True)[1]
        for e in rest_entries
    ]
    candidate = _assemble(primary_lines, sec_lines, 0)
    if len(candidate) + len(footer_line) > max_budget_chars:
        # Compact primary items too and trim secondary overflow cleanly to fit budget.
        primary_lines = [
            _describe_task_line(e[3], is_project=e[2], base_url=base_url, now_ts=now_ts, compact=True)[1]
            for e in decorated_full[:primary_limit]
        ]
        kept_sec: list[str] = []
        for idx_s, s_line in enumerate(sec_lines):
            rem_after = len(sec_lines) - (idx_s + 1)
            test_out = _assemble(primary_lines, kept_sec + [s_line], rem_after)
            if len(test_out) + len(footer_line) <= max_budget_chars:
                kept_sec.append(s_line)
            else:
                break
        omitted_sec = len(sec_lines) - len(kept_sec)
        candidate = _assemble(primary_lines, kept_sec, omitted_sec)
        while len(candidate) + len(footer_line) > max_budget_chars and len(primary_lines) > 1:
            primary_lines.pop()
            omitted_all = len(decorated_full) - len(primary_lines)
            candidate = _assemble(primary_lines, [], omitted_all)

    sem_hash = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    return candidate + footer_line, sem_hash


def compose_full_telegram_html(
    *,
    header_html: str,
    projects: list[dict[str, Any]],
    rooms: list[dict[str, Any]],
    base_url: str,
    now_ts: float,
) -> tuple[str, str]:
    budget = max(600, MAX_TELEGRAM_HTML_CHARS - len(header_html) - 4)
    board_html, sem_board_hash = render_live_board_section_html(
        projects=projects,
        rooms=rooms,
        base_url=base_url,
        now_ts=now_ts,
        max_budget_chars=budget,
        include_clock_footer=True,
    )
    full_html = f"{header_html}\n\n{board_html}"
    combined_sem_hash = hashlib.sha256(
        f"{header_html}\n---\n{sem_board_hash}".encode("utf-8")
    ).hexdigest()
    return full_html, combined_sem_hash


def compose_finalized_old_message_html(header_html: str) -> str:
    clean_head = (header_html or "📡 <b>Cross-Review</b>").strip()
    footer = "━━━━━━━━━━━━━━\n⤵ <i>Живой статус переехал в новое сообщение ниже.</i>"
    if len(clean_head) + len(footer) + 2 > MAX_TELEGRAM_HTML_CHARS:
        clean_head = clean_head[: MAX_TELEGRAM_HTML_CHARS - len(footer) - 10].rstrip() + "…"
    return f"{clean_head}\n\n{footer}"


def _is_message_gone_error(stderr_text: str) -> bool:
    low = (stderr_text or "").lower()
    return any(
        needle in low
        for needle in (
            "message to edit not found",
            "message can't be edited",
            "message_id_invalid",
            "message identifier is not specified",
        )
    )


def _extract_retry_after_sec(stderr_text: str) -> float:
    m = RETRY_AFTER_RE.search(stderr_text or "")
    if m is not None:
        return float(max(1, int(m.group(1))))
    return 0.0


def classify_telegram_alert_event(event: Mapping[str, Any]) -> str | None:
    ev_type = str(event.get("event_type") or "")
    room = event.get("room")
    if ev_type == "turn_ask_operator":
        return "ask_operator"
    if ev_type in ("room_created", "review_started", "project_created") and isinstance(room, Mapping):
        if room.get("ball") in ("operator_dev", "operator_rev"):
            return "ask_operator"
    if ev_type in ("project_approved", "project_closed_by_author"):
        return "project_completed"
    if ev_type == "turn_done" and not event.get("project_id"):
        if not (isinstance(room, Mapping) and room.get("project_id")):
            return "room_completed"
    if ev_type == "pickup_timeout":
        return "pickup_timeout"
    if ev_type == "opponent_timeout":
        return "opponent_timeout"
    return None


class TelegramStatusWorker:
    """Two-thread Telegram worker (non-blocking outbound board + offset-safe inbound replies via telegram.sh)."""

    def __init__(
        self,
        store: ReviewStore,
        *,
        config_path: str | Path = DEFAULT_TELEGRAM_CONFIG_PATH,
        telegram_bin: str | Path = DEFAULT_TELEGRAM_BIN,
        avatar_path: str | Path | None = None,
        base_url_provider: Callable[[], str] | None = None,
        refresh_interval_sec: float = DEFAULT_TELEGRAM_REFRESH_SEC,
        min_edit_interval_sec: float = DEFAULT_TELEGRAM_MIN_EDIT_INTERVAL_SEC,
        poll_timeout_sec: int = DEFAULT_TELEGRAM_POLL_TIMEOUT_SEC,
        cli_runner: Callable[[list[str], str | None, float], CliCallResult] | None = None,
    ) -> None:
        self.store = store
        self.config_path = Path(config_path)
        self.telegram_bin = Path(telegram_bin)
        self.avatar_path = Path(avatar_path) if avatar_path is not None else None
        self._base_url_provider = base_url_provider or (lambda: store.public_base_url)
        self.refresh_interval_sec = max(0.05, float(refresh_interval_sec))
        self.min_edit_interval_sec = max(0.0, float(min_edit_interval_sec))
        self.poll_timeout_sec = max(0, int(poll_timeout_sec))
        self._cli_runner = cli_runner or self._default_cli_runner

        self._stop = threading.Event()
        self._force_fresh_board = threading.Event()
        self._out_lock = threading.Lock()
        self._out_cond = threading.Condition(self._out_lock)
        self._poll_lock = threading.Lock()
        self._wake_gen = 0
        self._outbound_backoff_until = 0.0
        self._outbound_failures = 0
        self._debounce_retry_until = 0.0
        self._avatar_retry_after = 0.0
        self._has_locked_chat = False

        self._outbound_thread: threading.Thread | None = None
        self._inbound_thread: threading.Thread | None = None
        self.store.register_event_wake_callback(self.wake)

    @staticmethod
    def _default_cli_runner(
        cmd: list[str],
        stdin_text: str | None,
        timeout_sec: float,
    ) -> CliCallResult:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout_sec,
            check=False,
        )
        return CliCallResult(
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )

    def _is_cli_ready(self) -> bool:
        if self._cli_runner is not self._default_cli_runner:
            return self.config_path.is_file()
        return (
            self.config_path.is_file()
            and os.access(self.config_path, os.R_OK)
            and self.telegram_bin.is_file()
            and os.access(self.telegram_bin, os.X_OK)
        )

    def wake(self) -> None:
        with self._out_cond:
            self._wake_gen += 1
            self._out_cond.notify_all()

    def start(self) -> None:
        with self._out_cond:
            if self._stop.is_set():
                return
            if self._outbound_thread is None or not self._outbound_thread.is_alive():
                self._outbound_thread = threading.Thread(
                    target=self._outbound_loop,
                    name="xreview-telegram-outbound",
                    daemon=True,
                )
                self._outbound_thread.start()
            if self._inbound_thread is None or not self._inbound_thread.is_alive():
                self._inbound_thread = threading.Thread(
                    target=self._inbound_loop,
                    name="xreview-telegram-inbound",
                    daemon=True,
                )
                self._inbound_thread.start()

    def stop(self, timeout_sec: float = 3.0) -> None:
        self._stop.set()
        self.wake()
        for th in (self._outbound_thread, self._inbound_thread):
            if th is not None and th.is_alive():
                th.join(timeout=timeout_sec)

    def _resolve_ready_bot_and_chat(self) -> tuple[TelegramConfigMeta, dict[str, Any]] | None:
        if not self._is_cli_ready():
            return None
        try:
            meta = parse_telegram_config_file(self.config_path)
        except ValueError as exc:
            LOGGER.warning("telegram_config_invalid error=%s", exc)
            return None

        state = self.store.get_or_init_telegram_bot_state(
            meta.bot_id,
            configured_chat_id=meta.configured_chat_id,
        )
        if state["chat_id"]:
            self._has_locked_chat = True
            return meta, state

        # Auto-discover and lock single owner chat when TELEGRAM_CHAT is omitted in telegram.conf.
        # Serialize getUpdates calls under _poll_lock so outbound and inbound threads never collide.
        with self._poll_lock:
            state = self.store.get_or_init_telegram_bot_state(
                meta.bot_id,
                configured_chat_id=meta.configured_chat_id,
            )
            if state["chat_id"]:
                self._has_locked_chat = True
                return meta, state
            res = self._cli_runner(
                [str(self.telegram_bin), "-g", str(self.config_path), "-u"],
                None,
                25.0,
            )
            if res.returncode != 0:
                LOGGER.warning("telegram_autodiscover_failed stderr=%s", res.stderr.strip()[:200])
                return None
            try:
                parsed = json.loads(res.stdout)
                updates = parsed.get("result") if isinstance(parsed, dict) else []
            except Exception:
                return None
            if not isinstance(updates, list):
                return None
            chosen_chat, max_uid, reason = discover_unambiguous_chat_from_updates(updates)
            if not chosen_chat:
                if reason not in ("no_updates_yet",):
                    LOGGER.warning(
                        "telegram_autodiscover_ambiguous reason=%s hint='set TELEGRAM_CHAT in %s'",
                        reason,
                        self.config_path,
                    )
                return None
            locked = self.store.lock_telegram_discovered_chat(
                meta.bot_id,
                chosen_chat,
                initial_next_update_id=max_uid + 1 if max_uid > 0 else 0,
            )
        if not locked["chat_id"]:
            return None
        self._has_locked_chat = True
        LOGGER.info("telegram_chat_locked bot_id=%s chat_id=%s reason=%s", meta.bot_id, locked["chat_id"], reason)
        return meta, locked

    def _maybe_sync_avatar(self, meta: TelegramConfigMeta, state: Mapping[str, Any]) -> None:
        if self.avatar_path is None or not self.avatar_path.is_file():
            return
        try:
            av_sha = hashlib.sha256(self.avatar_path.read_bytes()).hexdigest()
        except OSError:
            return
        chat_id = str(state.get("chat_id") or "")
        wants_chat_photo = chat_id.startswith("-") or chat_id.startswith("@")
        target_sig = f"{av_sha}:bot+chat:{chat_id}" if wants_chat_photo else f"{av_sha}:bot"
        cur_sig = str(state.get("avatar_hash") or "")
        if cur_sig == target_sig or cur_sig == av_sha:
            return
        if time.monotonic() < self._avatar_retry_after:
            return

        bot_already_done = cur_sig.startswith(f"{av_sha}:bot")
        bot_ok = bot_already_done
        if not bot_already_done:
            bot_res = self._cli_runner(
                [str(self.telegram_bin), "-g", str(self.config_path), "-A", str(self.avatar_path)],
                None,
                30.0,
            )
            bot_ok = bot_res.returncode == 0

        chat_ok = False
        if wants_chat_photo:
            ch_res = self._cli_runner(
                [
                    str(self.telegram_bin),
                    "-g",
                    str(self.config_path),
                    "-c",
                    chat_id,
                    "-A",
                    str(self.avatar_path),
                ],
                None,
                30.0,
            )
            chat_ok = ch_res.returncode == 0
            if not chat_ok:
                LOGGER.info(
                    "telegram_channel_avatar_skipped chat_id=%s reason=%s",
                    chat_id,
                    ch_res.stderr.strip()[:160],
                )

        if wants_chat_photo and bot_ok and chat_ok:
            self._avatar_retry_after = 0.0
            self.store.record_telegram_avatar_hash(meta.bot_id, target_sig)
            LOGGER.info("telegram_avatar_synced bot_id=%s bot_ok=True chat_ok=True", meta.bot_id)
        elif not wants_chat_photo and bot_ok:
            self._avatar_retry_after = 0.0
            self.store.record_telegram_avatar_hash(meta.bot_id, target_sig)
            LOGGER.info("telegram_avatar_synced bot_id=%s bot_ok=True chat_ok=False", meta.bot_id)
        else:
            if bot_ok and not bot_already_done:
                self.store.record_telegram_avatar_hash(meta.bot_id, f"{av_sha}:bot")
            elif wants_chat_photo and chat_ok:
                self.store.record_telegram_avatar_hash(meta.bot_id, f"{av_sha}:chat:{chat_id}")
            self._avatar_retry_after = time.monotonic() + 300.0

    def _send_new_html_message(
        self,
        chat_id: str,
        html_body: str,
        *,
        silent: bool = False,
    ) -> tuple[int | None, CliCallResult]:
        cmd = [
            str(self.telegram_bin),
            "-g",
            str(self.config_path),
            "-c",
            str(chat_id),
            "-I",
            "-H",
            "-D",
        ]
        if silent:
            cmd.append("-N")
        cmd.append("-")
        res = self._cli_runner(cmd, html_body, 30.0)
        if res.returncode != 0:
            return None, res
        m = MSGID_LINE_RE.search(res.stdout)
        if m is None:
            return None, CliCallResult(1, res.stdout, "missing msgid in telegram output")
        return int(m.group(2)), res

    def _edit_html_message(
        self,
        chat_id: str,
        message_id: int,
        html_body: str,
    ) -> CliCallResult:
        cmd = [
            str(self.telegram_bin),
            "-g",
            str(self.config_path),
            "-e",
            f"{chat_id}:{int(message_id)}",
            "-I",
            "-H",
            "-D",
            "-",
        ]
        return self._cli_runner(cmd, html_body, 30.0)

    def _finalize_previous_board_if_needed(
        self,
        meta: TelegramConfigMeta,
        chat_id: str,
        pending_prev_id: int | None,
    ) -> None:
        if pending_prev_id is None:
            return
        prev_target = self.store.get_telegram_message_target(meta.bot_id, chat_id, pending_prev_id)
        prev_header = (
            prev_target["header_html"]
            if prev_target is not None and prev_target.get("header_html")
            else "📡 <b>Cross-Review</b>"
        )
        final_html = compose_finalized_old_message_html(prev_header)
        res = self._edit_html_message(chat_id, pending_prev_id, final_html)
        if res.returncode == 0 or _is_message_gone_error(res.stderr):
            self.store.clear_telegram_pending_finalize(meta.bot_id, pending_prev_id)

    def _record_outbound_failure(self, stderr_text: str) -> None:
        self._outbound_failures += 1
        ra = _extract_retry_after_sec(stderr_text)
        backoff = min(60.0, 2.0 ** min(5, self._outbound_failures - 1))
        self._outbound_backoff_until = time.monotonic() + max(ra, backoff)

    def _clear_outbound_failure(self) -> None:
        self._outbound_failures = 0
        self._outbound_backoff_until = 0.0

    def run_outbound_step(self, *, ignore_debounce: bool = False) -> bool:
        """Execute one outbound synchronization pass; returns True if an API send/edit succeeded."""
        if not ignore_debounce and time.monotonic() < self._outbound_backoff_until:
            return False

        resolved = self._resolve_ready_bot_and_chat()
        if resolved is None:
            return False
        meta, state = resolved
        chat_id = str(state["chat_id"])
        self._maybe_sync_avatar(meta, state)

        # Retry any pending old-board footer finalization left over from an earlier send.
        if state.get("pending_finalize_message_id") is not None:
            self._finalize_previous_board_if_needed(
                meta,
                chat_id,
                int(state["pending_finalize_message_id"]),
            )
            state = self.store.get_or_init_telegram_bot_state(
                meta.bot_id, configured_chat_id=meta.configured_chat_id
            )

        base_url = (self._base_url_provider() or "").strip()
        snap_seq, rooms, projects = self.store.list_dashboard_snapshot()
        now_ts = self.store._clock()
        proj_by_id = {str(p["project_id"]): p for p in projects}
        room_by_id = {str(r["room_id"]): r for r in rooms}

        did_work = False
        events = self.store.list_telegram_events_since(state["last_event_seq"], limit=64)
        highest_non_alert_seq = int(state["last_event_seq"])

        for ev in events:
            ev_seq = int(ev["event_seq"])
            alert_kind = classify_telegram_alert_event(ev)
            if alert_kind is None:
                highest_non_alert_seq = max(highest_non_alert_seq, ev_seq)
                continue

            ev_pid = str(ev["project_id"]) if ev.get("project_id") else None
            ev_rid = str(ev["room_id"]) if ev.get("room_id") else None
            proj_ctx = (
                proj_by_id.get(ev_pid)
                if ev_pid and ev_pid in proj_by_id
                else (ev.get("project") if isinstance(ev.get("project"), dict) else None)
            )
            room_ctx = (
                room_by_id.get(ev_rid)
                if ev_rid and ev_rid in room_by_id
                else (ev.get("room") if isinstance(ev.get("room"), dict) else None)
            )
            turn_ctx = ev.get("turn") if isinstance(ev.get("turn"), dict) else None

            header_html, q_opts, q_rec = render_alert_header_html(
                alert_kind=alert_kind,
                base_url=base_url,
                now_ts=now_ts,
                project=proj_ctx,
                room=room_ctx,
                turn=turn_ctx,
            )
            full_html, sem_hash = compose_full_telegram_html(
                header_html=header_html,
                projects=projects,
                rooms=rooms,
                base_url=base_url,
                now_ts=now_ts,
            )
            sent_mid, send_res = self._send_new_html_message(chat_id, full_html)
            if sent_mid is None:
                LOGGER.warning(
                    "telegram_alert_send_failed event_seq=%d kind=%s stderr=%s",
                    ev_seq,
                    alert_kind,
                    send_res.stderr.strip()[:200],
                )
                self._record_outbound_failure(send_res.stderr)
                return did_work

            self._clear_outbound_failure()
            ask_seq: int | None = None
            ask_role: str | None = None
            target_kind = "alert"
            if alert_kind == "ask_operator":
                target_kind = "ask_operator"
                ask_seq = (
                    int(turn_ctx["seq"])
                    if turn_ctx is not None and turn_ctx.get("seq") is not None
                    else (int(room_ctx.get("turn_count") or 1) if room_ctx else 1)
                )
                ev_ball = (
                    str((ev.get("room") or {}).get("ball") or (room_ctx or {}).get("ball") or "operator_dev")
                )
                ask_role = "author" if ev_ball == "operator_dev" else "reviewer"

            state = self.store.record_telegram_sent_message(
                bot_id=meta.bot_id,
                chat_id=chat_id,
                message_id=sent_mid,
                target_kind=target_kind,
                rendered_hash=sem_hash,
                last_event_seq=ev_seq,
                header_html=header_html,
                project_id=ev_pid,
                room_id=ev_rid,
                ask_turn_seq=ask_seq,
                ask_role=ask_role,
                options=q_opts,
                recommendation=q_rec,
                make_active_board=True,
            )
            self._finalize_previous_board_if_needed(
                meta,
                chat_id,
                state.get("pending_finalize_message_id"),
            )
            highest_non_alert_seq = max(highest_non_alert_seq, ev_seq)
            did_work = True

        # Ensure any currently-open unanswered ask_operator question has a bound reply card in this chat
        # (covers questions asked before initial bot setup or before channel migration without replaying old history).
        for is_p, obj in [(True, p) for p in projects if p.get("status") != "completed"] + [
            (False, r) for r in rooms if not r.get("project_id") and r.get("ball") != "done"
        ]:
            q_room = (
                obj.get("active_room")
                if is_p and isinstance(obj.get("active_room"), dict)
                else (None if is_p else obj)
            )
            if not isinstance(q_room, dict):
                continue
            q_ball = str(q_room.get("ball") or "")
            if q_ball not in ("operator_dev", "operator_rev") or q_room.get("operator_answered"):
                continue
            q_rid = str(q_room["room_id"])
            q_seq = int(q_room.get("turn_count") or 1)
            q_role = "author" if q_ball == "operator_dev" else "reviewer"
            if self.store.has_telegram_question_target(
                meta.bot_id,
                chat_id,
                q_rid,
                q_seq,
                q_role,
            ):
                continue
            full_q_room = self.store.get_room(q_rid)
            q_turn = (
                full_q_room.get("latest_turn")
                if isinstance(full_q_room.get("latest_turn"), dict)
                else None
            )
            header_html, q_opts, q_rec = render_alert_header_html(
                alert_kind="ask_operator",
                base_url=base_url,
                now_ts=now_ts,
                project=obj if is_p else None,
                room=full_q_room,
                turn=q_turn,
            )
            full_html, sem_hash = compose_full_telegram_html(
                header_html=header_html,
                projects=projects,
                rooms=rooms,
                base_url=base_url,
                now_ts=now_ts,
            )
            sent_mid, send_res = self._send_new_html_message(chat_id, full_html)
            if sent_mid is None:
                self._record_outbound_failure(send_res.stderr)
                return did_work
            self._clear_outbound_failure()
            eff_seq = max(snap_seq, highest_non_alert_seq)
            state = self.store.record_telegram_sent_message(
                bot_id=meta.bot_id,
                chat_id=chat_id,
                message_id=sent_mid,
                target_kind="ask_operator",
                rendered_hash=sem_hash,
                last_event_seq=eff_seq,
                header_html=header_html,
                project_id=str(obj["project_id"]) if is_p else None,
                room_id=q_rid,
                ask_turn_seq=q_seq,
                ask_role=q_role,
                options=q_opts,
                recommendation=q_rec,
                make_active_board=True,
            )
            self._finalize_previous_board_if_needed(
                meta,
                chat_id,
                state.get("pending_finalize_message_id"),
            )
            did_work = True

        # Scan active projects & standalone rooms for newly crossed stall episodes (at most 1 alert per episode).
        for is_p, obj in [(True, p) for p in projects if p.get("status") != "completed"] + [
            (False, r) for r in rooms if not r.get("project_id") and r.get("ball") != "done"
        ]:
            if obj.get("activity_state") != "stalled":
                continue
            # Skip duplicate alert if room already fired a formal pickup_timeout / opponent_timeout event.
            chk_room = obj.get("active_room") if is_p and isinstance(obj.get("active_room"), dict) else (None if is_p else obj)
            if isinstance(chk_room, dict) and chk_room.get("opponent_timed_out"):
                continue
            ep_anchor = obj.get("silence_episode_anchor")
            if ep_anchor is None:
                continue
            t_key = f"p:{obj['project_id']}" if is_p else f"r:{obj['room_id']}"
            if self.store.is_telegram_stall_episode_alerted(meta.bot_id, t_key, float(ep_anchor)):
                continue

            header_html, _, _ = render_alert_header_html(
                alert_kind="stalled",
                base_url=base_url,
                now_ts=now_ts,
                project=obj if is_p else None,
                room=chk_room if isinstance(chk_room, dict) else (None if is_p else obj),
            )
            full_html, sem_hash = compose_full_telegram_html(
                header_html=header_html,
                projects=projects,
                rooms=rooms,
                base_url=base_url,
                now_ts=now_ts,
            )
            sent_mid, send_res = self._send_new_html_message(chat_id, full_html)
            if sent_mid is None:
                LOGGER.warning(
                    "telegram_stall_send_failed target=%s stderr=%s",
                    t_key,
                    send_res.stderr.strip()[:200],
                )
                self._record_outbound_failure(send_res.stderr)
                return did_work

            self._clear_outbound_failure()
            eff_seq = max(snap_seq, highest_non_alert_seq)
            state = self.store.record_telegram_sent_message(
                bot_id=meta.bot_id,
                chat_id=chat_id,
                message_id=sent_mid,
                target_kind="alert",
                rendered_hash=sem_hash,
                last_event_seq=eff_seq,
                header_html=header_html,
                project_id=str(obj["project_id"]) if is_p else None,
                room_id=str(obj["room_id"]) if not is_p else (str(chk_room["room_id"]) if isinstance(chk_room, dict) else None),
                stall_episode=(t_key, float(ep_anchor)),
                make_active_board=True,
            )
            self._finalize_previous_board_if_needed(
                meta,
                chat_id,
                state.get("pending_finalize_message_id"),
            )
            did_work = True

        force_fresh = self._force_fresh_board.is_set()
        if force_fresh:
            self._force_fresh_board.clear()
        if (force_fresh or state.get("active_message_id") is None) and not did_work:
            header_html, _, _ = render_alert_header_html(
                alert_kind="status",
                base_url=base_url,
                now_ts=now_ts,
            )
            full_html, sem_hash = compose_full_telegram_html(
                header_html=header_html,
                projects=projects,
                rooms=rooms,
                base_url=base_url,
                now_ts=now_ts,
            )
            sent_mid, send_res = self._send_new_html_message(
                chat_id,
                full_html,
                silent=not force_fresh,
            )
            if sent_mid is None:
                self._record_outbound_failure(send_res.stderr)
                return did_work
            self._clear_outbound_failure()
            eff_seq = max(snap_seq, highest_non_alert_seq)
            state = self.store.record_telegram_sent_message(
                bot_id=meta.bot_id,
                chat_id=chat_id,
                message_id=sent_mid,
                target_kind="status",
                rendered_hash=sem_hash,
                last_event_seq=eff_seq,
                header_html=header_html,
                make_active_board=True,
            )
            self._finalize_previous_board_if_needed(
                meta,
                chat_id,
                state.get("pending_finalize_message_id"),
            )
            return True

        if did_work:
            if highest_non_alert_seq > int(state["last_event_seq"]):
                self.store.advance_telegram_event_seq(meta.bot_id, highest_non_alert_seq)
            return True

        active_mid = state.get("active_message_id")
        if active_mid is None:
            return False

        if not ignore_debounce and self.min_edit_interval_sec > 0:
            since_last_edit = now_ts - float(state.get("last_edit_at") or 0.0)
            if 0 <= since_last_edit < self.min_edit_interval_sec:
                self._debounce_retry_until = time.monotonic() + (
                    self.min_edit_interval_sec - since_last_edit
                )
                return False
        self._debounce_retry_until = 0.0

        cur_target = self.store.get_telegram_message_target(meta.bot_id, chat_id, int(active_mid))
        active_header = (
            cur_target["header_html"]
            if cur_target is not None and cur_target.get("header_html")
            else "📡 <b>Живое табло Cross-Review</b>"
        )
        full_html, sem_hash = compose_full_telegram_html(
            header_html=active_header,
            projects=projects,
            rooms=rooms,
            base_url=base_url,
            now_ts=now_ts,
        )
        eff_seq = max(snap_seq, highest_non_alert_seq)
        if sem_hash == state.get("last_rendered_hash"):
            if eff_seq > int(state.get("last_event_seq") or 0):
                self.store.advance_telegram_event_seq(meta.bot_id, eff_seq)
            return False

        edit_res = self._edit_html_message(chat_id, int(active_mid), full_html)
        if edit_res.returncode == 0:
            self._clear_outbound_failure()
            self.store.record_telegram_board_edit(
                bot_id=meta.bot_id,
                message_id=int(active_mid),
                rendered_hash=sem_hash,
                last_event_seq=eff_seq,
            )
            return True

        if _is_message_gone_error(edit_res.stderr):
            LOGGER.info("telegram_active_board_deleted message_id=%s", active_mid)
            self._clear_outbound_failure()
            self.store.clear_telegram_lost_active_message(
                meta.bot_id,
                int(active_mid),
                last_event_seq=eff_seq,
            )
            return False

        LOGGER.warning(
            "telegram_board_edit_failed message_id=%s stderr=%s",
            active_mid,
            edit_res.stderr.strip()[:200],
        )
        self._record_outbound_failure(edit_res.stderr)
        return False

    def run_inbound_step(self, *, poll_timeout_override: int | None = None) -> int:
        """Fetch one `getUpdates` batch and commit each update sequentially with its offset."""
        resolved = self._resolve_ready_bot_and_chat()
        if resolved is None:
            return 0
        meta, state = resolved
        allowed_chat = str(state["chat_id"] or "")
        if not allowed_chat:
            return 0

        eff_wait = self.poll_timeout_sec if poll_timeout_override is None else max(0, int(poll_timeout_override))
        next_offset = int(state.get("next_update_id") or 0)
        cmd = [str(self.telegram_bin), "-g", str(self.config_path), "-u", "-w", str(eff_wait)]
        if next_offset > 0:
            cmd.extend(["-o", str(next_offset)])

        with self._poll_lock:
            res = self._cli_runner(cmd, None, float(eff_wait + 25))
        if res.returncode != 0:
            LOGGER.warning("telegram_inbound_poll_failed stderr=%s", res.stderr.strip()[:200])
            return 0
        try:
            parsed = json.loads(res.stdout)
            raw_list = parsed.get("result") if isinstance(parsed, dict) else []
        except Exception:
            return 0
        if not isinstance(raw_list, list) or not raw_list:
            return 0

        valid_updates = [
            u for u in raw_list if isinstance(u, Mapping) and isinstance(u.get("update_id"), int)
        ]
        valid_updates.sort(key=lambda u: int(u["update_id"]))

        processed = 0
        for upd in valid_updates:
            if self._stop.is_set():
                break
            outcome = self.store.process_telegram_inbound_update(
                bot_id=meta.bot_id,
                allowed_chat_id=allowed_chat,
                update_id=int(upd["update_id"]),
                update_obj=upd,
                has_configured_chat=bool(meta.configured_chat_id),
            )
            processed += 1
            st = outcome.get("status")
            if st in ("send_fresh_board", "migrated_to_channel"):
                if st == "migrated_to_channel" and outcome.get("chat_id"):
                    allowed_chat = str(outcome["chat_id"])
                    self._avatar_retry_after = 0.0
                self._force_fresh_board.set()
                self.wake()
            elif st == "accepted":
                self.wake()
                role_lbl = "Автора" if outcome.get("target_role") == "author" else "Ревьюера"
                t_seq = outcome.get("ask_turn_seq")
                ack = (
                    f"✅ Ответ записан для {role_lbl} (ход №{t_seq}) — модель уже получает сигнал продолжения."
                )
                self._send_new_html_message(allowed_chat, _esc(ack), silent=True)
            elif st == "stale_question":
                t_seq = outcome.get("ask_turn_seq")
                msg = (
                    f"ℹ️ Вопрос хода №{t_seq} уже закрыт или ушёл вперёд — ответ не записан, чтобы не задеть другой шаг."
                )
                self._send_new_html_message(allowed_chat, _esc(msg), silent=True)
            elif st == "invalid_option_index":
                max_opt = outcome.get("max_option")
                msg = (
                    f"ℹ️ В этом вопросе варианты 1–{max_opt}. Ответь реплаем на сообщение вопроса номером от 1 до {max_opt} или своим текстом."
                )
                self._send_new_html_message(allowed_chat, _esc(msg), silent=True)
            elif st == "not_a_question":
                msg = "ℹ️ Это сообщение не ждёт решения. Смахни (Reply) карточку открытого вопроса или отправь /status."
                self._send_new_html_message(allowed_chat, _esc(msg), silent=True)
            elif st == "hint_need_reply":
                msg = "↩️ Чтобы ответить модели, смахни нужное сообщение с вопросом (Reply). Для свежего табло отправь /status."
                self._send_new_html_message(allowed_chat, _esc(msg), silent=True)
        return processed

    def _outbound_loop(self) -> None:
        seen_gen = -1
        while not self._stop.is_set():
            try:
                self.run_outbound_step()
            except Exception:
                LOGGER.exception("telegram_outbound_unexpected_error")

            if self._stop.is_set():
                break
            with self._out_cond:
                if self._stop.is_set():
                    break
                if self._wake_gen == seen_gen and not self._force_fresh_board.is_set():
                    now_mono = time.monotonic()
                    wait_sec = self.refresh_interval_sec
                    if not self._is_cli_ready():
                        wait_sec = min(wait_sec, 10.0)
                    elif self._outbound_backoff_until > now_mono:
                        wait_sec = min(wait_sec, max(0.2, self._outbound_backoff_until - now_mono))
                    elif self._debounce_retry_until > now_mono:
                        wait_sec = min(wait_sec, max(0.05, self._debounce_retry_until - now_mono))
                    self._out_cond.wait(timeout=wait_sec)
                seen_gen = self._wake_gen

    def _inbound_loop(self) -> None:
        while not self._stop.is_set():
            if not self._is_cli_ready():
                self._stop.wait(5.0)
                continue
            t0 = time.monotonic()
            try:
                count = self.run_inbound_step()
                elapsed = time.monotonic() - t0
                if count == 0 and (self.poll_timeout_sec == 0 or elapsed < 1.0):
                    self._stop.wait(2.0 if self._has_locked_chat else 5.0)
            except Exception:
                LOGGER.exception("telegram_inbound_unexpected_error")
                self._stop.wait(3.0)
