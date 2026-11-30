# Учебный помощник 2.0

Telegram-бот для собственной тестовой программы. Пользователь выбирает ответы в Telegram, а бот отмечает соответствующие варианты через Playwright на разрешённом демо-сайте.

Бот не отправляет тест и не выбирает ответы автоматически.

## Установка

```bash
pip install -r requirements.txt
playwright install chromium
```

В переменных окружения Replit задайте:

```text
TELEGRAM_TOKEN=токен_от_BotFather
ALLOWED_HOSTS=localhost,127.0.0.1
```

Запуск:

```bash
python main.py
```

## Команды

```text
/start
/open URL | Имя | Фамилия | Класс
/answer 1=A
/answer 2=C
/close
```

## Пример разметки

```html
<input id="name">
<input id="surname">
<input id="class">

<input type="radio" name="q1" value="A">
<input type="radio" name="q1" value="B">
<input type="radio" name="q1" value="C">

<button data-question="2" data-answer="A">A</button>
<button data-question="2" data-answer="B">B</button>
```

Список разрешённых доменов задаётся через `ALLOWED_HOSTS`. Используйте бот только на своей программе или стенде с разрешённой автоматизацией.
