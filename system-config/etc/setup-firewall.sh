#!/bin/bash
# Ограничивает веб-интерфейс aether-player (порт 8080) локальной сетью.
#
# Причина (2026-12-23): у Pi обнаружился собственный публичный IPv6-адрес
# (ISP выдаёт его напрямую, без NAT) - без этого правила порт 8080 был бы
# виден из интернета по IPv6 независимо от настроек port forwarding на
# роутере (которые касаются только IPv4/NAT). Доступ только из LAN - основа
# всей модели безопасности Bluetooth-сопряжения (см. /api/bluetooth/pairing/*
# в app.py): открыть окно сопряжения может только тот, кто уже внутри сети.
#
# Применить на новой системе:
#   sudo bash setup-firewall.sh
# Правила сохраняются постоянно через iptables-persistent/netfilter-persistent
# (устанавливается этим скриптом, если ещё не стоит) - переживают перезагрузку.

set -e

LAN_SUBNET="10.0.0.0/24"
PORT=8080

echo "Устанавливаю iptables-persistent (если ещё не стоит)..."
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y iptables-persistent

echo "IPv4: разрешаю $PORT только из $LAN_SUBNET и localhost, остальное - drop"
sudo iptables -I INPUT 1 -p tcp --dport "$PORT" -s "$LAN_SUBNET" -j ACCEPT
sudo iptables -I INPUT 2 -p tcp --dport "$PORT" -s 127.0.0.0/8 -j ACCEPT
sudo iptables -A INPUT -p tcp --dport "$PORT" -j DROP

echo "IPv6: полностью закрываю $PORT (локальный доступ и так есть по IPv4 в той же сети)"
sudo ip6tables -A INPUT -p tcp --dport "$PORT" -j DROP

echo "Сохраняю правила на диск..."
sudo netfilter-persistent save

echo "Готово. Проверка:"
sudo iptables -L INPUT -n --line-numbers | grep -E "$PORT|Chain"
sudo ip6tables -L INPUT -n --line-numbers | grep -E "$PORT|Chain"
