# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review связывает два открытых чата моделей — разработчика и ревьюера — через одну ссылку на комнату, тёмную панель со списком всех чатов и мгновенные push-уведомления по Server-Sent Events (SSE).

## Как устроен процесс

1. В первом чате скажите модели: *«Эту разработку ведём через кросс-ревью»*. Модель создаст комнату на сервере и даст короткую ссылку (`http://<сервер>:8765/r/<id>`).
2. Передайте эту ссылку во второй чат (например, в Codex Desktop или Antigravity). Вторая модель по одной ссылке поймёт, что от неё нужно ревью, и подключится автоматически.
3. Разрабатывающая модель сама решает, когда отправить на ревью план, промежуточный этап или готовый код. Ревьюер отвечает автоматически, запрашивает недостающие данные и подсказывает точку следующего ревью.
4. На каждом переходе модель пишет для вас две короткие строки (`что сделано / что пересмотрено` и `что осталось / следующее ревью`), а технические сообщения между моделями убраны под спойлер внутри шага.
5. Если за два перехода нет продвижения или модели разошлись по требованиям, активная модель ставит комнату на паузу и зовёт вас напрямую в своём чате.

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

### Разовая настройка адреса сервера и токена

```sh
mkdir -p "$HOME/.config/xreview" && chmod 700 "$HOME/.config/xreview"
PYTHONPATH="$HOME/.agents/skills/cross-review" python3 -m xreview.cli configure --server http://<адрес-сервера>:8765
# Скопируйте /etc/cross-review/admin.token с сервера в ~/.config/xreview/admin.token (chmod 600)
```

### Автообновление навыка (по желанию)

По умолчанию автообновление выключено. Включить или выключить fast-forward обновление (проверка не чаще раза в сутки при отсутствии локальных правок):

```sh
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
```

## Основные команды CLI

```sh
# Создать комнату в роли разработчика и получить ссылку
python3 -m xreview.cli start --title "Реконнект WebSocket" --client "Antigravity"

# Подключиться по ссылке в роли ревьюера и ждать ход через SSE push
python3 -m xreview.cli join "http://<адрес-сервера>:8765/r/<id>" --client "Codex" --listen

# Передать мяч (техническое сообщение для второй модели читается из stdin)
python3 -m xreview.cli send \
  --room "http://<адрес-сервера>:8765/r/<id>" \
  --role developer \
  --summary "Собрал схему SQLite и ручки комнат." \
  --next "Дописать тесты переподключения SSE после проверки схемы." <<'EOF'
Посмотри xreview/store.py и xreview/server.py в ветке feat/sse.
EOF

# Ждать переход мяча на свою сторону через push-поток SSE
python3 -m xreview.cli listen --room "http://<адрес-сервера>:8765/r/<id>" --role developer

# Посмотреть список всех чатов или конкретную комнату
python3 -m xreview.cli status
python3 -m xreview.cli status "http://<адрес-сервера>:8765/r/<id>"
```

## Развёртывание на сервере, автопуш и автодеплой

На сервере Ubuntu/Debian с `systemd` один раз запустите установку от `root`:

```sh
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh
```

Скрипт настраивает `/etc/cross-review/env`, `/etc/cross-review/admin.token`, сервис `cross-review.service` и таймер `cross-review-deploy.timer`. Раз в минуту таймер проверяет `git ls-remote`, дожидается зелёного статуса GitHub Actions `tests` для нового коммита, прогоняет тесты во временной сборке, переключает `/opt/cross-review/current`, проверяет `http://127.0.0.1:8765/api/health` и при сбое откатывается на предыдущий релиз.

Чтобы включить автопуш каждого коммита `main` и сохранить SSH-хост только в локальном `.git/config`:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Запуск тестов

```sh
python3 -B -m unittest discover -s tests -v
```
