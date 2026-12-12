# Управление Точи на BB

Для прежней версии см. [установку T3](recovery.md) и [диагностику](t3-health.md).

Команды ниже выполняются по SSH от администратора. Обёртка `sudo tochi` запускает CLI под пользователем службы с его окружением. У него собственные настройки моделей. Вход в Codex на ноутбуке на VPS не переносится.

## Проверка после установки

```bash
sudo tochi status
sudo tochi linear status
sudo tochi bb agents list
sudo tochi bb remind list
sudo tochi bb budget today
sudo tochi bb kb stats
sudo tochi tg-send 'Проверка связи'
```

В статусе нужны `enabled: true`, `agent mode: tochi` и свежая дата в `last poll ok`. Первый длинный опрос занимает до минуты. Сообщение от `tg-send` проверяет только исходящую доставку. Ответ на вопрос в чате проверяет входящие и модель. До первого обращения к модели отчёт о токенах может быть пустым.

| Симптом | Что проверить |
| --- | --- |
| Нет ответа | `sudo systemctl status tochi`, затем `sudo tochi status`. Если Telegram сообщает 409, убедитесь, что этим токеном не пользуется другой бот или процесс. |
| Входящие есть, ответ не приходит | `sudo tochi bb agents doctor`, `sudo tochi codex login status` или `sudo tochi claude auth status`. Повторный вход доступен через `sudo tochi codex login --device-auth` или `sudo tochi claude auth login`. |
| Почта недоступна | `sudo tochi mail-read --check`. Проверьте, разрешён ли IMAP с паролем приложения. Для повторной настройки используйте `sudo tochi mail`. |
| В статусе растёт failed | Просмотрите `sudo tochi bb plugin logs tochi-telegram` и `sudo journalctl -u tochi -n 50` на своём сервере. Не отправляйте полный лог в публичный issue. |
| Неверное время | Проверьте IANA-зону при установке, например `Europe/Berlin`. Список зон выдаёт `timedatectl list-timezones`. |

Для приватного доступа к BB со своего компьютера можно пробросить соединение по SSH. Замените `user@server` своим адресом, оставьте терминал открытым и перейдите в браузере на `http://127.0.0.1:38886`. Если BB запрашивает сопряжение, следуйте подсказкам установленной версии.

```bash
ssh -N -L 127.0.0.1:38886:127.0.0.1:38886 user@server
```

## Изменить под себя

В домашнем каталоге `/home/tochi` находятся созданные профили `.bb/agents/<имя>/IDENTITY.md`, заметки `kb/` и каталог готовых вложений `outbox/`. Основной профиль можно изменить командой `sudo -u tochi nano /home/tochi/.bb/agents/tochi/IDENTITY.md`, если на сервере установлен nano. Затем выполните `sudo tochi bb plugin reload agents`. Изменения действуют для новых сеансов. Установщик сохраняет уже созданные профили и заметки.

Для выбора модели из доступных посмотрите `sudo tochi bb provider models codex` или `sudo tochi bb provider models claude-code`. Свою модель для координатора и фоновых задач можно выбрать через `sudo tochi bb agents set tochi --help`. Установщик предпочитает модели исходной конфигурации, если они есть в каталоге, иначе выбирает первую доступную. Наличие модели в каталоге не гарантирует доступа по вашей подписке.

```bash
sudo tochi bb plugin config token-budget set dailyLimit 1000000
sudo tochi bb budget week
sudo tochi bb remind add 'Сверить планы' --cron '0 9 * * 1'
sudo tochi bb remind list
```

## Сценарии по расписанию

| Имя | Местное время | Результат |
| --- | --- | --- |
| morning | 08:00 ежедневно | Напоминания и задачи на сегодня |
| mail | 10:00 по будням | Письма, ожидающие ответа. Требуется IMAP |
| week | 19:00 по воскресеньям | Открытые вопросы и приоритеты недели |
| memory | 17:00 по пятницам | Предложения по обновлению заметок |
| saved | 18:00 по субботам | Обзор избранного. Требуется поиск по Telegram и Codex |

```bash
sudo tochi routines
sudo tochi routines morning on
sudo tochi routines morning off
```

При первом включении BB создаёт автоматизацию в личном проекте. Пауза сохраняет настройки. Модель получает указание отправлять итог владельцу через tg-send. Если контекста мало или провайдер запросил подтверждение, сводка может не прийти. Проверить запуски можно в BB или через `sudo tochi bb automation list --project proj_personal`.

## Дополнительные плагины BB

Из сторонних расширений мастер ставит [Agents 0.9.13](https://github.com/denya/bb-plugin-agents/tree/5d43df05ed6fe7c3032db1ecb4b3b61b0f719ffe) и по выбору [Linear](linear.md). Подключение через `sudo tochi linear` доступно и после установки. Расширения работают с правами пользователя BB. Для остальных можно выбрать нужные команды ниже. BB попросит подтвердить источник. Проверяйте его до установки.

```bash
sudo tochi bb plugin install git:https://github.com/AiXenix/bb-plugin-gigaam.git@c7fbc3c98b10c9d6845b32f64e4f685598bcd759
sudo tochi bb plugin install git:https://github.com/arzner/bb-plugin-i18n.git@52388d7263a948d08cdb8b5f8136ee0ef94aa513
```

Голосовые передаются в BB. Для расшифровки настройте выбранный движок в BB, например GigaAM. Расширение i18n добавляет локализацию интерфейса. Ни одна из этих интеграций не требуется для текстовой переписки.

В исходной конфигурации BB есть ещё шесть расширений интерфейса. Их можно добавить в свой профиль тем же способом, например `sudo tochi bb plugin install git:https://github.com/VKirill/bb-plugin-project-folders.git@6356ccb138a4f32b605cde0a4cce4939340ed48c`. Ссылки ниже ведут на версии, которые были установлены при подготовке репозитория.

| Расширение | Для чего |
| --- | --- |
| [Project Folders](https://github.com/VKirill/bb-plugin-project-folders/tree/6356ccb138a4f32b605cde0a4cce4939340ed48c) | Разложить проекты по папкам |
| [Project Instructions](https://github.com/Hazihell/bb-plugin-project-instructions/tree/1fdc01b6d6afb88c717a64384288e2b7f2324869) | Задать отдельные инструкции для проекта |
| [Floating Terminal](https://github.com/vburojevic/bb-plugin-floating-terminal/tree/56990ca383c0219416563769955537917bcb9345) | Работать с терминалом поверх чата |
| [Attention Sidebar](https://github.com/nosenss/bb-plugin-attention-sidebar/tree/9f75260f02a80e359e11ef94a5268cdee0708b22) | Видеть задачи, требующие внимания |
| [GenUI](https://github.com/ComicBit/bb-plugin-genui/tree/d8cac8d1781bac336214cc38981aba4a58d9c1c0) | Показывать в BB сгенерированные интерфейсы |
| [Usage Forecast](https://github.com/ponomr/bb-plugin-usage-forecast/tree/2d31e4264c5dc3924d002cec41a824e42c4ec754) | Оценивать расход лимитов провайдеров |

## Обновление и остановка

Перед обновлением сохраните защищённую резервную копию домашнего каталога `tochi`. В ней есть токены, история и личные данные. При подключённом поиске сессия Telegram хранится отдельно в `/var/lib/tochi-tg`. Не переносите эту сессию другому человеку.

Из исходного клона под учётной записью администратора проверяйте изменения перед запуском с sudo. Повторная установка перезапускает службу, обновляет копии плагинов и заново применяет стандартные параметры конфигурации. Дождитесь окончания текущих задач.

```bash
git fetch origin
git diff HEAD..origin/main
git pull --ff-only
sudo bash install.sh
```

Для остановки без удаления данных выполните команды ниже. Таймер почты и поиск отключайте, только если включали их.

```bash
sudo systemctl disable --now tochi-watchdog.timer tochi.service
sudo systemctl disable --now tochi-mail-watch.timer
sudo systemctl disable --now tochi-tg.service
```

Если токен бота раскрыт, отзовите его через BotFather. Токен того же бота можно заменить в `/home/tochi/tg-chief/.private/token` через редактор от пользователя tochi. Сохраните права 0600, затем перезапустите службу. Не передавайте свою установку другому человеку через замену owner_id, поскольку в ней остаются переписка и доступы предыдущего владельца.

## Что проверяет CI

Установка с `--smoke-test` предназначена для чистого временного сервера. Она создаёт системного пользователя, запускает реальный BB и проверяет плагины без входа в аккаунты. Telegram-опрос в этом режиме выключен. Отдельные тесты проверяют доставку, права доступа, отложенные напоминания, память, сценарии привязки владельца, почту и поиск на тестовых данных.
