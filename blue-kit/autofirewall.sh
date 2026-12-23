#!/bin/sh
set -e

if [ "$(id -u)" -ne 0 ]; then
  printf "[x] This script requires root privileges. Exiting\n"
  exit 1
fi

IN=$(head -n1 /var/tmp/port-sources)
OUT=$(tail -n1 /var/tmp/port-sources)
download_ports=false
nuke=false

while [ $# -gt 0 ]; do
  case $1 in
  -h | --help)
    cat <<EOF
[*] Displaying the help menu
Valid flags:
  -h | --help       Displays this help menu
  -c | --clear      Clears the firewall of all rules and sets default allow
  -d | --download   Unlocks port 80 and 53 reguardless of the port sources
                    to allow package managers to download files.
EOF
    exit 0
    ;;

  -c | --clear)
    echo "[*] Nuking firewall"
    nuke=true
    shift $#
    ;;

  -d | --download)
    echo "[*] Enabled package manager ports 80 and 53"
    download_ports=true
    shift 1
    ;;

  -*)
    echo "[x] unrecognized flag"
    echo "For more information use the \"-h\" flag"
    exit 1
    ;;

  *)
    shift 1
    ;;
  esac
done

if [ "$nuke" = false ]; then
  echo "[*] Applying hardened firewall rules..."
fi

if command -v systemctl >/dev/null 2>&1; then
  if systemctl list-unit-files 2>/dev/null | grep -q '^firewalld\.service'; then
    systemctl stop firewalld 2>/dev/null || true
    systemctl disable firewalld 2>/dev/null || true
    systemctl mask firewalld 2>/dev/null || true
  fi
  if systemctl list-unit-files 2>/dev/null | grep -q '^ufw\.service'; then
    systemctl stop ufw 2>/dev/null || true
    systemctl disable ufw 2>/dev/null || true
  fi
fi

if command -v ufw >/dev/null 2>&1; then
  ufw disable 2>/dev/null || true
fi

iptables -P INPUT ACCEPT
iptables -P OUTPUT ACCEPT

# Flush existing rules across tables while policies remain ACCEPT
iptables -F
iptables -X
iptables -t nat -F
iptables -t mangle -F
iptables -t raw -F 2>/dev/null || true
iptables -t security -F 2>/dev/null || true

if [ "$nuke" = true ]; then
  echo "[✓] Firewall is no longer"
  exit 0
fi

iptables -A INPUT -i lo -j ACCEPT
iptables -A OUTPUT -o lo -j ACCEPT

iptables -A INPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT


for port in $IN; do
  printf "[+] Allow inbound TCP port $port\n"
  iptables -A INPUT -p tcp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT
  printf "[+] Allow inbound UDP port $port\n"
  iptables -A INPUT -p udp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT
done

printf "[+] Deny outbound ICMP\n"
iptables -A OUTPUT -p icmp -j DROP

for port in $OUT; do
  printf "[+] Allow outbound TCP port $port\n"
  iptables -A OUTPUT -p tcp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT
  printf "[+] Allow outbound UDP port $port\n"
  iptables -A OUTPUT -p udp --dport "$port" -m conntrack --ctstate NEW -j ACCEPT
done

iptables -A INPUT -p icmp -j ACCEPT

if [ "$download_ports" = true ]; then
  printf "[+] Allow outbound UDP port 53 (DNS)\n"
  iptables -A OUTPUT -p udp --dport 53 -m conntrack --ctstate NEW -j ACCEPT

  printf "[+] Allow outbound TCP port 80\n"
  iptables -A OUTPUT -p tcp --dport 80 -m conntrack --ctstate NEW -j ACCEPT

  if command -v dnf >/dev/null 2>&1 || command -v pacman >/dev/null 2>&1; then
    printf "[+] Allow outbound TCP port 443\n"
    iptables -A OUTPUT -p tcp --dport 443 -m conntrack --ctstate NEW -j ACCEPT
  fi

fi

# Drop invalid early (before allow/log rules)
iptables -I INPUT 1 -m conntrack --ctstate INVALID -j DROP
iptables -I OUTPUT 1 -m conntrack --ctstate INVALID -j DROP

TEAM_SUBNET=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | grep -E '^192\.168\.[0-9]+\.' | head -n1 | sed -E 's|\.[0-9]+/[0-9]+$|.0/24|')
if [ -n "$TEAM_SUBNET" ]; then
  iptables -A INPUT -s "$TEAM_SUBNET" -j ACCEPT
  iptables -A OUTPUT -d "$TEAM_SUBNET" -j ACCEPT
fi

# optional logging (rate limited), placed AFTER all allow rules
iptables -A INPUT -m limit --limit 5/min -j LOG --log-prefix "DROP_INPUT "
iptables -A OUTPUT -m limit --limit 5/min -j LOG --log-prefix "DROP_OUTPUT "

# Default deny LAST so live SSH sessions are never locked out mid-apply
iptables -P INPUT DROP
iptables -P OUTPUT DROP
iptables -P FORWARD DROP

sysctl -w net.ipv6.conf.all.disable_ipv6=1
sysctl -w net.ipv6.conf.default.disable_ipv6=1

ip6tables -P INPUT DROP
ip6tables -P OUTPUT DROP
ip6tables -P FORWARD DROP

echo "[*] Saving iptable rules across reboot..."

mkdir -p /etc/iptables
iptables-save > /etc/iptables/iptables.rules
ip6tables-save > /etc/iptables/ip6tables.rules

echo "[✓] Firewall locked down successfully."

