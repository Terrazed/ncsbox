#!/bin/sh
# ncsbox proxy. Config (read-only mount): /etc/ncsbox-proxy/mode ("allowlist" | "all") and allow.txt
# (one domain per line, "*.example.com" includes subdomains). `/entrypoint.sh reload` applies changes live.
# The firewall is installed before tinyproxy starts; if IPv4 rules cannot be installed the proxy refuses to start
# (fail closed: no egress at all rather than egress with LAN access).
set -eu
CFG=/etc/ncsbox-proxy
PRIVATE4="0.0.0.0/8 10.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.0.0.0/24 192.168.0.0/16 198.18.0.0/15 224.0.0.0/4 240.0.0.0/4"
PRIVATE6="::1/128 fc00::/7 fe80::/10 ff00::/8"
firewall() {
    for v in 4 6; do
        if [ $v = 4 ]; then ipt="iptables -w"; nets=$PRIVATE4; else ipt="ip6tables -w"; nets=$PRIVATE6; fi
        if ! {
            { $ipt -N NCSBOX_OUT 2>/dev/null || $ipt -F NCSBOX_OUT; } &&
            { $ipt -C OUTPUT -j NCSBOX_OUT 2>/dev/null || $ipt -I OUTPUT 1 -j NCSBOX_OUT; } &&
            $ipt -A NCSBOX_OUT -o lo -j RETURN &&
            $ipt -A NCSBOX_OUT -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN &&
            $ipt -A NCSBOX_OUT -p udp --dport 53 -j RETURN &&
            $ipt -A NCSBOX_OUT -p tcp --dport 53 -j RETURN &&
            for n in $nets; do $ipt -A NCSBOX_OUT -d "$n" -j REJECT || exit 1; done
        } 2>/tmp/fw$v.err; then
            if [ $v = 4 ]; then
                echo "ncsbox: FATAL: cannot install the IPv4 firewall (needs CAP_NET_ADMIN): $(cat /tmp/fw4.err)" >&2
                exit 1
            fi
            echo "ncsbox: IPv6 firewall not installed (no IPv6 in this network namespace)"
        fi
    done
    echo "ncsbox: firewall active (private/LAN destinations rejected)"
}
gen() {
    mode=$(cat $CFG/mode 2>/dev/null || echo allowlist)
    mkdir -p /run/tinyproxy
    {
        echo "User nobody"; echo "Group nobody"; echo "Port 3128"; echo "Listen 0.0.0.0"; echo "Timeout 600"
        echo "MaxClients 64"; echo "LogLevel Connect"; echo "DisableViaHeader Yes"
        if [ "$mode" = all ]; then
            echo "# full mode: any public host and port; private ranges blocked by the firewall"
        else
            echo 'Filter "/run/tinyproxy/filter"'; echo "FilterType ere"; echo "FilterDefaultDeny Yes"
            echo "FilterURLs Off"; echo "FilterCaseSensitive Off"; echo "ConnectPort 443"
            grep -vE '^\s*(#|$)' $CFG/allow.txt 2>/dev/null | while read -r d; do
                case "$d" in
                    \*.*) b=$(echo "${d#\*.}" | sed 's/\./\\./g'); echo "^([a-z0-9-]+\.)*$b\$";;
                    *) echo "^$(echo "$d" | sed 's/\./\\./g')\$";;
                esac
            done > /run/tinyproxy/filter.new
            [ -s /run/tinyproxy/filter.new ] || echo '^$' > /run/tinyproxy/filter.new
            mv /run/tinyproxy/filter.new /run/tinyproxy/filter
        fi
    } > /run/tinyproxy/tinyproxy.conf.new
    mv /run/tinyproxy/tinyproxy.conf.new /run/tinyproxy/tinyproxy.conf
    echo "ncsbox: proxy mode $mode"
}
if [ "${1:-}" = reload ]; then gen; kill -USR1 "$(pidof tinyproxy)"; echo reloaded; exit 0; fi
firewall
gen
exec tinyproxy -d -c /run/tinyproxy/tinyproxy.conf
