#!/usr/bin/env bash
set -euo pipefail

APP_USER="app"
APP_GROUP="app"
DATA_ROOT="${SAKURAMEDIA_DATA_ROOT:-/data}"
APP_ROOT="${SAKURAMEDIA_APP_ROOT:-/app}"
PYTHON_BIN="${SAKURAMEDIA_PYTHON_BIN:-python}"
SETPRIV_BIN="${SAKURAMEDIA_SETPRIV_BIN:-$(command -v setpriv || echo /usr/bin/setpriv)}"
LOG_ROTATOR_BIN="${SAKURAMEDIA_LOG_ROTATOR_BIN:-/usr/local/bin/log-rotator}"
LOG_MAX_BYTES="${SAKURAMEDIA_LOG_MAX_BYTES:-52428800}"
LOG_BACKUP_COUNT="${SAKURAMEDIA_LOG_BACKUP_COUNT:-10}"
GRACEFUL_SHUTDOWN_TIMEOUT="${SAKURAMEDIA_GRACEFUL_SHUTDOWN_TIMEOUT:-5}"
SERVER_PID=""
LOG_ROTATOR_PID=""
STOP_REQUESTED=0

ensure_app_identity() {
    local target_uid="${PUID:-1000}"
    local target_gid="${PGID:-1000}"
    local existing_group_name=""

    if ! id "${APP_USER}" >/dev/null 2>&1; then
        useradd --create-home --shell /bin/bash "${APP_USER}"
    fi

    existing_group_name="$(getent group "${target_gid}" | cut -d: -f1 || true)"
    if [ -n "${existing_group_name}" ]; then
        usermod -g "${existing_group_name}" "${APP_USER}"
    else
        groupmod -o -g "${target_gid}" "${APP_GROUP}"
        usermod -g "${target_gid}" "${APP_USER}"
    fi

    usermod -o -u "${target_uid}" "${APP_USER}"
}

chown_if_mismatch() {
    # 目录属主已经是目标 UID/GID 时直接返回，正常重启零开销；只在不匹配时 chown，且仅改 inode 本身。
    local target_uid="$1"
    local target_gid="$2"
    local path="$3"
    [ -e "${path}" ] || return 0
    local cur_uid cur_gid
    cur_uid="$(stat -c '%u' "${path}")"
    cur_gid="$(stat -c '%g' "${path}")"
    if [ "${cur_uid}" != "${target_uid}" ] || [ "${cur_gid}" != "${target_gid}" ]; then
        chown "${target_uid}:${target_gid}" "${path}" || true
    fi
}

bootstrap_data_dirs() {
    mkdir -p \
        "${DATA_ROOT}/config" \
        "${DATA_ROOT}/cache/assets" \
        "${DATA_ROOT}/cache/gfriends" \
        "${DATA_ROOT}/media-clips" \
        "${DATA_ROOT}/plugins" \
        "${DATA_ROOT}/logs"

    # bind mount 上来的 /data 可能属主是 root 或宿主机用户，导致切到 app 用户后写不进 config.toml/日志。
    # 只把我们自己 mkdir 的目录节点归给 app，非递归——volume 里的历史缓存/媒体文件保持原样，避免海量文件被扫。
    # 顶层 ${DATA_ROOT} 是用户挂载点，此处不动；app 用户只需要在下列子目录内新建文件即可。
    local target_uid="${PUID:-1000}"
    local target_gid="${PGID:-1000}"
    local dir
    for dir in \
        "${DATA_ROOT}/config" \
        "${DATA_ROOT}/cache" \
        "${DATA_ROOT}/cache/assets" \
        "${DATA_ROOT}/cache/gfriends" \
        "${DATA_ROOT}/media-clips" \
        "${DATA_ROOT}/plugins" \
        "${DATA_ROOT}/logs"; do
        chown_if_mismatch "${target_uid}" "${target_gid}" "${dir}"
    done
}

wait_for_database() {
    echo "Waiting for database to become ready..."
    # 显式等待 PostgreSQL 可连接：宿主机重启时容器间无启动顺序保证，避免应用先于数据库就绪导致迁移失败。
    su -s /bin/bash -c "cd \"${APP_ROOT}\" && PYTHONPATH=\"${APP_ROOT}\" \"${PYTHON_BIN}\" \"${APP_ROOT}/cli.py\" wait-db --timeout 120" "${APP_USER}"
}

run_database_migrations() {
    echo "Running database migrations..."
    # 迁移必须以应用用户执行，保持运行期文件与日志权限一致。
    su -s /bin/bash -c "cd \"${APP_ROOT}\" && PYTHONPATH=\"${APP_ROOT}\" \"${PYTHON_BIN}\" \"${APP_ROOT}/cli.py\" migrate" "${APP_USER}"
}

bootstrap_default_data() {
    echo "Bootstrapping default account and system playlists..."
    # 默认数据初始化保持幂等，首装补齐账号/系统播放列表，老库重复执行会自动跳过。
    su -s /bin/bash -c "cd \"${APP_ROOT}\" && PYTHONPATH=\"${APP_ROOT}\" \"${PYTHON_BIN}\" \"${APP_ROOT}/cli.py\" initdb" "${APP_USER}"
}

install_bundled_plugins() {
    echo "Installing bundled official plugins..."
    # 镜像内置插件按版本同步：缺失时安装，镜像版本更高时升级；保留 data/ 与启停状态，不降级。
    # 单个插件失败只落盘记录，命令本身保持成功，不让内置插件阻断容器启动。
    su -s /bin/bash -c "cd \"${APP_ROOT}\" && PYTHONPATH=\"${APP_ROOT}\" \"${PYTHON_BIN}\" \"${APP_ROOT}/cli.py\" plugins install-bundled" "${APP_USER}"
}

sync_plugin_dependencies() {
    echo "Syncing plugin dependencies..."
    # 必须在服务进程启动前串行执行：API 与调度器在同一个进程导入插件。
    # 单个插件失败由命令落盘并由加载器隔离，命令本身保持成功以便服务继续启动。
    su -s /bin/bash -c "cd \"${APP_ROOT}\" && PYTHONPATH=\"${APP_ROOT}\" \"${PYTHON_BIN}\" \"${APP_ROOT}/cli.py\" plugins sync-dependencies" "${APP_USER}"
}

validate_plugin_installation() {
    echo "Validating plugin installation..."
    su -s /bin/bash -c "cd \"${APP_ROOT}\" && PYTHONPATH=\"${APP_ROOT}\" \"${PYTHON_BIN}\" \"${APP_ROOT}/cli.py\" plugins validate-installation" "${APP_USER}"
}

request_stop() {
    STOP_REQUESTED=1
    if [ -n "${SERVER_PID}" ]; then
        kill -TERM "${SERVER_PID}" 2>/dev/null || true
    fi
}

start_log_rotator() {
    local log_fifo_dir log_fifo
    log_fifo_dir="$(mktemp -d)"
    log_fifo="${log_fifo_dir}/app.log.fifo"
    mkfifo "${log_fifo}"
    # 整个服务进程的 stdout/stderr 经 FIFO 交给低内存 C 轮转器写 /data/logs/app.log 并镜像到 stdout。
    "${SETPRIV_BIN}" \
        --reuid="${PUID:-1000}" \
        --regid="${PGID:-1000}" \
        --clear-groups \
        "${LOG_ROTATOR_BIN}" "${DATA_ROOT}/logs/app.log" "${LOG_MAX_BYTES}" "${LOG_BACKUP_COUNT}" < "${log_fifo}" &
    LOG_ROTATOR_PID=$!
    exec 3> "${log_fifo}"
    rm -rf "${log_fifo_dir}"
}

start_server() {
    HOME="/home/${APP_USER}" \
        PYTHONPATH="${APP_ROOT}" \
        SAKURAMEDIA_MANAGED_RESTART=1 \
        "${SETPRIV_BIN}" \
        --reuid="${PUID:-1000}" \
        --regid="${PGID:-1000}" \
        --clear-groups \
        "${PYTHON_BIN}" -m uvicorn src.api.app:app \
        --workers 1 \
        --host 0.0.0.0 \
        --port 8000 \
        --timeout-graceful-shutdown "${GRACEFUL_SHUTDOWN_TIMEOUT}" \
        --log-config "${APP_ROOT}/src/api/uvicorn_config.json" >&3 2>&1 3>&- &
    SERVER_PID=$!
    # 防止在 start_server 赋值 SERVER_PID 前一刻收到 SIGTERM 漏发信号。
    if [ "${STOP_REQUESTED}" -eq 1 ]; then
        kill -TERM "${SERVER_PID}" 2>/dev/null || true
    fi
}

run_server_loop() {
    cd "${APP_ROOT}"
    if ! [[ "${LOG_MAX_BYTES}" =~ ^[1-9][0-9]*$ ]]; then
        echo "ERROR: Invalid SAKURAMEDIA_LOG_MAX_BYTES: ${LOG_MAX_BYTES}" >&2
        exit 2
    fi
    if ! [[ "${LOG_BACKUP_COUNT}" =~ ^[0-9]+$ ]]; then
        echo "ERROR: Invalid SAKURAMEDIA_LOG_BACKUP_COUNT: ${LOG_BACKUP_COUNT}" >&2
        exit 2
    fi
    if ! [[ "${GRACEFUL_SHUTDOWN_TIMEOUT}" =~ ^[1-9][0-9]*$ ]]; then
        echo "ERROR: Invalid SAKURAMEDIA_GRACEFUL_SHUTDOWN_TIMEOUT: ${GRACEFUL_SHUTDOWN_TIMEOUT}" >&2
        exit 2
    fi

    # 避免 log-rotator 异常退出导致向 FD 3 写日志触发 SIGPIPE 杀掉 PID 1。
    trap '' PIPE
    start_log_rotator

    trap request_stop TERM INT
    while [ "${STOP_REQUESTED}" -eq 0 ]; do
        if [ -z "${LOG_ROTATOR_PID}" ] || ! kill -0 "${LOG_ROTATOR_PID}" 2>/dev/null; then
            if [ -n "${LOG_ROTATOR_PID}" ]; then
                wait "${LOG_ROTATOR_PID}" 2>/dev/null || true
                LOG_ROTATOR_PID=""
            fi
            exec 3>&- 2>/dev/null || true
            start_log_rotator
        fi
        start_server
        local status=0
        wait "${SERVER_PID}" || status=$?
        if [ "${STOP_REQUESTED}" -eq 1 ]; then
            # wait 被外部 SIGTERM 打断后必须继续等子进程完成优雅停机，避免 PID 1 先退出。
            while kill -0 "${SERVER_PID}" 2>/dev/null; do
                wait "${SERVER_PID}" 2>/dev/null || true
            done
            SERVER_PID=""
            break
        fi
        SERVER_PID=""
        # 正常退出视为「立即生效」触发的自重启；异常崩溃短暂退避后再拉起。
        if [ "${status}" -ne 0 ]; then
            echo "Server exited with status ${status}, restarting in 1s..." >&3 2>/dev/null || \
                echo "Server exited with status ${status}, restarting in 1s..." >&2
            sleep 1 || true
        fi
    done

    exec 3>&-
    if [ -n "${LOG_ROTATOR_PID}" ]; then
        wait "${LOG_ROTATOR_PID}" 2>/dev/null || true
        LOG_ROTATOR_PID=""
    fi
}

if [ "${1:-}" = "start" ]; then
    ensure_app_identity
    bootstrap_data_dirs
    wait_for_database
    run_database_migrations
    bootstrap_default_data
    # 内置插件是便捷预装：整步失败也只告警继续启动，不能把服务卡在启动阶段。
    if ! install_bundled_plugins; then
        echo "WARNING: bundled plugin installation failed, continuing startup" >&2
    fi
    sync_plugin_dependencies
    validate_plugin_installation

    # 主服务只负责 API 和任务编排，不处理嵌入推理设备映射。
    id "${APP_USER}" || true

    echo "Starting server..."
    run_server_loop
    exit 0
fi

exec "$@"
