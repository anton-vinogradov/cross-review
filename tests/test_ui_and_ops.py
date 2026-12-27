"""Tests for web UI JS state machine (Scenarios 5, 6, 12) and deployment scripts (Scenarios 13, 14, 15, 16)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any
import unittest

from ops.github_auto_deploy import DeployError, default_app_root, default_health_url, run_deploy_cycle
from tests.helpers import SwappableServerHarness, commit_files, run_git
from xreview.ui import DASHBOARD_HTML

REPO_ROOT = Path(__file__).resolve().parent.parent


class UiAndOpsTest(unittest.TestCase):
    def test_dashboard_js_handles_stale_gets_503_errors_navigation_races_and_author_close(self) -> None:
        """Scenarios 5, 6, 12: run actual DASHBOARD_HTML script in Node.js against simulated SSE & HTTP races."""
        node_bin = shutil.which("node")
        if node_bin is None:
            self.skipTest("node is not installed")

        script_start = DASHBOARD_HTML.index("<script>") + len("<script>")
        script_end = DASHBOARD_HTML.rindex("</script>")
        ui_js = DASHBOARD_HTML[script_start:script_end]

        harness_js = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const uiCode = fs.readFileSync(process.argv[2], "utf8");

class Element {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = "";
    this._text = "";
    this.children = [];
    this.dataset = {};
    this.style = {};
    this.listeners = {};
    this.open = false;
    this.value = "";
    this.id = "";
    this.disabled = false;
    this.selectionStart = 0;
    this.selectionEnd = 0;
    const self = this;
    this.classList = {
      add(c) {
        const parts = new Set(self.className.split(/\s+/).filter(Boolean));
        parts.add(c);
        self.className = Array.from(parts).join(" ");
      },
      remove(c) {
        self.className = self.className.split(/\s+/).filter(x => x && x !== c).join(" ");
      }
    };
  }
  set textContent(v) {
    this._text = String(v ?? "");
    this.children = [];
  }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this._text + this.children.map(c => c.textContent).join(" ");
  }
  append(...nodes) {
    for (const n of nodes) this.children.push(n);
  }
  appendChild(n) {
    this.children.push(n);
    return n;
  }
  replaceChildren(...nodes) {
    this.children = [...nodes];
    this._text = "";
  }
  addEventListener(ev, fn) {
    (this.listeners[ev] = this.listeners[ev] || []).push(fn);
  }
  click() {
    for (const fn of (this.listeners.click || [])) fn({ preventDefault() {} });
  }
  focus() { documentObj.activeElement = this; }
  setSelectionRange(s, e) { this.selectionStart = s; this.selectionEnd = e; }
  select() {}
}

const byId = {
  homeBtn: new Element("button"),
  topCountTag: new Element("span"),
  topRoomRoles: new Element("span"),
  ssePill: new Element("span"),
  sseText: new Element("span"),
  appRoot: new Element("main"),
};

let copiedText = "";
let activeES = null;
const pendingFetches = [];

class FakeEventSource {
  constructor(url) {
    this.url = url;
    this.handlers = {};
    activeES = this;
  }
  addEventListener(type, fn) {
    (this.handlers[type] = this.handlers[type] || []).push(fn);
  }
  emit(type, obj) {
    for (const fn of (this.handlers[type] || [])) {
      fn({ data: JSON.stringify(obj) });
    }
  }
  close() {}
}

const windowObj = {
  location: { pathname: "/", origin: "http://example.test:8765" },
  history: {
    pushState(_s, _t, url) {
      windowObj.location.pathname = url;
    }
  },
  listeners: {},
  addEventListener(ev, fn) {
    (this.listeners[ev] = this.listeners[ev] || []).push(fn);
  }
};

const documentObj = {
  title: "",
  body: new Element("body"),
  activeElement: null,
  createElement(tag) { return new Element(tag); },
  getElementById(id) {
    if (byId[id]) return byId[id];
    const stack = [byId.appRoot];
    while (stack.length > 0) {
      const cur = stack.pop();
      if (cur && cur.id === id) return cur;
      for (const ch of (cur && cur.children || [])) stack.push(ch);
    }
    return null;
  },
  querySelectorAll() { return []; },
  execCommand() {}
};
documentObj.body.removeChild = function() {};

let fetchHandler = async (url) => {
  if (url === "/api/auth") {
    return { ok: true, status: 200, async json() { return { require_read_auth: false, authenticated: true }; } };
  }
  throw new Error("unexpected fetch: " + url);
};

const sandbox = {
  window: windowObj,
  document: documentObj,
  navigator: {
    clipboard: {
      async writeText(t) { copiedText = t; }
    }
  },
  EventSource: FakeEventSource,
  fetch: (url, opts) => fetchHandler(url, opts),
  setInterval: () => 1,
  setTimeout: () => 1,
  Date,
  Number,
  String,
  Boolean,
  Object,
  Array,
  Set,
  Math,
  JSON,
  encodeURIComponent,
};

vm.createContext(sandbox);
vm.runInContext(uiCode, sandbox);

(async () => {
  await new Promise(r => setTimeout(r, 10));
  assert(activeES, "EventSource should connect");

  // 1. Check empty room text ('автор', not 'разработчик') + author-closed vs reviewer-closed (Scenarios 6 & 12)
  activeES.emit("snapshot", {
    event_seq: 3,
    rooms: [
      {
        room_id: "empty-1",
        title: "Empty room",
        developer_client: "Antigravity",
        reviewer_client: "",
        ball: "developer",
        turn_count: 0,
        event_seq: 1,
        updated_at: 100,
        ball_updated_at: 100,
        latest_turn: null
      },
      {
        room_id: "author-done",
        title: "Closed by author",
        developer_client: "Antigravity",
        reviewer_client: "",
        ball: "done",
        turn_count: 1,
        event_seq: 2,
        updated_at: 110,
        ball_updated_at: 110,
        latest_turn: {
          seq: 1,
          actor: "developer",
          client_name: "Antigravity",
          action: "done",
          ball_after: "done",
          summary_primary: "Cancelled task",
          summary_next: "No review requested",
          created_at: 110
        }
      },
      {
        room_id: "author-done-after-rev",
        title: "Closed by author after remarks",
        developer_client: "Antigravity",
        reviewer_client: "Codex",
        ball: "done",
        turn_count: 3,
        event_seq: 4,
        updated_at: 115,
        ball_updated_at: 115,
        latest_turn: {
          seq: 3,
          actor: "developer",
          client_name: "Antigravity",
          action: "done",
          ball_after: "done",
          summary_primary: "Stopped task after remarks",
          summary_next: "Deferred to next sprint",
          created_at: 115
        }
      },
      {
        room_id: "rev-done",
        title: "Approved by reviewer",
        developer_client: "Antigravity",
        reviewer_client: "Codex",
        ball: "done",
        turn_count: 2,
        event_seq: 3,
        updated_at: 120,
        ball_updated_at: 120,
        latest_turn: {
          seq: 2,
          actor: "reviewer",
          client_name: "Codex",
          action: "done",
          ball_after: "done",
          summary_primary: "Checked everything",
          summary_next: "Clean",
          created_at: 120
        }
      }
    ]
  });

  // Default `/` shows Projects screen with a direct link to standalone sessions; `/sessions` shows active standalone rooms!
  assert(byId.appRoot.textContent.includes("Активные проекты"), "default / heading should be Активные проекты");
  assert(byId.appRoot.textContent.includes("К разовым сессиям (4) →"), "empty Projects screen offers jump to standalone sessions");
  documentObj.getElementById("screenSessionsBtn").click();
  assert.strictEqual(windowObj.location.pathname, "/sessions");

  const activeOnlyText = byId.appRoot.textContent;
  assert(activeOnlyText.includes("Активные разовые сессии"), "default /sessions heading should be Активные разовые сессии");
  assert(activeOnlyText.includes("когда автор отправит первый шаг"), "empty room should say автор");
  assert(!activeOnlyText.includes("когда разработчик"), "empty room must not say разработчик");
  assert(!activeOnlyText.includes("Approved by reviewer"), "completed rooms must be hidden by default");
  assert(!activeOnlyText.includes("Closed by author"), "author-closed rooms must be hidden by default");

  // Switching to 'Все чаты' reveals completed rooms with distinct author-close vs reviewer-close badges (Scenario 6).
  const allBtn = documentObj.getElementById("filterAllBtn");
  assert(allBtn, "filterAllBtn must render");
  allBtn.click();
  const overviewText = byId.appRoot.textContent;
  assert(overviewText.includes("Закрыто автором без подтверждения ревьюера"), "author close must warn no reviewer confirmation");
  assert(overviewText.includes("Завершено · замечаний нет"), "reviewer close must show no findings");
  const authorCloseMatches = overviewText.split("Закрыто автором без подтверждения ревьюера").length - 1;
  assert.strictEqual(authorCloseMatches, 2, "both turn-1 and post-remarks author closes must warn no reviewer confirmation");

  // Switch back to default active-only filter.
  documentObj.getElementById("filterActiveBtn").click();
  assert(!byId.appRoot.textContent.includes("Approved by reviewer"), "filterActiveBtn must hide completed rooms again");

  // 2. Scenario 5a: SSE ask_operator (event_seq=10) must NOT be overwritten by late GET (event_seq=9),
  //    AND Scenario 5b: if GET returns HTTP 503 after SSE update, new SSE summary is STILL displayed with a warning!
  let resolveStaleGet;
  const stalePromise = new Promise(res => { resolveStaleGet = res; });
  fetchHandler = (url) => {
    if (url === "/api/rooms/r-race") return stalePromise;
    return Promise.resolve({ ok: false, status: 503 });
  };

  activeES.emit("room_update", {
    event_seq: 9,
    event_type: "turn_review",
    room: {
      room_id: "r-race",
      title: "Race test",
      developer_client: "Antigravity",
      reviewer_client: "Codex",
      ball: "reviewer",
      turn_count: 1,
      event_seq: 9,
      updated_at: 200,
      ball_updated_at: 200,
      latest_turn: {
        seq: 1,
        actor: "developer",
        client_name: "Antigravity",
        action: "review",
        ball_after: "reviewer",
        summary_primary: "Old turn 1",
        summary_next: "Wait",
        created_at: 200
      }
    }
  });

  sandbox.navigateTo("r-race");

  // Now SSE delivers event_seq=10 (ask_operator), and its follow-up GET fails with 503!
  fetchHandler = async () => ({ ok: false, status: 503 });
  activeES.emit("room_update", {
    event_seq: 10,
    event_type: "turn_ask_operator",
    room: {
      room_id: "r-race",
      title: "Race test",
      developer_client: "Antigravity",
      reviewer_client: "Codex",
      ball: "operator_rev",
      turn_count: 2,
      event_seq: 10,
      updated_at: 210,
      ball_updated_at: 210,
      latest_turn: {
        seq: 2,
        actor: "reviewer",
        client_name: "Codex",
        action: "ask_operator",
        ball_after: "operator_rev",
        summary_primary: "Need human decision on retry cap",
        summary_next: "Answer in Codex chat",
        created_at: 210
      }
    }
  });
  await new Promise(r => setTimeout(r, 10));

  // Resolve the earlier stale GET with event_seq=9 AFTER event_seq=10 was already rendered!
  resolveStaleGet({
    ok: true,
    status: 200,
    async json() {
      return {
        room: {
          room_id: "r-race",
          title: "Race test",
          developer_client: "Antigravity",
          reviewer_client: "Codex",
          ball: "reviewer",
          turn_count: 1,
          event_seq: 9,
          updated_at: 200,
          ball_updated_at: 200,
          latest_turn: {
            seq: 1,
            actor: "developer",
            client_name: "Antigravity",
            action: "review",
            ball_after: "reviewer",
            summary_primary: "Old turn 1",
            summary_next: "Wait",
            created_at: 200
          },
          turns: []
        }
      };
    }
  });
  await new Promise(r => setTimeout(r, 10));

  const raceText = byId.appRoot.textContent;
  assert(raceText.includes("Ждёт тебя в чате Codex"), "operator banner must stay visible");
  assert(raceText.includes("Need human decision on retry cap"), "new SSE summary must render despite 503");
  assert(raceText.includes("HTTP 503"), "503 history fetch warning must be shown separately");

  // 3. Scenario 5c: Navigating A -> B updates link immediately even if B fails, and late 404 from B after returning to A is ignored.
  let resolveLate404B;
  fetchHandler = (url) => {
    if (url === "/api/rooms/room-b") {
      return new Promise(res => { resolveLate404B = res; });
    }
    return Promise.resolve({
      ok: true,
      status: 200,
      async json() {
        return {
          room: {
            room_id: "empty-1",
            title: "Empty room",
            developer_client: "Antigravity",
            reviewer_client: "",
            ball: "developer",
            turn_count: 0,
            event_seq: 1,
            updated_at: 100,
            ball_updated_at: 100,
            latest_turn: null,
            turns: []
          }
        };
      }
    });
  };

  sandbox.navigateTo("room-b");
  assert(byId.appRoot.textContent.includes("http://example.test:8765/r/room-b"), "URL box must immediately show room-b");

  // Navigate back to empty-1 BEFORE room-b returns 404!
  sandbox.navigateTo("empty-1");
  resolveLate404B({ ok: false, status: 404 });
  await new Promise(r => setTimeout(r, 10));

  assert(!byId.appRoot.textContent.includes("не найден"), "late 404 from room-b must be ignored on empty-1");
  assert(byId.appRoot.textContent.includes("Empty room"), "empty-1 must remain rendered");

  // 4. Operator composer preserves draft & cursor across SSE updates, posts shared message, and interleaves timeline.
  const textarea1 = documentObj.getElementById("operatorMsgInput");
  assert(textarea1, "composer textarea must render inside open room");
  textarea1.focus();
  textarea1.value = "Общая мысль для обеих моделей";
  textarea1.setSelectionRange(5, 11);
  for (const fn of (textarea1.listeners.input || [])) fn();

  // Incoming SSE update while operator is typing must NOT wipe draft or lose focus/selection!
  activeES.emit("room_update", {
    event_seq: 11,
    event_type: "turn_review",
    room: {
      room_id: "empty-1",
      title: "Empty room",
      developer_client: "Antigravity",
      reviewer_client: "Codex",
      ball: "reviewer",
      turn_count: 1,
      event_seq: 11,
      updated_at: 250,
      ball_updated_at: 250,
      latest_turn: {
        seq: 1,
        actor: "developer",
        client_name: "Antigravity",
        action: "review",
        ball_after: "reviewer",
        summary_primary: "Turn 1 arrived while typing",
        summary_next: "Review",
        created_at: 250
      }
    }
  });
  const textareaAfterSse = documentObj.getElementById("operatorMsgInput");
  assert(textareaAfterSse, "composer textarea must still exist after SSE render");
  assert.strictEqual(textareaAfterSse.value, "Общая мысль для обеих моделей", "draft text must survive SSE rerender");
  assert.strictEqual(documentObj.activeElement, textareaAfterSse, "focus must be restored to composer after SSE rerender");
  assert.strictEqual(textareaAfterSse.selectionStart, 5, "cursor selectionStart must survive SSE rerender");
  assert.strictEqual(textareaAfterSse.selectionEnd, 11, "cursor selectionEnd must survive SSE rerender");

  let postedBody = null;
  fetchHandler = async (url, opts) => {
    if (url === "/api/rooms/empty-1/messages" && opts && opts.method === "POST") {
      postedBody = JSON.parse(opts.body);
      const roomWithOp = {
        room_id: "empty-1",
        title: "Empty room",
        developer_client: "Antigravity",
        reviewer_client: "Codex",
        ball: "reviewer",
        turn_count: 1,
        event_seq: 12,
        last_operator_msg_id: 1,
        latest_operator_message: {
          id: 1,
          after_turn_seq: 1,
          author_name: "Оператор",
          text: postedBody.text,
          created_at: 255
        },
        updated_at: 255,
        ball_updated_at: 250,
        latest_turn: {
          seq: 1,
          actor: "developer",
          client_name: "Antigravity",
          action: "review",
          ball_after: "reviewer",
          summary_primary: "Turn 1 arrived while typing",
          summary_next: "Review",
          created_at: 250
        },
        turns: [
          {
            seq: 1,
            actor: "developer",
            client_name: "Antigravity",
            action: "review",
            ball_after: "reviewer",
            summary_primary: "Turn 1 arrived while typing",
            summary_next: "Review",
            created_at: 250
          }
        ],
        operator_messages: [
          {
            id: 1,
            after_turn_seq: 1,
            author_name: "Оператор",
            text: postedBody.text,
            created_at: 255
          }
        ]
      };
      return { ok: true, status: 200, async json() { return { message: roomWithOp.latest_operator_message, room: roomWithOp }; } };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };

  // Trigger Cmd+Enter submit on textarea
  for (const fn of (textareaAfterSse.listeners.keydown || [])) {
    fn({ metaKey: true, key: "Enter", preventDefault() {} });
  }
  await new Promise(r => setTimeout(r, 15));

  assert(postedBody && postedBody.text === "Общая мысль для обеих моделей", "POST /messages must send trimmed draft");
  assert(postedBody.request_id && postedBody.request_id.startsWith("ui-"), "POST /messages must include idempotency request_id");
  const roomAfterPostText = byId.appRoot.textContent;
  assert(roomAfterPostText.includes("Оператор → Обеим моделям"), "timeline must render shared operator message card");
  assert(roomAfterPostText.includes("Общее сообщение #1"), "timeline must show message badge");
  assert(roomAfterPostText.includes("Общая мысль для обеих моделей"), "timeline must display full operator message");
  assert.strictEqual(documentObj.getElementById("operatorMsgInput").value, "", "composer draft must clear after 200 OK");

  // Overview card on /sessions must show 1-line operator message preview strip when after_turn_seq >= turn_count
  sandbox.navigateToScreen("sessions");
  assert(byId.appRoot.textContent.includes("Твоё сообщение моделям: Общая мысль для обеих моделей"), "overview must preview latest operator message");
  assert(!byId.appRoot.textContent.includes("Мячи сейчас:"), "balls strip label must be removed");

  // 5. User Req 1, 2, 3: handed_off vs in_progress, live subtask in overview/header/document.title, and reverse chronological order!
  activeES.emit("room_update", {
    event_seq: 20,
    event_type: "turn_review",
    room: {
      room_id: "order-room",
      title: "Cross-Review",
      subtask: "Проверяю восстановление после разрыва связи",
      developer_client: "Antigravity",
      reviewer_client: "Codex",
      ball: "reviewer",
      work_state: "handed_off",
      turn_count: 2,
      event_seq: 20,
      last_operator_msg_id: 3,
      updated_at: 300,
      ball_updated_at: 300,
      latest_turn: {
        seq: 2,
        actor: "developer",
        client_name: "Antigravity",
        action: "review",
        ball_after: "reviewer",
        summary_primary: "Turn 2 latest",
        summary_next: "Verify",
        created_at: 300
      }
    }
  });
  const ovWithSub = byId.appRoot.textContent;
  assert(ovWithSub.includes("Cross-Review  ·  Проверяю восстановление после разрыва связи") || ovWithSub.includes("Cross-Review · Проверяю восстановление после разрыва связи"), "overview must combine title and subtask");
  assert(ovWithSub.includes("Передано · ожидает Codex"), "unclaimed turn with registered reviewer must show Передано · ожидает Codex");
  assert(documentObj.title.includes("Cross-Review · Проверяю восстановление после разрыва связи"), "document.title must reflect active subtask");

  fetchHandler = async (url) => {
    if (url === "/api/rooms/order-room") {
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            room: {
              room_id: "order-room",
              title: "Cross-Review",
              subtask: "Проверяю восстановление после разрыва связи",
              developer_client: "Antigravity",
              reviewer_client: "Codex",
              ball: "reviewer",
              work_state: "in_progress",
              turn_count: 2,
              event_seq: 21,
              last_operator_msg_id: 3,
              updated_at: 305,
              ball_updated_at: 300,
              ball_claimed_at: 305,
              latest_turn: {
                seq: 2,
                actor: "developer",
                client_name: "Antigravity",
                action: "review",
                ball_after: "reviewer",
                summary_primary: "MARK_TURN_2",
                summary_next: "Verify",
                created_at: 300
              },
              turns: [
                {
                  seq: 1,
                  actor: "developer",
                  client_name: "Antigravity",
                  action: "review",
                  ball_after: "reviewer",
                  summary_primary: "MARK_TURN_1",
                  summary_next: "Next",
                  created_at: 260
                },
                {
                  seq: 2,
                  actor: "developer",
                  client_name: "Antigravity",
                  action: "review",
                  ball_after: "reviewer",
                  summary_primary: "MARK_TURN_2",
                  summary_next: "Verify",
                  created_at: 300
                }
              ],
              operator_messages: [
                { id: 1, after_turn_seq: 0, author_name: "Оператор", text: "MARK_OP_BEFORE_1", created_at: 250 },
                { id: 2, after_turn_seq: 1, author_name: "Оператор", text: "MARK_OP_AFTER_1_FIRST", created_at: 270 },
                { id: 3, after_turn_seq: 1, author_name: "Оператор", text: "MARK_OP_AFTER_1_SECOND", created_at: 280 }
              ]
            }
          };
        }
      };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };

  sandbox.navigateTo("order-room");
  await new Promise(r => setTimeout(r, 15));

  const detailText = byId.appRoot.textContent;
  assert(detailText.includes("В работе · Codex · ход № 2"), "claimed turn must show compact В работе · Codex · ход № 2");
  assert(documentObj.title === "Cross-Review · Проверяю восстановление после разрыва связи — Cross-Review", "room tab title must include room title and subtask");
  assert.strictEqual(byId.sseText.textContent, "На связи", "topbar connection pill must show concise На связи label");

  const idxT2 = detailText.indexOf("MARK_TURN_2");
  const idxOp3 = detailText.indexOf("MARK_OP_AFTER_1_SECOND");
  const idxOp2 = detailText.indexOf("MARK_OP_AFTER_1_FIRST");
  const idxT1 = detailText.indexOf("MARK_TURN_1");
  const idxOp1 = detailText.indexOf("MARK_OP_BEFORE_1");
  assert(idxT2 > 0 && idxOp3 > idxT2 && idxOp2 > idxOp3 && idxT1 > idxOp2 && idxOp1 > idxT1, "timeline must be sorted newest-first including multiple operator messages after one turn");

  // 6. User Req 5, 6 & Turn 10 UI agreement: roles in sticky topbar (not duplicated in room card), collapsible narrow composer, @-mentions!
  assert(byId.topRoomRoles.textContent.includes("Автор: Antigravity"), "sticky topbar must display Author name");
  assert(byId.topRoomRoles.textContent.includes("Ревьюер: Codex"), "sticky topbar must display Reviewer name");
  assert(!detailText.includes("Автор: Antigravity"), "open room body must not duplicate topbar role badges");

  const openCompBtn = documentObj.getElementById("openComposerBtn");
  assert(openCompBtn && openCompBtn.textContent === "Написать сообщение", "narrow-mode collapsed composer trigger must render");
  openCompBtn.click();
  assert.strictEqual(documentObj.activeElement, documentObj.getElementById("operatorMsgInput"), "clicking Написать сообщение must focus composer input");

  const mentionInput = documentObj.getElementById("operatorMsgInput");
  const mentionMenu = documentObj.getElementById("mentionAutocompleteMenu");
  assert(mentionInput && mentionMenu, "composer input and mention autocomplete menu must exist");
  mentionInput.focus();
  mentionInput.value = "@co";
  mentionInput.setSelectionRange(3, 3);
  for (const fn of (mentionInput.listeners.input || [])) fn();

  assert(!mentionMenu.className.includes("hidden"), "typing @co must open autocomplete menu");
  assert(mentionMenu.textContent.includes("@Codex"), "autocomplete menu must suggest @Codex");

  // Press Tab to accept @Codex autocomplete suggestion!
  for (const fn of (mentionInput.listeners.keydown || [])) {
    fn({ key: "Tab", preventDefault() {} });
  }
  assert.strictEqual(mentionInput.value, "@Codex ", "Tab must complete @co into '@Codex '");
  assert(mentionMenu.className.includes("hidden"), "autocomplete menu must close after completion");
  assert(documentObj.getElementById("composerTargetTag").textContent.includes("Адресат: Ревьюер (Codex)"), "target indicator must switch to Reviewer");

  // 7. Turn 6 P2 #7: colliding normalized names ('Codex 1' vs 'Codex-1' and 'Codex' vs 'Codex+') must disambiguate as @author / @reviewer!
  for (const [devC, revC] of [["Codex 1", "Codex-1"], ["Codex", "Codex+"]]) {
    const fakeRoom = { developer_client: devC, reviewer_client: revC };
    const opts = sandbox.getMentionOptions(fakeRoom);
    assert.strictEqual(opts[0].handle, "author", "colliding dev handle must fall back to @author for " + devC + " / " + revC);
    assert.strictEqual(opts[1].handle, "reviewer", "colliding rev handle must fall back to @reviewer for " + devC + " / " + revC);
    assert.strictEqual(sandbox.inferDraftTargetRole(fakeRoom, "@author проверь"), "author");
    assert.strictEqual(sandbox.inferDraftTargetRole(fakeRoom, "@reviewer проверь"), "reviewer");
  }

  // 8. User Req 9 & Turn 10 UI checks: preserved numbered items, single-line triple-backticks, XSS safety, and live toggleAllDetailsBtn sync!
  const detContainer = documentObj.createElement("div");
  sandbox.renderStructuredDetails(
    detContainer,
    "# Heading `code`\n- item <img src=x onerror=alert(1)>\n8. Eighth point\n15. Fifteenth point\n```bin/xreview status```\n```sh\nbin/xreview listen\n```"
  );
  assert.strictEqual(detContainer.children.length, 6, "structured details must render heading, bullet, 2 numbered items, 1-line pre, and multiline pre");
  assert.strictEqual(detContainer.children[0].className, "raw-h");
  assert.strictEqual(detContainer.children[1].className, "raw-li");
  assert(detContainer.children[1].textContent.includes("<img src=x onerror=alert(1)>"), "raw HTML tags in details must stay literal text");
  assert.strictEqual(detContainer.children[2].className, "raw-ol");
  assert(detContainer.children[2].textContent.includes("8."), "numbered list must preserve 8.");
  assert(detContainer.children[3].textContent.includes("15."), "numbered list must preserve 15.");
  assert.strictEqual(detContainer.children[4].tagName, "PRE");
  assert.strictEqual(detContainer.children[4].textContent, "bin/xreview status", "single-line triple-backtick command must not render empty");
  assert.strictEqual(detContainer.children[5].tagName, "PRE");

  // Verify manual toggle of the last <details> immediately updates toggleAllDetailsBtn and first click collapses!
  fetchHandler = async (url) => {
    if (url === "/api/rooms/det-sync") {
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            room: {
              room_id: "det-sync",
              title: "Details sync",
              subtask: "Toggle check",
              developer_client: "Antigravity",
              reviewer_client: "Codex",
              ball: "reviewer",
              work_state: "in_progress",
              turn_count: 1,
              event_seq: 30,
              updated_at: 400,
              ball_updated_at: 400,
              ball_claimed_at: 400,
              latest_turn: {
                seq: 1,
                actor: "developer",
                client_name: "Antigravity",
                action: "review",
                ball_after: "reviewer",
                summary_primary: "S",
                summary_next: "N",
                details: "1. Detail body",
                created_at: 400
              },
              turns: [
                {
                  seq: 1,
                  actor: "developer",
                  client_name: "Antigravity",
                  action: "review",
                  ball_after: "reviewer",
                  summary_primary: "S",
                  summary_next: "N",
                  details: "1. Detail body",
                  created_at: 400
                }
              ],
              operator_messages: []
            }
          };
        }
      };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };
  sandbox.navigateTo("det-sync");
  await new Promise(r => setTimeout(r, 15));

  const toggleAllBtn1 = documentObj.getElementById("toggleAllDetailsBtn");
  assert(toggleAllBtn1 && toggleAllBtn1.textContent === "Развернуть все детали", "initial toggleAllDetailsBtn must say Развернуть все детали");
  // Find the <details> element in DOM and simulate user manually opening it!
  let foundDet = null;
  const searchStack = [byId.appRoot];
  while (searchStack.length > 0) {
    const node = searchStack.pop();
    if (node && node.tagName === "DETAILS") { foundDet = node; break; }
    for (const ch of (node && node.children || [])) searchStack.push(ch);
  }
  assert(foundDet, "details node must render");
  foundDet.open = true;
  for (const fn of (foundDet.listeners.toggle || [])) fn();
  assert.strictEqual(toggleAllBtn1.textContent, "Свернуть все детали", "manual open of last details must immediately switch button to Свернуть все детали");
  toggleAllBtn1.click();
  const toggleAllBtnAfter = documentObj.getElementById("toggleAllDetailsBtn");
  assert.strictEqual(toggleAllBtnAfter.textContent, "Развернуть все детали", "first click on Свернуть все детали must collapse immediately");

  // 9. Turn 12 P2: delayed resp.json() + intermediate SSE room_update keeps sending lock, blocks @-chips, preserves error draft & changed draft!
  let resolveDelayedJson = null;
  fetchHandler = async (url, opts) => {
    if (url === "/api/rooms/det-sync/messages" && opts && opts.method === "POST") {
      return {
        ok: true,
        status: 200,
        json() {
          return new Promise((res) => { resolveDelayedJson = res; });
        }
      };
    }
    if (url === "/api/rooms/det-sync") {
      return {
        ok: true,
        status: 200,
        async json() {
          return {
            room: {
              room_id: "det-sync",
              title: "Details sync",
              subtask: "Toggle check",
              developer_client: "Antigravity",
              reviewer_client: "Codex",
              ball: "reviewer",
              work_state: "in_progress",
              turn_count: 1,
              event_seq: 31,
              last_operator_msg_id: 1,
              latest_operator_message: { id: 1, after_turn_seq: 1, author_name: "Оператор", target_role: "both", text: "Первое сообщение", created_at: 405 },
              updated_at: 405,
              ball_updated_at: 400,
              ball_claimed_at: 400,
              latest_turn: { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "S", summary_next: "N", details: "1. Detail body", created_at: 400 },
              turns: [{ seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "S", summary_next: "N", details: "1. Detail body", created_at: 400 }],
              operator_messages: [{ id: 1, after_turn_seq: 1, author_name: "Оператор", target_role: "both", text: "Первое сообщение", created_at: 405 }]
            }
          };
        }
      };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };

  const inpFlight = documentObj.getElementById("operatorMsgInput");
  inpFlight.focus();
  inpFlight.value = "Первое сообщение";
  for (const fn of (inpFlight.listeners.input || [])) fn();
  for (const fn of (inpFlight.listeners.keydown || [])) {
    fn({ metaKey: true, key: "Enter", preventDefault() {} });
  }
  await new Promise(r => setTimeout(r, 15));
  assert(resolveDelayedJson, "POST /messages headers returned and json() should now be pending");

  // Emit SSE room_update while resp.json() is still pending!
  activeES.emit("room_update", {
    event_seq: 31,
    event_type: "operator_message",
    room: {
      room_id: "det-sync",
      title: "Details sync",
      subtask: "Toggle check",
      developer_client: "Antigravity",
      reviewer_client: "Codex",
      ball: "reviewer",
      work_state: "in_progress",
      turn_count: 1,
      event_seq: 31,
      last_operator_msg_id: 1,
      latest_operator_message: { id: 1, after_turn_seq: 1, author_name: "Оператор", target_role: "both", text: "Первое сообщение", created_at: 405 },
      updated_at: 405,
      ball_updated_at: 400,
      ball_claimed_at: 400
    }
  });
  await new Promise(r => setTimeout(r, 15));

  const inpDuringJson = documentObj.getElementById("operatorMsgInput");
  assert.strictEqual(inpDuringJson.disabled, true, "composer textarea MUST stay disabled until resp.json() finishes");
  // Find @-chip buttons and ensure they are disabled and clicking them does NOT mutate the draft!
  const chipBtns = [];
  const chipStack = [byId.appRoot];
  while (chipStack.length > 0) {
    const n = chipStack.pop();
    if (n && typeof n.className === "string" && n.className.includes("mention-chip-btn")) chipBtns.push(n);
    for (const ch of (n && n.children || [])) chipStack.push(ch);
  }
  assert(chipBtns.length >= 3, "mention quick-chip buttons must render");
  chipBtns.forEach((b) => {
    assert.strictEqual(b.disabled, true, "mention chip button must be disabled while sending");
    b.click();
  });
  assert.strictEqual(documentObj.getElementById("operatorMsgInput").value, "Первое сообщение", "clicking @-chips during send must not alter text");

  // Also verify: if draft text changed before json() settled, completion MUST NOT wipe the newer draft!
  vm.runInContext('draftMessages.set("det-sync", "Второе сообщение");', sandbox);
  resolveDelayedJson({
    message: { id: 1, after_turn_seq: 1, author_name: "Оператор", target_role: "both", text: "Первое сообщение", created_at: 405 }
  });
  await new Promise(r => setTimeout(r, 15));
  const inpAfterFirst = documentObj.getElementById("operatorMsgInput");
  assert.strictEqual(inpAfterFirst.disabled, false, "composer must unlock after resp.json() finishes");
  assert.strictEqual(inpAfterFirst.value, "Второе сообщение", "changed draft must never be wiped by earlier send completion");

  // Verify failed send (HTTP 500) preserves draft text and keeps composer open with error!
  let firstRetryReqId = null;
  fetchHandler = async (url, opts) => {
    if (opts && opts.body) firstRetryReqId = JSON.parse(opts.body).request_id;
    return {
      ok: false,
      status: 500,
      async json() { return { error: "Temporary DB lock" }; }
    };
  };
  for (const fn of (inpAfterFirst.listeners.keydown || [])) {
    fn({ metaKey: true, key: "Enter", preventDefault() {} });
  }
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(documentObj.getElementById("operatorMsgInput").value, "Второе сообщение", "failed send must preserve draft input");
  assert(byId.appRoot.textContent.includes("Temporary DB lock"), "failed send must display error message");

  // Verify truncated 200 OK body (resp.json() rejects) also preserves draft and reuses the same request_id!
  let secondRetryReqId = null;
  fetchHandler = async (url, opts) => {
    if (opts && opts.body) secondRetryReqId = JSON.parse(opts.body).request_id;
    return {
      ok: true,
      status: 200,
      async json() { throw new SyntaxError("Unexpected end of JSON input"); }
    };
  };
  const inpRetry = documentObj.getElementById("operatorMsgInput");
  for (const fn of (inpRetry.listeners.keydown || [])) {
    fn({ metaKey: true, key: "Enter", preventDefault() {} });
  }
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(secondRetryReqId, firstRetryReqId, "retry of same draft must reuse idempotency request_id");
  assert.strictEqual(documentObj.getElementById("operatorMsgInput").value, "Второе сообщение", "truncated 200 JSON body must preserve draft input");
  assert(byId.appRoot.textContent.includes("Ответ сервера оборвался"), "truncated 200 JSON body must surface retry error");

  // 10. Turn 14 P2: delayed POST /messages + concurrent SSE ball=done + HTTP 409 room_closed shows read-only copyable draft and explicit message without reopening or offering retry!
  let resolveClosingPost = null;
  const doneRoomSnapshot = {
    room_id: "det-sync",
    title: "Details sync",
    subtask: "Toggle check",
    developer_client: "Antigravity",
    reviewer_client: "Codex",
    ball: "done",
    work_state: "done",
    turn_count: 2,
    event_seq: 40,
    last_operator_msg_id: 1,
    latest_operator_message: { id: 1, after_turn_seq: 1, author_name: "Оператор", target_role: "both", kind: "operator", text: "Первое сообщение", created_at: 405 },
    updated_at: 420,
    ball_updated_at: 420,
    ball_claimed_at: null,
    latest_turn: { seq: 2, actor: "reviewer", client_name: "Codex", action: "done", ball_after: "done", summary_primary: "All clean", summary_next: "Closed", details: "", created_at: 420 },
    turns: [
      { seq: 1, actor: "developer", client_name: "Antigravity", action: "review", ball_after: "reviewer", summary_primary: "S", summary_next: "N", details: "1. Detail body", created_at: 400 },
      { seq: 2, actor: "reviewer", client_name: "Codex", action: "done", ball_after: "done", summary_primary: "All clean", summary_next: "Closed", details: "", created_at: 420 }
    ],
    operator_messages: [{ id: 1, after_turn_seq: 1, author_name: "Оператор", target_role: "both", kind: "operator", text: "Первое сообщение", created_at: 405 }]
  };

  fetchHandler = async (url, opts) => {
    if (url === "/api/rooms/det-sync/messages" && opts && opts.method === "POST") {
      return new Promise((res) => { resolveClosingPost = res; });
    }
    if (url === "/api/rooms/det-sync") {
      return { ok: true, status: 200, async json() { return { room: doneRoomSnapshot }; } };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };

  const inpBeforeClose = documentObj.getElementById("operatorMsgInput");
  inpBeforeClose.value = "Неотправленная мысль при закрытии";
  for (const fn of (inpBeforeClose.listeners.input || [])) fn();
  for (const fn of (inpBeforeClose.listeners.keydown || [])) {
    fn({ metaKey: true, key: "Enter", preventDefault() {} });
  }
  await new Promise(r => setTimeout(r, 15));
  assert(resolveClosingPost, "POST /messages must be in flight when room closes");

  // Reviewer closes the room over SSE while POST /messages is still in flight
  activeES.emit("room_update", {
    event_seq: 40,
    event_type: "turn_done",
    room: doneRoomSnapshot
  });
  await new Promise(r => setTimeout(r, 15));

  // Now POST /messages resolves with HTTP 409 room_closed
  resolveClosingPost({
    ok: false,
    status: 409,
    async json() {
      return { code: "room_closed", error: "review room is already completed" };
    }
  });
  await new Promise(r => setTimeout(r, 15));

  const closedRoomText = byId.appRoot.textContent;
  assert(closedRoomText.includes("Завершено · замечаний нет"), "room must stay completed and not reopen");
  assert(closedRoomText.includes("Комната закрыта. Сообщение не отправлено"), "409 room_closed must show explicit Russian rejection");
  assert(!closedRoomText.includes("нажми ещё раз"), "closed room must NOT suggest retrying message send");
  const roInput = documentObj.getElementById("operatorMsgInput");
  assert(roInput, "unsent draft textarea must remain visible in closed room");
  assert.strictEqual(roInput.value, "Неотправленная мысль при закрытии", "unsent draft text must be preserved");
  assert.strictEqual(roInput.readOnly, true, "unsent draft textarea in closed room must be read-only");
  assert(!roInput.disabled, "unsent draft textarea must not be disabled so text stays selectable/copyable");

  // Ensure no submit button renders in the closed room
  const allBtnsClosed = [];
  const stClosed = [byId.appRoot];
  while (stClosed.length > 0) {
    const n = stClosed.pop();
    if (n && n.tag === "button") allBtnsClosed.push(n);
    for (const ch of (n && n.children || [])) stClosed.push(ch);
  }
  assert(!allBtnsClosed.some((b) => b.type === "submit"), "closed room must not render a submit button");
  assert(documentObj.getElementById("copyUnsentDraftBtn"), "copy unsent draft button must render");

  // Dismissing clears the unsent card and leaves a normal single-column closed room
  documentObj.getElementById("dismissUnsentDraftBtn").click();
  assert.strictEqual(documentObj.getElementById("operatorMsgInput"), null, "normal closed room without draft must not render textarea");

  // Also check: if delayed POST /messages actually succeeded (200 OK) right before SSE done, warning disappears cleanly!
  vm.runInContext(`
    rooms = rooms.filter(r => r.room_id !== "race-ok");
    activeRoomDetail = null;
  `, sandbox);
  const openRaceRoom = Object.assign({}, doneRoomSnapshot, {
    room_id: "race-ok",
    ball: "reviewer",
    work_state: "in_progress",
    turn_count: 1,
    event_seq: 50,
    turns: [doneRoomSnapshot.turns[0]],
    latest_turn: doneRoomSnapshot.turns[0],
    operator_messages: []
  });
  const doneRaceRoom = Object.assign({}, doneRoomSnapshot, {
    room_id: "race-ok",
    event_seq: 52,
    operator_messages: []
  });
  let resolveRaceOkPost = null;
  let raceRoomIsDone = false;
  fetchHandler = async (url, opts) => {
    if (url === "/api/rooms/race-ok/messages" && opts && opts.method === "POST") {
      return new Promise((res) => { resolveRaceOkPost = res; });
    }
    if (url === "/api/rooms/race-ok") {
      return { ok: true, status: 200, async json() { return { room: raceRoomIsDone ? doneRaceRoom : openRaceRoom }; } };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };
  activeES.emit("room_update", { event_seq: 50, event_type: "turn_review", room: openRaceRoom });
  sandbox.navigateTo("race-ok");
  await new Promise(r => setTimeout(r, 15));
  const inpRaceOk = documentObj.getElementById("operatorMsgInput");
  inpRaceOk.value = "Успело до закрытия";
  for (const fn of (inpRaceOk.listeners.input || [])) fn();
  for (const fn of (inpRaceOk.listeners.keydown || [])) {
    fn({ metaKey: true, key: "Enter", preventDefault() {} });
  }
  await new Promise(r => setTimeout(r, 15));
  raceRoomIsDone = true;
  activeES.emit("room_update", { event_seq: 52, event_type: "turn_done", room: doneRaceRoom });
  await new Promise(r => setTimeout(r, 15));
  assert(byId.appRoot.textContent.includes("Комната закрыта во время отправки"), "while POST is still pending after done, temporary check notice is shown");
  const savedOpMsg = { id: 2, after_turn_seq: 1, author_name: "Оператор", target_role: "both", kind: "operator", text: "Успело до закрытия", created_at: 419 };
  resolveRaceOkPost({
    ok: true,
    status: 200,
    async json() {
      return {
        message: savedOpMsg,
        room: Object.assign({}, openRaceRoom, { event_seq: 51, last_operator_msg_id: 2, latest_operator_message: savedOpMsg, operator_messages: [savedOpMsg] })
      };
    }
  });
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(documentObj.getElementById("operatorMsgInput"), null, "once POST 200 resolves, closed-room warning card must disappear");
  assert(!byId.appRoot.textContent.includes("Сообщение не отправлено"), "200 OK must remove any unsent warning");
  assert(byId.appRoot.textContent.includes("Успело до закрытия"), "delivered message must render in closed room timeline");

  // 11. Operator messages #10 & #11: 4-hour opponent timeout banner and server notice card
  const tmoMsg = {
    id: 5,
    after_turn_seq: 1,
    author_name: "Сервер",
    target_role: "author",
    kind: "opponent_timeout",
    text: "Тайм-аут ожидания (4 ч): от Codex нет ответа. Проверьте, жив ли чат оппонента — возможно, закончились токены или сессия перезагрузилась.",
    created_at: 15000
  };
  const tmoRoom = {
    room_id: "tmo-ui",
    title: "Timeout room",
    subtask: "Проверка",
    developer_client: "Antigravity",
    reviewer_client: "Codex",
    ball: "reviewer",
    work_state: "handed_off",
    turn_count: 1,
    event_seq: 60,
    last_operator_msg_id: 5,
    latest_operator_message: tmoMsg,
    updated_at: 15000,
    ball_updated_at: 600,
    ball_activity_at: 600,
    opponent_timed_out: true,
    timeout_waiting_role: "author",
    timeout_message_id: 5,
    latest_turn: doneRoomSnapshot.turns[0],
    turns: [doneRoomSnapshot.turns[0]],
    operator_messages: [tmoMsg]
  };
  fetchHandler = async (url) => {
    if (url === "/api/rooms/tmo-ui") {
      return { ok: true, status: 200, async json() { return { room: tmoRoom }; } };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };
  activeES.emit("room_update", { event_seq: 60, event_type: "opponent_timeout", room: tmoRoom });
  sandbox.navigateToScreen("sessions");
  assert(byId.appRoot.textContent.includes("Тайм-аут · нет ответа от Codex"), "overview must highlight 4-hour opponent timeout");
  assert(byId.appRoot.textContent.includes("Автопроверка: Тайм-аут ожидания (4 ч)"), "overview strip must label automatic timeout notice");
  sandbox.navigateTo("tmo-ui");
  await new Promise(r => setTimeout(r, 15));
  assert(byId.appRoot.textContent.includes("Сервер → Автору (Antigravity)"), "timeline must address timeout notice to waiting model");
  assert(byId.appRoot.textContent.includes("Тайм-аут ожидания"), "timeline must show timeout pill");
  assert(!byId.appRoot.textContent.includes("сообщений оператора:"), "automatic server timeout notice must not count as human operator message");

  // Turn 16 #3: once opponent resumes via progress (opponent_timed_out=false), overview must drop the stale timeout strip while room history keeps the record!
  const resumedAfterTmo = Object.assign({}, tmoRoom, {
    event_seq: 61,
    work_state: "in_progress",
    subtask: "Продолжил работу",
    ball_claimed_at: 15005,
    ball_activity_at: 15005,
    updated_at: 15005,
    opponent_timed_out: false,
    timeout_waiting_role: null,
    timeout_message_id: null,
    latest_operator_message: null
  });
  // Also test when summary still carries an older latest_operator_message with kind=opponent_timeout!
  const resumedWithCachedTimeoutMsg = Object.assign({}, resumedAfterTmo, {
    latest_operator_message: tmoMsg
  });
  fetchHandler = async (url) => {
    if (url === "/api/rooms/tmo-ui") {
      return { ok: true, status: 200, async json() { return { room: resumedAfterTmo }; } };
    }
    return { ok: true, status: 200, async json() { return {}; } };
  };
  activeES.emit("room_update", { event_seq: 61, event_type: "progress_updated", room: resumedWithCachedTimeoutMsg });
  sandbox.navigateToScreen("sessions");
  const overviewAfterResume = byId.appRoot.textContent;
  assert(overviewAfterResume.includes("В работе · Codex"), "overview must switch to В работе after progress");
  assert(!overviewAfterResume.includes("Автопроверка:"), "overview must NOT render stale timeout strip after opponent resumes");
  assert(!overviewAfterResume.includes("Тайм-аут ожидания (4 ч)"), "overview must hide resolved timeout text");
  sandbox.navigateTo("tmo-ui");
  await new Promise(r => setTimeout(r, 15));
  assert(byId.appRoot.textContent.includes("Сервер → Автору (Antigravity)"), "room history must preserve historical timeout notice");
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            ui_js_file = tmp / "ui.js"
            harness_file = tmp / "test_ui.js"
            ui_js_file.write_text(ui_js, encoding="utf-8")
            harness_file.write_text(harness_js, encoding="utf-8")

            proc = subprocess.run(
                [node_bin, str(harness_file), str(ui_js_file)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

        # Also verify favicon endpoints and absence of "Мячи сейчас:" in raw HTML.
        self.assertNotIn("Мячи сейчас:", DASHBOARD_HTML)
        self.assertIn('href="/favicon.svg"', DASHBOARD_HTML)
        self.assertIn('href="/favicon.ico"', DASHBOARD_HTML)
        with tempfile.TemporaryDirectory() as fav_tmp:
            harness = SwappableServerHarness(Path(fav_tmp) / "fav.db")
            self.addCleanup(harness.close)
            svg_resp = harness.app.dispatch("GET", "/favicon.svg", {})
            ico_resp = harness.app.dispatch("GET", "/favicon.ico", {})
            self.assertEqual(svg_resp.status, 200)
            self.assertIn("image/svg+xml", svg_resp.headers["Content-Type"])
            self.assertIn(b"<svg", svg_resp.body)
            self.assertEqual(ico_resp.status, 200)
            self.assertEqual(ico_resp.headers["Content-Type"], "image/x-icon")
            self.assertEqual(ico_resp.body[:4], b"\x00\x00\x01\x00")

    def test_deploy_sh_refuses_topic_branch_and_detached_head_without_moving_origin_main(self) -> None:
        """Scenario 14: deploy.sh must stop before pushing when run from a topic branch or detached HEAD."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            origin = tmp / "origin.git"
            origin.mkdir()
            run_git(origin, "init", "--bare", "-b", "main")

            work = tmp / "checkout"
            work.mkdir()
            run_git(work, "init", "-b", "main")
            run_git(work, "config", "user.name", "Deployer")
            run_git(work, "config", "user.email", "deployer@example.local")

            deploy_script = (REPO_ROOT / "deploy.sh").read_text(encoding="utf-8")
            main_sha = commit_files(
                work,
                {
                    "deploy.sh": deploy_script,
                    "tests/__init__.py": "",
                    "tests/test_ok.py": (
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertTrue(True)\n"
                    ),
                },
                "Initial main",
            )
            os.chmod(work / "deploy.sh", 0o755)
            run_git(work, "remote", "add", "origin", str(origin))
            run_git(work, "push", "origin", "main")

            # 1. Checked-out clean topic branch
            run_git(work, "checkout", "-b", "topic")
            commit_files(work, {"topic.txt": "do not push to main\n"}, "Topic work")

            env = dict(os.environ, XREVIEW_SSH_HOST="192.0.2.250")
            proc_topic = subprocess.run(
                [str(work / "deploy.sh"), "--skip-ci"],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_topic.returncode, 0)
            self.assertIn("requires checked-out branch 'main'", proc_topic.stderr)
            self.assertEqual(run_git(origin, "rev-parse", "refs/heads/main"), main_sha)

            # 2. Detached HEAD
            run_git(work, "switch", "--detach", "HEAD")
            proc_detached = subprocess.run(
                [str(work / "deploy.sh"), "--skip-ci"],
                cwd=str(work),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_detached.returncode, 0)
            self.assertIn("detached HEAD", proc_detached.stderr)
            self.assertEqual(run_git(origin, "rev-parse", "refs/heads/main"), main_sha)

    def test_auto_deploy_rolls_back_to_prior_target_when_previous_absent_and_health_transiently_down(self) -> None:
        """Scenario 15: even without `previous` symlink and with transient health blip, restart failure on B restores A and verifies A."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream = tmp / "upstream"
            upstream.mkdir()
            run_git(upstream, "init", "-b", "main")
            run_git(upstream, "config", "user.name", "Builder")
            run_git(upstream, "config", "user.email", "builder@example.local")

            sha_a = commit_files(
                upstream,
                {
                    "tests/__init__.py": "",
                    "tests/test_ok.py": (
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertTrue(True)\n"
                    ),
                    "app.txt": "A\n",
                },
                "Release A",
            )
            app_root = tmp / "srv-xreview"
            live_version: dict[str, str | None] = {"v": None}

            def _green_ci(url: str, token: str | None) -> dict[str, Any]:
                return {"check_runs": [{"name": "tests", "status": "completed", "conclusion": "success"}]}

            def _restart_a_ok(service_name: str) -> None:
                live_version["v"] = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()

            res_a = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_green_ci,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_a_ok,
            )
            self.assertEqual(res_a.outcome, "deployed")
            self.assertFalse((app_root / "previous").exists())

            sha_b = commit_files(upstream, {"app.txt": "B\n"}, "Release B")

            # Simulate transient health blip right when cycle B starts (`live_version["v"] = None`),
            # and `systemctl restart` failing on B while succeeding when rolled back to A!
            live_version["v"] = None

            def _restart_b_fails_a_recovers(service_name: str) -> None:
                curr_sha = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()
                if curr_sha == sha_b:
                    raise RuntimeError("unit B failed to start")
                live_version["v"] = curr_sha

            with self.assertRaises(DeployError) as err:
                run_deploy_cycle(
                    app_root=app_root,
                    github_repo="owner/cross-review",
                    clone_url=str(upstream),
                    health_timeout_sec=0.5,
                    health_poll_interval_sec=0.05,
                    github_fetcher=_green_ci,
                    health_fetcher=lambda _: live_version["v"],
                    service_restarter=_restart_b_fails_a_recovers,
                )

            self.assertIn("rolled back and verified", str(err.exception))
            self.assertEqual(
                (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip(),
                sha_a,
            )
            self.assertEqual(live_version["v"], sha_a)

            res_next = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_green_ci,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_b_fails_a_recovers,
            )
            self.assertEqual(res_next.outcome, "skipped_failed_sha")
            self.assertEqual(
                (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip(),
                sha_a,
            )

    def test_custom_app_root_is_inferred_from_installed_bin_location_and_installer(self) -> None:
        """Scenario 16: github_auto_deploy.py inside <root>/bin defaults --app-root to <root>, and install-server.sh passes it."""
        with tempfile.TemporaryDirectory() as tmp_str:
            custom_root = Path(tmp_str) / "srv" / "xreview-custom"
            bin_dir = custom_root / "bin"
            bin_dir.mkdir(parents=True)
            copied = bin_dir / "github_auto_deploy.py"
            shutil.copy2(REPO_ROOT / "ops" / "github_auto_deploy.py", copied)

            env = dict(os.environ)
            env.pop("XREVIEW_APP_ROOT", None)
            probe = subprocess.run(
                [
                    "python3",
                    "-B",
                    "-c",
                    (
                        "import importlib.util, sys; "
                        f"spec = importlib.util.spec_from_file_location('gad', {str(copied)!r}); "
                        "mod = importlib.util.module_from_spec(spec); sys.modules['gad'] = mod; "
                        "spec.loader.exec_module(mod); "
                        "print(mod.default_app_root())"
                    ),
                ],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(Path(probe.stdout.strip()).resolve(), custom_root.resolve())

            installer_text = (REPO_ROOT / "ops" / "install-server.sh").read_text(encoding="utf-8")
            self.assertIn("XREVIEW_APP_ROOT=$APP_ROOT", installer_text)
            self.assertIn("--app-root $APP_ROOT", installer_text)

    def test_single_release_recovery_keeps_current_symlink_and_retries_after_transient_failure(self) -> None:
        """Finding 3 (P1): when current already points to sole release A and restart transiently fails, keep current and retry."""
        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream = tmp / "upstream"
            upstream.mkdir()
            run_git(upstream, "init", "-b", "main")
            run_git(upstream, "config", "user.name", "Builder")
            run_git(upstream, "config", "user.email", "builder@example.local")

            sha_a = commit_files(
                upstream,
                {
                    "tests/__init__.py": "",
                    "tests/test_ok.py": (
                        "import unittest\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_ok(self):\n"
                        "        self.assertTrue(True)\n"
                    ),
                },
                "Sole Release A",
            )
            app_root = tmp / "srv-sole"
            live_version: dict[str, str | None] = {"v": None}

            def _green_ci(url: str, token: str | None) -> dict[str, Any]:
                return {"check_runs": [{"name": "tests", "status": "completed", "conclusion": "success"}]}

            def _restart_ok(service_name: str) -> None:
                live_version["v"] = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()

            first = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_green_ci,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_ok,
            )
            self.assertEqual(first.outcome, "deployed")
            self.assertTrue((app_root / "current").is_symlink())
            self.assertFalse((app_root / "previous").exists())

            # Service goes down (`live_version["v"] = None`) and restart fails transiently once!
            live_version["v"] = None

            def _restart_fails_once(service_name: str) -> None:
                raise RuntimeError("transient systemd error")

            with self.assertRaises(DeployError):
                run_deploy_cycle(
                    app_root=app_root,
                    github_repo="owner/cross-review",
                    clone_url=str(upstream),
                    health_timeout_sec=0.2,
                    health_poll_interval_sec=0.05,
                    github_fetcher=_green_ci,
                    health_fetcher=lambda _: live_version["v"],
                    service_restarter=_restart_fails_once,
                )

            # `current` MUST still exist and point to sha_a, and the next cycle MUST retry and recover (NOT skipped_failed_sha)!
            self.assertTrue((app_root / "current").is_symlink())
            self.assertEqual(
                (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip(),
                sha_a,
            )
            recovered = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_green_ci,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_ok,
            )
            self.assertEqual(recovered.outcome, "deployed")
            self.assertEqual(live_version["v"], sha_a)

    def test_custom_port_propagates_to_default_health_url_and_installer_bootstrap(self) -> None:
        """Finding 8 (P2): XREVIEW_PORT=9876 sets default health URL and install-server.sh loads /etc/cross-review/env before bootstrap."""
        old_health = os.environ.get("XREVIEW_HEALTH_URL")
        old_port = os.environ.get("XREVIEW_PORT")
        try:
            os.environ.pop("XREVIEW_HEALTH_URL", None)
            os.environ["XREVIEW_PORT"] = "9876"
            self.assertEqual(default_health_url(), "http://127.0.0.1:9876/api/health")
        finally:
            if old_health is None:
                os.environ.pop("XREVIEW_HEALTH_URL", None)
            else:
                os.environ["XREVIEW_HEALTH_URL"] = old_health
            if old_port is None:
                os.environ.pop("XREVIEW_PORT", None)
            else:
                os.environ["XREVIEW_PORT"] = old_port

        installer_text = (REPO_ROOT / "ops" / "install-server.sh").read_text(encoding="utf-8")
        self.assertIn('. "$ETC_DIR/env"', installer_text)

    def test_interrupted_switch_to_unstarted_b_preserves_healthy_a_in_previous_on_failed_c(self) -> None:
        """Turn 6 deploy recovery: if current->B was never restarted and health still answers A, failed C must roll back to A, not B."""
        from ops.github_auto_deploy import atomic_symlink_switch

        with tempfile.TemporaryDirectory() as tmp_str:
            tmp = Path(tmp_str)
            upstream = tmp / "upstream"
            upstream.mkdir()
            run_git(upstream, "init", "-b", "main")
            run_git(upstream, "config", "user.name", "Builder")
            run_git(upstream, "config", "user.email", "builder@example.local")

            base_files = {
                "tests/__init__.py": "",
                "tests/test_ok.py": (
                    "import unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self):\n"
                    "        self.assertTrue(True)\n"
                ),
            }
            sha_a = commit_files(upstream, dict(base_files, **{"ver.txt": "A\n"}), "Release A")
            app_root = tmp / "srv-abc"
            live_version: dict[str, str | None] = {"v": None}

            def _green_ci(url: str, token: str | None) -> dict[str, Any]:
                return {"check_runs": [{"name": "tests", "status": "completed", "conclusion": "success"}]}

            def _restart_only_a_works(service_name: str) -> None:
                curr_sha = (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip()
                if curr_sha != sha_a:
                    raise RuntimeError(f"release {curr_sha[:8]} failed to start")
                live_version["v"] = curr_sha

            res_a = run_deploy_cycle(
                app_root=app_root,
                github_repo="owner/cross-review",
                clone_url=str(upstream),
                github_fetcher=_green_ci,
                health_fetcher=lambda _: live_version["v"],
                service_restarter=_restart_only_a_works,
            )
            self.assertEqual(res_a.outcome, "deployed")
            self.assertEqual(live_version["v"], sha_a)

            # Simulate interrupted A -> B switch before restart: previous -> A, current -> unverified B, health still answers A!
            sha_b = "b" * 40
            rel_b = app_root / "releases" / sha_b
            rel_b.mkdir(parents=True)
            (rel_b / "BUILD_COMMIT").write_text(sha_b + "\n", encoding="utf-8")
            atomic_symlink_switch(app_root / "previous", (app_root / "releases" / sha_a).resolve())
            atomic_symlink_switch(app_root / "current", rel_b.resolve())

            # Now push broken C: C fails to start -> MUST roll back to healthy A (NOT unverified broken B)!
            commit_files(upstream, {"ver.txt": "C\n"}, "Release C")
            with self.assertRaises(DeployError) as err:
                run_deploy_cycle(
                    app_root=app_root,
                    github_repo="owner/cross-review",
                    clone_url=str(upstream),
                    health_timeout_sec=0.3,
                    health_poll_interval_sec=0.05,
                    github_fetcher=_green_ci,
                    health_fetcher=lambda _: live_version["v"],
                    service_restarter=_restart_only_a_works,
                )
            self.assertIn(f"rolled back and verified {sha_a[:12]}", str(err.exception))
            self.assertEqual(
                (app_root / "current" / "BUILD_COMMIT").read_text(encoding="utf-8").strip(),
                sha_a,
            )
            self.assertEqual(live_version["v"], sha_a)

    def test_showcase_svg_mockups_stay_up_to_date_fit_bounds_and_match_dashboard_and_readmes(self) -> None:
        """Stage 4: SVG showcase mockups must match generator, fit container/pill bounds, align with ui.py, and resolve in READMEs."""
        import importlib.util
        import re
        import xml.etree.ElementTree as ET

        gen_path = REPO_ROOT / "scripts" / "generate_showcase.py"
        spec = importlib.util.spec_from_file_location("generate_showcase", gen_path)
        assert spec is not None and spec.loader is not None
        gen_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen_mod)

        # 1. `--check` passes against committed `docs/assets/*.svg` and `--out-dir` writes identical deterministic SVGs:
        self.assertEqual(gen_mod.main(["--check"]), 0)
        with tempfile.TemporaryDirectory() as tmp_str:
            out_dir = Path(tmp_str) / "assets"
            self.assertEqual(gen_mod.main(["--out-dir", str(out_dir)]), 0)
            for name in gen_mod.SHOWCASE_BUILDERS:
                committed = (REPO_ROOT / "docs" / "assets" / name).read_text(encoding="utf-8")
                fresh = (out_dir / name).read_text(encoding="utf-8")
                self.assertEqual(committed, fresh, name)

        # 2. Showcase assets remain repo-only and never bloat `GET /api/skill?include_files=1`,
        #    while unpacked `README*.md` inside a standalone site bundle provide working local links + GitHub mockup URLs:
        link_re = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
        with tempfile.TemporaryDirectory() as b_tmp:
            unpacked_dir = Path(b_tmp) / "unpacked-skill"
            harness = SwappableServerHarness(Path(b_tmp) / "bundle.db")
            try:
                bundle = harness.client().get_skill_bundle(include_files=True)
                for rel, content in bundle["contents"].items():
                    self.assertFalse(rel.startswith("docs/"), rel)
                    self.assertNotEqual(rel, "scripts/generate_showcase.py")
                    dst = unpacked_dir / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text(content, encoding="utf-8")
                for doc_name in ("README.md", "README.ru.md"):
                    unpacked_doc = (unpacked_dir / doc_name).read_text(encoding="utf-8")
                    for raw_target in link_re.findall(unpacked_doc):
                        target = raw_target.split("#", 1)[0].strip()
                        if not target or target.startswith(("http://", "https://", "mailto:")):
                            continue
                        if target.startswith("docs/assets/mockup-"):
                            self.assertIn(
                                f"https://github.com/anton-vinogradov/cross-review/blob/main/{target}",
                                unpacked_doc,
                                f"unpacked {doc_name} missing GitHub fallback URL for {target}",
                            )
                        else:
                            self.assertTrue(
                                (unpacked_dir / target).is_file(),
                                f"unpacked {doc_name} references missing bundle file {target!r}",
                            )
                # Also verify documented `configure --server` (no --token-file) and `status --token-file` CLI invocations:
                from unittest.mock import patch
                import io
                from xreview import cli

                tok_path = Path(b_tmp) / "admin.token"
                tok_path.write_text("secret-tok\n", encoding="utf-8")
                cfg_env = patch.dict(
                    os.environ,
                    {
                        "XREVIEW_CONFIG_DIR": str(Path(b_tmp) / "cfg"),
                        "XREVIEW_STATE_DIR": str(Path(b_tmp) / "state"),
                    },
                    clear=False,
                )
                with cfg_env, patch("sys.stdout", io.StringIO()):
                    self.assertEqual(cli.main(["configure", "--server", "http://127.0.0.1:8765"]), 0)
                with (
                    cfg_env,
                    patch("xreview.cli.ReviewClient", side_effect=lambda *a, **kw: harness.client()),
                    patch("sys.stdout", io.StringIO()),
                ):
                    self.assertEqual(
                        cli.main(["status", "--server", "http://127.0.0.1:8765", "--token-file", str(tok_path)]),
                        0,
                    )
            finally:
                harness.close()

        # 3. Color palette and core UI strings in `generate_showcase.py` align with `xreview/ui.py`:
        for tok_name, hex_val in (
            ("canvas", gen_mod.COLORS["canvas"]),
            ("card", gen_mod.COLORS["card"]),
            ("blue", gen_mod.COLORS["blue"]),
            ("green", gen_mod.COLORS["green"]),
            ("purple", gen_mod.COLORS["purple"]),
            ("amber", gen_mod.COLORS["amber"]),
        ):
            self.assertIn(hex_val.lower(), DASHBOARD_HTML.lower(), f"palette token {tok_name}={hex_val} missing in ui.py")
        for ui_term in (
            "Проекты",
            "Разовые сессии",
            "На связи",
            "Активные проекты",
            "Только активные",
            "Только завершённые",
            "Связанные сессии кросс-ревью",
            "Пауза у контрольной точки",
            "Цель проекта и ожидаемый результат",
            "Формальное описание цели и критерии завершения",
            "Актуальные артефакты проекта",
            "Проверено ревьюером",
            "Готово к проверке",
            "Всё общение",
            "Свежие записи сверху",
        ):
            self.assertIn(ui_term, DASHBOARD_HTML, ui_term)

        # 4. XML validity + conservative horizontal text/pill/column geometry checks on all 3 SVGs:
        ns = {"svg": "http://www.w3.org/2000/svg"}
        for name in gen_mod.SHOWCASE_BUILDERS:
            svg_text = (REPO_ROOT / "docs" / "assets" / name).read_text(encoding="utf-8")
            root = ET.fromstring(svg_text)
            canvas_w = float(root.attrib["width"])
            self.assertIn("UI Mockup · Макет панели", svg_text, name)

            rects = []
            for r in root.findall(".//svg:rect", ns):
                w = float(r.attrib["width"])
                h = float(r.attrib["height"])
                rects.append((float(r.attrib["x"]), float(r.attrib["y"]), w, h))

            # Vertical divider lines at x=560 mark 2-column subcards (`y1..y2`):
            two_col_bands = [
                (float(ln.attrib["y1"]), float(ln.attrib["y2"]))
                for ln in root.findall(".//svg:line", ns)
                if float(ln.attrib["x1"]) == 560.0 and float(ln.attrib["x2"]) == 560.0
            ]
            pills = [(rx, ry, rw, rh) for (rx, ry, rw, rh) in rects if 18.0 <= rh <= 32.0 and rw < 500.0]

            for t_el in root.findall(".//svg:text", ns):
                txt = (t_el.text or "").strip()
                self.assertTrue(txt, f"empty <text> in {name}")
                tx = float(t_el.attrib["x"])
                ty = float(t_el.attrib["y"])
                fs = float(t_el.attrib.get("font-size", "12"))
                anchor = t_el.attrib.get("text-anchor", "start")
                is_mono = "mono" in t_el.attrib.get("class", "")
                is_bold = t_el.attrib.get("font-weight", "400") in ("600", "700")
                factor = 0.62 if is_mono else (0.61 if is_bold else 0.57)
                est_w = len(txt) * fs * factor
                if anchor == "middle":
                    x0, x1 = tx - est_w / 2.0, tx + est_w / 2.0
                elif anchor == "end":
                    x0, x1 = tx - est_w, tx
                else:
                    x0, x1 = tx, tx + est_w

                self.assertGreaterEqual(x0, 12.0, f"{name}: {txt!r} overflows left canvas edge ({x0:.1f})")
                self.assertLessEqual(x1, canvas_w - 12.0, f"{name}: {txt!r} overflows right canvas edge ({x1:.1f})")

                # If inside a 2-column subcard's left column, must stay left of the x=560 divider!
                for y1_div, y2_div in two_col_bands:
                    if (y1_div - 4.0) <= ty <= (y2_div + 4.0) and x0 < 560.0:
                        self.assertLessEqual(
                            x1,
                            552.0,
                            f"{name}: left-column text {txt!r} crosses x=560 divider (est x1={x1:.1f})",
                        )

                # Check pill containment vs sibling pill collision:
                containing_pills = [
                    (px, py, pw, ph)
                    for (px, py, pw, ph) in pills
                    if py <= ty <= (py + ph) and (px - 2.0) <= tx <= (px + pw + 2.0)
                ]
                if containing_pills:
                    px, py, pw, ph = min(containing_pills, key=lambda item: item[2])
                    self.assertGreaterEqual(
                        x0,
                        px + 3.0,
                        f"{name}: pill text {txt!r} overflows pill left edge ({x0:.1f} < {px + 3.0:.1f})",
                    )
                    self.assertLessEqual(
                        x1,
                        px + pw - 3.0,
                        f"{name}: pill text {txt!r} overflows pill right edge ({x1:.1f} > {px + pw - 3.0:.1f})",
                    )
                else:
                    for px, py, pw, ph in pills:
                        if (py - 2.0) <= ty <= (py + ph + 4.0):
                            overlaps = min(x1, px + pw) - max(x0, px)
                            self.assertLessEqual(
                                overlaps,
                                0.0,
                                f"{name}: text {txt!r} ({x0:.1f}..{x1:.1f}) collides with pill ({px:.1f}..{px + pw:.1f})",
                            )

        # 5. Both `README.md` and `README.ru.md` embed all 3 SVGs and have zero broken relative links:
        link_re = re.compile(r"!?\[[^\]]*\]\(([^)]+)\)")
        for doc_name in ("README.md", "README.ru.md"):
            doc_text = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
            for required in (
                "docs/assets/mockup-1-projects-overview.svg",
                "docs/assets/mockup-2-project-passport.svg",
                "docs/assets/mockup-3-unified-review-feed.svg",
                "scripts/generate_showcase.py --check",
                "--bootstrap-from-server",
                "sync-skill --bootstrap",
            ):
                self.assertIn(required, doc_text, f"{doc_name} missing {required!r}")
            for raw_target in link_re.findall(doc_text):
                target = raw_target.split("#", 1)[0].strip()
                if not target or target.startswith(("http://", "https://", "mailto:")):
                    continue
                self.assertTrue(
                    (REPO_ROOT / target).is_file(),
                    f"{doc_name} references missing relative path: {target!r}",
                )


if __name__ == "__main__":
    unittest.main()
