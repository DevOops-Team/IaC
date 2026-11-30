#!/bin/sh
# 매분 cron이 시작한다. tick은 별도 flock으로 중복 실행을 거부한다.
end=$(( $(date +%s) + 55 ))
while [ "$(date +%s)" -lt "$end" ]; do
    [ -e /conf/devoops-wan-guard/enabled ] || exit 0
    /bin/timeout 16 /usr/local/bin/php /conf/devoops-wan-guard/wan-guard.php --tick 2>&1 |
        /usr/bin/logger -t devoops-wan-guard
    sleep 5
done
