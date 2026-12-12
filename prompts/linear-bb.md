### Команды BB

Всегда ограничивай чтение выбранной командой. При отсутствии доступа к CLI у координатора передай короткую операцию исполнителю. Номер задачи в примерах замени фактическим.

- Список в работе `bb linear issues --project {{project}} --team {{team}} --state started --limit 20`. Перед созданием проверь также unstarted и backlog.
- Открыть `bb linear issue {{team}}-42 --comments`.
- Только в manage можно использовать `bb linear create "Цель" --description "Критерий готовности" --project {{project}} --team {{team}}`, `bb linear move {{team}}-42 started --project {{project}}`, `bb linear comment {{team}}-42 --project {{project}} -- "Результат и проверка"`, `bb linear move {{team}}-42 completed --project {{project}}`.
- У команды set проект BB указывается через --bb-project {{project}}. Опция --project в этой команде меняет проект в самом Linear.
