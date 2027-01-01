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
import shutil
import signal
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
MAX_HEADER_HTML_CHARS = 3300
HTML_TAG_STRIP_RE = re.compile(r"<[^>]+>")
ASSIGN_LEADING_SPACE_RE = re.compile(
    r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*=\s+\S"
)

MSGID_LINE_RE = re.compile(r"^msgid\s+(\S+)\s+(\d+)\s*$", re.MULTILINE)
RETRY_AFTER_RE = re.compile(r"retry[_ ]after[:=\s]+(\d+)", re.IGNORECASE)
TG_ERROR_CODE_RE = re.compile(r"telegram error\s+(\d{3})", re.IGNORECASE)
CURL_EXIT_RE = re.compile(r"curl error\s*\(exit\s+(\d+)\)", re.IGNORECASE)
BOT_ID_FROM_TOKEN_RE = re.compile(r"^([0-9]{3,20}):[A-Za-z0-9_-]{8,}$")
CHAT_ID_TOKEN_RE = re.compile(r"^(?:@[A-Za-z0-9_]{4,}|-?[0-9]{3,25})$")
OWNER_ID_TOKEN_RE = re.compile(r"^[0-9]{3,25}$")
FINALIZED_OLD_BOARD_FOOTER = "━━━━━━━━━━━━━━\n⤵ <i>Живой статус переехал в новое сообщение ниже.</i>"


@dataclass(frozen=True)
class TelegramConfigMeta:
    config_path: Path
    bot_id: str
    configured_chat_id: str
    configured_owner_user_id: str = ""


@dataclass(frozen=True)
class CliCallResult:
    returncode: int
    stdout: str
    stderr: str


def parse_telegram_config_file(config_path: str | Path) -> TelegramConfigMeta:
    """Extract non-secret `bot_id` and optional `configured_chat_id` / `configured_owner_user_id` unambiguously."""
    if not str(config_path).strip():
        raise ValueError("Telegram config file path is empty")
    path = Path(config_path).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.R_OK):
        raise ValueError(f"Telegram config file is not readable: {path}")
    raw = path.read_text(encoding="utf-8", errors="replace")
    token_direct = ""
    token_tg = ""
    chats_arr: list[str] = []
    chats_tg: list[str] = []
    owner_uid = ""

    for lineno, raw_line in enumerate(raw.splitlines(), start=1):
        if ASSIGN_LEADING_SPACE_RE.match(raw_line):
            raise ValueError(
                f"Invalid assignment whitespace after '=' in {path} (line {lineno})"
            )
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
            chats_arr = [p.strip() for p in parts if p.strip()]
            continue

        if "=" not in line:
            continue
        key, rhs = line.split("=", 1)
        key = key.strip()
        if key not in ("TELEGRAM_TOKEN", "TOKEN", "TELEGRAM_CHAT", "TELEGRAM_OWNER_ID"):
            continue
        try:
            tokens = shlex.split(rhs, comments=True)
            val = tokens[0] if tokens else ""
        except ValueError:
            val = rhs.strip().strip("\"'")
        val = val.strip()
        if key == "TOKEN":
            token_direct = val
        elif key == "TELEGRAM_TOKEN":
            token_tg = val
        elif key == "TELEGRAM_CHAT":
            chats_tg = [p for p in val.split() if p]
        elif key == "TELEGRAM_OWNER_ID":
            owner_uid = val

    if token_direct and token_tg and token_direct != token_tg:
        raise ValueError(f"Conflicting TOKEN and TELEGRAM_TOKEN in {path}")
    token_val = token_direct or token_tg
    m_tok = BOT_ID_FROM_TOKEN_RE.match(token_val)
    if m_tok is None:
        raise ValueError(f"TELEGRAM_TOKEN is missing or malformed in {path}")
    bot_id = m_tok.group(1)

    if chats_arr and chats_tg and chats_arr != chats_tg:
        raise ValueError(f"Conflicting CHATS and TELEGRAM_CHAT in {path}")
    eff_chats = chats_arr or chats_tg
    chat_val = eff_chats[0] if eff_chats else ""
    if chat_val and not CHAT_ID_TOKEN_RE.match(chat_val):
        raise ValueError(f"TELEGRAM_CHAT has invalid format in {path}")

    if owner_uid and not OWNER_ID_TOKEN_RE.match(owner_uid):
        raise ValueError(f"TELEGRAM_OWNER_ID has invalid format in {path}")
    if not owner_uid and chat_val and chat_val.isdigit():
        owner_uid = chat_val

    return TelegramConfigMeta(
        config_path=path,
        bot_id=bot_id,
        configured_chat_id=chat_val,
        configured_owner_user_id=owner_uid,
    )


def resolve_trusted_base_url(
    public_base_url: str | None,
    configured_host: str | None = None,
    actual_port: int = 0,
) -> str:
    """Resolve external base URL strictly from trusted server config (never from untrusted request Host headers)."""
    explicit = (public_base_url or "").strip().rstrip("/")
    if explicit:
        return explicit
    host = (configured_host or "").strip()
    if not host or host in ("0.0.0.0", "::", "[::]", "localhost", "127.0.0.1", "::1", "[::1]"):
        return ""
    if host.startswith("127."):
        return ""
    if ":" in host and not host.startswith("["):
        host_fmt = f"[{host}]"
    else:
        host_fmt = host
    if actual_port > 0:
        return f"http://{host_fmt}:{actual_port}"
    return f"http://{host_fmt}"


def _esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


def _telegram_visible_len(html_text: str) -> int:
    """Return Telegram Bot API visible message length in UTF-16 code units after stripping tags and unescaping entities."""
    plain = html.unescape(HTML_TAG_STRIP_RE.sub("", html_text or ""))
    return sum(2 if ord(ch) > 0xFFFF else 1 for ch in plain)


def _trim_plain(value: Any, max_chars: int) -> str:
    collapsed = " ".join(str(value or "").strip().split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max(1, max_chars - 1)].rstrip() + "…"


def _trim_middle_plain(value: Any, max_chars: int) -> str:
    """Preserve both prefix and distinguishing suffix when shortening an option line."""
    collapsed = " ".join(str(value or "").strip().split())
    if len(collapsed) <= max_chars:
        return collapsed
    if max_chars <= 5:
        return _trim_plain(collapsed, max_chars)
    tail_len = min(48, max(2, (max_chars - 1) // 2))
    head_len = max(1, max_chars - tail_len - 1)
    return f"{collapsed[:head_len].rstrip()}…{collapsed[-tail_len:].lstrip()}"


def _shorten_options_preserving_differences(
    full_options: list[str],
    max_chars: int,
) -> list[str]:
    """Shorten option lines within `max_chars` while keeping every pairwise distinguishing span visible."""
    norm = [" ".join(str(o or "").strip().split()) for o in full_options]
    if max_chars <= 0:
        return ["" for _ in norm]
    if all(len(s) <= max_chars for s in norm):
        return list(norm)

    out: list[str] = []
    for idx, s_i in enumerate(norm):
        if len(s_i) <= max_chars:
            out.append(s_i)
            continue
        diff_positions: list[int] = []
        for jdx, s_j in enumerate(norm):
            if jdx == idx or s_j == s_i:
                continue
            lim = min(len(s_i), len(s_j))
            pos = next((k for k in range(lim) if s_i[k] != s_j[k]), lim)
            pos = min(pos, max(0, len(s_i) - 1))
            if pos not in diff_positions:
                diff_positions.append(pos)
        diff_positions.sort()
        if not diff_positions or max_chars <= 6:
            out.append(_trim_middle_plain(s_i, max_chars))
            continue

        span_lo = diff_positions[0]
        span_hi = diff_positions[-1] + 1
        span_len = span_hi - span_lo
        lead_budget = min(20, max(6, max_chars // 5))

        if span_lo > lead_budget + 3 and (max_chars - lead_budget - 3) >= span_len:
            rem = max_chars - lead_budget - 1
            need_tail_ell = True
            win_budget = max(span_len, rem - 1)
            extra = max(0, win_budget - span_len)
            w_lo = max(lead_budget + 1, span_lo - (extra // 2))
            w_hi = min(len(s_i), w_lo + win_budget)
            if w_hi == len(s_i):
                need_tail_ell = False
                w_lo = max(lead_budget + 1, len(s_i) - rem)
            piece = f"{s_i[:lead_budget].rstrip()}…{s_i[w_lo:w_hi].strip()}"
            if need_tail_ell and len(piece) < max_chars:
                piece += "…"
            out.append(piece[:max_chars])
            continue

        if span_len + 2 <= max_chars:
            avail = max_chars - 2
            extra = max(0, avail - span_len)
            w_lo = max(0, span_lo - (extra // 2))
            w_hi = min(len(s_i), w_lo + avail)
            if w_hi == len(s_i):
                w_lo = max(0, len(s_i) - (max_chars - 1))
            prefix_ell = "…" if w_lo > 0 else ""
            suffix_ell = "…" if w_hi < len(s_i) else ""
            body_cap = max(1, max_chars - len(prefix_ell) - len(suffix_ell))
            out.append(f"{prefix_ell}{s_i[w_lo : w_lo + body_cap].strip()}{suffix_ell}")
            continue

        k_pts = len(diff_positions)
        per_win = max(2, (max_chars - k_pts - 1) // k_pts)
        intervals: list[list[int]] = []
        for p in diff_positions:
            a = max(0, p - (per_win // 2))
            b = min(len(s_i), a + per_win)
            a = max(0, b - per_win)
            if intervals and a <= intervals[-1][1] + 1:
                intervals[-1][1] = max(intervals[-1][1], b)
            else:
                intervals.append([a, b])
        parts = [s_i[a:b].strip() for a, b in intervals if s_i[a:b].strip()]
        prefix_ell = "…" if intervals and intervals[0][0] > 0 else ""
        suffix_ell = "…" if intervals and intervals[-1][1] < len(s_i) else ""
        joined = prefix_ell + "…".join(parts) + suffix_ell
        out.append(joined[:max_chars] if len(joined) > max_chars else joined)
    return out


def _rendered_options_preserve_uniqueness(
    full_options: list[str],
    displayed_options: list[str],
) -> bool:
    """Verify that un-numbered displayed option strings preserve every distinction present in `full_options`."""
    norm = [" ".join(str(o or "").strip().split()) for o in full_options]
    if len(displayed_options) != len(norm):
        return False
    disp_norm = [" ".join(str(d or "").strip().split()) for d in displayed_options]
    for i in range(len(norm)):
        for j in range(i + 1, len(norm)):
            if norm[i] != norm[j] and disp_norm[i] == disp_norm[j]:
                return False
    return True


def _trim_multiline(value: Any, max_chars: int) -> str:
    text = str(value or "").strip()
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1].rstrip() + "…"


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


def _build_ask_header_within_budget(
    outer_lines: list[str],
    full_options: list[str],
    raw_details: str,
    after_answer_hint: str,
    max_visible_chars: int = MAX_HEADER_HTML_CHARS,
    numeric_reply_hint: str = "",
) -> str:
    """Assemble balanced HTML blocks budgeted by Telegram visible UTF-16 length without losing option differences."""
    ambiguous_reply_hint = (
        "↩️ <i>Варианты длинные — проверь полный список по ссылке выше и ответь реплаем своим текстом.</i>"
    )

    def _render_with(opt_char_cap: int | None, details_char_cap: int) -> tuple[str, bool]:
        expand_parts: list[str] = []
        opts_distinct = True
        if full_options:
            disp_list = (
                [" ".join(str(o or "").strip().split()) for o in full_options]
                if opt_char_cap is None
                else _shorten_options_preserving_differences(full_options, opt_char_cap)
            )
            opts_distinct = _rendered_options_preserve_uniqueness(full_options, disp_list)
            opt_lines = ["<b>Варианты решения:</b>"]
            for idx, disp_opt in enumerate(disp_list, start=1):
                opt_lines.append(f"{idx}) {_esc(disp_opt)}")
            expand_parts.append("\n".join(opt_lines))
        eff_outer_lines = list(outer_lines)
        if numeric_reply_hint:
            eff_outer_lines.append(numeric_reply_hint if opts_distinct else ambiguous_reply_hint)
        outer_html = "\n".join(eff_outer_lines)
        if details_char_cap > 0 and raw_details:
            trimmed_det = _trim_multiline(raw_details, details_char_cap)
            if trimmed_det:
                expand_parts.append(f"<b>Контекст:</b>\n{_esc(trimmed_det)}")
        elif after_answer_hint and details_char_cap > 0:
            expand_parts.append(f"<b>После ответа:</b> {_esc(after_answer_hint)}")
        if not expand_parts:
            return outer_html, opts_distinct
        inner = "\n\n".join(expand_parts)
        return f"{outer_html}\n<blockquote expandable>{inner}</blockquote>", opts_distinct

    # Measure visible UTF-16 length (what Telegram enforces for its 4096-character HTML message limit).
    init_det_cap = min(len(raw_details), 950) if raw_details else (1 if after_answer_hint else 0)
    cand, _ = _render_with(None, init_det_cap)
    if _telegram_visible_len(cand) <= max_visible_chars:
        return cand

    # Trim context details BEFORE touching options so all full 280-char options remain 100% distinct.
    lo, hi = 0, init_det_cap
    best, _ = _render_with(None, 0)
    if _telegram_visible_len(best) <= max_visible_chars:
        while lo <= hi:
            mid = (lo + hi) // 2
            attempt, _ = _render_with(None, mid)
            if _telegram_visible_len(attempt) <= max_visible_chars:
                best = attempt
                lo = mid + 1
            else:
                hi = mid - 1
        return best

    # Difference-preserving option windowing fallback: verify uniqueness on un-numbered strings!
    max_opt_len = max((len(o) for o in full_options), default=0)
    lo_o, hi_o = 2, max_opt_len
    best_o, _ = _render_with(2, 0)
    while lo_o <= hi_o:
        mid_o = (lo_o + hi_o) // 2
        attempt_o, is_dist = _render_with(mid_o, 0)
        if _telegram_visible_len(attempt_o) <= max_visible_chars:
            if is_dist or not _rendered_options_preserve_uniqueness(
                full_options,
                _shorten_options_preserving_differences(full_options, 2),
            ):
                best_o = attempt_o
            lo_o = mid_o + 1
        else:
            hi_o = mid_o - 1
    return best_o


def render_alert_header_html(
    *,
    alert_kind: str,
    base_url: str,
    now_ts: float,
    project: Mapping[str, Any] | None = None,
    room: Mapping[str, Any] | None = None,
    turn: Mapping[str, Any] | None = None,
    reply_via_owner_dm: bool = False,
    owner_dm_unavailable: bool = False,
) -> tuple[str, list[str], str]:
    """Render permanent event header HTML (<= MAX_HEADER_HTML_CHARS, balanced tags) + full un-truncated options."""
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
        full_options = [
            " ".join(str(x).strip().split())
            for x in (raw_opts if isinstance(raw_opts, list) else [])
            if str(x or "").strip()
        ]
        recommendation = _trim_plain(
            (t_obj.get("recommendation") if isinstance(t_obj, Mapping) else "") or "",
            280,
        )
        next_hint = _trim_plain(
            (t_obj.get("summary_next") if isinstance(t_obj, Mapping) else "") or "",
            200,
        )
        raw_details = str((t_obj.get("details") if isinstance(t_obj, Mapping) else "") or "").strip()

        outer_lines = [
            f"🙋 <b>Нужен твой ответ</b> · {link_tag}",
            f"<b>Задача:</b> {_esc(title)}",
            f"<b>Ждёт:</b> {_esc(who_name)} (ход №{turn_seq})",
            f"<b>Суть:</b> {_esc(q_summary)}",
        ]
        if recommendation:
            outer_lines.append(f"⭐ <b>Рекомендация:</b> {_esc(recommendation)}")
        elif next_hint:
            outer_lines.append(f"<b>Что решить:</b> {_esc(next_hint)}")

        numeric_hint_line = ""
        if reply_via_owner_dm:
            outer_lines.append(
                "↩️ <i>Карточка для ответа отправлена владельцу в личный диалог с ботом.</i>"
            )
        elif owner_dm_unavailable:
            outer_lines.append(
                "↩️ <i>Чтобы отвечать с телефона, открой личный диалог с ботом (/start) — либо ответь в веб-панели.</i>"
            )
        elif full_options:
            numeric_hint_line = (
                f"↩️ <i>Ответь реплаем (Reply) на это сообщение номером 1–{len(full_options)} или своим текстом.</i>"
            )
        else:
            outer_lines.append("↩️ <i>Ответь реплаем (Reply) на это сообщение своим решением.</i>")

        header_out = _build_ask_header_within_budget(
            outer_lines=outer_lines,
            full_options=full_options,
            raw_details=raw_details,
            after_answer_hint=(next_hint if recommendation and not raw_details else ""),
            max_visible_chars=MAX_HEADER_HTML_CHARS,
            numeric_reply_hint=numeric_hint_line,
        )
        return header_out, full_options, recommendation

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

    return "📡 <b>Живое табло Cross-Review</b>", [], ""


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
        phase_lbl = "в разработке у " if (is_project and ar is None) else "в работе у "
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
        "idle": 0,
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
        elif st == "listening_idle":
            counts["idle"] += 1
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

    if (
        counts["working"] == 0
        and counts["waiting"] == 0
        and counts["idle"] == 0
        and counts["stalled"] > 0
        and counts["ask"] == 0
    ):
        silence_dur = format_silence_duration_ru(latest_move_ts, now_ts)
        pulse_line = f"🥶 <b>Всё замерло:</b> нет движения {silence_dur}{clk_part} · замерло: {counts['stalled']}"
    elif counts["working"] == 0 and counts["waiting"] == 0 and counts["idle"] == 0 and counts["ask"] > 0:
        pulse_line = (
            f"🙋 <b>Ожидание твоего решения:</b> последнее движение {move_age}{clk_part}"
            f" · ждут ответа: {counts['ask']}"
        )
        if counts["stalled"] > 0:
            pulse_line += f" · 🥶 замерло: {counts['stalled']}"
    elif counts["working"] == 0 and counts["waiting"] == 0 and counts["idle"] == 0 and counts["paused"] > 0:
        pulse_line = f"⏸ <b>Все активные проекты на паузе</b> ({counts['paused']}) · движение {move_age}{clk_part}"
    else:
        parts_p = [f"движение {move_age}{clk_part}"]
        if counts["working"] > 0:
            parts_p.append(f"в работе: {counts['working']}")
        if counts["waiting"] > 0:
            parts_p.append(f"ждут подхвата: {counts['waiting']}")
        if counts["idle"] > 0:
            parts_p.append(f"на ожидании: {counts['idle']}")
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
    if _telegram_visible_len(candidate + footer_line) > max_budget_chars:
        primary_lines = [
            _describe_task_line(e[3], is_project=e[2], base_url=base_url, now_ts=now_ts, compact=True)[1]
            for e in decorated_full[:primary_limit]
        ]
        kept_sec: list[str] = []
        for idx_s, s_line in enumerate(sec_lines):
            rem_after = len(sec_lines) - (idx_s + 1)
            test_out = _assemble(primary_lines, kept_sec + [s_line], rem_after)
            if _telegram_visible_len(test_out + footer_line) <= max_budget_chars:
                kept_sec.append(s_line)
            else:
                break
        omitted_sec = len(sec_lines) - len(kept_sec)
        candidate = _assemble(primary_lines, kept_sec, omitted_sec)
        while _telegram_visible_len(candidate + footer_line) > max_budget_chars and len(primary_lines) > 1:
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
    budget = max(550, MAX_TELEGRAM_HTML_CHARS - _telegram_visible_len(header_html) - 4)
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
    """Attach moved-board footer budgeted by Telegram visible UTF-16 length without ever slicing tags or dropping the question."""
    clean_head = (header_html or "📡 <b>Cross-Review</b>").strip()
    footer_vis = _telegram_visible_len(FINALIZED_OLD_BOARD_FOOTER) + 2
    if _telegram_visible_len(clean_head) + footer_vis <= MAX_TELEGRAM_HTML_CHARS:
        return f"{clean_head}\n\n{FINALIZED_OLD_BOARD_FOOTER}"
    # Fallback only if legacy raw header exceeded visible limit: keep outer question lines intact outside <blockquote.
    outer_part = clean_head.split("<blockquote", 1)[0].rstrip()
    kept_lines: list[str] = []
    for ln in outer_part.splitlines():
        cand_outer = "\n".join(kept_lines + [ln])
        if _telegram_visible_len(cand_outer) + footer_vis <= MAX_TELEGRAM_HTML_CHARS:
            kept_lines.append(ln)
        else:
            break
    safe_head = "\n".join(kept_lines) if kept_lines else "📡 <b>Cross-Review</b>"
    return f"{safe_head}\n\n{FINALIZED_OLD_BOARD_FOOTER}"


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


def _format_cli_error_diag(res: CliCallResult) -> str:
    """Return concise operational failure summary (exit code, API code, retry_after) without leaking raw payloads."""
    parts = [f"rc={res.returncode}"]
    err = res.stderr or ""
    m_tg = TG_ERROR_CODE_RE.search(err)
    if m_tg is not None:
        parts.append(f"http_code={m_tg.group(1)}")
    m_curl = CURL_EXIT_RE.search(err)
    if m_curl is not None:
        parts.append(f"curl_exit={m_curl.group(1)}")
    ra = _extract_retry_after_sec(err)
    if ra > 0:
        parts.append(f"retry_after={int(ra)}s")
    if _is_message_gone_error(err):
        parts.append("reason=message_gone")
    elif "timed out" in err.lower() or res.returncode == 124:
        parts.append("reason=timeout")
    elif "unauthorized" in err.lower():
        parts.append("reason=unauthorized")
    elif "not enough rights" in err.lower() or "forbidden" in err.lower():
        parts.append("reason=forbidden")
    return " ".join(parts)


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
        self.config_path = (
            Path(config_path).expanduser().resolve()
            if str(config_path).strip()
            else Path(config_path)
        )
        raw_bin_str = os.path.expanduser(str(telegram_bin).strip())
        if os.path.sep in raw_bin_str or (os.path.altsep and os.path.altsep in raw_bin_str):
            self.telegram_bin = Path(raw_bin_str).resolve()
            self._telegram_bin_from_path = False
        else:
            self.telegram_bin = Path(raw_bin_str)
            self._telegram_bin_from_path = True
        self.avatar_path = Path(avatar_path).expanduser().resolve() if avatar_path is not None else None
        self._base_url_provider = base_url_provider or (lambda: store.public_base_url)
        self.refresh_interval_sec = max(0.05, float(refresh_interval_sec))
        self.min_edit_interval_sec = max(0.0, float(min_edit_interval_sec))
        self.poll_timeout_sec = max(0, int(poll_timeout_sec))
        self._cli_runner = cli_runner or self._default_cli_runner

        self._stop = threading.Event()
        self._force_fresh_board = threading.Event()
        self._fresh_board_gen = 0
        self._ready_for_outbound = False
        self._out_lock = threading.Lock()
        self._out_cond = threading.Condition(self._out_lock)
        self._poll_lock = threading.Lock()
        self._wake_gen = 0
        self._outbound_backoff_until = 0.0
        self._outbound_failures = 0
        self._inbound_backoff_until = 0.0
        self._inbound_failures = 0
        self._dm_retry_after_by_chat: dict[str, float] = {}
        self._dm_backoff_reason_by_chat: dict[str, str] = {}
        self._debounce_retry_until = 0.0
        self._avatar_retry_after = 0.0
        self._avatar_retry_chat_id = ""
        self._avatar_rate_limit_until = 0.0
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
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k != "TOKEN" and not k.startswith("TELEGRAM_")
        }
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=clean_env,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_sec)
            return CliCallResult(
                returncode=proc.returncode,
                stdout=stdout,
                stderr=stderr,
            )
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=2.0)
            except Exception:
                pass
            return CliCallResult(
                returncode=124,
                stdout="",
                stderr=f"telegram cli timed out after {timeout_sec:.1f}s",
            )

    def _resolve_executable_bin(self) -> Path | None:
        raw_name = str(self.telegram_bin).strip()
        if not raw_name:
            return None
        if self._telegram_bin_from_path:
            found = shutil.which(raw_name)
            return Path(found).resolve() if found else None
        if self.telegram_bin.is_file() and os.access(self.telegram_bin, os.X_OK):
            return self.telegram_bin
        return None

    def _cli_executable_arg(self) -> str:
        resolved = self._resolve_executable_bin()
        return str(resolved if resolved is not None else self.telegram_bin)

    def _is_cli_ready(self) -> bool:
        if self._cli_runner is not self._default_cli_runner:
            return self.config_path.is_file()
        return (
            self.config_path.is_file()
            and os.access(self.config_path, os.R_OK)
            and self._resolve_executable_bin() is not None
        )

    def wake(self) -> None:
        with self._out_cond:
            self._wake_gen += 1
            self._out_cond.notify_all()

    def request_fresh_board(self, *, destination_changed: bool = False) -> None:
        with self._out_cond:
            self._fresh_board_gen += 1
            self._force_fresh_board.set()
            if destination_changed and time.monotonic() >= self._avatar_rate_limit_until:
                self._avatar_retry_after = 0.0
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

    def _load_bot_meta_and_state(self) -> tuple[TelegramConfigMeta, dict[str, Any]] | None:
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
            configured_owner_user_id=meta.configured_owner_user_id,
        )
        self._has_locked_chat = bool(state.get("chat_locked") and state.get("chat_id"))
        return meta, state

    def _maybe_sync_avatar(self, meta: TelegramConfigMeta, state: Mapping[str, Any]) -> None:
        if self.avatar_path is None or not self.avatar_path.is_file():
            return
        if not state.get("chat_locked") or not state.get("chat_id"):
            return
        chat_id = str(state.get("chat_id") or "")
        now_av = time.monotonic()
        if now_av < self._avatar_rate_limit_until:
            return
        if now_av < self._avatar_retry_after and self._avatar_retry_chat_id in ("", chat_id):
            return
        try:
            av_sha = hashlib.sha256(self.avatar_path.read_bytes()).hexdigest()
        except OSError:
            return

        wants_chat_photo = chat_id.startswith("-") or chat_id.startswith("@")
        target_sig = f"{av_sha}:bot+chat:{chat_id}" if wants_chat_photo else f"{av_sha}:bot"
        cur_sig = str(state.get("avatar_hash") or "")
        if cur_sig == target_sig or cur_sig == av_sha:
            return

        synced_complete = False
        avatar_retry_delay = 300.0
        hit_avatar_429 = False
        try:
            bot_already_done = cur_sig.startswith(f"{av_sha}:bot")
            bot_ok = bot_already_done
            if not bot_already_done:
                bot_res = self._cli_runner(
                    [self._cli_executable_arg(), "-g", str(self.config_path), "-A", str(self.avatar_path)],
                    None,
                    12.0,
                )
                bot_ok = bot_res.returncode == 0
                if not bot_ok:
                    ra_b = _extract_retry_after_sec(bot_res.stderr)
                    low_b = (bot_res.stderr or "").lower()
                    if ra_b > 0 or "telegram error 429" in low_b or "http 429" in low_b or "too many requests" in low_b:
                        hit_avatar_429 = True
                    avatar_retry_delay = max(avatar_retry_delay, ra_b)
                    LOGGER.warning(
                        "telegram_bot_avatar_failed bot_id=%s %s",
                        meta.bot_id,
                        _format_cli_error_diag(bot_res),
                    )
                    return

            chat_ok = False
            if wants_chat_photo:
                ch_res = self._cli_runner(
                    [
                        self._cli_executable_arg(),
                        "-g",
                        str(self.config_path),
                        "-c",
                        chat_id,
                        "-A",
                        str(self.avatar_path),
                    ],
                    None,
                    12.0,
                )
                chat_ok = ch_res.returncode == 0
                if not chat_ok:
                    ra_c = _extract_retry_after_sec(ch_res.stderr)
                    low_c = (ch_res.stderr or "").lower()
                    if ra_c > 0 or "telegram error 429" in low_c or "http 429" in low_c or "too many requests" in low_c:
                        hit_avatar_429 = True
                    avatar_retry_delay = max(avatar_retry_delay, ra_c)
                    LOGGER.info(
                        "telegram_channel_avatar_skipped chat_id=%s %s",
                        chat_id,
                        _format_cli_error_diag(ch_res),
                    )

            if wants_chat_photo and bot_ok and chat_ok:
                synced_complete = True
                self.store.record_telegram_avatar_hash(meta.bot_id, target_sig)
                LOGGER.info("telegram_avatar_synced bot_id=%s bot_ok=True chat_ok=True", meta.bot_id)
            elif not wants_chat_photo and bot_ok:
                synced_complete = True
                self.store.record_telegram_avatar_hash(meta.bot_id, target_sig)
                LOGGER.info("telegram_avatar_synced bot_id=%s bot_ok=True chat_ok=False", meta.bot_id)
            elif bot_ok and not bot_already_done:
                self.store.record_telegram_avatar_hash(meta.bot_id, f"{av_sha}:bot")
        finally:
            if synced_complete:
                self._avatar_retry_after = 0.0
                self._avatar_retry_chat_id = ""
            else:
                until_av = time.monotonic() + avatar_retry_delay
                self._avatar_retry_after = until_av
                self._avatar_retry_chat_id = chat_id
                if hit_avatar_429:
                    self._avatar_rate_limit_until = max(self._avatar_rate_limit_until, until_av)

    def _send_new_html_message(
        self,
        chat_id: str,
        html_body: str,
        *,
        silent: bool = False,
    ) -> tuple[int | None, CliCallResult]:
        cmd = [
            self._cli_executable_arg(),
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
        res = self._cli_runner(cmd, html_body, 25.0)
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
            self._cli_executable_arg(),
            "-g",
            str(self.config_path),
            "-e",
            f"{chat_id}:{int(message_id)}",
            "-I",
            "-H",
            "-D",
            "-",
        ]
        return self._cli_runner(cmd, html_body, 25.0)

    def _finalize_previous_boards_if_needed(
        self,
        meta: TelegramConfigMeta,
        chat_id: str,
        active_message_id: int | None,
    ) -> None:
        pending = self.store.list_telegram_unfinalized_targets(
            meta.bot_id,
            chat_id,
            exclude_message_id=active_message_id,
        )
        for item in pending:
            prev_mid = int(item["message_id"])
            prev_header = str(item.get("header_html") or "") or "📡 <b>Cross-Review</b>"
            final_html = compose_finalized_old_message_html(prev_header)
            res = self._edit_html_message(chat_id, prev_mid, final_html)
            if res.returncode == 0:
                self.store.mark_telegram_target_finalized(
                    meta.bot_id,
                    chat_id,
                    prev_mid,
                    is_deleted=False,
                )
            elif _is_message_gone_error(res.stderr):
                self.store.mark_telegram_target_finalized(
                    meta.bot_id,
                    chat_id,
                    prev_mid,
                    is_deleted=True,
                )
            else:
                LOGGER.warning(
                    "telegram_finalize_prev_board_failed message_id=%d %s",
                    prev_mid,
                    _format_cli_error_diag(res),
                )
                err_low = (res.stderr or "").lower()
                if (
                    _extract_retry_after_sec(res.stderr) > 0
                    or "telegram error 429" in err_low
                    or "http 429" in err_low
                    or "too many requests" in err_low
                ):
                    self._record_outbound_failure(res.stderr)
                    break

    def _record_outbound_failure(self, stderr_text: str) -> None:
        self._outbound_failures += 1
        ra = _extract_retry_after_sec(stderr_text)
        backoff = min(60.0, 2.0 ** min(5, self._outbound_failures - 1))
        self._outbound_backoff_until = time.monotonic() + max(ra, backoff)

    def _clear_outbound_failure(self) -> None:
        self._outbound_failures = 0
        self._outbound_backoff_until = 0.0

    def _record_inbound_failure(self, stderr_text: str) -> None:
        self._inbound_failures += 1
        ra = _extract_retry_after_sec(stderr_text)
        backoff = min(60.0, 2.0 ** min(5, self._inbound_failures - 1))
        self._inbound_backoff_until = time.monotonic() + max(ra, backoff)

    def _clear_inbound_failure(self) -> None:
        self._inbound_failures = 0
        self._inbound_backoff_until = 0.0

    def _is_alert_event_still_current(
        self,
        alert_kind: str,
        ev: Mapping[str, Any],
        live_room: Mapping[str, Any] | None,
        live_proj: Mapping[str, Any] | None,
    ) -> bool:
        if alert_kind in ("project_completed", "room_completed"):
            return True
        if live_room is None or live_room.get("ball") == "done":
            return False
        if live_proj is not None:
            if live_proj.get("status") == "completed":
                return False
            if str(live_proj.get("active_room_id") or "") != str(live_room.get("room_id") or ""):
                return False

        ev_turn_obj = ev.get("turn") if isinstance(ev.get("turn"), Mapping) else None
        ev_room_obj = ev.get("room") if isinstance(ev.get("room"), Mapping) else None
        ev_seq_turn = (
            int(ev_turn_obj["seq"])
            if ev_turn_obj is not None and ev_turn_obj.get("seq") is not None
            else (
                int(ev["turn_seq"])
                if ev.get("turn_seq") is not None
                else (
                    int(ev_room_obj["turn_count"])
                    if ev_room_obj is not None and ev_room_obj.get("turn_count") is not None
                    else None
                )
            )
        )

        if alert_kind == "ask_operator":
            if live_room.get("ball") not in ("operator_dev", "operator_rev"):
                return False
            if live_room.get("operator_answered"):
                return False
            if ev_seq_turn is not None and int(live_room.get("turn_count") or 0) != ev_seq_turn:
                return False
            return True

        if alert_kind in ("pickup_timeout", "opponent_timeout"):
            if not live_room.get("opponent_timed_out"):
                return False
            if ev_seq_turn is not None and int(live_room.get("turn_count") or 0) != ev_seq_turn:
                return False
            if alert_kind == "pickup_timeout" and live_room.get("timeout_kind") != "pickup_timeout":
                return False
            ev_tmo_mid = ev_room_obj.get("timeout_message_id") if ev_room_obj is not None else None
            live_tmo_mid = live_room.get("timeout_message_id")
            if (
                ev_tmo_mid is not None
                and live_tmo_mid is not None
                and int(ev_tmo_mid) != int(live_tmo_mid)
            ):
                return False
            return True

        return True

    def _record_dm_failure(self, dm_chat_id: str, stderr_text: str) -> None:
        clean_dm = str(dm_chat_id or "").strip()
        if not clean_dm:
            return
        ra = _extract_retry_after_sec(stderr_text)
        low = (stderr_text or "").lower()
        is_rate_limit = (
            ra > 0
            or "telegram error 429" in low
            or "http 429" in low
            or "too many requests" in low
        )
        is_perm_or_unstarted = any(
            tok in low
            for tok in (
                "telegram error 403",
                "forbidden",
                "can't initiate",
                "bot was blocked",
                "chat not found",
            )
        )
        now_m = time.monotonic()
        if is_rate_limit:
            delay = max(ra, 15.0)
            prev_until = self._dm_retry_after_by_chat.get(clean_dm, 0.0)
            self._dm_retry_after_by_chat[clean_dm] = max(prev_until, now_m + delay)
            self._dm_backoff_reason_by_chat[clean_dm] = "rate_limit"
        elif is_perm_or_unstarted:
            if (
                self._dm_backoff_reason_by_chat.get(clean_dm) == "rate_limit"
                and self._dm_retry_after_by_chat.get(clean_dm, 0.0) > now_m
            ):
                return
            self._dm_retry_after_by_chat[clean_dm] = now_m + 300.0
            self._dm_backoff_reason_by_chat[clean_dm] = "unstarted_dm"
        else:
            if (
                self._dm_backoff_reason_by_chat.get(clean_dm) == "rate_limit"
                and self._dm_retry_after_by_chat.get(clean_dm, 0.0) > now_m
            ):
                return
            self._dm_retry_after_by_chat[clean_dm] = now_m + 15.0
            self._dm_backoff_reason_by_chat[clean_dm] = "transient"

    def _clear_dm_failure(self, dm_chat_id: str) -> None:
        clean_dm = str(dm_chat_id or "").strip()
        self._dm_retry_after_by_chat.pop(clean_dm, None)
        self._dm_backoff_reason_by_chat.pop(clean_dm, None)

    def _is_dm_backed_off(self, dm_chat_id: str) -> bool:
        until = self._dm_retry_after_by_chat.get(str(dm_chat_id or "").strip(), 0.0)
        return until > 0.0 and time.monotonic() < until

    def _deliver_owner_dm_question_card_if_needed(
        self,
        *,
        meta: TelegramConfigMeta,
        publish_chat_id: str,
        owner_user_id: str,
        base_url: str,
        now_ts: float,
        project_ctx: Mapping[str, Any] | None,
        room_ctx: Mapping[str, Any],
        turn_ctx: Mapping[str, Any] | None,
        ask_turn_seq: int,
        ask_role: str,
        cursor_seq: int,
    ) -> tuple[bool, bool]:
        """Ensure owner DM has a direct question card when publish board is a channel/group.

        Returns `(has_dm_card_now, newly_sent_now)`. Failures record per-DM backoff without blocking channel edits.
        """
        if not owner_user_id or owner_user_id == publish_chat_id:
            return False, False
        q_rid = str(room_ctx["room_id"])
        if self.store.has_telegram_question_target(
            meta.bot_id,
            owner_user_id,
            q_rid,
            ask_turn_seq,
            ask_role,
        ):
            return True, False
        if self._is_dm_backed_off(owner_user_id):
            return False, False
        dm_header, q_opts, q_rec = render_alert_header_html(
            alert_kind="ask_operator",
            base_url=base_url,
            now_ts=now_ts,
            project=project_ctx,
            room=room_ctx,
            turn=turn_ctx,
            reply_via_owner_dm=False,
        )
        dm_mid, dm_res = self._send_new_html_message(owner_user_id, dm_header)
        if dm_mid is None:
            LOGGER.warning(
                "telegram_owner_dm_question_failed owner_id=%s %s",
                owner_user_id,
                _format_cli_error_diag(dm_res),
            )
            self._record_dm_failure(owner_user_id, dm_res.stderr)
            return False, False
        self._clear_dm_failure(owner_user_id)
        ev_pid = (
            str(project_ctx["project_id"])
            if isinstance(project_ctx, Mapping) and project_ctx.get("project_id")
            else (str(room_ctx.get("project_id")) if room_ctx.get("project_id") else None)
        )
        self.store.record_telegram_sent_message(
            bot_id=meta.bot_id,
            chat_id=owner_user_id,
            message_id=dm_mid,
            target_kind="ask_operator",
            rendered_hash="",
            last_event_seq=cursor_seq,
            header_html=dm_header,
            project_id=ev_pid,
            room_id=q_rid,
            ask_turn_seq=ask_turn_seq,
            ask_role=ask_role,
            options=q_opts,
            recommendation=q_rec,
            make_active_board=False,
        )
        return True, True

    def run_outbound_step(
        self,
        *,
        ignore_debounce: bool = False,
        ignore_backoff: bool = False,
    ) -> bool:
        """Execute one outbound synchronization pass; returns True if an API send/edit succeeded."""
        if not ignore_backoff and time.monotonic() < self._outbound_backoff_until:
            return False

        loaded = self._load_bot_meta_and_state()
        if loaded is None:
            self._ready_for_outbound = False
            return False
        meta, state = loaded
        if not state.get("chat_locked") or not state.get("chat_id"):
            self._ready_for_outbound = False
            return False

        self._ready_for_outbound = True
        chat_id = str(state["chat_id"])
        owner_uid = str(state.get("owner_user_id") or "")
        is_non_private_board = chat_id.startswith("-") or chat_id.startswith("@")
        fresh_gen_at_start = self._fresh_board_gen
        had_force_fresh_at_start = self._force_fresh_board.is_set()

        def _destination_still_current() -> bool:
            cur_st = self.store.get_or_init_telegram_bot_state(meta.bot_id)
            return bool(cur_st.get("chat_locked")) and str(cur_st.get("chat_id") or "") == chat_id

        self._maybe_sync_avatar(meta, state)
        if not _destination_still_current():
            self.wake()
            return False

        # Materialize due pickup/opponent timeouts before snapshotting so stall vs pickup alerts stay deterministic.
        self.store.check_expired_opponent_timeouts()

        self._finalize_previous_boards_if_needed(
            meta,
            chat_id,
            state.get("active_message_id"),
        )
        if not ignore_backoff and time.monotonic() < self._outbound_backoff_until:
            return False
        state = self.store.get_or_init_telegram_bot_state(
            meta.bot_id,
            configured_chat_id=meta.configured_chat_id,
            configured_owner_user_id=meta.configured_owner_user_id,
        )
        if not state.get("chat_locked") or str(state.get("chat_id") or "") != chat_id:
            self.wake()
            return False

        base_url = (self._base_url_provider() or "").strip()
        snap_seq, rooms, projects = self.store.list_dashboard_snapshot()
        now_ts = self.store._clock()
        proj_by_id = {str(p["project_id"]): p for p in projects}
        room_by_id = {str(r["room_id"]): r for r in rooms}

        did_work = False
        cursor_seq = int(state.get("last_event_seq") or 0)

        # Drain event pages strictly up to `snap_seq` so no event is ever evaluated against an older snapshot;
        # if concurrent writes append newer events during the pass, take a fresh snapshot before draining them.
        for _snap_round in range(4):
            while True:
                events = self.store.list_telegram_events_since(
                    cursor_seq,
                    limit=64,
                    max_seq=snap_seq,
                )
                if not events:
                    break
                for ev in events:
                    ev_seq = int(ev["event_seq"])
                    alert_kind = classify_telegram_alert_event(ev)
                    if alert_kind is None:
                        cursor_seq = ev_seq
                        continue

                    ev_pid = str(ev["project_id"]) if ev.get("project_id") else None
                    ev_rid = str(ev["room_id"]) if ev.get("room_id") else None
                    live_proj = proj_by_id.get(ev_pid) if ev_pid else None
                    live_room = room_by_id.get(ev_rid) if ev_rid else None
                    if not self._is_alert_event_still_current(alert_kind, ev, live_room, live_proj):
                        cursor_seq = ev_seq
                        self.store.advance_telegram_event_seq(meta.bot_id, cursor_seq)
                        continue

                    proj_ctx = (
                        live_proj
                        if live_proj is not None
                        else (ev.get("project") if isinstance(ev.get("project"), dict) else None)
                    )
                    room_ctx = (
                        live_room
                        if live_room is not None
                        else (ev.get("room") if isinstance(ev.get("room"), dict) else None)
                    )
                    turn_ctx = ev.get("turn") if isinstance(ev.get("turn"), dict) else None

                    stall_ep_for_pickup: tuple[str, float] | None = None
                    if alert_kind == "pickup_timeout" and isinstance(room_ctx, Mapping):
                        t_key_pk = f"p:{ev_pid}" if ev_pid else f"r:{ev_rid}"
                        pk_anchor = float(
                            room_ctx.get("ball_updated_at")
                            or room_ctx.get("last_activity_at")
                            or 0.0
                        )
                        if pk_anchor > 0:
                            if self.store.is_telegram_stall_episode_alerted(
                                meta.bot_id, t_key_pk, pk_anchor
                            ):
                                cursor_seq = ev_seq
                                self.store.advance_telegram_event_seq(meta.bot_id, cursor_seq)
                                continue
                            stall_ep_for_pickup = (t_key_pk, pk_anchor)

                    if not _destination_still_current():
                        if cursor_seq > int(state.get("last_event_seq") or 0):
                            self.store.advance_telegram_event_seq(meta.bot_id, cursor_seq)
                        self.wake()
                        return did_work

                    ask_seq: int | None = None
                    ask_role: str | None = None
                    target_kind = "alert"
                    dm_ready = False
                    dm_unavailable = False
                    if alert_kind == "ask_operator":
                        target_kind = "ask_operator"
                        ask_seq = (
                            int(turn_ctx["seq"])
                            if turn_ctx is not None and turn_ctx.get("seq") is not None
                            else (int(room_ctx.get("turn_count") or 1) if room_ctx else 1)
                        )
                        ev_ball = str(
                            (room_ctx or {}).get("ball")
                            or (ev.get("room") or {}).get("ball")
                            or "operator_dev"
                        )
                        ask_role = "author" if ev_ball == "operator_dev" else "reviewer"
                        if (
                            is_non_private_board
                            and isinstance(room_ctx, Mapping)
                            and owner_uid
                            and owner_uid != chat_id
                        ):
                            dm_ready, _ = self._deliver_owner_dm_question_card_if_needed(
                                meta=meta,
                                publish_chat_id=chat_id,
                                owner_user_id=owner_uid,
                                base_url=base_url,
                                now_ts=now_ts,
                                project_ctx=proj_ctx,
                                room_ctx=room_ctx,
                                turn_ctx=turn_ctx,
                                ask_turn_seq=ask_seq,
                                ask_role=ask_role,
                                cursor_seq=ev_seq,
                            )
                            dm_unavailable = not dm_ready
                        elif is_non_private_board and not owner_uid:
                            dm_unavailable = True

                    header_html, q_opts, q_rec = render_alert_header_html(
                        alert_kind=alert_kind,
                        base_url=base_url,
                        now_ts=now_ts,
                        project=proj_ctx,
                        room=room_ctx,
                        turn=turn_ctx,
                        reply_via_owner_dm=dm_ready,
                        owner_dm_unavailable=dm_unavailable,
                    )
                    full_html, sem_hash = compose_full_telegram_html(
                        header_html=header_html,
                        projects=projects,
                        rooms=rooms,
                        base_url=base_url,
                        now_ts=now_ts,
                    )
                    if not _destination_still_current():
                        if cursor_seq > int(state.get("last_event_seq") or 0):
                            self.store.advance_telegram_event_seq(meta.bot_id, cursor_seq)
                        self.wake()
                        return did_work
                    sent_mid, send_res = self._send_new_html_message(chat_id, full_html)
                    if sent_mid is None:
                        LOGGER.warning(
                            "telegram_alert_send_failed event_seq=%d kind=%s %s",
                            ev_seq,
                            alert_kind,
                            _format_cli_error_diag(send_res),
                        )
                        if cursor_seq > int(state.get("last_event_seq") or 0):
                            self.store.advance_telegram_event_seq(meta.bot_id, cursor_seq)
                        self._record_outbound_failure(send_res.stderr)
                        return did_work

                    self._clear_outbound_failure()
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
                        stall_episode=stall_ep_for_pickup,
                        make_active_board=True,
                    )
                    cursor_seq = ev_seq
                    did_work = True
                    if (
                        state.get("destination_changed")
                        or not state.get("chat_locked")
                        or str(state.get("chat_id") or "") != chat_id
                    ):
                        self.wake()
                        return did_work
                    self._finalize_previous_boards_if_needed(
                        meta,
                        chat_id,
                        state.get("active_message_id"),
                    )
                    if not ignore_backoff and time.monotonic() < self._outbound_backoff_until:
                        return did_work

                if cursor_seq > int(state.get("last_event_seq") or 0):
                    self.store.advance_telegram_event_seq(meta.bot_id, cursor_seq)
                    state = self.store.get_or_init_telegram_bot_state(
                        meta.bot_id,
                        configured_chat_id=meta.configured_chat_id,
                        configured_owner_user_id=meta.configured_owner_user_id,
                    )
                if len(events) < 64:
                    break

            if not self.store.list_telegram_events_since(snap_seq, limit=1):
                break
            if _snap_round >= 3:
                self.wake()
                break
            snap_seq, rooms, projects = self.store.list_dashboard_snapshot()
            now_ts = self.store._clock()
            proj_by_id = {str(p["project_id"]): p for p in projects}
            room_by_id = {str(r["room_id"]): r for r in rooms}

        def _ensure_open_questions_restored() -> bool:
            nonlocal state, did_work, snap_seq, rooms, projects, now_ts, proj_by_id, room_by_id
            restored_board = False
            snapshot_stale = False
            for is_p_q, obj_q in [(True, p) for p in projects if p.get("status") != "completed"] + [
                (False, r) for r in rooms if not r.get("project_id") and r.get("ball") != "done"
            ]:
                if not _destination_still_current():
                    self.wake()
                    return restored_board
                q_room = (
                    obj_q.get("active_room")
                    if is_p_q and isinstance(obj_q.get("active_room"), dict)
                    else (None if is_p_q else obj_q)
                )
                if not isinstance(q_room, dict):
                    continue
                q_ball = str(q_room.get("ball") or "")
                if q_ball not in ("operator_dev", "operator_rev") or q_room.get("operator_answered"):
                    continue
                q_rid = str(q_room["room_id"])
                q_seq = int(q_room.get("turn_count") or 1)
                q_role = "author" if q_ball == "operator_dev" else "reviewer"
                need_board_q = not self.store.has_telegram_question_target(
                    meta.bot_id,
                    chat_id,
                    q_rid,
                    q_seq,
                    q_role,
                )
                need_dm_q = bool(
                    is_non_private_board
                    and owner_uid
                    and owner_uid != chat_id
                    and not self.store.has_telegram_question_target(
                        meta.bot_id,
                        owner_uid,
                        q_rid,
                        q_seq,
                        q_role,
                    )
                    and not self._is_dm_backed_off(owner_uid)
                )
                if not need_board_q and not need_dm_q:
                    continue
                full_q_room = self.store.get_room(q_rid)
                q_turn = (
                    full_q_room.get("latest_turn")
                    if isinstance(full_q_room.get("latest_turn"), dict)
                    else None
                )
                live_q_ball = str(full_q_room.get("ball") or "")
                live_q_role = (
                    "author"
                    if live_q_ball == "operator_dev"
                    else ("reviewer" if live_q_ball == "operator_rev" else "")
                )
                if (
                    live_q_ball not in ("operator_dev", "operator_rev")
                    or live_q_role != q_role
                    or bool(full_q_room.get("operator_answered"))
                    or int(full_q_room.get("turn_count") or 0) != q_seq
                    or not isinstance(q_turn, dict)
                    or int(q_turn.get("seq") or 0) != q_seq
                    or str(q_turn.get("action") or "") != "ask_operator"
                ):
                    snapshot_stale = True
                    continue
                dm_ready_q = bool(
                    is_non_private_board
                    and owner_uid
                    and owner_uid != chat_id
                    and self.store.has_telegram_question_target(
                        meta.bot_id,
                        owner_uid,
                        q_rid,
                        q_seq,
                        q_role,
                    )
                )
                dm_newly_sent = False
                if need_dm_q:
                    dm_ready_q, dm_newly_sent = self._deliver_owner_dm_question_card_if_needed(
                        meta=meta,
                        publish_chat_id=chat_id,
                        owner_user_id=owner_uid,
                        base_url=base_url,
                        now_ts=now_ts,
                        project_ctx=obj_q if is_p_q else None,
                        room_ctx=full_q_room,
                        turn_ctx=q_turn,
                        ask_turn_seq=q_seq,
                        ask_role=q_role,
                        cursor_seq=cursor_seq,
                    )
                if need_board_q:
                    dm_unavail_q = bool(is_non_private_board and not dm_ready_q)
                    header_html_q, q_opts_q, q_rec_q = render_alert_header_html(
                        alert_kind="ask_operator",
                        base_url=base_url,
                        now_ts=now_ts,
                        project=obj_q if is_p_q else None,
                        room=full_q_room,
                        turn=q_turn,
                        reply_via_owner_dm=dm_ready_q,
                        owner_dm_unavailable=dm_unavail_q,
                    )
                    full_html_q, sem_hash_q = compose_full_telegram_html(
                        header_html=header_html_q,
                        projects=projects,
                        rooms=rooms,
                        base_url=base_url,
                        now_ts=now_ts,
                    )
                    if not _destination_still_current():
                        self.wake()
                        return restored_board
                    sent_mid_q, send_res_q = self._send_new_html_message(chat_id, full_html_q)
                    if sent_mid_q is None:
                        self._record_outbound_failure(send_res_q.stderr)
                        return restored_board
                    self._clear_outbound_failure()
                    state = self.store.record_telegram_sent_message(
                        bot_id=meta.bot_id,
                        chat_id=chat_id,
                        message_id=sent_mid_q,
                        target_kind="ask_operator",
                        rendered_hash=sem_hash_q,
                        last_event_seq=cursor_seq,
                        header_html=header_html_q,
                        project_id=str(obj_q["project_id"]) if is_p_q else None,
                        room_id=q_rid,
                        ask_turn_seq=q_seq,
                        ask_role=q_role,
                        options=q_opts_q,
                        recommendation=q_rec_q,
                        make_active_board=True,
                    )
                    did_work = True
                    restored_board = True
                    if (
                        state.get("destination_changed")
                        or not state.get("chat_locked")
                        or str(state.get("chat_id") or "") != chat_id
                    ):
                        self.wake()
                        return restored_board
                    self._finalize_previous_boards_if_needed(
                        meta,
                        chat_id,
                        state.get("active_message_id"),
                    )
                    if not ignore_backoff and time.monotonic() < self._outbound_backoff_until:
                        return restored_board
                elif dm_newly_sent and state.get("active_message_id") is not None:
                    # Update stored channel question header so next board edit reflects confirmed DM card delivery!
                    cur_act_mid = int(state["active_message_id"])
                    cur_tgt = self.store.get_telegram_message_target(meta.bot_id, chat_id, cur_act_mid)
                    if (
                        cur_tgt is not None
                        and cur_tgt.get("target_kind") == "ask_operator"
                        and str(cur_tgt.get("room_id") or "") == q_rid
                        and int(cur_tgt.get("ask_turn_seq") or 0) == q_seq
                    ):
                        upd_hdr, upd_opts, upd_rec = render_alert_header_html(
                            alert_kind="ask_operator",
                            base_url=base_url,
                            now_ts=now_ts,
                            project=obj_q if is_p_q else None,
                            room=full_q_room,
                            turn=q_turn,
                            reply_via_owner_dm=True,
                            owner_dm_unavailable=False,
                        )
                        state = self.store.record_telegram_sent_message(
                            bot_id=meta.bot_id,
                            chat_id=chat_id,
                            message_id=cur_act_mid,
                            target_kind="ask_operator",
                            rendered_hash="",
                            last_event_seq=cursor_seq,
                            header_html=upd_hdr,
                            project_id=str(obj_q["project_id"]) if is_p_q else None,
                            room_id=q_rid,
                            ask_turn_seq=q_seq,
                            ask_role=q_role,
                            options=upd_opts,
                            recommendation=upd_rec,
                            make_active_board=True,
                        )
            if snapshot_stale:
                snap_seq, rooms, projects = self.store.list_dashboard_snapshot()
                now_ts = self.store._clock()
                proj_by_id = {str(p["project_id"]): p for p in projects}
                room_by_id = {str(r["room_id"]): r for r in rooms}
            return restored_board

        _ensure_open_questions_restored()
        if not _destination_still_current():
            self.wake()
            return did_work
        if not ignore_backoff and time.monotonic() < self._outbound_backoff_until:
            return did_work

        # Scan active projects & standalone rooms for newly crossed stall episodes (at most 1 alert per episode).
        for is_p, obj in [(True, p) for p in projects if p.get("status") != "completed"] + [
            (False, r) for r in rooms if not r.get("project_id") and r.get("ball") != "done"
        ]:
            if obj.get("activity_state") != "stalled":
                continue
            chk_room = (
                obj.get("active_room")
                if is_p and isinstance(obj.get("active_room"), dict)
                else (None if is_p else obj)
            )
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
            if not _destination_still_current():
                self.wake()
                return did_work
            sent_mid, send_res = self._send_new_html_message(chat_id, full_html)
            if sent_mid is None:
                LOGGER.warning(
                    "telegram_stall_send_failed target=%s %s",
                    t_key,
                    _format_cli_error_diag(send_res),
                )
                self._record_outbound_failure(send_res.stderr)
                return did_work

            self._clear_outbound_failure()
            state = self.store.record_telegram_sent_message(
                bot_id=meta.bot_id,
                chat_id=chat_id,
                message_id=sent_mid,
                target_kind="alert",
                rendered_hash=sem_hash,
                last_event_seq=cursor_seq,
                header_html=header_html,
                project_id=str(obj["project_id"]) if is_p else None,
                room_id=(
                    str(obj["room_id"])
                    if not is_p
                    else (str(chk_room["room_id"]) if isinstance(chk_room, dict) else None)
                ),
                stall_episode=(t_key, float(ep_anchor)),
                make_active_board=True,
            )
            did_work = True
            if (
                state.get("destination_changed")
                or not state.get("chat_locked")
                or str(state.get("chat_id") or "") != chat_id
            ):
                self.wake()
                return did_work
            self._finalize_previous_boards_if_needed(
                meta,
                chat_id,
                state.get("active_message_id"),
            )
            if not ignore_backoff and time.monotonic() < self._outbound_backoff_until:
                return did_work

        if not _destination_still_current():
            self.wake()
            return did_work

        force_fresh = self._force_fresh_board.is_set()
        if (
            did_work
            and had_force_fresh_at_start
            and self._fresh_board_gen == fresh_gen_at_start
        ):
            self._force_fresh_board.clear()
            force_fresh = False
        if (force_fresh or state.get("active_message_id") is None) and not did_work:
            fresh_gen_before_send = self._fresh_board_gen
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
            state = self.store.record_telegram_sent_message(
                bot_id=meta.bot_id,
                chat_id=chat_id,
                message_id=sent_mid,
                target_kind="status",
                rendered_hash=sem_hash,
                last_event_seq=cursor_seq,
                header_html=header_html,
                make_active_board=True,
            )
            if (
                state.get("destination_changed")
                or not state.get("chat_locked")
                or str(state.get("chat_id") or "") != chat_id
            ):
                self.wake()
                return True
            if force_fresh and self._fresh_board_gen == fresh_gen_before_send:
                self._force_fresh_board.clear()
            self._finalize_previous_boards_if_needed(
                meta,
                chat_id,
                state.get("active_message_id"),
            )
            return True

        if did_work:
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

        if not _destination_still_current():
            self.wake()
            return False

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
        if sem_hash == state.get("last_rendered_hash"):
            return False

        edit_res = self._edit_html_message(chat_id, int(active_mid), full_html)
        if edit_res.returncode == 0:
            self._clear_outbound_failure()
            self.store.record_telegram_board_edit(
                bot_id=meta.bot_id,
                message_id=int(active_mid),
                rendered_hash=sem_hash,
                last_event_seq=cursor_seq,
                chat_id=chat_id,
            )
            return True

        if _is_message_gone_error(edit_res.stderr):
            LOGGER.info("telegram_active_board_deleted message_id=%s", active_mid)
            self._clear_outbound_failure()
            self.store.clear_telegram_lost_active_message(
                meta.bot_id,
                int(active_mid),
                last_event_seq=cursor_seq,
                chat_id=chat_id,
            )
            # If the deleted message was an open unanswered question card, restore the question card immediately!
            if _ensure_open_questions_restored():
                return True
            return False

        LOGGER.warning(
            "telegram_board_edit_failed message_id=%s %s",
            active_mid,
            _format_cli_error_diag(edit_res),
        )
        self._record_outbound_failure(edit_res.stderr)
        return False

    def _send_inbound_feedback(
        self,
        reply_chat: str,
        allowed_chat: str,
        html_body: str,
    ) -> None:
        clean_target = str(reply_chat or "").strip()
        if not clean_target:
            return
        if clean_target == allowed_chat and time.monotonic() < self._outbound_backoff_until:
            return
        if self._is_dm_backed_off(clean_target):
            return
        mid, fb_res = self._send_new_html_message(clean_target, html_body, silent=True)
        if mid is None:
            if clean_target == allowed_chat:
                self._record_outbound_failure(fb_res.stderr)
            self._record_dm_failure(clean_target, fb_res.stderr)
        else:
            self._clear_dm_failure(clean_target)

    def run_inbound_step(
        self,
        *,
        poll_timeout_override: int | None = None,
        ignore_backoff: bool = False,
    ) -> int:
        """Fetch one `getUpdates` batch and commit each update sequentially with its offset."""
        if not ignore_backoff and time.monotonic() < self._inbound_backoff_until:
            return 0

        loaded = self._load_bot_meta_and_state()
        if loaded is None:
            return 0
        meta, state = loaded
        allowed_chat = str(state["chat_id"] or "") if state.get("chat_locked") else ""

        eff_wait = self.poll_timeout_sec if poll_timeout_override is None else max(0, int(poll_timeout_override))
        next_offset = int(state.get("next_update_id") or 0)
        cmd = [self._cli_executable_arg(), "-g", str(self.config_path), "-u", "-w", str(eff_wait)]
        if next_offset > 0:
            cmd.extend(["-o", str(next_offset)])

        with self._poll_lock:
            res = self._cli_runner(cmd, None, float(eff_wait + 25))
        if res.returncode != 0:
            LOGGER.warning("telegram_inbound_poll_failed %s", _format_cli_error_diag(res))
            self._record_inbound_failure(res.stderr)
            return 0
        self._clear_inbound_failure()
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
            msg_in = upd.get("message") if isinstance(upd.get("message"), Mapping) else None
            if msg_in is not None:
                c_in = msg_in.get("chat")
                if isinstance(c_in, Mapping) and str(c_in.get("type") or "") == "private" and c_in.get("id") is not None:
                    # User initiated/messaged the bot in private DM -> clear ONLY unstarted-DM (403) cooldown, never 429 rate_limit!
                    dm_cid = str(c_in["id"]).strip()
                    if self._dm_backoff_reason_by_chat.get(dm_cid) == "unstarted_dm":
                        self._clear_dm_failure(dm_cid)

            outcome = self.store.process_telegram_inbound_update(
                bot_id=meta.bot_id,
                allowed_chat_id=allowed_chat,
                update_id=int(upd["update_id"]),
                update_obj=upd,
                has_configured_chat=bool(meta.configured_chat_id),
                configured_owner_user_id=meta.configured_owner_user_id,
            )
            processed += 1
            st = outcome.get("status")
            reply_chat = str(outcome.get("reply_chat_id") or allowed_chat or "")
            if st in ("send_fresh_board", "migrated_to_channel", "bound_via_code"):
                dest_switched = False
                if outcome.get("chat_id"):
                    new_cid = str(outcome["chat_id"])
                    dest_switched = new_cid != allowed_chat
                    allowed_chat = new_cid
                    self._has_locked_chat = True
                self.request_fresh_board(destination_changed=dest_switched)
                if st == "bound_via_code" and reply_chat:
                    self._send_inbound_feedback(
                        reply_chat,
                        allowed_chat,
                        _esc("✅ Чат владельца подтверждён — подключаю живое табло Cross-Review."),
                    )
            elif st == "accepted" and reply_chat:
                self.wake()
                role_lbl = "Автора" if outcome.get("target_role") == "author" else "Ревьюера"
                t_seq = outcome.get("ask_turn_seq")
                ack = (
                    f"✅ Ответ записан для {role_lbl} (ход №{t_seq}) — модель уже получает сигнал продолжения."
                )
                self._send_inbound_feedback(reply_chat, allowed_chat, _esc(ack))
            elif st == "stale_question" and reply_chat:
                t_seq = outcome.get("ask_turn_seq")
                msg = (
                    f"ℹ️ Вопрос хода №{t_seq} уже закрыт или ушёл вперёд — ответ не записан, чтобы не задеть другой шаг."
                )
                self._send_inbound_feedback(reply_chat, allowed_chat, _esc(msg))
            elif st == "invalid_option_index" and reply_chat:
                max_opt = outcome.get("max_option")
                msg = (
                    f"ℹ️ В этом вопросе варианты 1–{max_opt}. Ответь реплаем на сообщение вопроса номером от 1 до {max_opt} или своим текстом."
                )
                self._send_inbound_feedback(reply_chat, allowed_chat, _esc(msg))
            elif st == "not_a_question" and reply_chat:
                msg = "ℹ️ Это сообщение не ждёт решения. Смахни (Reply) карточку открытого вопроса или отправь /status."
                self._send_inbound_feedback(reply_chat, allowed_chat, _esc(msg))
            elif st == "hint_need_reply" and reply_chat:
                msg = "↩️ Чтобы ответить модели, смахни нужное сообщение с вопросом (Reply). Для свежего табло отправь /status."
                self._send_inbound_feedback(reply_chat, allowed_chat, _esc(msg))
            elif st == "owner_not_bound" and reply_chat:
                msg = "🔒 Для ответов с телефона привяжи личный аккаунт владельца командой /bind <КОД> из веб-панели или укажи TELEGRAM_OWNER_ID."
                self._send_inbound_feedback(reply_chat, allowed_chat, _esc(msg))
            elif st == "anonymous_sender_rejected" and reply_chat:
                msg = "🔒 Анонимный пост канала не может принять решение за оператора — ответь реплаем в личном диалоге с ботом (или включи подпись автора поста)."
                self._send_inbound_feedback(reply_chat, allowed_chat, _esc(msg))
        return processed

    def _outbound_loop(self) -> None:
        while not self._stop.is_set():
            with self._out_cond:
                gen_before = self._wake_gen
            try:
                self.run_outbound_step()
            except Exception:
                LOGGER.exception("telegram_outbound_unexpected_error")
                self._record_outbound_failure("")

            if self._stop.is_set():
                break
            with self._out_cond:
                if self._stop.is_set():
                    break
                now_mono = time.monotonic()
                if self._outbound_backoff_until > now_mono:
                    # Always sleep through rate-limit backoff even when _force_fresh_board or _wake_gen is pending!
                    wait_backoff = min(
                        self.refresh_interval_sec,
                        max(0.2, self._outbound_backoff_until - now_mono),
                    )
                    self._out_cond.wait(timeout=wait_backoff)
                elif not self._ready_for_outbound:
                    # Preserve _force_fresh_board without busy-spinning while waiting for CLI install, config fix, or chat bind!
                    if self._wake_gen == gen_before:
                        self._out_cond.wait(timeout=min(self.refresh_interval_sec, 5.0))
                elif self._wake_gen == gen_before and not self._force_fresh_board.is_set():
                    wait_sec = self.refresh_interval_sec
                    if self._debounce_retry_until > now_mono:
                        wait_sec = min(wait_sec, max(0.05, self._debounce_retry_until - now_mono))
                    self._out_cond.wait(timeout=wait_sec)

    def _inbound_loop(self) -> None:
        while not self._stop.is_set():
            if not self._is_cli_ready():
                self._stop.wait(5.0)
                continue
            now_mono = time.monotonic()
            if self._inbound_backoff_until > now_mono:
                self._stop.wait(min(60.0, max(0.2, self._inbound_backoff_until - now_mono)))
                continue
            t0 = time.monotonic()
            try:
                count = self.run_inbound_step()
                elapsed = time.monotonic() - t0
                if self._inbound_backoff_until > time.monotonic():
                    continue
                if count == 0 and (self.poll_timeout_sec == 0 or elapsed < 1.0):
                    self._stop.wait(2.0 if self._has_locked_chat else 5.0)
            except Exception:
                LOGGER.exception("telegram_inbound_unexpected_error")
                self._stop.wait(3.0)
