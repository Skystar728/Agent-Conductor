#!/bin/sh
# Use a throwaway Redis in a private network namespace. No application env file.
set -eu
image=${TEST_IMAGE:-agent-conductor:latest}
test_redis=$(docker run --rm -d --network none redis:7-alpine)
trap 'docker stop "$test_redis" >/dev/null' EXIT
tries=0
until docker exec "$test_redis" redis-cli ping 2>/dev/null | grep -q PONG; do
    tries=$((tries+1))
    [ "$tries" -lt 20 ] || exit 1
    sleep 1
done
docker run --rm --network "container:$test_redis" \
    -e REDIS_HOST=127.0.0.1 -e BOTTOKEN=test -e ADMIN_PASSWORD=test \
    -e PYTHONPATH=/work/src -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$PWD/src:/work/src:ro" -v "$PWD/tests:/work/tests:ro" \
    -w /work --entrypoint python "$image" \
    -m pytest -p no:cacheprovider -q --tb=short tests "$@"
