# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review связывает двух агентов в ролях разработчика и ревьюера (например, Antigravity и Codex) через HTTP-сервер, базу SQLite и страницу статуса в браузере. Репозиторий содержит как серверную часть, так и готовый навык для агентов (`SKILL.md` и `SKILL.ru.md`).

## Установка навыка в агента

Если агент поддерживает навыки, доступ к файлам и выполнение команд, отправьте ему этот запрос:

```text
Установи cross-review из https://github.com/anton-vinogradov/cross-review как навык для текущего агента.
Используй поддерживаемый этим агентом способ установки и каталог навыков.
Если поддерживается установка отдельным Git-клоном, используй её. Автообновление оставь выключенным.
Проверь, что навык доступен.
```

### Ручная установка в Codex

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.agents/skills/cross-review"
```

### Ручная установка в Antigravity

Клонируйте репозиторий в `~/.gemini/config/skills/cross-review` (или внутри плагина `~/.gemini/config/plugins/cross-review/skills/cross-review` с манифестом `plugin.json`):

```sh
git clone --branch main https://github.com/anton-vinogradov/cross-review.git "$HOME/.gemini/config/skills/cross-review"
```

### Разовая привязка адреса сервера и токена

Сохраните адрес вашего сервера ревью и файл `admin.token` на машине с агентами:

```sh
mkdir -p "$HOME/.config/xreview" && chmod 700 "$HOME/.config/xreview"
PYTHONPATH="$HOME/.agents/skills/cross-review" python3 -m xreview.cli configure --server http://<адрес-сервера>:8765
# Положите admin.token с сервера (/etc/cross-review/admin.token) в ~/.config/xreview/admin.token с правами 600
```

После этого кросс-ревью запускается одной фразой в чате:

> Используй `$cross-review`, чтобы провести кросс-ревью этой ветки с Codex и исправить подтверждённые замечания в пределах задачи.

### Включение автообновления навыка

По умолчанию автообновление выключено. Управление обновлением для конкретного Git-клона навыка:

```sh
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --enable
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --force
python3 "$HOME/.agents/skills/cross-review/scripts/update.py" --disable
```

Включение разрешает скачивать и применять методом fast-forward будущие коммиты из ветки `main` этого репозитория (не чаще раза в сутки и только при отсутствии локальных правок в каталоге навыка).

## Из чего состоит репозиторий

- `SKILL.md`, `SKILL.ru.md`, `agents/openai.yaml`, `scripts/update.py` — инструкции навыка для агентов и скрипт автообновления.
- `xreview.server` — HTTP-сервер, транзакционная машина состояний SQLite и веб-страница наблюдения.
- `xreview.launcher` — внешний запускатель роли, который готовит `git worktree` и вызывает `codex exec` или локальный скрипт.
- `xreview.cli` — консольная утилита настройки, создания сессий и отправки ходов из открытого чата.
- `ops/install-server.sh` и `ops/github_auto_deploy.py` — установка `systemd`-сервиса и автодеплой из GitHub после успешного CI с автоматическим откатом.
- `scripts/install-git-hooks.sh` и `deploy.sh` — локальный Git-хук автопуша коммитов `main` и скрипт немедленной выкатки.

## Быстрый запуск через CLI вручную

Подготовьте две отдельные папки `git worktree` целевого проекта: выделенную ветку задачи для разработчика и копию в `detached HEAD` для ревьюера.

1. Создайте сессию (по умолчанию используются `~/.config/xreview/config.json` и `~/.config/xreview/admin.token`):

```sh
python3 -m xreview.cli create-session \
  --title "Сохранение квитанций" \
  --goal "Сохранять квитанции идемпотентности после перезапуска процесса" \
  --repo /path/to/dev-worktree \
  --base-rev main \
  --head-rev HEAD \
  --developer-client antigravity \
  --reviewer-client codex
```

2. Запустите внешний запускатель ревьюера для Codex:

```sh
python3 -m xreview.launcher \
  --session <SESSION_ID> \
  --role reviewer \
  --worktree /path/to/reviewer-worktree \
  --adapter codex
```

3. Откройте `<адрес-сервера>/#session=<SESSION_ID>`, вставьте `admin.token` или `human.token` в верхнее поле для кнопок управления и отправьте ход разработчика:

```sh
python3 -m xreview.cli submit \
  --session <SESSION_ID> \
  --role developer \
  --worktree /path/to/dev-worktree \
  --receipt-file /tmp/xreview-dev-submit.json \
  --wait <<'EOF'
{
  "decision": "ready",
  "summary": "Сохранил квитанции в SQLite",
  "checks": ["python3 -m unittest"],
  "files": ["xreview/store.py"]
}
EOF
```

Если разработчик и ревьюер работают на разных машинах, добавьте `--auto-push --git-remote origin` при отправке хода разработчика и `--git-remote origin` у запускателя ревьюера.

## Развёртывание на сервере, автопуш и автодеплой

На сервере Ubuntu/Debian с `systemd` один раз выполните установку от `root`:

```sh
sudo XREVIEW_GITHUB_REPO=<owner>/cross-review ./ops/install-server.sh
```

Скрипт создаёт `/etc/cross-review/env`, `/etc/cross-review/admin.token`, сервис `cross-review.service` и таймер `cross-review-deploy.timer`. Раз в минуту таймер сверяет ветку через `git ls-remote`, проверяет статус CI `tests` для новых коммитов, прогоняет тесты в новой сборке, переключает `/opt/cross-review/current` и сверяет версию через `http://127.0.0.1:8765/api/health`.

Чтобы включить автопуш каждого коммита `main` в GitHub и привязать адрес сервера только в локальном `.git/config`:

```sh
git config xreview.deployHost <ssh-host>
./scripts/install-git-hooks.sh
```

## Что делать при сбое

- **Прервался процесс `xreview.launcher`.** Перезапустите команду с тем же `--state-dir`: запускатель повторит сохранённую отправку по прежнему ключу или переведёт сессию в «Нужен человек» без дублирования коммита.
- **Сбой выкатки на сервере.** Если новая версия не ответила на `/api/health` за 20 секунд, `github_auto_deploy.py` возвращает `/opt/cross-review/previous`, записывает `failed-sha` и оставляет причину в `journalctl -u cross-review-deploy.service`.
- **Посторонние файлы в копии ревьюера.** Запускатель не удаляет файлы в папке ревьюера автоматически: проверьте `git status`, уберите или сохраните файлы вручную и запустите `xreview.launcher` снова.

## Запуск тестов

```sh
python3 -B -m unittest discover -s tests -v
```
