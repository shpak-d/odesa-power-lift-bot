# Розгортання й безпечне оновлення

Команди виконуються в Bash на Linux-сервері в каталозі `odesa-power-lift-bot`.
Не запускайте одночасно локальний `python main.py` та контейнер із тим самим токеном.
Новий Compose залишає сервіс `telegram` і контейнер `odesa-power-lift-telegram`.

## Перехід із двох контейнерів на один

### 1. Визначити чинний Telegram volume та зробити резервну копію

Виконайте **до зупинки чинного Telegram-контейнера**, в одному Bash-сеансі.
`set -euo pipefail` зупинить послідовність у разі помилки. Не продовжуйте,
якщо контейнер відсутній, `/app/data` не є named volume або база не проходить перевірку.

```bash
set -euo pipefail
migration_volume="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{if eq .Type "volume"}}{{.Name}}{{end}}{{end}}{{end}}' odesa-power-lift-telegram)"
test -n "$migration_volume"
docker volume inspect "$migration_volume" --format '{{.Name}}'
migration_project="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' odesa-power-lift-telegram)"
test -n "$migration_project"
migration_backup="$(mktemp -d "$HOME/odesa-power-lift-backup.XXXXXX")"
chmod 700 "$migration_backup"
cp .env "$migration_backup/env.before"
cp docker-compose.yml "$migration_backup/compose.before.yml"
git rev-parse HEAD > "$migration_backup/revision.before"
docker inspect --format '{{.Image}}' odesa-power-lift-telegram > "$migration_backup/image.before"
chmod 600 "$migration_backup/env.before"

docker exec -i odesa-power-lift-telegram python - <<'PY'
import sqlite3
from contextlib import closing

with closing(sqlite3.connect('file:/app/data/bot.sqlite3?mode=ro', uri=True)) as source:
    with closing(sqlite3.connect('/app/data/pre-single-container.sqlite3')) as target:
        source.backup(target)
        assert target.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        for table in ('schedules', 'revisions', 'outbox', 'meta'):
            count = target.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
            print(f'{table}: {count}')
PY
docker cp odesa-power-lift-telegram:/app/data/pre-single-container.sqlite3 "$migration_backup/telegram.sqlite3"
test -s "$migration_backup/telegram.sqlite3"
chmod 600 "$migration_backup/telegram.sqlite3"
printf 'Volume: %s\nBackup: %s\n' "$migration_volume" "$migration_backup"
```

SQLite backup API включає дані активного WAL. Просте копіювання одного
`bot.sqlite3` під час роботи не є повною резервною копією. Окрема копія лишається
на хості, а оригінальна база продовжує жити в тому самому volume.

Типова фізична назва — `odesa-power-lift_telegram_data`, але джерелом істини є
mount чинного контейнера. Не підставляйте `bot_data` чи новий порожній volume.
Не виконуйте `docker volume create` під час міграції.

### 2. Оновити код і зафіксувати точну назву volume

```bash
git pull --ff-only
sed -i '/^TELEGRAM_DATA_VOLUME=/d' .env
printf '\nTELEGRAM_DATA_VOLUME=%s\n' "$migration_volume" >> .env
export TELEGRAM_DATA_VOLUME="$migration_volume"
# Зберігаємо також Compose project name, якщо раніше використовували -p.
sed -i '/^COMPOSE_PROJECT_NAME=/d' .env
printf '\nCOMPOSE_PROJECT_NAME=%s\n' "$migration_project" >> .env
export COMPOSE_PROJECT_NAME="$migration_project"
chmod 600 .env
docker compose config --quiet
docker compose config --services
docker compose build
```

Список сервісів має містити лише `telegram`. Не перезаписуйте `.env` прикладом:
чинні `BOT_TOKEN`, `ALLOWED_CHAT_IDS` та налаштування залишаються.
Старі `APP_MODE` і `WEB_*` ігноруються; їх можна прибрати вручну.
Збірка відбувається до зупинки сервісів, щоб збій збірки не переривав роботу.
Поточний volume оголошений `external: true`: за відсутності вказаного volume
Compose відмовиться запускатися.

### 3. Зупинити старі процеси та запустити один контейнер

Старий вебсервіс `bot` після зміни Compose стає orphan. Його потрібно явно
зупинити, щоб звільнити `8086` або інший раніше налаштований вебпорт.
Команди нижче видаляють лише старий вебконтейнер, без його volume.
Зупиніть також будь-які ручні polling-процеси з цим токеном.

```bash
if docker container inspect odesa-power-lift-bot >/dev/null 2>&1; then
  docker stop --time 30 odesa-power-lift-bot
  docker rm odesa-power-lift-bot
fi
docker stop --time 30 odesa-power-lift-telegram
docker compose up -d
test "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Name}}{{end}}{{end}}' odesa-power-lift-telegram)" = "$migration_volume"
docker compose ps -a
docker compose logs --tail=100 telegram
sudo systemctl enable --now docker
```

Compose використовує те саме ім'я сервісу й контейнера. Відсутні профіль,
`ports`, `expose`, вебзалежності запуску та перемикач режимів.
`bot_data` лишається на диску; його очищення не входить у міграцію.
Жодна наведена команда не видаляє Docker volumes.

### 4. Перевірити дані та Telegram

Дочекайтеся завершення старту й першого healthcheck, зазвичай до 90 секунд.
Збережений cooldown Telegram може затримати готовність планувальника;
дивіться `telegram_backoff` у логах, не обходьте паузу перезапусками.

```bash
docker inspect --format '{{.State.Health.Status}}' odesa-power-lift-telegram
docker compose exec -T telegram python healthcheck.py
docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' odesa-power-lift-telegram
docker port odesa-power-lift-telegram
docker ps -a --filter "label=com.docker.compose.project=$migration_project" --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
docker compose exec -T telegram python - <<'PY'
import sqlite3
from contextlib import closing

with closing(sqlite3.connect('file:/app/data/bot.sqlite3?mode=ro', uri=True)) as db:
    assert db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    for table in ('schedules', 'revisions', 'outbox', 'meta'):
        print(table, db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
    print('delivery:', db.execute('SELECT status, COUNT(*) FROM outbox GROUP BY status').fetchall())
    print('saved menus:', db.execute("SELECT COUNT(*) FROM meta WHERE key LIKE 'telegram_panel:%'").fetchone()[0])
PY
```

Очікується `healthy`, політика `unless-stopped`, один контейнер проєкту й порожній
вивід `docker port`. Старі рядки в SQLite мають зберегтися, крім штатного очищення
історії старше 90 днів та актуалізації pending-подій. Schema migration не потрібна.

У дозволеному чаті:

1. `/status`: черги `2.1`, `4.1`, перевірка кожні 10 хвилин, час отримання й доставка.
2. Команди з меню Telegram або введені вручну — `/start`, `/menu`, `/today`,
   `/tomorrow`, `/lift`, `/status`, `/ping`, `/help` — кожного разу додають новий
   допис внизу чату, зокрема при повторному виклику тієї самої команди.
3. Кнопки «Сьогодні», «Завтра», «Ліфт», «Стан моніторингу», «Перевірити бота»,
   «Допомога» під повідомленням редагують саме це повідомлення.
   Перевірте також кнопку під старим дописом: новіші відповіді мають залишитися без змін.
4. Автоматична зміна графіка, ранковий звіт чи нагадування створюють окремі
   повідомлення без кнопок. Не змінюйте графік або таблицю outbox задля примусової перевірки.

Неповторення вже доставлених подій після перезапуску забезпечують чинні ключі
SQLite. Якщо ранкового звіту цього дня ще не було, після 08:00 він може надійти один раз.

## Перевірка після перезавантаження сервера

Перед reboot контейнер має працювати. Ручна зупинка зберігається політикою
`unless-stopped`; після `docker compose stop` спочатку виконайте `docker compose up -d`.

```bash
sudo systemctl is-enabled docker
sudo reboot
```

Після повторного входу на сервер перейдіть у каталог проєкту та перевірте,
**не виконуючи `up` чи `start` перед перевіркою автозапуску**:

```bash
cd ~/odesa-power-lift-bot  # або ваш фактичний каталог
systemctl is-active docker
docker compose ps
docker inspect --format '{{.State.StartedAt}} {{.State.Health.Status}} {{.HostConfig.RestartPolicy.Name}}' odesa-power-lift-telegram
docker compose exec -T telegram python healthcheck.py
docker inspect --format '{{range .Mounts}}{{if eq .Destination "/app/data"}}{{.Name}}{{end}}{{end}}' odesa-power-lift-telegram
docker port odesa-power-lift-telegram
docker compose logs --since=10m telegram
```

Після старту очікується один працюючий контейнер із тим самим volume та без портів.
У Telegram перевірте `/ping`, `/status`, нове меню й кнопки. Уже надіслані ранковий
звіт і нагадування не мають дублюватися. Зберігаються меню, історія й cooldown.
Docker healthcheck — діагностика, а не автоматичне лікування статусу `unhealthy`.

## Подальші оновлення та резервні копії

```bash
git pull --ff-only
docker compose up -d --build
docker compose ps
docker compose logs --tail=100 telegram
```

Для резервної копії повторіть SQLite backup API та `docker cp` із першого кроку
в новий захищений каталог. Не копіюйте лише основний SQLite-файл при активному WAL.
Зберігайте робочу SQLite на локальному диску Linux.

## Відкат коду без повернення старого стану

Якщо новий образ не запускається, можна тимчасово запустити попередній Telegram-образ
на тому самому volume. При цьому новий контейнер має бути повністю зупинений.
`migration_backup` нижче — каталог із першого кроку; у новому Bash-сеансі задайте його
фактичний шлях, а `migration_volume` — точну назву volume із першого кроку.
Збережено точний image ID попереднього контейнера; не видаляйте цей образ до завершення перевірок.

```bash
docker compose stop telegram
migration_old_image="$(cat "$migration_backup/image.before")"
docker image inspect "$migration_old_image" >/dev/null
docker run -d --name odesa-power-lift-rollback --init --restart unless-stopped \
  --env-file .env -e APP_MODE=telegram -e DATABASE_PATH=/app/data/bot.sqlite3 \
  -e TZ=Europe/Kyiv --read-only --tmpfs /tmp:size=16m,mode=1777 \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --mount "type=volume,source=$migration_volume,target=/app/data" \
  "$migration_old_image"
```

Це повертає код, зберігаючи найновіші дані й ключі доставки. Не відновлюйте старий
snapshot поверх чинної бази при звичайному відкаті: повернення історії outbox назад
може повторити вже доставлені події. Перед поверненням до нового сервісу зупиніть
і видаліть лише rollback-контейнер: `docker stop odesa-power-lift-rollback`,
`docker rm odesa-power-lift-rollback`, потім `docker compose up -d`.

Не використовуйте `docker compose down -v`, `docker volume rm` або volume pruning
ані для міграції, ані для відкату.
