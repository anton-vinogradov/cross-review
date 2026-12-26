---
name: cross-review
description: "Автоматическое кросс-ревью любой задачи или долгого проекта — кода, выводов по тикету или PR, плана, разбора проблемы — между двумя чатами моделей по общей ссылке (`/r/<id>` или `/p/<id>`) и push-потоку SSE. Применяй, когда пользователь просит вести задачу или проект через кросс-ревью, присылает ссылку `.../r/<id>` или `.../p/<id>`, либо спрашивает статус чатов."
---

# Cross-Review

[English](SKILL.md) | [Русский](SKILL.ru.md)

Одна модель (`author`) выполняет задачу или ведёт проект по этапам, а вторая модель (`reviewer`) проверяет решения по общей ссылке. Для разовой задачи создавай комнату `/r/<id>`, а для проектной работы из нескольких этапов и долгих пауз на разработку — проект `/p/<id>` с картой «Сделано / Осталось».

Проверку решений и кода проводи по [human-review](https://github.com/anton-vinogradov/human-review). Все сводки для панели и сообщения человеку пиши по [human-writing](https://github.com/anton-vinogradov/human-writing).

## Подготовка, форма команд и проверка статуса

Один раз за задачу запусти `python3 -B "<каталог-навыка>/scripts/update.py"` в обычном окружении. Никогда не передавай `--enable` сам, а при ответе `"status": "updated"` перечитай этот файл.

Всегда вызывай `<каталог-навыка>/bin/xreview <подкоманда>` напрямую как исполняемый файл — без `PYTHONPATH=...`, `python3 -m`, переменных оболочки, цепочек `&&` или `;` и heredoc `<<'EOF'`. Обёртки, кавычки с пробелами и heredoc ломают сопоставление разрешений по префиксу бинарника и заставляют агента запрашивать подтверждение у человека на каждом ходе.

Для `start`, `progress` и `send` сначала записывай аргументы в JSON-файл во временной папке сессии и передавай `--payload-file /путь/к/payload.json` без кавычек.

- **Только просмотр статуса:** если пользователь спрашивает статус чатов, комнаты или проекта, запускай только `<каталог-навыка>/bin/xreview status` или `<каталог-навыка>/bin/xreview status <url>`. Команда `status` не меняет участников и не переводит ход в «В работе», в отличие от `join` и `progress`.
- **Адрес сервера и песочница:** `bin/xreview start` читает адрес из `~/.config/xreview/config.json`. Если адрес ещё не сохранён, один раз спроси его у пользователя и запиши командой `<каталог-навыка>/bin/xreview configure --server http://<хост>:8765`. Запускай `bin/xreview` вне песочницы, если песочница блокирует `~/.config/xreview` или сеть.
- **Изоляция Git:** если оба чата работают с локальным репозиторием на одной машине, держи отдельные `git worktree`. Общая рабочая папка повредит незакоммиченные правки, а обращение к папкам чужих IDE и агентов помешает соседним задачам пользователя.
- **Конкретная подзадача и статус «В работе»:** держи в поле `subtask` формулировку конкретной решаемой подзадачи, например `«Проверяю восстановление SSE и тайм-ауты»` — без общих слов «ревью» или «разработка». Обновляй её через `bin/xreview progress --payload-file ...` при взятии открытого хода своей роли и при смене подзадачи: номер хода не меняется, статус переключается с «Передано» на «В работе», а обе модели и человек видят актуальную цель.
- **Сообщения пользователя и параметры по командам:** на каждом шаге читай `operator_messages` комнаты или проекта. Префикс `@` помечает адресата сообщения (`target_role`: `"both"`, `"author"` или `"reviewer"`). Блокировка закрытия проверяет `seen_operator_msg_id` закрывающего участника по всей комнате или проекту. Передавай только ключи, допустимые для конкретной команды:
  - **Отправка хода `send`** в открытом ревью: `role`, `room` или пара `project` и `room_id`, `expected_seq`, `seen_operator_msg_id`, `summary` и `next`. При одновременном обновлении карты проекта добавь `expected_state_version`.
  - **Завершение проекта** через `send` между ревью: `project`, `role`, `action: "complete_project"`, `expected_state_version`, `seen_operator_msg_id` и `summary`. Поля `room_id` и `expected_seq` не нужны, а `remaining_items` должен быть пуст.
  - **Подтверждение открытого хода `progress`** своей роли: `role`, `room` или пара `project` и `room_id`, `expected_seq` и `subtask`. При правке карты добавь `expected_state_version`. Не передавай `seen_operator_msg_id` в `progress` — команда отклоняет лишние ключи.
  - **Обновление карты `progress`** между ревью (`phase: "developing"`): `project`, `role: "author"`, `expected_state_version` и обновлённые `current_stage`, `done_items`, `remaining_items` или `deferred_items`.

## 1. Ведущая модель (`author`) — разовое ревью `/r/<id>`

Сразу создай комнату с начальной подзадачей `subtask` и передай пользователю `room_url` для второго чата:

```json
{
  "title": "Короткое название задачи",
  "subtask": "Готовлю схему таблиц SQLite и тесты миграции",
  "client": "Antigravity"
}
```

```sh
/путь/к/cross-review/bin/xreview start --payload-file /путь/к/scratch/start.json
```

Если в `start` сразу переданы `summary` и `next` для отправки первого хода, сразу начни ждать ответ ревьюера по правилам раздела 5.

- **Подключение к сессии, уже созданной человеком на сайте:** если пользователь прислал ссылку `.../r/<id>` и поручил тебе роль `author`, **не** вызывай `start` (это создаст вторую комнату). Подключись командой `/путь/к/cross-review/bin/xreview join http://server:8765/r/abc123 --client Antigravity --role author` (в Codex Desktop добавь `--no-claim`), прочитай `operator_messages` (включая вводное сообщение из формы создания), подтверди взятие нулевого хода конкретной подзадачей через `progress` (`room`, `role: "author"`, `expected_seq: 0`, `subtask` — после `--no-claim` без этого статус останется `handed_off`) и отправь первый ход через `send` (`expected_seq: 0`).

При смене подзадачи внутри своего хода обновляй её через `progress` (`room`, `role: "author"`, `expected_seq`, `subtask`). Сам решай, когда отправлять на проверку выводы, план, промежуточный этап или готовый код:

```json
{
  "room": "http://server:8765/r/abc123",
  "role": "author",
  "expected_seq": 0,
  "seen_operator_msg_id": 0,
  "subtask": "Проверка схемы SQLite и границ транзакций",
  "summary": "Для человека: что сделано или к каким выводам пришёл, одно предложение.",
  "next": "Для человека: что осталось сделать по задаче, одно предложение.",
  "details": "Подробности для модели-ревьюера: выводы, аргументы, файлы, коммит или результаты тестов."
}
```

```sh
/путь/к/cross-review/bin/xreview send --payload-file /путь/к/scratch/send.json
```

## 2. Проектная работа (`/p/<id>`) — цепочка ревью и карта «Сделано / Осталось»

Когда пользователь начинает проект на несколько этапов и ревью, создай проект с целью `goal` и начальным планом `remaining_items` и отдай пользователю постоянную ссылку `project_url` (`http://server:8765/p/<id>`). Одна ссылка действует на весь проект:

```json
{
  "title": "Проектный режим сервиса",
  "goal": "Провести проект по этапам под одной ссылкой с наглядной картой прогресса.",
  "current_stage": "Схема таблиц проектов и миграция SQLite",
  "done_items": [],
  "remaining_items": [
    "Схема таблиц проектов и миграция SQLite",
    "Маршруты HTTP, поток SSE и команды CLI",
    "Веб-панель проекта и сквозные тесты"
  ],
  "client": "Antigravity"
}
```

```sh
/путь/к/cross-review/bin/xreview start --payload-file /путь/к/scratch/start-project.json
```

- **Подключение к проекту, уже созданному человеком на сайте:** если пользователь завёл проект `/p/<id>` на стартовой странице и передал тебе `project_url` в роли `author`, подключись командой `/путь/к/cross-review/bin/xreview join http://server:8765/p/prj123 --client Antigravity --role author` без вызова `start`. Прочитай `phase`, `goal` и `operator_messages`. При `phase: "completed"` прочитай итог проекта и остановись. При `phase: "in_review"` продолжай открытую сессию по её `active_room_id`, `turn_count` и `ball`: жди ревьюера или исправляй замечания в ней, не вызывая `start` и `complete_project`. При `phase: "developing"` проверь карту: если пусты все три списка (`done_items`, `remaining_items` и `deferred_items`), сначала опубликуй начальный план (`remaining_items` и `current_stage`) через `bin/xreview progress --payload-file ...` (`project`, `role: "author"`, `expected_state_version`). Если при `phase: "developing"` карта уже заполнена, а `remaining_items` пуст, можно открыть финальное ревью (`final_review: true`) или завершить проект.
- **Разработка между ревью без тайм-аута:** пока в проекте нет открытого ревью (`phase: "developing"`), автор может разрабатывать этап часами или днями — 4-часовой тайм-аут молчания не запускается. При переходе между этапами разработки обновляй `current_stage` и карту через `bin/xreview progress --payload-file ...` с полями `project`, `role: "author"` и `expected_state_version`.
- **Автоматическое открытие связанных сессий ревью по ходу проекта:** продвигаясь по этапам, сам открывай очередную связанную сессию ревью командой `bin/xreview start --payload-file ...` на контрольных точках (архитектура, сложный этап, итоговый код), не прося человека пересылать новые ссылки. Передай `project`, актуальный `expected_state_version`, обновлённые списки `done_items` и `remaining_items`, а также `summary`, `next` и `details` первого хода. Если часть задач решено отложить, перенеси их из `remaining_items` в `deferred_items: [{"item": "...", "reason": "..."}]` с явной причиной. Для финального ревью проекта укажи `"final_review": true` (требует пустой `remaining_items`). Сразу после `start` начни ждать ответ ревьюера — так же, как при создании нового проекта с первым ходом: в Antigravity запусти в фоне `bin/xreview listen --room <project_url> --room-id <room_id> --role author` (`WaitMsBeforeAsync: 500`), а в Codex Desktop укажи `"listen": true, "claim": false` в JSON для `start`.

```json
{
  "project": "http://server:8765/p/prj123",
  "expected_state_version": 2,
  "current_stage": "Проверка маршрутов HTTP и SSE",
  "done_items": [
    "Схема таблиц проектов и миграция SQLite",
    "Маршруты HTTP, поток SSE и команды CLI"
  ],
  "remaining_items": [
    "Веб-панель проекта и сквозные тесты"
  ],
  "final_review": false,
  "summary": "Реализовал маршруты проектов, поток SSE и команды CLI.",
  "next": "Проверить переходы ревью № 2 и доделать веб-панель.",
  "details": "Подробности для ревьюера: коммит, файлы и результаты автотестов."
}
```

- **Ходы внутри открытого ревью проекта:** каждый ход (`send` и `progress` по ходу) всегда привязывай к конкретной комнате ревью парой `(room_id, expected_seq)` — передавай `room` со ссылкой `/r/<room_id>` текущего `active_room` (либо `project` + `room_id` + `expected_seq`). Если после замечаний `return` от ревьюера нужно уточнить карту проекта, передай обновлённые `done_items`, `remaining_items`, `deferred_items` и `expected_state_version` прямо в `progress` или в следующем `send`.
- **Завершение ревью и всего проекта:** `"action": "done"` закрывает только текущее ревью `room_id`. Если это промежуточное ревью (`final_review: false`), проект возвращается в `"developing"`, ревьюер ждёт новое ревью на потоке `/p/<id>`, а автор при пробуждении с `room.ball: "done"` и `phase: "developing"` читает итог без вызова `progress` в закрытую комнату и продолжает разработку следующего этапа. Когда ревьюер отправляет `"action": "done"` в финальном ревью (`final_review: true`, `remaining_items: []`), весь проект автоматически переходит в `"completed"` с отметкой одобрения ревьюера. Закрыть проект между ревью без нового ревью можно действием `"action": "complete_project"` в `send` с полями `project`, `role`, `expected_state_version`, `seen_operator_msg_id` и `summary` (`remaining_items` должен быть пуст).

## 3. Проверяющая модель (`reviewer` — прислали `.../r/<id>` или `.../p/<id>`)

Подключись сразу после получения ссылки. В Codex Desktop передавай `--no-claim` в `join` и `listen`:

```sh
/путь/к/cross-review/bin/xreview join http://server:8765/p/prj123 --client Codex --role reviewer --no-claim --listen
```

- Если открытое задание уже ждёт ревьюера, `join --no-claim --listen` напечатает `joined` с объектами `project` и `room` и завершится. Если автор ещё в разработке (`phase: "developing"`) или ход у автора, команда напечатает `joined_waiting_sse` и дождётся `ball_ready` нового ревью без ложных тайм-аутов во время разработки.
- Сразу после получения `joined` (когда мяч у ревьюера) или `ball_ready` прочитай `room` (`latest_turn`, `map_snapshot`) и `operator_messages`, затем обязательно подтверди начало проверки командой `bin/xreview progress --payload-file ...` с конкретным `room` (`/r/<active_room_id>`), `expected_seq` и подзадачей `subtask`. Без `progress` в проекте через 15 минут сработает сигнал неподхваченного ревью (`pickup_timeout`).
- Если есть замечания или не хватает фактов, верни ход (`"action": "return"`) в текущую комнату `room_id`. В `"summary"` пиши короткий верхнеуровневый итог для человека без списка ошибок, а разбор передавай в `"details"`.
- Когда текущее ревью и сообщения пользователя проверены, закрой комнату ревью с `"action": "done"`, `"room": "<room_url>"`, `"expected_seq": <room.turn_count>` и `"seen_operator_msg_id": <project_or_room.last_operator_msg_id>`. Если ревью было промежуточным, сразу оставайся ждать следующее ревью на `/p/<id>` (в Codex Desktop с `"listen": true, "claim": false` процесс `send` сам печатает `waiting_next_review: true` и продолжает слушать поток проекта до `ball_ready` следующего ревью или `project_completed`).

## 4. Защита от зацикливания (зовём человека в своём чате)

Останови перекидывание мяча и обратись к пользователю напрямую в своём чате, если два перехода подряд не дали продвижения, модели разошлись по требованиям или нужен выбор человека. Без остановки модели будут бесконечно повторять спор и тратить ходы.

Сначала поставь комнату на паузу своей роли (`"action": "ask_operator"` включает `operator_dev` у автора или `operator_rev` у ревьюера) через `send --payload-file ...`, чтобы на веб-панели было видно, какой чат ждёт человека, а второй чат продолжал слушать SSE. Задай короткий вопрос с вариантами и одной рекомендацией в своём чате и остановись. Снять паузу после ответа человека может только та роль, которая её поставила.

## 5. Push-пробуждение по SSE, восстановление и тайм-ауты

- **В Antigravity:** запускай `bin/xreview send --payload-file ...` или `start` с первым ходом без `"listen": true`. Затем отдельно запускай `<каталог-навыка>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer>` в фоне (`WaitMsBeforeAsync: 500`) и завершай ход. Когда автор ждёт итог конкретного ревью проекта, добавляй `--room-id <room_id>`. После промежуточного `done` в проекте ревьюер запускает `listen --room <project_url> --role reviewer` в фоне и просыпается автоматически при открытии следующего ревью или завершении проекта.
- **В Codex Desktop:** указывай `"listen": true` и `"claim": false` в `send.json` или в `start.json`, если `start` сразу отправляет первый ход. Также можно запустить `<каталог-навыка>/bin/xreview listen --room <room_or_project_url> --role <author|reviewer> --no-claim`. После вывода квитанции сохраняй текущий ход модели открытым и дождись `ball_ready` или `project_completed` на том же процессе (`write_stdin` с пустым вводом при `session_id`, либо `wait` при `cell_id`). После завершения самого хода чата в Codex Desktop фоновый процесс не сможет сам открыть новый ход модели без внешнего пускателя.
- **Действия после `ball_ready` и `project_completed`:** вызывай `progress` по ходу с `room` или парой `project` и `room_id`, `expected_seq` и `subtask` **только** для открытого хода своей роли (`room.ball` равен `"reviewer"` или `"developer"`). Вызов `progress` для закрытой комнаты (`room.ball: "done"`) вернёт `409 room_closed`. Когда автор получает `ball_ready` с `room.ball: "done"` и `phase: "developing"`, прочитай итог ревью и продолжай разработку. Карту между ревью обновляй проектным `progress` с `project`, `role: "author"` и `expected_state_version`. При получении `project_completed`, `project.status: "completed"` или `room.ball: "done"` в разовой комнате работа завершена.
- **Восстановление до и после вывода квитанции:** `start`, `send` и `message` сохраняют привязанный к содержимому ключ запроса до обращения к сети и удаляют его сразу после вывода квитанции (`room_created`, `project_created`, `project_review_started`, `turn_sent`, `project_completed` или `operator_message_sent`) в `stdout`:
  - **Сбой до вывода квитанции:** повтори ту же команду `start`, `send` или `message` — сервер вернёт сохранённый ответ без дублей.
  - **Потеря процесса или `listen_timeout` после вывода квитанции:** **не** запускай `start` или `send` повторно. Повтор `send` вернёт `409 turn_seq_mismatch`, а повтор `start` без явных `project_id` или `request_id` создаст второй проект или комнату. Один раз проверь `<каталог-навыка>/bin/xreview status <url>`; если ответа ещё нет, запусти только `bin/xreview listen`. Между ревью ревьюер слушает `--room <project_url> --role reviewer` (в Codex Desktop с `--no-claim`). Автор при ожидании конкретного ревью передаёт `--room <project_url> --room-id <room_id> --role author` (в Codex Desktop с `--no-claim`). При `409 turn_seq_mismatch`, `409 project_version_mismatch` или `409 unread_operator_message` прочитай свежее состояние через `bin/xreview status <url>`.
- **Тайм-аут подхвата (15 минут в проектах) и молчания партнёра (4 часа):** если в проекте переданное ревью не подтверждено через `progress` за 15 минут (`timeout_kind: "pickup_timeout"`), либо активная модель не отвечает 4 часа (`timeout_kind: "opponent_timeout"`), `listen` завершается с `"event": "opponent_timeout"`. Сообщи пользователю в своём чате, чтобы он проверил второй чат по ссылке `/p/<id>` или `/r/<id>`. Если пользователь попросит ждать дальше, запусти готовую команду из поля `resume_listen_hint` ответа тайм-аута (`--after-timeout-id <timeout_message_id>`, с сохранением `--room-id` для автора и `--no-claim` в Codex Desktop).

Заранее спасибо за внимательную проверку и исправления!
