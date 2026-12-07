# Пульт Оркестр Чат — тонкое расширение VS Code

Лёгкий единый интерфейс чата поверх локального шлюза `orch-gateway` (`127.0.0.1:47452`) без сторонних `node_modules`, Electron и тяжёлых сборщиков. Общая папка `ui/` сразу разделена от VS Code через `HostBridge` и готова к переиспользованию во вкладке `#chat` Пульта (С2).

## Возможности
- Боковая панель (`Оркестр Чат`) и открытие любого чата во вкладке редактора (`Оркестр: открыть чат во вкладке`) рядом с файлами кода.
- Выбор провайдера (`Antigravity`, `Codex`, `Claude`, `Kimi`, `Qwen`, `Factory Droid`, `GLM`), модели, усилия и режима (`Обычный` / `План`).
- Компактная полоска квот всех пулов в шапке с ручным обновлением.
- Потоковый вывод Markdown, сворачиваемые рассуждения и вызовы инструментов, интерактивные карточки разрешений (`Разрешить раз` / `Отклонить`), кнопка `Стоп`.
- Кликабельные ссылки `path:line` открывают файл прямо в VS Code; кнопки `+ Файл`, `+ Выделение`, `+ Выбрать…` прикрепляют контекст редактора.
- **Безопасность:** токен шлюза `.local/orch-gateway/orch-gateway.token` читается только в Extension Host и не попадает в Webview; CSP с одноразовым `nonce`; строгая валидация всех `postMessage`.

## Локальное подключение в VS Code (без публикации)
Создать junction в папке расширений VS Code и перезагрузить окно (`Developer: Reload Window`):

```powershell
New-Item -ItemType Junction `
  -Path "$env:USERPROFILE\.vscode\extensions\artyudin89.pult-orchestra-chat-0.1.0" `
  -Target "C:\path\to\orchestra-chat\vscode-ext"
```

Шлюз запускается автоматически при открытии панели (`python -X utf8 -m gateway serve`), либо вручную из `C:\path\to\orchestra-chat`:

```powershell
python -X utf8 -m gateway serve --port 47452
```

## Проверка тестами (Node 22, без запуска моделей)
```powershell
node --test C:\path\to\orchestra-chat\tests\test_vscode_ext.cjs
```
