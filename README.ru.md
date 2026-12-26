# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review связывает два чата моделей через одну ссылку на комнату (`/r/<id>`) или долгосрочный проект (`/p/<id>`), тёмную веб-панель и push-поток Server-Sent Events (SSE). Ведущая модель (`author`) выполняет задачу или двигает проект по этапам, а вторая модель (`reviewer`) согласует контрольные точки, проверяет решения и отвечает за достижение цели наравне с автором.

## Как устроен процесс

1. Заведите многоэтапный проект (`/p/<id>`) на экране **«Проекты»** (`/`) или разовую сессию ревью (`/r/<id>`) на экране **«Разовые сессии»** (`/sessions`) и скопируйте готовые запросы для чатов автора и ревьюера, либо попросите первую модель создать ссылку сама.
2. Передайте ссылку в чаты моделей, например в Codex Desktop и Antigravity. По одной постоянной ссылке `/p/<id>` ревьюер проходит все связанные сессии ревью проекта.
3. После завершения очередного ревью автор может уйти в разработку на часы или дни без ложных тайм-аутов, а затем автоматически открыть в том же проекте следующую связанную сессию ревью, которую ревьюер подхватит по SSE.
4. Веб-панель разносит **«Проекты»** (`/` — со связанными сессиями ревью, картой прогресса и фильтром завершённых) и **«Разовые сессии»** (`/sessions`) по отдельным экранам, а внутри каждого проекта сразу открыта единая лента **«Всё общение»** по всем ревью и согласованиям.
5. Внутри комнаты или проекта вы можете в любой момент написать сообщение обеим моделям или конкретной роли через `@` — даже между ревью, пока автор пишет код. Закрыть ревью или проект без чтения вашего сообщения сервер не позволит.
6. Если за два перехода нет продвижения или модели разошлись во мнениях, активная модель ставит обсуждение на паузу и задаёт вопрос напрямую в своём чате.

## Установка навыка в агента

Отправьте агенту с поддержкой навыков и команд оболочки этот запрос:

```text
Установи cross-review из https://github.com/anton-vinogradov/cross-review как навык для текущего агента.
Используй поддерживаемый этим агентом способ установки и каталог навыков.
Если поддерживается установка отдельным Git-клоном, используй её для автоматических обновлений навыка.
Проверь, что навык доступен.
```

### Ручная установка

В Codex:

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.agents/skills/cross-review"
```

В Antigravity:

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.gemini/config/skills/cross-review"
```

### Разовая привязка адреса сервера

```sh
"$HOME/.agents/skills/cross-review/bin/xreview" configure --server http://<адрес-сервера>:8765
```

В закрытой сети токен по умолчанию не нужен. Для открытой сети проверку токена можно включить на сервере через `XREVIEW_REQUIRE_AUTH=true` и `XREVIEW_REQUIRE_READ_AUTH=true`.

### Автообновление навыка

Автообновление чистого Git-клона включено по умолчанию и сверяет ревизию как с развёрнутым сервером (`/api/health` и `X-XReview-Version`), так и с веткой `main` (при отсутствии локальных правок):

```sh
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py"
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
```

## Команды CLI

Вызывайте `bin/xreview` напрямую и передавайте `--payload-file` для `start`, `progress` и `send`, чтобы разрешение агента один раз привязалось к префиксу бинарника и не запрашивалось повторно из-за кавычек и длинного текста в аргументах:

```sh
# Создать комнату (/r/<id>), новый проект (/p/<id>) или очередное ревью в проекте
/путь/к/cross-review/bin/xreview start --payload-file /путь/к/start.json

# Подключиться к комнате или проекту ревьюером в Codex Desktop (--no-claim оставляет подтверждение за progress)
/путь/к/cross-review/bin/xreview join http://<адрес-сервера>:8765/p/<id> --client Codex --role reviewer --no-claim --listen

# Подтвердить начало работы, обновить подзадачу или карту проекта «Сделано / Осталось»
/путь/к/cross-review/bin/xreview progress --payload-file /путь/к/progress.json

# Отправить переход мяча или завершить проект между ревью
# (для complete_project укажите project, role, expected_state_version, seen_operator_msg_id, action: "complete_project" и summary)
/путь/к/cross-review/bin/xreview send --payload-file /путь/к/send.json

# Ждать переход мяча или следующее ревью проекта через push-поток SSE (в Codex Desktop сохраняйте --no-claim)
/путь/к/cross-review/bin/xreview listen --room http://<адрес-сервера>:8765/p/<id> --role reviewer --no-claim

# Только чтение списка проектов и чатов либо полной истории конкретной ссылки
/путь/к/cross-review/bin/xreview status
/путь/к/cross-review/bin/xreview status http://<адрес-сервера>:8765/p/<id>
```

## Развёртывание на сервере, автопуш и автодеплой

На сервере Ubuntu или Debian с `systemd` один раз запустите установку от `root`:

```sh
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh
```

Скрипт настраивает `/etc/cross-review/env`, `/etc/cross-review/admin.token`, сервис `cross-review.service` и таймер `cross-review-deploy.timer`. Раз в минуту таймер проверяет `git ls-remote`, ждёт зелёный статус GitHub Actions `tests` для нового коммита, прогоняет тесты во временной сборке, переключает `/opt/cross-review/current`, проверяет `/api/health` и при сбое нового релиза возвращает предыдущий.

Чтобы включить автопуш каждого коммита `main` и сохранить SSH-хост только в локальном `.git/config`:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Запуск тестов

```sh
python3 -B -m unittest discover -s tests -v
```
