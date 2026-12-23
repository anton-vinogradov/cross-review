"""Single-page local status dashboard with XSS-safe DOM rendering."""

from __future__ import annotations


DASHBOARD_HTML = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Кросс-ревью моделей — статус сессии</title>
  <style>
    :root {
      --bg: #f6f7f9;
      --card: #ffffff;
      --border: #d8dee6;
      --text: #1b2430;
      --muted: #5b6777;
      --dev: #1d4ed8;
      --dev-bg: #dbeafe;
      --rev: #6d28d9;
      --rev-bg: #ede9fe;
      --human: #b45309;
      --human-bg: #fef3c7;
      --ok: #15803d;
      --ok-bg: #dcfce7;
      --stop: #b91c1c;
      --stop-bg: #fee2e2;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.45;
    }
    header {
      background: var(--card);
      border-bottom: 1px solid var(--border);
      padding: 14px 24px;
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
      align-items: center;
      justify-content: space-between;
    }
    h1 { font-size: 18px; margin: 0; }
    main { max-width: 1140px; margin: 20px auto; padding: 0 20px 40px; }
    .row { display: flex; gap: 14px; flex-wrap: wrap; align-items: center; }
    .grid-2 {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(320px, 1fr));
      gap: 16px;
      margin-top: 16px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      margin-top: 16px;
    }
    .grid-2 .card { margin-top: 0; }
    .banner {
      border-radius: 10px;
      padding: 18px 20px;
      border: 2px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
      justify-content: space-between;
      align-items: center;
    }
    .banner.developer_turn { background: var(--dev-bg); border-color: var(--dev); }
    .banner.reviewer_turn { background: var(--rev-bg); border-color: var(--rev); }
    .banner.needs_human { background: var(--human-bg); border-color: var(--human); }
    .banner.accepted { background: var(--ok-bg); border-color: var(--ok); }
    .banner.stopped, .banner.stop_requested { background: var(--stop-bg); border-color: var(--stop); }
    .turn-title { font-size: 22px; font-weight: 700; }
    .badge {
      display: inline-block;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      background: #e5e7eb;
      color: #1f2937;
    }
    .badge.running { background: var(--dev-bg); color: var(--dev); }
    .badge.waiting { background: #e0f2fe; color: #0369a1; }
    .badge.needs_human { background: var(--human-bg); color: var(--human); }
    .badge.disconnected, .badge.failed, .badge.open { background: var(--stop-bg); color: var(--stop); }
    .badge.resolved, .badge.passed, .badge.finished { background: var(--ok-bg); color: var(--ok); }
    .badge.stop_requested { background: var(--stop-bg); color: var(--stop); }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 12.5px;
      word-break: break-all;
    }
    .muted { color: var(--muted); font-size: 13px; }
    h2 { font-size: 15px; margin: 0 0 10px; }
    dl { display: grid; grid-template-columns: 155px 1fr; gap: 6px 10px; margin: 0; font-size: 13.5px; }
    dt { color: var(--muted); }
    dd { margin: 0; }
    table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
    th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; }
    input, select, textarea, button {
      font: inherit;
      font-size: 13.5px;
      padding: 7px 10px;
      border: 1px solid var(--border);
      border-radius: 6px;
    }
    textarea { width: 100%; min-height: 68px; resize: vertical; }
    button {
      cursor: pointer;
      background: #1f2937;
      color: #ffffff;
      border-color: #1f2937;
      font-weight: 600;
    }
    button.secondary { background: #ffffff; color: var(--text); border-color: var(--border); }
    button.danger { background: var(--stop); border-color: var(--stop); }
    button.success { background: var(--ok); border-color: var(--ok); }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
    .msg-item { border-left: 3px solid var(--border); padding: 8px 12px; margin-bottom: 10px; background: #fafbfc; }
    .error-box { color: var(--stop); font-size: 13px; margin-top: 8px; }
  </style>
</head>
<body>
  <header>
    <h1>Кросс-ревью моделей</h1>
    <div class="row">
      <label class="muted" for="sessionSelect">Сессия:</label>
      <select id="sessionSelect"></select>
      <input id="humanTokenInput" type="password" placeholder="Токен человека (для кнопок)" style="width:230px">
      <button id="saveTokenBtn" class="secondary" type="button">Сохранить токен</button>
    </div>
  </header>
  <main>
    <div id="emptyState" class="card" style="display:none">Активных сессий пока нет. Создайте сессию через CLI.</div>
    <div id="sessionView" style="display:none">
      <div id="turnBanner" class="banner">
        <div>
          <div id="bannerTitle" class="turn-title"></div>
          <div id="bannerSub" class="muted"></div>
        </div>
        <div class="row">
          <span id="pauseBadge" class="badge" style="display:none">ПАУЗА ВКЛЮЧЕНА</span>
          <span id="roundBadge" class="badge"></span>
          <span id="versionBadge" class="muted mono"></span>
        </div>
      </div>

      <div class="grid-2">
        <div class="card">
          <h2>Разработчик</h2>
          <div id="devCard"></div>
        </div>
        <div class="card">
          <h2>Ревьюер</h2>
          <div id="revCard"></div>
        </div>
      </div>

      <div class="grid-2">
        <div class="card">
          <h2>Задача и версии Git</h2>
          <dl id="gitInfo"></dl>
        </div>
        <div class="card">
          <h2>Обязательные и выполненные проверки</h2>
          <div id="checksInfo"></div>
        </div>
      </div>

      <div class="card">
        <h2>Замечания и их судьба</h2>
        <div id="findingsContainer"></div>
      </div>

      <div class="card">
        <h2>Управление человеком</h2>
        <div class="row" style="margin-bottom:10px">
          <button id="pauseBtn" class="secondary" type="button">Пауза</button>
          <button id="acceptBtn" class="success" type="button">Принять переданный SHA</button>
          <button id="stopBtn" class="danger" type="button">Стоп</button>
        </div>
        <div style="margin-top:10px">
          <textarea id="humanNote" placeholder="Указание для следующего хода или причина решения"></textarea>
          <div class="row" style="margin-top:8px">
            <label class="muted" for="nextRoleSelect">Следующая роль:</label>
            <select id="nextRoleSelect">
              <option value="developer">Разработчик</option>
              <option value="reviewer">Ревьюер</option>
            </select>
            <label class="muted" for="addRoundsInput">Добавить раундов:</label>
            <input id="addRoundsInput" type="number" min="0" max="20" value="0" style="width:74px">
            <button id="resolveBtn" type="button">Передать ход с указанием</button>
          </div>
        </div>
        <div id="controlError" class="error-box"></div>
      </div>

      <div class="card">
        <h2>История ходов</h2>
        <div id="messagesContainer"></div>
      </div>
    </div>
  </main>

  <script>
    const STATUS_LABELS = {
      developer_turn: "Ход разработчика",
      reviewer_turn: "Ход ревьюера",
      needs_human: "Нужен человек",
      accepted: "Принято",
      stop_requested: "Остановка запрошена",
      stopped: "Остановлено"
    };

    let currentSessionId = null;
    let currentSession = null;

    function parseHashParams() {
      if (!location.hash || location.hash.length < 2) return;
      const params = new URLSearchParams(location.hash.slice(1));
      const sid = params.get("session");
      const tok = params.get("human_token");
      if (sid) currentSessionId = sid;
      if (tok) {
        sessionStorage.setItem("xreview_human_token", tok);
        history.replaceState(null, "", location.pathname + (sid ? "#session=" + encodeURIComponent(sid) : ""));
      }
    }

    function getHumanToken() {
      return sessionStorage.getItem("xreview_human_token") || "";
    }

    function el(tag, className, text) {
      const node = document.createElement(tag);
      if (className) node.className = className;
      if (text !== undefined && text !== null) node.textContent = String(text);
      return node;
    }

    function makeReqId() {
      return "ui-" + Date.now() + "-" + Math.random().toString(16).slice(2, 10);
    }

    function renderParticipant(container, p) {
      container.replaceChildren();
      const top = el("div", "row");
      top.appendChild(el("strong", "", p.client));
      top.appendChild(el("span", "badge " + p.process_state, p.label));
      container.appendChild(top);

      const meta = el("div", "muted", "");
      meta.style.marginTop = "8px";
      const parts = [];
      if (p.last_signal_ago_sec !== null && p.last_signal_ago_sec !== undefined) {
        parts.push("последний сигнал: " + p.last_signal_ago_sec + " с назад");
      } else {
        parts.push("сигналов ещё не было");
      }
      if (p.turn_duration_sec !== null && p.turn_duration_sec !== undefined) {
        parts.push("длительность хода: " + p.turn_duration_sec + " с");
      }
      meta.textContent = parts.join(" · ");
      container.appendChild(meta);
    }

    function addDlRow(dl, label, value, isMono) {
      dl.appendChild(el("dt", "", label));
      dl.appendChild(el("dd", isMono ? "mono" : "", value || "—"));
    }

    function renderSession(s) {
      currentSession = s;
      document.getElementById("emptyState").style.display = "none";
      document.getElementById("sessionView").style.display = "block";

      const banner = document.getElementById("turnBanner");
      banner.className = "banner " + s.display_status;
      document.getElementById("bannerTitle").textContent =
        (STATUS_LABELS[s.display_status] || s.display_status) + " — " + s.title;
      document.getElementById("bannerSub").textContent =
        s.status_reason ? ("Причина: " + s.status_reason) : ("Цель: " + s.goal);

      const pauseBadge = document.getElementById("pauseBadge");
      pauseBadge.style.display = s.paused ? "inline-block" : "none";
      document.getElementById("roundBadge").textContent =
        "Раунд " + s.round_number + " из " + s.max_rounds + " · ход #" + s.turn_number;
      document.getElementById("versionBadge").textContent = "v" + s.state_version;

      renderParticipant(document.getElementById("devCard"), s.participants.developer);
      renderParticipant(document.getElementById("revCard"), s.participants.reviewer);

      const gitDl = document.getElementById("gitInfo");
      gitDl.replaceChildren();
      addDlRow(gitDl, "Цель", s.goal, false);
      addDlRow(gitDl, "Базовый SHA", s.base_sha, true);
      addDlRow(gitDl, "Предыдущий SHA", s.previous_reviewed_sha, true);
      addDlRow(gitDl, "Переданный SHA", s.submitted_head_sha, true);
      addDlRow(gitDl, "Принятый SHA", s.accepted_sha, true);
      if (s.human_note) addDlRow(gitDl, "Указание человека", s.human_note, false);

      const checksDiv = document.getElementById("checksInfo");
      checksDiv.replaceChildren();
      const reqText = s.required_checks.length ? s.required_checks.join(", ") : "не заданы";
      checksDiv.appendChild(el("div", "muted", "Обязательные проверки: " + reqText));
      if (!s.version_checks.length) {
        const empty = el("div", "muted", "Для текущей версии отчётов о проверках пока нет.");
        empty.style.marginTop = "8px";
        checksDiv.appendChild(empty);
      } else {
        const list = el("div", "");
        list.style.marginTop = "8px";
        for (const chk of s.version_checks) {
          const item = el("div", "row");
          item.style.marginBottom = "6px";
          item.appendChild(el("span", "badge " + chk.status, chk.status));
          item.appendChild(el("strong", "mono", chk.name));
          item.appendChild(el("span", "muted", "(" + chk.actor + ") " + (chk.summary || "")));
          list.appendChild(item);
        }
        checksDiv.appendChild(list);
      }

      const fDiv = document.getElementById("findingsContainer");
      fDiv.replaceChildren();
      if (!s.findings.length) {
        fDiv.appendChild(el("div", "muted", "Замечаний пока нет."));
      } else {
        const tbl = el("table");
        const thead = el("thead");
        const hr = el("tr");
        for (const h of ["ID", "Статус", "Место", "Суть и проверка", "Версии"]) {
          hr.appendChild(el("th", "", h));
        }
        thead.appendChild(hr);
        tbl.appendChild(thead);
        const tbody = el("tbody");
        for (const f of s.findings) {
          const tr = el("tr");
          tr.appendChild(el("td", "mono", f.id));
          const stTd = el("td");
          stTd.appendChild(el("span", "badge " + f.status, f.status === "open" ? "открыто" : "закрыто"));
          tr.appendChild(stTd);
          tr.appendChild(el("td", "mono", f.location));
          const probTd = el("td");
          probTd.appendChild(el("div", "", f.problem));
          probTd.appendChild(el("div", "muted", "Проверка: " + f.verify));
          tr.appendChild(probTd);
          const verText = "открыто: r" + f.opened_round + " (" + f.opened_sha.slice(0, 8) + ")" +
            (f.resolved_sha ? (" -> закрыто: r" + f.resolved_round + " (" + f.resolved_sha.slice(0, 8) + ")") : "");
          tr.appendChild(el("td", "mono", verText));
          tbody.appendChild(tr);
        }
        tbl.appendChild(tbody);
        fDiv.appendChild(tbl);
      }

      const closed = s.status === "accepted" || s.status === "stopped";
      const pauseBtn = document.getElementById("pauseBtn");
      pauseBtn.disabled = closed;
      pauseBtn.textContent = s.paused ? "Снять паузу" : "Пауза";

      const acceptBtn = document.getElementById("acceptBtn");
      acceptBtn.disabled = closed || !s.submitted_head_sha;
      acceptBtn.textContent = s.submitted_head_sha
        ? ("Принять " + s.submitted_head_sha.slice(0, 8))
        : "Принять (нет коммита)";

      document.getElementById("stopBtn").disabled = closed;
      document.getElementById("resolveBtn").disabled = closed;
      const revOption = document.querySelector("#nextRoleSelect option[value='reviewer']");
      revOption.disabled = !s.submitted_head_sha;
      if (!s.submitted_head_sha) {
        document.getElementById("nextRoleSelect").value = "developer";
      }

      const mDiv = document.getElementById("messagesContainer");
      mDiv.replaceChildren();
      if (!s.messages.length) {
        mDiv.appendChild(el("div", "muted", "Сообщений пока нет."));
      } else {
        for (const m of s.messages) {
          const box = el("div", "msg-item");
          const head = el("div", "row");
          head.appendChild(el("strong", "", m.actor + " · " + m.decision));
          head.appendChild(el("span", "muted", "раунд " + m.round_number + " · ход #" + m.turn_number));
          if (m.head_sha) head.appendChild(el("span", "mono muted", m.head_sha.slice(0, 12)));
          box.appendChild(head);
          const body = el("div", "", m.summary);
          body.style.marginTop = "4px";
          box.appendChild(body);
          if (m.checks && m.checks.length) {
            box.appendChild(el("div", "muted", "Проверки: " + m.checks.join("; ")));
          }
          mDiv.appendChild(box);
        }
      }
    }

    async function sendControl(payload) {
      const errBox = document.getElementById("controlError");
      errBox.textContent = "";
      if (!currentSession) return;
      const token = getHumanToken();
      if (!token) {
        errBox.textContent = "Введите и сохраните токен человека в верхней панели.";
        return;
      }
      const body = Object.assign({
        request_id: makeReqId(),
        expected_state_version: currentSession.state_version
      }, payload);
      const resp = await fetch("/api/sessions/" + encodeURIComponent(currentSession.session_id) + "/control", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "Authorization": "Bearer " + token
        },
        body: JSON.stringify(body)
      });
      const data = await resp.json();
      if (!resp.ok) {
        errBox.textContent = (data && data.error) ? (data.code + ": " + data.error) : ("HTTP " + resp.status);
        await pollSessions();
        return;
      }
      document.getElementById("humanNote").value = "";
      document.getElementById("addRoundsInput").value = "0";
      renderSession(data.session);
    }

    async function pollSessions() {
      try {
        const headers = {};
        const tok = getHumanToken();
        if (tok) headers["Authorization"] = "Bearer " + tok;
        const resp = await fetch("/api/sessions", { headers });
        const emptyBox = document.getElementById("emptyState");
        if (resp.status === 401) {
          document.getElementById("sessionSelect").replaceChildren();
          emptyBox.textContent = "Сервер требует токен доступа. Введите токен человека или администратора в верхней панели и нажмите «Сохранить токен».";
          emptyBox.style.display = "block";
          document.getElementById("sessionView").style.display = "none";
          return;
        }
        if (!resp.ok) return;
        const data = await resp.json();
        const list = data.sessions || [];
        const sel = document.getElementById("sessionSelect");
        if (!list.length) {
          sel.replaceChildren();
          emptyBox.textContent = "Активных сессий пока нет. Создайте сессию через CLI.";
          emptyBox.style.display = "block";
          document.getElementById("sessionView").style.display = "none";
          return;
        }
        if (!currentSessionId || !list.some(s => s.session_id === currentSessionId)) {
          currentSessionId = list[0].session_id;
        }
        sel.replaceChildren();
        for (const s of list) {
          const opt = el("option", "", s.session_id + " — " + s.title);
          opt.value = s.session_id;
          if (s.session_id === currentSessionId) opt.selected = true;
          sel.appendChild(opt);
        }
        const active = list.find(s => s.session_id === currentSessionId) || list[0];
        renderSession(active);
      } catch (e) {
        // Ignore transient local polling errors.
      }
    }

    parseHashParams();
    document.getElementById("humanTokenInput").value = getHumanToken();
    document.getElementById("saveTokenBtn").addEventListener("click", () => {
      sessionStorage.setItem("xreview_human_token", document.getElementById("humanTokenInput").value.trim());
      document.getElementById("controlError").textContent = "";
      pollSessions();
    });
    document.getElementById("sessionSelect").addEventListener("change", (ev) => {
      currentSessionId = ev.target.value;
      pollSessions();
    });
    document.getElementById("pauseBtn").addEventListener("click", () => {
      if (!currentSession) return;
      sendControl({ action: currentSession.paused ? "unpause" : "pause" });
    });
    document.getElementById("acceptBtn").addEventListener("click", () => {
      if (!currentSession || !currentSession.submitted_head_sha) return;
      sendControl({
        action: "accept",
        expected_head_sha: currentSession.submitted_head_sha,
        note: document.getElementById("humanNote").value
      });
    });
    document.getElementById("stopBtn").addEventListener("click", () => {
      sendControl({ action: "stop", note: document.getElementById("humanNote").value });
    });
    document.getElementById("resolveBtn").addEventListener("click", () => {
      sendControl({
        action: "resolve",
        next_role: document.getElementById("nextRoleSelect").value,
        add_rounds: parseInt(document.getElementById("addRoundsInput").value || "0", 10),
        note: document.getElementById("humanNote").value
      });
    });

    pollSessions();
    setInterval(pollSessions, 2000);
  </script>
</body>
</html>
"""
