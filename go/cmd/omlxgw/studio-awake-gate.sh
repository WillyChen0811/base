#!/bin/bash
# Studio 端：omlxwake 账号上「网关钥匙」（authorized_keys 里 omlxgw 那把）的强制命令。
# 只认 on / off / status（取自 $SSH_ORIGINAL_COMMAND），回一行 "SleepDisabled 0|1"。
# 开关靠 sudoers 只放行的两条 pmset；装法见 go/README.md「omlxgw → 不睡眠」。bash 3.2 兼容。
set -u
PATH=/usr/bin:/bin:/usr/sbin:/sbin
case "${SSH_ORIGINAL_COMMAND:-}" in
  on)     sudo -n /usr/bin/pmset -a disablesleep 1 || exit 1 ;;
  off)    sudo -n /usr/bin/pmset -a disablesleep 0 || exit 1 ;;
  status) ;;
  "")     exec /usr/bin/caffeinate -i -t 300 ;;   # 兼容旧网关（keepawake 起 caffeinate），新网关上线后可删
  *)      echo "只认 on / off / status" >&2; exit 2 ;;
esac
/usr/bin/pmset -g | awk '/SleepDisabled/ {print "SleepDisabled", $2; f=1} END {if (!f) print "SleepDisabled 0"}'
