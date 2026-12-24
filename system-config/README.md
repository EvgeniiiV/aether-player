# system-config

Снэпшот системных настроек Raspberry Pi, от которых зависит aether-player,
но которые физически лежат вне этого репозитория (в `/etc`, `/usr/local/bin`,
`/home/eu`). Два разных способа хранения, в зависимости от того, кто владеет
оригинальным файлом на диске:

## Симлинки (редактируются "на месте", правки сразу видны в git)

Эти файлы **перенесены** сюда, а на исходном месте оставлен симлинк - открыть
и отредактировать файл можно как по старому системному пути, так и прямо
в репозитории, это один и тот же файл на диске (всё это принадлежало
пользователю `eu`, поэтому симлинк безопасен - никакой systemd-сервис
с `ProtectHome=true` их не читает).

| Путь в репозитории | Симлинк на диске |
|---|---|
| `camilladsp/configs/*.yml` | `/etc/camilladsp/configs/*.yml` |
| `bin/camilladsp-switch` | `/usr/local/bin/camilladsp-switch` |
| `bin/audio-input` | `/usr/local/bin/audio-input` |
| `home/.asoundrc` | `/home/eu/.asoundrc` |

`/etc/camilladsp/active-config.yml` (какой пресет сейчас активен) - это
runtime-состояние, не конфигурация, сюда намеренно не включено.

## Снэпшоты (копии, нужно руками пересохранять при правке)

Эти файлы принадлежат root (systemd-юниты, `/etc/asound.conf`,
`/etc/bluetooth/main.conf`) - симлинк на файл внутри `/home/eu` для них
рискован: некоторые systemd-сервисы (например `bluealsa.service`, см.
`ProtectHome=true` в его юните) запускаются в песочнице, где `/home` вообще
не виден процессу - следование по такому симлинку привело бы к "файл не
найден" именно внутри этой песочницы. Поэтому здесь просто копии "на
память" - если меняете оригинал на диске, скопируйте изменение и сюда.

| Путь в репозитории | Путь на диске |
|---|---|
| `etc/asound.conf` | `/etc/asound.conf` |
| `etc/bluetooth-main.conf` | `/etc/bluetooth/main.conf` |
| `systemd/bt-agent.service` | `/etc/systemd/system/bt-agent.service` |
| `systemd/bt-discoverable.service` | `/etc/systemd/system/bt-discoverable.service` |
| `systemd/aether-player.service` | `/etc/systemd/system/aether-player.service` |
| `systemd/bluealsa-override.conf` | `/etc/systemd/system/bluealsa.service.d/override.conf` (добавляет `--a2dp-volume` - громкостью по Bluetooth управляет сам телефон своей обычной плавной шкалой, а не грубое софт-усиление bluealsa) |
| `etc/setup-firewall.sh` | — (воспроизводит правила `/etc/iptables/rules.v4`/`rules.v6`, сгенерированные `netfilter-persistent`, а не их сырой дамп) |

## Разворачивание на новом Pi (кратко)

1. Склонировать этот репозиторий в `/home/eu/aether-player`.
2. Для каждой строки из таблицы "Симлинки" - удалить файл по системному
   пути (если есть) и создать симлинк на файл в репозитории.
3. Скопировать файлы из таблицы "Снэпшоты" по указанным системным путям;
   для systemd-юнитов - `sudo systemctl daemon-reload && sudo systemctl enable --now <unit>`.
4. Выполнить `sudo bash etc/setup-firewall.sh`.
5. Установить системные пакеты: `bluez`, `bluez-alsa-utils`, `bluez-tools`,
   `camilladsp` (отдельно, см. `CAMILLADSP_SETUP.md` в корне репозитория).
