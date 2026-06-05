# Railway Deploy

Этот бот запускается на Railway как long-polling worker. Ему не нужен HTTP-порт и веб-сервер: контейнер просто выполняет `python bot.py`.

## 1. Загрузите проект

Вариант через GitHub:

1. Создайте репозиторий на GitHub.
2. Загрузите в него файлы проекта.
3. В Railway создайте новый Project и выберите Deploy from GitHub repo.

Вариант через CLI:

```powershell
railway login
railway init
railway up
```

Railway увидит `Dockerfile` и соберёт контейнер сам.

## 2. Добавьте переменные

В Railway откройте сервис бота и добавьте Variables:

```env
TELEGRAM_BOT_TOKEN=ваш_токен_от_BotFather
ADMIN_USER_IDS=ваш_telegram_user_id
GLOBAL_MESSAGES_PER_SECOND=25
SINGLE_CHAT_MIN_SECONDS=1.05
GROUP_CHAT_MIN_SECONDS=3.1
ALLOW_PAID_BROADCAST=false
```

Если админов несколько, укажите их через запятую:

```env
ADMIN_USER_IDS=111111111,222222222
```

`.env` в Railway загружать не нужно: секреты задаются через Variables.

## 3. Подключите Volume

Без Volume бот тоже запустится, но `chats.json` и очередь могут потеряться при redeploy/restart.

Чтобы состояние сохранялось:

1. В Railway создайте Volume для сервиса бота.
2. Укажите mount path, например `/data`.
3. Перезапустите сервис.

Бот автоматически увидит `RAILWAY_VOLUME_MOUNT_PATH` и будет хранить файл состояния здесь:

```text
/data/chats.json
```

Если хотите задать путь вручную, добавьте переменную:

```env
DATA_FILE=/data/chats.json
```

## 4. Проверьте запуск

В Deploy Logs должно быть:

```text
Bot is running. Press Ctrl+C to stop.
```

После этого:

1. Напишите боту `/id`, чтобы проверить свой `user_id`.
2. Добавьте бота в группу.
3. Дайте боту право отправлять сообщения.
4. В группе или нужной теме выполните `/subscribe`.
5. В личке с ботом выполните `/broadcast текст`.

## Важно для Railway

- Не ставьте больше одной реплики. В `railway.json` уже задано `numReplicas: 1`, потому что несколько long-polling процессов с одним Telegram token будут конфликтовать.
- Не включайте sleep mode: бот должен работать постоянно, чтобы читать updates и досылать очередь.
- Для долгой рассылки по группам с slow mode Volume особенно важен: очередь должна переживать перезапуск контейнера.
