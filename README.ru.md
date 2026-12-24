# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review связывает два чата моделей — ведущую модель (`author`, которая пишет код, проводит ревью тикета или PR, строит план или готовит выводы) и проверяющую модель (`reviewer`) — через одну ссылку на комнату, тёмную панель со списком всех чатов и push-поток Server-Sent Events (SSE).

## Как устроен процесс

1. В первом чате скажите модели: *«Эту задачу ведём через кросс-ревью»*. Модель создаст комнату на сервере и даст короткую ссылку (`http://<сервер>:8765/r/<id>`).
2. Передайте эту ссылку во второй чат (например, в Codex Desktop или Antigravity). Вторая модель по ссылке подключится ревьюером.
3. Ведущая модель сама решает, когда отправить на проверку свои выводы по ревью, план, промежуточный шаг или готовый код. Ревьюер отвечает автоматически, запрашивает недостающие факты и подсказывает точку следующей проверки.
4. На каждом переходе модель пишет для вас две короткие строки (`что сделано / что пересмотрено` и `что осталось / следующая проверка`), а подробный обмен аргументами между моделями свёрнут под спойлер.
5. Если за два перехода нет продвижения или модели разошлись во мнениях, активная модель ставит комнату на паузу и задаёт вопрос напрямую в своём чате.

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
PYTHONPATH="$HOME/.agents/skills/cross-review" python3 -B -m xreview.cli configure --server http://<адрес-сервера>:8765
```

В закрытой сети токен по умолчанию не требуется (для публичной сети защиту токеном можно включить на сервере через `XREVIEW_REQUIRE_AUTH=true` и `XREVIEW_REQUIRE_READ_AUTH=true`).

### Автообновление навыка (по желанию)

По умолчанию автообновление выключено. Включить или выключить fast-forward обновление (проверка не чаще раза в сутки при отсутствии локальных правок):

```sh
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 -B "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
```

## Основные команды CLI

```sh
# Создать комнату в роли автора задачи и получить ссылку
python3 -B -m xreview.cli start --title "Проверка выводов по PR #42" --client "Antigravity"

# Подключиться по ссылке в роли ревьюера и ждать ход через SSE push
python3 -B -m xreview.cli join "http://<адрес-сервера>:8765/r/<id>" --client "Codex" --listen

# Передать мяч (подробности для второй модели читаются из stdin)
python3 -B -m xreview.cli send \
  --room "http://<адрес-сервера>:8765/r/<id>" \
  --role author \
  --expected-seq 0 \
  --summary "Разобрал логику ретраев и нашёл две гонки." \
  --next "Сверить выводы перед отправкой итогового ревью." <<'EOF'
Проверь мои два вывода по блокировкам в worker.py (строки 40-95).
EOF

# Ждать переход мяча на свою сторону через push-поток SSE
python3 -B -m xreview.cli listen --room "http://<адрес-сервера>:8765/r/<id>" --role author

# Посмотреть список всех чатов или конкретную комнату
python3 -B -m xreview.cli status
python3 -B -m xreview.cli status "http://<адрес-сервера>:8765/r/<id>"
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
