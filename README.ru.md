# Cross-Review

[English](README.md) | [Русский](README.ru.md)

Cross-Review связывает двух агентов в ролях разработчика и ревьюера (например, Antigravity и Codex) через HTTP-сервер, базу SQLite и страницу статуса в браузере.

## Из чего состоит сервис

- `xreview.server` — HTTP-сервер, транзакционная машина состояний SQLite и веб-страница наблюдения.
- `xreview.launcher` — внешний запускатель роли, который готовит `git worktree` и вызывает `codex exec` или локальный скрипт.
- `xreview.cli` — консольная утилита для создания сессий и отправки ходов из открытого чата.
- `ops/install-server.sh` и `ops/github_auto_deploy.py` — установка `systemd`-сервиса и автодеплой из GitHub после успешного CI с автоматическим откатом.
- `scripts/install-git-hooks.sh` и `deploy.sh` — локальный Git-хук автопуша коммитов `main` и скрипт немедленной выкатки.

## Что подготовить перед запуском

Выполняйте команды из корня репозитория с Python 3.11+ и Git 2.38+. Создайте две отдельные папки `git worktree` целевого проекта: выделенную ветку задачи для разработчика и копию в `detached HEAD` для ревьюера.

## Быстрый старт на одной машине

1. Запустите сервер ревью:

```sh
python3 -m xreview.server \
  --db /tmp/xreview/xreview.db \
  --admin-token-file /tmp/xreview/admin.token \
  --host 127.0.0.1 \
  --port 8765
```

2. Создайте сессию и отдельные токены ролей (`--base-rev` задаёт точку ответвления, `--head-rev` — текущий `HEAD` разработчика):

```sh
python3 -m xreview.cli --server http://127.0.0.1:8765 create-session \
  --admin-token-file /tmp/xreview/admin.token \
  --secrets-dir /tmp/xreview/secrets \
  --title "Сохранение квитанций" \
  --goal "Сохранять квитанции идемпотентности после перезапуска процесса" \
  --repo /path/to/dev-worktree \
  --base-rev main \
  --head-rev HEAD \
  --developer-client antigravity \
  --reviewer-client codex \
  --max-rounds 3
```

3. Запустите внешний запускатель ревьюера для Codex:

```sh
python3 -m xreview.launcher \
  --server http://127.0.0.1:8765 \
  --session <SESSION_ID> \
  --role reviewer \
  --token-file /tmp/xreview/secrets/<SESSION_ID>/reviewer.token \
  --worktree /path/to/reviewer-worktree \
  --state-dir /tmp/xreview/reviewer-state \
  --adapter codex
```

Откройте `http://127.0.0.1:8765/#session=<SESSION_ID>` и проверьте, что карточка ревьюера показывает «ждёт хода». Вставьте `human.token` или `admin.token` в верхнее поле страницы для активации кнопок управления.

4. Создайте коммит в ветке разработчика и отправьте ход:

```sh
python3 -m xreview.cli --server http://127.0.0.1:8765 submit \
  --session <SESSION_ID> \
  --role developer \
  --token-file /tmp/xreview/secrets/<SESSION_ID>/developer.token \
  --worktree /path/to/dev-worktree \
  --receipt-file /tmp/xreview/dev-submit-receipt.json \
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

Скрипт создаёт `/etc/cross-review/env`, `/etc/cross-review/admin.token`, сервис `cross-review.service` и таймер `cross-review-deploy.timer`. Раз в минуту таймер проверяет в GitHub новый коммит `main` с зелёной проверкой `tests`, прогоняет тесты в новой сборке, переключает `/opt/cross-review/current` и сверяет версию через `http://127.0.0.1:8765/api/health`.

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
python3 -m unittest discover -s tests -v
```
