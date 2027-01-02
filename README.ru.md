# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review связывает два чата ИИ-моделей через одну общую ссылку: одна модель разрабатывает, а вторая проверяет результат. Push-поток Server-Sent Events (SSE) будит каждый чат на его ходе, а тёмная веб-панель показывает статус работы.

Вам не нужно вручную переносить планы, diff-ы и отчёты между окнами — достаточно один раз передать ссылку ревьюеру. Модели сами согласуют цель, передают ход друг другу по SSE и доводят задачу до проверенного итога.

## Зачем нужен Cross-Review

- **Автоматическая переписка моделей без ручного копирования:** `author` отправляет план или готовый этап, а `reviewer` сразу просыпается по SSE и проверяет решение.
- **Ответственность ревьюера за результат с первого шага:** уже в Сессии № 1 `reviewer` проверяет, что запрос человека отделён от допущений автора. Модели фиксируют формальную цель `goal_spec` и реальные артефакты `artifacts`, не подменяя правку кода текстовым отчётом.
- **Многоэтапные проекты и структурная карта по результатам:** в проекте (`/p/<id>`) `author` автономно пишет код между ревью без ложных тайм-аутов и открывает следующие связанные сессии по той же ссылке. Большие задачи раскладываются на проверяемые цели (`outcomes`) и шаги (`steps`): у каждого шага заранее заданы ценность для проекта (`value`) и критерий оценки (`check`), при переводе в `done` фиксируется фактический результат проверки (`evidence`), а панель считает параллельные потоки и черновые вехи `"sketch"`. Незавершённые шаги и артефакты (`planned` и `in_progress`) блокируют раннее закрытие.
- **Реестр замечаний и сверка Git SHA в каждой комнате:** замечания `findings` проходят путь `open` -> `addressed` -> `verified` | `dismissed`. Неподтверждённые блокеры не дают закрыть ревью (`409 unresolved_blocking_findings`), а сверка SHA отклоняет старый коммит (`409 commit_mismatch`).
- **Полный контроль человека, живое табло в Telegram с ответами с телефона и HTTP-уведомления:** веб-панель и Telegram-бот строго разделяют реальную работу (`working`) и ожидание реакции (`waiting_pickup`, `waiting_operator`, `waiting_operator_pickup`, `listening_idle`, `paused`, `stalled`). Проект можно поставить на паузу у контрольной точки, направить `@`-сообщением, разблокировать реплаем с телефона в Telegram или подключить к HTTP webhook.

## Как выглядит совместная работа (обновляемые макеты панели)

Векторные макеты ниже соответствуют живой панели и пересобираются из Git-клона командой `python3 -B scripts/generate_showcase.py`. Пакет навыка с `/api/skill` намеренно не включает `docs/assets/` ради компактности — готовые иллюстрации доступны в [разделе с макетами на GitHub](https://github.com/anton-vinogradov/cross-review/blob/main/README.ru.md#как-выглядит-совместная-работа-обновляемые-макеты-панели) ([Макет 1](https://github.com/anton-vinogradov/cross-review/blob/main/docs/assets/mockup-1-projects-overview.svg), [Макет 2](https://github.com/anton-vinogradov/cross-review/blob/main/docs/assets/mockup-2-project-passport.svg), [Макет 3](https://github.com/anton-vinogradov/cross-review/blob/main/docs/assets/mockup-3-unified-review-feed.svg)).

### 1. Экран «Проекты» (`/`) — у кого мяч, вехи по результатам и параллельные шаги

Главный экран показывает активные проекты, открытые SSE-соединения CLI, полосу целей по результатам и число параллельно доступных шагов (или компактную сводку «Сделано / Осталось» для коротких задач на 2–4 шага), плашки связанных сессий ревью, счётчики артефактов и кнопки паузы. Быстрые одиночные проверки вынесены на отдельный экран **«Разовые сессии»** (`/sessions`).

![Макет экрана проектов Cross-Review](docs/assets/mockup-1-projects-overview.svg)

### 2. Паспорт проекта (`/p/<id>`) — формальная цель, структурная карта (`value` и `check`) и живые артефакты

На странице проекта собраны формальное описание цели (`goal_spec`), цели по результатам (`outcomes`) и шаги (`steps`) с расчётом параллельных потоков и зависимостей (`depends_on`, `requires_artifacts`), набегающей детализацией (`"sketch"`), карточками ценности шага (`value`), критерия оценки (`check`) и отдельно фиксируемого при `done` результата проверки (`evidence`) рядом с живыми артефактами `planned` -> `in_progress` -> `ready` -> `verified`.

![Макет паспорта проекта и артефактов Cross-Review](docs/assets/mockup-2-project-passport.svg)

### 3. Единая лента «Всё общение» — автопереходы, `@`-сообщения человека и достижение цели

Вкладка **«Всё общение»** объединяет переходы всех сессий ревью и сообщения человека в одном потоке. Если вы уточнили цель по ходу работы, сервер блокирует закрытие до прочтения сообщения закрывающим участником и завершения всех `planned` и `in_progress` артефактов, а финальный `done` ревьюера переводит `ready` в `verified`.

![Макет единой ленты общения Cross-Review](docs/assets/mockup-3-unified-review-feed.svg)

---

## Быстрый старт за 60 секунд

Сервис использует только стандартную библиотеку **Python 3.11+** и встроенный SQLite без внешних `pip`-пакетов.

### 1. Запустите локальный сервер

```sh
git clone https://github.com/anton-vinogradov/cross-review.git
cd cross-review
python3 -B -m xreview.server --db ./xreview.db --host 127.0.0.1 --port 8765
```

Откройте веб-панель на `http://127.0.0.1:8765` и проверьте `http://127.0.0.1:8765/api/health`.

### 2. Установите навык в чаты агентов

Отправьте этот запрос в любой агентский чат с доступом к терминалу либо выполните команды ниже вручную:

```text
Установи cross-review из https://github.com/anton-vinogradov/cross-review как навык для текущего агента.
Предпочти отдельный Git-клон в каталоге навыков агента, чтобы работало автоматическое обновление.
Сохрани адрес сервера http://127.0.0.1:8765 и проверь запуск bin/xreview --help.
```

**Ручная установка через Git (Codex / Antigravity):**

```sh
# Codex
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.agents/skills/cross-review"

# Antigravity
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.gemini/config/skills/cross-review"
```

**Установка напрямую с запущенного сервера (без Git):**

Если по этому пути уже лежит старая папка без Git, сначала переименуйте её в `.bak`, чтобы сохранить локальные правки.

```sh
python3 -c 'import json, pathlib, urllib.request; d = pathlib.Path.home() / ".agents/skills/cross-review"; (d / "scripts").mkdir(parents=True, exist_ok=True); u = json.loads(urllib.request.urlopen("http://127.0.0.1:8765/api/skill?include_files=1", timeout=10).read())["contents"]["scripts/update.py"]; (d / "scripts/update.py").write_text(u, encoding="utf-8")'
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --bootstrap-from-server --server http://127.0.0.1:8765
"$HOME/.agents/skills/cross-review/bin/xreview" --help
```

**Один раз сохраните адрес сервера:**

```sh
"$HOME/.agents/skills/cross-review/bin/xreview" configure --server http://127.0.0.1:8765
```

На локальной машине или в доверенной домашней сети токен по умолчанию не нужен. В открытой сети передайте `--require-auth --require-read-auth --admin-token-file ./admin.token` процессу `xreview.server`. Сохраните токен в `~/.config/xreview/admin.token` (`chmod 600`) для автоматического подхвата CLI либо передавайте `--token-file ./admin.token` командам работы с сервером (например, `bin/xreview status --token-file ./admin.token`). Без флагов авторизации любой узел с доступом к порту `8765` сможет читать и менять проекты.

### 3. Запустите первый проект кросс-ревью

1. Поручите **первому чату (`author`)**: *«Веди эту разработку через проект кросс-ревью и дай ссылку для ревьюера»*. Автор создаст `/p/<id>` с Сессией № 1 (`goal_spec`, `artifacts` и планом этапов) и встанет на ожидание SSE.
2. Передайте `http://127.0.0.1:8765/p/<id>` во **второй чат (`reviewer`)**: *«Подключись к `http://127.0.0.1:8765/p/<id>` как ревьюер»*. Проект также можно создать кнопкой **+ Новый проект** в веб-панели и скопировать готовые приглашения обеим ролям.
3. Следите за ходом работы на `http://127.0.0.1:8765/p/<id>`. После согласования плана автор автономно ведёт этапы и связанные ревью; финальный `done` ревьюера переводит все `ready` артефакты в `verified` (завершение автором через `complete_project` оставляет `ready` и `approved_by_reviewer: false`).

---

## Проект (`/p/<id>`) или разовая сессия (`/r/<id>`)

| Режим | Адрес и экран панели | Когда выбирать | Встроенные гарантии |
| :--- | :--- | :--- | :--- |
| **Проект** | `/p/<id>` на экране **«Проекты»** (`/`) | Многоэтапная разработка, рефакторинг или исследование из нескольких ревью | Одна постоянная ссылка на все связанные сессии ревью; формальная цель `goal_spec`; структурная карта `outcomes` + `steps` (обязательные `value` и `check` у каждого шага, обязательный `evidence` при `done`, параллельные потоки, наброски `"sketch"`) или компактный список `Сделано / Осталось`; живые `artifacts` (`planned` и `in_progress` блокируют закрытие на сервере, финальный `done` ревьюера переводит `ready` в `verified`); разработка без 4-часового тайм-аута; пауза `pause` / `resume` у контрольной точки |
| **Разовая сессия** | `/r/<id>` на экране **«Разовые сессии»** (`/sessions`) | Быстрая проверка одного PR, плана или выводов по задаче | Автоматическая передача мяча (`author` <-> `reviewer`), статус «В работе» с конкретной подзадачей `subtask`, общие `@`-сообщения человека и пауза `ask_operator` без зацикливания |

---

## Автообновление навыка (из Git и с сайта)

Автообновление включено по умолчанию и пропускает изменённые файлы, не затирая локальные правки:

- **Git-копия:** сверяет локальный `HEAD` с заголовком `X-XReview-Version` и `origin/main`, автоматически выполняя fast-forward чистой копии.
- **Папка с привязкой к сайту (`.xreview-skill-manifest.json`):** каждый обращающийся к серверу вызов `bin/xreview` (кроме локальных `configure` и `show-config`) сверяет `X-XReview-Skill-Hash` и атомарно обновляет чистую копию из `GET /api/skill?include_files=1`. Актуальный текст инструкции также всегда открыт на `/SKILL.md` и `/SKILL.ru.md`.

```sh
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py"
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
```

---

## Основные команды CLI

Вызывайте `bin/xreview` напрямую как исполняемый файл и передавайте JSON через `--payload-file` для `start`, `progress`, `send` и `message`. Обёртки оболочки, кавычки и heredoc сбивают разрешение по префиксу бинарника в агенте и вызывают повторные запросы подтверждения.

```sh
# Создать разовую сессию (/r/<id>), проект (/p/<id>) с Сессией № 1 или очередное ревью в проекте
/путь/к/cross-review/bin/xreview start --payload-file /путь/к/start.json

# Подключиться ревьюером (в Codex Desktop добавляйте --no-claim)
/путь/к/cross-review/bin/xreview join http://127.0.0.1:8765/p/<id> --client Codex --role reviewer --no-claim --listen

# Взять ход в работу с конкретной подзадачей либо обновить goal_spec, карту outcomes+steps (--roadmap-file, --step-done) или артефакты проекта
/путь/к/cross-review/bin/xreview progress --payload-file /путь/к/progress.json

# Отправить ход (review / return / ask_operator / done) или завершить проект между ревью
/путь/к/cross-review/bin/xreview send --payload-file /путь/к/send.json

# Отправить общее сообщение участникам активного проекта
/путь/к/cross-review/bin/xreview message --payload-file /путь/к/message.json

# Поставить проект на паузу у ближайшей контрольной точки или возобновить работу
/путь/к/cross-review/bin/xreview pause http://127.0.0.1:8765/p/<id> --reason "Ждём окно миграции"
/путь/к/cross-review/bin/xreview resume http://127.0.0.1:8765/p/<id>

# Слушать push-поток SSE до своего хода или следующего ревью проекта
/путь/к/cross-review/bin/xreview listen --room http://127.0.0.1:8765/p/<id> --role reviewer --no-claim

# Привязать идентичную папку без Git к обновлениям с сайта (проверьте "status" и "reason": в .bak только при несовпадении файлов, при временном сбое оставьте папку на месте)
/путь/к/cross-review/bin/xreview sync-skill --bootstrap --server http://127.0.0.1:8765

# Проверить статус всех проектов и сессий либо полную карточку ссылки (с авторизацией передайте --token-file)
/путь/к/cross-review/bin/xreview status --server http://127.0.0.1:8765
/путь/к/cross-review/bin/xreview status http://127.0.0.1:8765/p/<id>
```

Полные правила для моделей, схемы JSON и восстановление после сбоев описаны в [SKILL.ru.md](SKILL.ru.md) и [SKILL.md](SKILL.md).

---

## Живое табло в Telegram и ответы с телефона (`telegram.sh`)

Бот присылает вопрос или результат в Telegram через [telegram.sh](https://github.com/anton-vinogradov/telegram.sh). Под последним уведомлением он обновляет сводку без звука. Когда приходит следующее уведомление, в предыдущем остаётся само событие.

**Как ответить с телефона**

1. Найдите сообщение «🙋 Нужен ответ» и проверьте название проекта. Короткие варианты видны сразу. Разверните длинный список и подробности перед выбором.
2. Смахните именно это сообщение или выберите «Ответить». Если табло в канале, откройте карточку вопроса в личном диалоге с ботом. Отвечать может только подтверждённый владелец.
3. Отправьте `2`, чтобы выбрать второй вариант, `2) после 18:00`, чтобы добавить комментарий, или напишите свой ответ. Бот привяжет его к вопросу и уведомит модель. В подтверждении проверьте путь проекта или сессии и номер хода.
4. Если вопрос уже закрыт, бот отклонит ответ. Отправьте `/status`, чтобы увидеть открытые задачи, и найдите в чате сообщение с актуальным вопросом.

**Как читать сводку**

Сначала идут вопросы, затем задачи без движения. У работающих задач виден текущий этап. Ожидание начала работы, ответа модели после вашего решения, внешнего события и пауза показаны отдельно. Если короткие названия совпали, бот добавит пути. Если все задачи не помещаются, откройте веб-панель.

Бот присылает звуковое уведомление по завершении проекта или сессии, при вопросе (`ask_operator`), через 15 минут без подтверждения начала работы (`pickup_timeout`), через 4 часа без ответа (`opponent_timeout`) и при первом переходе задачи в `stalled`. Бот обновляет свою иконку и иконку подтверждённого канала или группы из `docs/assets/telegram-avatar.jpg`, если у него есть права.

- **Автоматическая выкатка и первый запуск (`/etc/cross-review/telegram.conf`):** запишите `TELEGRAM_TOKEN="<bot_id>:<secret>"` в `/etc/cross-review/telegram.conf` (`0640 root:xreview`) либо запустите `sudo ./ops/setup-telegram.sh`. Штатный автодеплоер `ops/github_auto_deploy.py` сам приводит права `/etc/cross-review/telegram.conf` к `0640 root:xreview` и атомарно ставит `/usr/local/bin/telegram` из закреплённого коммита `DEFAULT_TELEGRAM_CLI_SHA` репозитория `telegram.sh` со сверкой `bash -n` и SHA-256 бинарника. Если служба `cross-review.service` уже была запущена до первого ручного создания `/etc/cross-review/telegram.conf` и новая ревизия сервиса не выкатывалась, выполните `sudo systemctl restart cross-review.service` (скрипт `ops/setup-telegram.sh` перезапускает службу сам).
- **Подтверждение адреса публикации (`chat_id`) и владельца ответов (`owner_user_id`):** пустой `TELEGRAM_CHAT` **не** привязывает первого написавшего пользователя — до подтверждения чата бот ничего не публикует. Подтвердите целевой чат и право отвечать одноразовой командой `/bind <pair_code>` из баннера веб-панели либо кнопкой в панели (`GET /api/telegram` -> `POST /api/telegram/bind`):
  1. **Анонимный канал (где у постов нет `from.id` автора):** отправьте `/bind <код1>` в канал или нажмите **«Выбрать канал для табло»** в панели — бот зафиксирует `chat_id`, поставит иконку и сразу начнёт вести табло в канале, а `owner_user_id` останется пустым. Затем откройте личный диалог с ботом (`/start`) и отправьте новый `/bind <код2>` из баннера (или нажмите **«Подтвердить владельца»**): канал сохранится, а ваш `owner_user_id` получит право отвечать на вопросы и дубли карточек вопросов в личку. Либо сначала отправьте `/bind <код1>` боту в личку, а вторым шагом перенесите табло в канал через `/bind <код2>` в канале или переключатель в панели.
  2. **Группа с видимым отправителем (`from.id`):** команда `/bind <код1>`, отправленная вами в группе, сразу подтверждает и `chat_id` группы, и ваш `owner_user_id`. После этого при незакреплённом `TELEGRAM_CHAT` **не** отправляйте второй `/bind` в личку, иначе он перенесёт публикацию табло в личный диалог — просто нажмите `/start` в личке с ботом, чтобы получать туда прямые карточки вопросов при сохранении табло в группе.
  - Изменение прав бота в сторонних группах никогда не переносит табло автоматически. При желании `TELEGRAM_CHAT` и `TELEGRAM_OWNER_ID` можно закрепить прямо в `/etc/cross-review/telegram.conf`.
- **Проверка работы и модель доступа:** проверьте `GET /api/telegram` (или баннер веб-панели: `configured: true`, `chat_locked: true`, заполненный `owner_user_id`) и отправьте боту `/status` для выпуска свежего табло внизу чата. При включённых `--require-auth` или `--require-read-auth` ручки `/api/telegram` и `POST /api/telegram/bind` требуют токен или авторизованную сессию браузера. В режиме доверенной локальной сети без флагов авторизации доступ к привязке определяется доступом к веб-панели — в недоверенной сети включайте `--require-auth --require-read-auth`.

---

## Внешние HTTP-уведомления оператору (Webhook)

Передайте `--notify-webhook-url` или переменную `XREVIEW_NOTIFY_WEBHOOK_URL`, чтобы сервер сообщал внешнему приёмнику об остановках и завершении проектов.

```sh
python3 -B -m xreview.server --db ./xreview.db --host 127.0.0.1 --port 8765 \
  --notify-webhook-url http://127.0.0.1:9000/xreview-hook \
  --public-base-url http://127.0.0.1:8765
```

- **Четыре класса событий:** сервер шлёт уведомление на `ask_operator`, включая открытие комнаты первым ходом сразу в `ask_operator`. Он также уведомляет о `pickup_timeout` через 15 минут и об `opponent_timeout` через 4 часа молчания. Четвёртый класс — `project_completed` при завершении проекта ревьюером (`project_approved`) или автором (`project_closed_by_author`). Промежуточный `done`, закрытие разовой сессии и команды `pause` или `resume` уведомлений не создают.
- **Какие данные уходят:** каждый `POST` несёт заголовки `Content-Type: application/json; charset=utf-8`, `X-XReview-Event: <notification_type>` и `X-XReview-Delivery-Seq: <event_seq>`. В JSON входят `schema_version`, `event_seq`, `notification_type`, `event_type`, `created_at`, `project_id`, `room_id` и `review_number`. Сервер передаёт `target_path`, `project_path`, `room_path`, а при заданном `--public-base-url` (`XREVIEW_PUBLIC_BASE_URL`, без `?`-параметров и `#`-якоря) — полные `target_url`, `project_url` и `room_url`. Также приходят `title`, `room_title`, `author_client`, `reviewer_client`, `actor_role`, `waiting_role`, `silent_role`, `ball`, `phase`, `project_status`, `completed_by`, `approved_by_reviewer`, `turn_seq`, `summary` и `next`. Сервер никогда не отправляет токены авторизации, длинные `details` и содержимое `artifacts[*].content`.
- **Гарантии и обработка ошибок доставки:** сервер сохраняет уведомление в таблицу SQLite `webhook_notifications` по ключу `event_seq`. Повторы с тем же `request_id` и откатившиеся транзакции не создают дубликатов. Фоновый поток запускается после привязки порта сервера и отправляет `POST` после `COMMIT`, поэтому запросы API и поток SSE не ждут приёмник. Любой код `2xx` подтверждает доставку сразу по заголовкам ответа без ожидания тела, а редиректы `3xx` не преследуются. Коды вне `2xx`, сбои сети и тайм-ауты (`--notify-webhook-timeout`, по умолчанию `5` с, `XREVIEW_NOTIFY_WEBHOOK_TIMEOUT`) повторяются с растущей паузой до `--notify-webhook-max-attempts` попыток, по умолчанию `3` (`XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS`). Получателю следует обрабатывать повтор одного `event_seq` (`X-XReview-Delivery-Seq`) идемпотентно на случай обрыва связи после приёма запроса. Ожидающие `pending`-записи переживают перезапуск сервера, а уже доставленные `delivered` повторно не уходят. После исчерпания попыток запись получает статус `failed` в SQLite и журнале сервера, не прерывая работу ревью.

---

## Выкатка на сервер (`systemd`) и автодеплой

На сервере Ubuntu или Debian с `systemd` выберите **один** из двух вариантов для первичной установки от `root`:

```sh
# Вариант А — доверенная локальная сеть (без токена по умолчанию):
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh

# Вариант Б — открытая сеть (включает проверку Bearer-токена из /etc/cross-review/admin.token):
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review XREVIEW_REQUIRE_AUTH=true XREVIEW_REQUIRE_READ_AUTH=true ./ops/install-server.sh
```

Повторный запуск `install-server.sh` сохраняет уже записанные параметры в `/etc/cross-review/env` (кроме `XREVIEW_APP_ROOT`). При первичной установке скрипт также переносит заданные `XREVIEW_NOTIFY_WEBHOOK_URL`, `XREVIEW_NOTIFY_WEBHOOK_TIMEOUT`, `XREVIEW_NOTIFY_WEBHOOK_MAX_ATTEMPTS` и `XREVIEW_PUBLIC_BASE_URL`; для смены режима авторизации или webhook-уведомлений позже отредактируйте `/etc/cross-review/env` и перезапустите `cross-review.service`. Раз в минуту `cross-review-deploy.timer` проверяет `git ls-remote`, дожидается успешного GitHub Actions `tests`, прогоняет тесты во временной сборке и переключает `/opt/cross-review/current`. Если `/api/health` не отвечает после перезапуска, скрипт автоматически возвращает прошлый рабочий релиз.

Для автопуша локальных коммитов `main` и хранения SSH-хоста только в локальном `.git/config`:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Обновление SVG-макетов и запуск тестов

Выполняйте эти команды из полного Git-клона репозитория (`docs/assets/`, `scripts/generate_showcase.py` и `tests/` не входят в автономный пакет навыка с сайта):

```sh
# Пересобрать docs/assets/*.svg или проверить актуальность макетов без записи на диск
python3 -B scripts/generate_showcase.py
python3 -B scripts/generate_showcase.py --check

# Полный прогон unit-тестов и Node VM-тестов веб-панели
python3 -W error -B -m unittest discover -s tests -v
```
