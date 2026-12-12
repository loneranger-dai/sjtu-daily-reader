#!/usr/bin/env bash
# Run as an administrator with access to the local Docker daemon.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
errors=0

check() {
    local label=$1
    shift
    if "$@"; then
        printf 'OK    %s\n' "$label"
    else
        printf 'FAIL  %s\n' "$label" >&2
        errors=$((errors + 1))
    fi
}

docker_version_ok() {
    local version
    version=$(docker version --format '{{.Server.Version}}') || return 1
    printf 'Docker Engine %s\n' "$version"
    [[ $version =~ ^([0-9]+)\.[0-9]+\.[0-9]+ ]] && (( BASH_REMATCH[1] >= 28 ))
}

loopback_only() {
    local listeners mapping
    mapping=$(docker port sjtu-radar-werss 8001/tcp) || return 1
    [[ $mapping == "127.0.0.1:8001" ]] || return 1
    listeners=$(ss -H -ltn 'sport = :8001' | awk '{print $4}') || return 1
    # Docker without userland-proxy can use NAT with no listening socket in ss.
    [[ -z $listeners || $listeners == "127.0.0.1:8001" ]] || return 1
    curl -q -fsS --noproxy '*' --max-time 8 -o /dev/null http://127.0.0.1:8001/
}

probe() {
    local status
    status=$(curl -q -sS --noproxy '*' --max-time 12 -o /dev/null -w '%{http_code}' "$1") || return 1
    printf 'HTTP %s  ' "$status"
    [[ $status =~ ^[23][0-9][0-9]$ || $status =~ ^(400|401|403)$ ]]
}

check 'Python >= 3.11 (recommended 3.12)' /usr/bin/python3 -IB -c 'import sys; sys.exit(sys.version_info < (3, 11))'
check 'Asia/Shanghai' test "$(timedatectl show -p Timezone --value)" = Asia/Shanghai
check 'Swap' awk '/^SwapTotal:/ {on = $2 > 0} END {exit !on}' /proc/meminfo
check 'Docker Engine >= 28' docker_version_ok
check 'WeRSS loopback HTTP' loopback_only
check '.env mode 600' test "$(stat -c '%a' .env)" = 600
check 'SJTU reachability' probe https://www.sjtu.edu.cn/
check 'Shuiyuan reachability' probe 'https://shuiyuan.sjtu.edu.cn/top.json?period=daily'
check 'Bailian reachability' probe https://dashscope.aliyuncs.com/compatible-mode/v1/models
exit "$errors"
