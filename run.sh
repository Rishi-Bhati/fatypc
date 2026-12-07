#!/usr/bin/env bash
# fatypc control. Usage: ./run.sh status|start|restart|stop|logs|passphrase [new]
# Config (access mode, folder, network) lives in ~/.config/fatypc/env
cd "$(dirname "$0")"
UNITS=(fatypc.service)
systemctl --user cat fatypc-tunnel.service >/dev/null 2>&1 && UNITS+=(fatypc-tunnel.service)
case "${1:-status}" in
  start) systemctl --user enable --now "${UNITS[@]}" ;;
  restart) systemctl --user daemon-reload; systemctl --user restart "${UNITS[@]}" ;;
  stop) systemctl --user disable --now "${UNITS[@]}" ;;
  logs) journalctl --user $(printf -- '-u %s ' "${UNITS[@]}") -n 60 --no-pager; exit ;;
  passphrase)
    if [ -n "${2:-}" ]; then
      printf '%s' "$2" > state/passphrase; chmod 600 state/passphrase
      systemctl --user restart fatypc.service
    else
      cat state/passphrase; echo; exit
    fi ;;
esac
sleep 2
for u in "${UNITS[@]}"; do echo "$u: $(systemctl --user is-active "$u")"; done
ENVF="${XDG_CONFIG_HOME:-$HOME/.config}/fatypc/env"
conf() { grep -m1 "^$1=" "$ENVF" 2>/dev/null | cut -d= -f2-; }
echo "MCP URL: $(conf PUBLIC_URL)/mcp"
curl -s --noproxy '*' --max-time 3 "http://127.0.0.1:$(conf PORT)/health"; echo
