# ncsbox egress proxy sidecar: tinyproxy + a firewall that blocks private/LAN destinations in every mode.
FROM alpine:3.22
RUN apk add --no-cache tinyproxy tini iptables ip6tables
COPY entrypoint.sh /entrypoint.sh
RUN chmod 0755 /entrypoint.sh && mkdir -p /etc/ncsbox-proxy
EXPOSE 3128
ENTRYPOINT ["/sbin/tini", "--", "/entrypoint.sh"]
