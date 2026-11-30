#!/bin/bash
# 冒烟：起服务，开 bash，输命令、按键，全屏程序，读屏和快照。用法：smoke.sh <foxterm 二进制>
set -u
BIN=$1; PORT=17681; T=secret
FOXTERM_TOKEN=$T "$BIN" --port $PORT 2>/tmp/foxterm.log & PID=$!
trap 'kill $PID' EXIT
for i in $(seq 50); do curl -sf localhost:$PORT/health >/dev/null && break; sleep 0.1; done
H=(-H "x-foxterm-token: $T" -H 'content-type: application/json')
echo "== 无 token"; curl -s localhost:$PORT/sessions; echo
ID=$(curl -s "${H[@]}" -d '{"argv":["bash","--norc","-i"],"cols":80,"rows":24,"env":{"PS1":"$ "},"meta":{"session_id":"s1"}}' localhost:$PORT/sessions | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')
echo "id=$ID"
curl -s "${H[@]}" -d '{"idle_ms":300,"timeout_ms":3000}' localhost:$PORT/sessions/$ID/wait >/dev/null
curl -s "${H[@]}" -d '{"items":[{"text":"echo 你好 $((6*7))\n"}]}' localhost:$PORT/sessions/$ID/input; echo
curl -s "${H[@]}" -d '{"idle_ms":300,"timeout_ms":3000}' localhost:$PORT/sessions/$ID/wait | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["waited_ms"],d["cursor"]);print("\n".join(l for l in d["lines"] if l))'
echo "== pattern"
curl -s "${H[@]}" -d '{"items":[{"text":"sleep 1; echo DONE-MARK\n"}],"wait":{"pattern":"DONE-MARK","timeout_ms":5000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["waited_ms"])'
curl -s "${H[@]}" -d '{"items":[{"text":"echo X-$((1+1))\n"}],"wait":{"pattern":"^X-2$","timeout_ms":5000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print("行首锚点",d["reason"],d["waited_ms"])'
curl -s "${H[@]}" -d '{"items":[{"text":"printf \"\\033[6n\"; read -s -d R pos; echo \"POS=${pos#*[}\"\n"}],"wait":{"pattern":"^POS=","timeout_ms":3000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print("光标位置查询",d["reason"],[l for l in d["lines"] if l.startswith("POS")])'
echo "== 命令结束：没有钩子，靠提示符"
curl -s "${H[@]}" -d '{"items":[{"text":"sleep 2; echo A\n"}],"wait":{"until_command":true,"prompt":"^\\$ ?$","timeout_ms":8000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["waited_ms"],d.get("command_exit"))'
echo "== 命令结束：OSC 133 钩子带退出码"
curl -s "${H[@]}" -d '{"items":[{"text":" PROMPT_COMMAND='"'"'printf \"\\033]133;D;%s\\007\" \"$?\"'"'"'\n"}],"wait":{"idle_ms":300}}' localhost:$PORT/sessions/$ID/input >/dev/null
curl -s "${H[@]}" -d '{"items":[{"text":"sleep 1.5; (exit 5)\n"}],"wait":{"until_command":true,"timeout_ms":8000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["waited_ms"],"exit",d.get("command_exit"))'
echo "== 命令在等输入：画面不动就回来"
curl -s "${H[@]}" -d '{"items":[{"text":"read -p \"继续吗？[y/N] \" x; echo got-$x\n"}],"wait":{"until_command":true,"command_idle_ms":1500,"timeout_ms":8000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["waited_ms"],[l for l in d["lines"] if l][-1:])'
curl -s "${H[@]}" -d '{"items":[{"text":"y\n"}],"wait":{"until_command":true,"timeout_ms":5000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],"exit",d.get("command_exit"),[l for l in d["lines"] if l][-2:])'
echo "== 转圈：只有一行在动"
curl -s "${H[@]}" -d '{"items":[{"text":"for i in $(seq 40); do printf \"\\r%s 下载中 %d%%\" \"/-\\\\|\" $i; sleep 0.2; done; echo\n"}],"wait":{"idle_ms":1000,"timeout_ms":6000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["waited_ms"],d.get("moving_rows"))'
curl -s "${H[@]}" -d '{"until_command":true,"timeout_ms":15000}' localhost:$PORT/sessions/$ID/wait | python3 -c 'import sys,json;d=json.load(sys.stdin);print("等它结束",d["reason"],d.get("command_exit"))'
echo "== 全屏周期刷新"
curl -s "${H[@]}" -d '{"items":[{"text":"watch -n 0.5 date\n"}],"wait":{"idle_ms":1000,"timeout_ms":10000}}' localhost:$PORT/sessions/$ID/input | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["waited_ms"],"alt",d["alt_screen"],d.get("moving_rows_total"))'
curl -s "${H[@]}" -d '{"items":[{"key":"C-c"}],"wait":{"idle_ms":300}}' localhost:$PORT/sessions/$ID/input >/dev/null
echo "== 全屏 less + 按键"
curl -s "${H[@]}" -d '{"items":[{"text":"seq 1 200 | less\n"}]}' localhost:$PORT/sessions/$ID/input >/dev/null
curl -s "${H[@]}" -d '{"idle_ms":300}' localhost:$PORT/sessions/$ID/wait | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],"alt",d["alt_screen"],d["lines"][:2],d["lines"][-1:])'
curl -s "${H[@]}" -d '{"items":[{"key":"PageDown"},{"key":"Down"}]}' localhost:$PORT/sessions/$ID/input >/dev/null
curl -s "${H[@]}" -d '{"idle_ms":300}' localhost:$PORT/sessions/$ID/wait | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["lines"][:2])'
curl -s "${H[@]}" -d '{"items":[{"key":"q"}]}' localhost:$PORT/sessions/$ID/input >/dev/null
curl -s "${H[@]}" -d '{"idle_ms":300}' localhost:$PORT/sessions/$ID/wait | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],"alt",d["alt_screen"],[l for l in d["lines"] if l][-2:])'
echo "== 颜色与 resize"
curl -s "${H[@]}" -d '{"items":[{"text":"printf \"\\033[1;31mRED\\033[0m \\033]0;my-title\\007\\n\"\n"}]}' localhost:$PORT/sessions/$ID/input >/dev/null
curl -s "${H[@]}" -d '{"cols":100,"rows":30}' localhost:$PORT/sessions/$ID/resize | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["cols"],d["rows"],d["title"])'
curl -s "${H[@]}" -d '{"items":[{"text":"tput cols; tput lines\n"}]}' localhost:$PORT/sessions/$ID/input >/dev/null
curl -s "${H[@]}" -d '{"idle_ms":300,"history":5}' localhost:$PORT/sessions/$ID/wait | python3 -c 'import sys,json;d=json.load(sys.stdin);print([l for l in d["lines"] if l][-3:], "history", d["history_size"])'
echo "== 键名错误"; curl -s "${H[@]}" -d '{"items":[{"key":"Hyper-x"}]}' localhost:$PORT/sessions/$ID/input; echo
echo "== 退出"
curl -s "${H[@]}" -d '{"items":[{"text":"exit 3\n"}]}' localhost:$PORT/sessions/$ID/input >/dev/null
curl -s "${H[@]}" -d '{"timeout_ms":3000}' localhost:$PORT/sessions/$ID/wait | python3 -c 'import sys,json;d=json.load(sys.stdin);print(d["reason"],d["exited"],d["exit_code"])'
curl -s "${H[@]}" localhost:$PORT/sessions | python3 -c 'import sys,json;print([(s["id"],s["exited"],s["meta"]) for s in json.load(sys.stdin)["sessions"]])'
curl -s "${H[@]}" -X DELETE localhost:$PORT/sessions/$ID; echo
echo "== 不存在的程序"; curl -s "${H[@]}" -d '{"argv":["no-such-prog-xyz"]}' localhost:$PORT/sessions; echo
echo "== 日志"; cat /tmp/foxterm.log
