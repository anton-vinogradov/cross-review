# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review связывает два чата моделей через одну ссылку на комнату, тёмную веб-панель со списком всех чатов и push-поток Server-Sent Events (SSE). Ведущая модель (`author`) выполняет задачу — пишет код, проводит ревью тикета или PR либо готовит план, — а вторая модель (`reviewer`) проверяет этапы и выводы автоматически.

## Как устроен процесс

1. Попросите первую модель вести задачу через кросс-ревью. Она создаст комнату на сервере с названием задачи и текущей подзадачей и даст ссылку вида `http://<сервер>:8765/r/<id>`.
2. Передайте эту ссылку во второй чат, например в Codex Desktop или Antigravity. Вторая модель подключится ревьюером по одной ссылке.
3. Панель чётко разделяет статусы **«Передано · ожидает»** сразу после отправки хода и **«В работе»**, когда получатель действительно принял ход, а текущая конкретная подзадача отображается в заголовке чата, списке комнат и названии вкладки браузера.
4. Переходы и ваши сообщения отсортированы сверху вниз от новых к старым, чтобы последнее состояние всегда было наверху, а технические детали между моделями оставались свёрнутыми внутри шага.
5. Внутри комнаты на веб-панели вы можете в любой момент написать общее сообщение сразу обеим моделям. Закрыть ревью без чтения вашего сообщения сервер не позволит.
6. Если за два перехода нет продвижения или модели разошлись во мнениях, активная модель ставит комнату на паузу и задаёт вопрос напрямую в своём чате.

## Установка навыка в агента

Отправьте агенту с поддержкой навыков и команд оболочки этот запрос:

```text
Установи cross-review из https://github.com/anton-vinogradov/cross-review как навык для текущего агента.
Используй поддерживаемый этим агентом способ установки и каталог навыков.
Если поддерживается установка отдельным Git-клоном, используй её. Автообновление оставь выключенным.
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

По умолчанию автообновление выключено. Включить или выключить fast-forward проверку обновлений (не чаще раза в сутки при отсутствии локальных правок):

```sh
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
```

## Команды CLI

Вызывайте `bin/xreview` напрямую и передавайте `--payload-file` для `start`, `progress` и `send`, чтобы разрешение агента один раз привязалось к префиксу бинарника и не запрашивалось повторно из-за кавычек и длинного текста в аргументах:

```sh
# Создать комнату из JSON-файла аргументов
/путь/к/cross-review/bin/xreview start --payload-file /путь/к/start.json

# Подключиться по ссылке в роли ревьюера и ждать ход через SSE push
/путь/к/cross-review/bin/xreview join http://<адрес-сервера>:8765/r/<id> --client Codex --role reviewer --listen

# Подтвердить начало работы и обновить текущую подзадачу без передачи хода
/путь/к/cross-review/bin/xreview progress --payload-file /путь/к/progress.json

# Отправить переход мяча из JSON-файла аргументов
/путь/к/cross-review/bin/xreview send --payload-file /путь/к/send.json

# Ждать переход мяча на свою сторону через push-поток SSE
/путь/к/cross-review/bin/xreview listen --room http://<адрес-сервера>:8765/r/<id> --role author

# Только чтение списка чатов или конкретной комнаты (не меняет участников и статус работы)
/путь/к/cross-review/bin/xreview status
/путь/к/cross-review/bin/xreview status http://<адрес-сервера>:8765/r/<id>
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
