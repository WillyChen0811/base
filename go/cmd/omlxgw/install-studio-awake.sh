#!/bin/bash
# 在 Studio 上用管理员账号（weiyichen）执行：bash install-studio-awake.sh
# 装三样东西，让 65.2 的 omlx 网关能经 omlxwake 账号开关「不睡眠」（pmset disablesleep）：
#   1) /usr/local/bin/omlxwake-awake：网关那把钥匙的强制命令，只认 on / off / status
#   2) /etc/sudoers.d/omlxwake-pmset：omlxwake 只能免密跑 pmset -a disablesleep 1 / 0
#   3) omlxwake 的 authorized_keys 里 omlxgw@ubuntu 那行换成上面的强制命令（先备份，改前给你看 diff 再确认）
# 可重复执行。bash 3.2 兼容。
set -euo pipefail

K='AAAAC3NzaC1lZDI1NTE5AAAAINTriHnrRBY+Ou53Tc10qqYRJ+nN9Vux1S46azI/dRoU'   # 65.2 ~/.ssh/omlxgw_studio.pub
GATE=/usr/local/bin/omlxwake-awake
SUDOERS=/etc/sudoers.d/omlxwake-pmset

[ "$(uname)" = Darwin ] || { echo "只在 Studio（macOS）上执行"; exit 1; }
[ "$(id -u)" != 0 ] || { echo "用管理员账号直接执行，不要加 sudo（脚本里需要时会问密码）"; exit 1; }
id omlxwake >/dev/null 2>&1 || { echo "没有 omlxwake 账号"; exit 1; }
sudo -v
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

echo "== 1) 开关脚本 $GATE"
cat > "$TMP/gate" <<'EOF'
#!/bin/bash
# omlxwake 上 omlx 网关钥匙的强制命令：只认 on / off / status（取自 $SSH_ORIGINAL_COMMAND），回一行 "SleepDisabled 0|1"。
set -u
PATH=/usr/bin:/bin:/usr/sbin:/sbin
case "${SSH_ORIGINAL_COMMAND:-}" in
  on)     sudo -n /usr/bin/pmset -a disablesleep 1 || exit 1 ;;
  off)    sudo -n /usr/bin/pmset -a disablesleep 0 || exit 1 ;;
  status) ;;
  "")     exec /usr/bin/caffeinate -i -t 300 ;;   # 兼容旧网关（caffeinate），新网关上线后可删
  *)      echo "只认 on / off / status" >&2; exit 2 ;;
esac
/usr/bin/pmset -g | awk '/SleepDisabled/ {print "SleepDisabled", $2; f=1} END {if (!f) print "SleepDisabled 0"}'
EOF
sudo mkdir -p /usr/local/bin
sudo install -o root -g wheel -m 755 "$TMP/gate" "$GATE"
echo "   装好"

echo "== 2) sudoers $SUDOERS"
printf '%s\n' 'omlxwake ALL=(root) NOPASSWD: /usr/bin/pmset -a disablesleep 1, /usr/bin/pmset -a disablesleep 0' > "$TMP/sudoers"
visudo -cf "$TMP/sudoers" >/dev/null || { echo "sudoers 语法检查没过，停"; exit 1; }
sudo install -o root -g wheel -m 440 "$TMP/sudoers" "$SUDOERS"
sudo -l -U omlxwake > "$TMP/l"
grep -q 'disablesleep' "$TMP/l" || { echo "sudo -l 里看不到 pmset 规则（/etc/sudoers 没 includedir sudoers.d？），停"; exit 1; }
echo "   装好"

echo "== 3) authorized_keys"
HOMEDIR=$(dscl . -read /Users/omlxwake NFSHomeDirectory | awk '{print $2}')
F="$HOMEDIR/.ssh/authorized_keys"
n=$(sudo grep -c "$K" "$F" || true)
[ "$n" = 1 ] || { echo "$F 里 omlxgw@ubuntu 的钥匙出现 $n 次（应为 1），停，把这句发给 Claude"; exit 1; }
NEW="command=\"$GATE\",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 $K omlxgw@ubuntu"
sudo awk -v k="$K" -v line="$NEW" 'index($0,k){print line; next} {print}' "$F" > "$TMP/ak"
sudo cat "$F" > "$TMP/ak.old"
if cmp -s "$TMP/ak.old" "$TMP/ak"; then
  echo "   已经是新的，不用改"
else
  echo "   要改的地方（< 原来  > 改后）："
  diff "$TMP/ak.old" "$TMP/ak" || true
  printf "   只有 omlxgw@ubuntu 这一行变了吗？确认就输入 y 回车："
  read -r ans
  [ "$ans" = y ] || { echo "没改，停"; exit 1; }
  B="$F.bak-$(date +%m%d%H%M%S)"
  sudo cp -p "$F" "$B"
  sudo sh -c "cat '$TMP/ak' > '$F'"
  echo "   改好（备份 $B）"
fi

echo "== 4) 自检"
on=$(sudo -u omlxwake env SSH_ORIGINAL_COMMAND=on "$GATE")
off=$(sudo -u omlxwake env SSH_ORIGINAL_COMMAND=off "$GATE")
echo "   on  → $on"
echo "   off → $off"
if [ "$on" = "SleepDisabled 1" ] && [ "$off" = "SleepDisabled 0" ]; then
  echo "全部完成，告诉 Claude 可以切 65.2 了"
else
  echo "自检不对，把上面的输出发给 Claude"; exit 1
fi
