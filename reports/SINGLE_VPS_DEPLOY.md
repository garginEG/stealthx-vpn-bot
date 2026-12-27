# Один Linux VPS для бота и закрытого шлюза

Предпочтительно отдельный небольшой VPS с Ubuntu/Debian и root. Не покупайте VPS до сверки цены/локации и наличия SSH. Пример ниже — архитектура, не выполненная установка. Готовый VPN-тариф нельзя использовать как универсальный сервер.

## Схема

```
Telegram <-- HTTPS polling --> family bot (uid stealthx-bot)
  -> HTTPS localhost:8443/ru|pl (проверяемый локальный сертификат)
       -> nginx loopback -> 127.0.0.1:8787 -> gateway (uid stealthx-gateway)
           -> HTTPS панели RU/PL с отдельными admin bearer
```

Открывать порты 8443 и 8787 в интернет не нужно. Nginx и шлюз слушают только 127.0.0.1 (при необходимости `::1` с тем же ограничением). На VPS создаются разные непривилегированные системные пользователи; gateway-only файлы и токены недоступны боту. Бот имеет только два scoped-токена. Открытый административный bearer остаётся мощной учётной записью; его безопасность зависит от VPS, прав файлов, обновлений и доверенной сети. Не путайте закрытый шлюз с сервисом, предоставляющим интернет-подключение.

## Конфигурация

1. Установить Python 3.12 и Nginx из доверенных репозиториев и перенести исходники в закрытый каталог. Отдельные сервисные аккаунты, отдельные каталоги данных, отдельные `.env` или systemd `EnvironmentFile` с режимом 0600. Не ставить секреты в аргументы команд или публичную конфигурацию.
2. Подготовить доверенный локальный TLS-сертификат для localhost (SAN DNS:localhost, при обращении по IP — SAN IP:127.0.0.1). Либо собственный локальный CA и доверить его сертификат системному хранилищу VPS, либо иной нормально проверяемый TLS. Не выключать проверку сертификатов. Закрытый CA key не хранить у бота.
3. Nginx конфигурация (пути сертификата — свои):

```nginx
server {
    listen 127.0.0.1:8443 ssl;
    server_name localhost;
    ssl_certificate /etc/ssl/stealthx/localhost.crt;
    ssl_certificate_key /etc/ssl/stealthx/localhost.key;
    access_log off;
    error_log /dev/null crit;
    client_max_body_size 16k;
    proxy_connect_timeout 3s;
    proxy_read_timeout 60s;
    location / {
        proxy_pass http://127.0.0.1:8787;
        proxy_set_header Authorization $http_authorization;
        proxy_set_header Host localhost;
        proxy_buffering off;
        proxy_cache off;
    }
}
```

Проверить синтаксис до перезагрузки Nginx (`nginx -t`). Не изменять существующие сайты или конфигурации без резервной копии. Nginx не должен проксировать нативную панель или иметь публичный listener на этом порту.

4. gateway: EnvironmentFile с GW_… по `.env.gateway.example`, сервис `python -m family.gateway`, `User=stealthx-gateway`, `UMask=0077`, `NoNewPrivileges=true`, автостарт, отдельный ledger.
5. bot: EnvironmentFile с FAMILY_… по `.env.family.example`, `FAMILY_RU_PANEL_URL=https://localhost:8443/ru`, `FAMILY_PL_PANEL_URL=https://localhost:8443/pl`, соответствующие токены шлюза (не admin панели), `User=stealthx-bot`, `UMask=0077`, `NoNewPrivileges=true`, `python -m family.bot` или `python run_family.py` при единственном файле `.env.family`. База семейной подписки — отдельная от gateway ledger. Запустить сначала шлюз, затем бот и проверить две тестовые записи согласно FAMILY_QA.md.
6. Остановка/откат: остановить выдачу и бот, отозвать только тестовые учётные записи, убедиться в отключении клиентов в обеих панелях, затем остановить gateway. Не менять существующие рабочие инбаунды. Сохранить резервную копию обеих БД и идентификационного секрета в закрытом месте. Замена секретов после утечки — через их источники.

Это развёртывание относится к закрытому семейному использованию; продажи и общедоступная выдача не включены. Отсутствие реальных оплат и публичного интерфейса — намеренно.
