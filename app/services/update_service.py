import hashlib
import json
import os
import sys
import shutil
import tempfile
import subprocess
import zipfile
import zlib
import requests
import threading
from urllib.parse import quote

from app.config.constants import get_exe_path
from app.utils.version import is_newer_version
from app.utils.logger import logger

# GitHub 下载代理镜像列表（按优先级排序，直连失败后自动回退）
# 说明：
#  - 这些是社区公益加速服务，随时可能失效；失效后按此格式替换/增删即可。
#  - 此类代理只代理 github.com 的下载/raw 链接，不代理 api.github.com 接口，
#    因此检查更新始终直连 api.github.com（见 check_for_updates）。
GITHUB_PROXY_MIRRORS = [
    "https://ghfast.top/",
    "https://gh-proxy.com/",
    "https://ghproxy.net/",
    "https://gh.llkk.cc/",
    "https://ghp.ci/",
    "https://github.moeyy.xyz/",
]


def _build_proxy_urls(direct_url):
    """为给定的 GitHub URL 生成直连 + 所有代理镜像的 URL 列表"""
    urls = [direct_url]  # 直连排在第一位
    for proxy in GITHUB_PROXY_MIRRORS:
        urls.append(proxy.rstrip("/") + "/" + direct_url)
    return urls


def _try_request(urls, timeout=30, stream=False, method="get"):
    """依次尝试多个 URL，返回第一个成功的响应；全部失败则抛出最后一个异常"""
    last_error = None
    for i, url in enumerate(urls):
        try:
            source = "direct" if i == 0 else f"mirror[{i}]"
            logger.info(f"Trying {source}: {url[:80]}...")
            if method == "get":
                resp = requests.get(url, timeout=timeout, stream=stream)
            else:
                raise ValueError(f"Unsupported method: {method}")
            if resp.status_code == 200:
                return resp, url
            else:
                logger.warning(f"{source} returned HTTP {resp.status_code}")
                last_error = Exception(f"HTTP {resp.status_code} from {source}")
        except Exception as e:
            logger.warning(f"{'direct' if i == 0 else f'mirror[{i}]'} failed: {e}")
            last_error = e
    raise last_error if last_error else Exception("All URLs failed")


def _is_packaged():
    """当前是否运行在打包后的 exe 中。

    Nuitka standalone 不会设置 sys.frozen，而是在每个编译模块里注入
    __compiled__；PyInstaller 则设置 sys.frozen。两者都算打包模式。
    """
    return "__compiled__" in globals() or bool(getattr(sys, "frozen", False))


def _sha256_file(path):
    """计算文件 sha256（分块读取，避免大文件占内存）。"""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _select_files_to_fetch(manifest_files, app_dir):
    """挑出需要下载的文件：本地缺失、大小不符或内容（sha256）不符。

    先比大小再算哈希，绝大多数未变化的文件只做一次 stat，避免全量哈希开销。
    """
    to_fetch = []
    for entry in manifest_files:
        rel_path = entry.get("path", "")
        if not rel_path:
            continue
        local_path = os.path.join(app_dir, *rel_path.split("/"))
        if not os.path.isfile(local_path):
            to_fetch.append(entry)
            continue
        if os.path.getsize(local_path) != entry.get("size"):
            to_fetch.append(entry)
            continue
        if _sha256_file(local_path) != entry.get("sha256"):
            to_fetch.append(entry)
    return to_fetch


# 更新脚本模板（占位符由 prepare_updater_script 替换）。
# 设计目标：无论复制成功与否，脚本结束时应用都必须重新跑起来；
# 提权只在应用目录不可写时进行，避免用户点掉 UAC 后没人拉起应用。
# 全程写 update.log（应用目录下），下次出问题可直接看日志。
_UPDATER_TEMPLATE = r"""@echo off
setlocal EnableExtensions EnableDelayedExpansion

set "APP_DIR=__APP_DIR__"
set "EXE_NAME=__EXE_NAME__"
set "SRC_DIR=__SRC_DIR__"
set "BACKUP_DIR=%TEMP%\MiniTools_update_backup"
set "LOG_FILE=%APP_DIR%\update.log"
set "NEW_EXE_SIZE=__NEW_EXE_SIZE__"
set "STARTS=0"

call :log "==== update start ===="
call :log "app_dir=!APP_DIR!"
call :log "src_dir=!SRC_DIR!"

rem 1) Only elevate when the app directory is really not writable. Always
rem    elevating means a declined UAC prompt leaves the user with no app at all.
del /q "%APP_DIR%\.update_probe" >nul 2>&1
break > "%APP_DIR%\.update_probe" 2>nul
if not exist "%APP_DIR%\.update_probe" (
    call :log "app dir not writable, relaunching elevated"
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs" 2>nul
    exit /b
)
del /q "%APP_DIR%\.update_probe" >nul 2>&1

cd /d "%APP_DIR%"

rem 2) Wait up to 10s for the old process to exit, then force kill it.
rem    NOTE: never use timeout.exe here - the updater is started by a GUI app
rem    without stdin, so timeout aborts instantly ("Input redirection is not
rem    supported") and the copy would race against the still running exe.
set /a WAITED=0
:wait_exit
tasklist /fi "imagename eq %EXE_NAME%" 2>nul | find /i "%EXE_NAME%" >nul
if errorlevel 1 goto backup_files
set /a WAITED+=1
if !WAITED! GEQ 10 (
    call :log "app still running after ~10s, force killing"
    taskkill /f /im "%EXE_NAME%" >nul 2>&1
    call :sleep 2
    goto backup_files
)
call :sleep 1
goto wait_exit

:backup_files
rem 3) Back up files that are about to be overwritten, so a failed start can
rem    be rolled back instead of leaving a broken installation behind.
if exist "%BACKUP_DIR%" rmdir /s /q "%BACKUP_DIR%" >nul 2>&1
for /r "%SRC_DIR%" %%F in (*) do (
    set "SRC_FULL=%%F"
    set "REL=!SRC_FULL:%SRC_DIR%\=!"
    set "APP_FILE=%APP_DIR%\!REL!"
    set "BAK_FILE=%BACKUP_DIR%\!REL!"
    if exist "!APP_FILE!" (
        for %%P in ("!BAK_FILE!") do (
            if not exist "%%~dpP" mkdir "%%~dpP" >nul 2>&1
        )
        copy /y "!APP_FILE!" "!BAK_FILE!" >nul 2>&1
    )
)

rem 4) Copy update files. Files that are not in the staging dir (settings.json,
rem    logs, user animations) are kept untouched.
robocopy "%SRC_DIR%" "%APP_DIR%" /E /IS /IT /R:2 /W:1 /NJH /NJS /NDL >nul
set "COPY_RC=!ERRORLEVEL!"
call :log "robocopy exit code = !COPY_RC!"
if !COPY_RC! GEQ 8 goto launch_new

rem 5) Verify the executable was replaced completely (a short size means the
rem    copy was blocked or truncated).
if "!NEW_EXE_SIZE!"=="0" goto launch_new
set "CUR_SIZE=0"
for %%F in ("%APP_DIR%\%EXE_NAME%") do set "CUR_SIZE=%%~zF"
if "!CUR_SIZE!"=="!NEW_EXE_SIZE!" goto launch_new
call :log "exe size mismatch (expected !NEW_EXE_SIZE!, got !CUR_SIZE!)"
goto rollback

:launch_new
set "STARTS=0"
call :launch_app
if errorlevel 1 goto rollback
call :log "update ok, application restarted"
goto cleanup

:rollback
call :log "rolling back to previous files"
if exist "%BACKUP_DIR%" (
    robocopy "%BACKUP_DIR%" "%APP_DIR%" /E /IS /IT /R:2 /W:1 /NJH /NJS /NDL >nul
) else (
    call :log "no backup found, keeping current files"
)
set "STARTS=0"
call :launch_app
if errorlevel 1 goto rollback_failed
call :log "rollback ok, previous version restarted"
goto cleanup

:rollback_failed
call :log "rollback failed, manual reinstall required"
powershell -NoProfile -Command "Add-Type -AssemblyName PresentationFramework; [System.Windows.MessageBox]::Show('MiniTools update failed and the app could not be restarted. Please reinstall from MiniTools.zip.','MiniTools')" 2>nul
(goto) 2>nul & del "%~f0"
exit /b 1

:cleanup
if exist "%BACKUP_DIR%" rmdir /s /q "%BACKUP_DIR%" >nul 2>&1
if exist "%SRC_DIR%" rmdir /s /q "%SRC_DIR%" >nul 2>&1
rem (goto) moves the read pointer past EOF so deleting this script does not
rem print "The batch file cannot be found."
(goto) 2>nul & del "%~f0"
exit /b

:launch_app
set /a STARTS+=1
call :log "starting application (attempt !STARTS!)"
start "" /D "%APP_DIR%" "%EXE_NAME%"
set /a TICKS=0
:wait_start
call :sleep 1
set /a TICKS+=1
tasklist /fi "imagename eq %EXE_NAME%" 2>nul | find /i "%EXE_NAME%" >nul
if errorlevel 1 goto wait_start_check
rem The process showed up: make sure it is not crashing right after start.
call :sleep 3
tasklist /fi "imagename eq %EXE_NAME%" 2>nul | find /i "%EXE_NAME%" >nul
if not errorlevel 1 exit /b 0
:wait_start_check
if !TICKS! GEQ 12 exit /b 1
goto wait_start

:sleep
rem ~%1 seconds. ping is used because timeout.exe cannot run without stdin.
set /a SLEEP_N=%~1+1
ping -n !SLEEP_N! 127.0.0.1 >nul 2>&1
exit /b

:log
>>"%LOG_FILE%" echo [%DATE% %TIME%] %~1
exit /b
"""


class UpdateService:
    APP_NAME = "MiniTools"
    EXE_NAME = "MiniTools.exe"
    GITHUB_API_URL = "https://api.github.com/repos/uuvccc/WorkDayTimer/releases/latest"
    # 发布资产根地址（latest/download）：增量清单、逐文件 .gz 资产与全量 zip 都在这里
    RELEASE_ASSET_BASE = "https://github.com/uuvccc/WorkDayTimer/releases/latest/download"
    # 全量包：增量下载失败时的回退路径
    GITHUB_DOWNLOAD_URL = f"{RELEASE_ASSET_BASE}/MiniTools.zip"
    # 增量更新清单：记录每个文件的大小与 sha256
    MANIFEST_URL = f"{RELEASE_ASSET_BASE}/MiniTools.manifest.json"
    # 需要下载的文件数超过该阈值时直接走全量包：
    # 此时逐文件下载既省不下流量（每个文件一次请求，还失去整包压缩收益），
    # 又容易触发 GitHub 限流。典型场景是从旧 PyInstaller 单 exe 版本首次迁移。
    MAX_INCREMENTAL_FILES = 50

    def __init__(self):
        self._download_progress_callback = None
        self._download_complete_callback = None

    def set_callbacks(self, progress_callback=None, complete_callback=None):
        self._download_progress_callback = progress_callback
        self._download_complete_callback = complete_callback

    def get_current_version(self):
        """Get current version from app/__init__.py.

        无法确定版本时返回 None（而非静默回退到 "1.0.0"），
        否则 current 会被当成旧版本，GitHub latest 永远比它新，
        导致每次启动都误判有更新。
        """
        try:
            from app import __version__
            return __version__
        except Exception as e:
            logger.error(f"Error getting current version: {e}")
            return None

    def check_for_updates(self):
        """检查更新。

        下载代理镜像（ghfast.top 等）只代理 github.com 的下载/raw 链接，
        不代理 api.github.com 接口，所以这里始终直连 API，避免对无效
        代理做无意义的等待。若直连失败则本次跳过检查（不影响应用运行）。
        """
        try:
            current_version = self.get_current_version()
            if not current_version:
                logger.warning("Cannot determine current version, skipping update check")
                return False, None, None
            logger.info(f"Checking for updates, current version: {current_version}")
            response = requests.get(self.GITHUB_API_URL, timeout=15)
            response.raise_for_status()
            release_data = response.json()
            latest_version = release_data['tag_name'].lstrip('v')

            if is_newer_version(latest_version, current_version):
                return True, latest_version, current_version
            return False, latest_version, current_version
        except Exception as e:
            logger.error(f"Error checking for updates: {e}")
            return False, None, self.get_current_version()

    def download_update(self, progress_callback=None):
        """下载更新：优先逐文件增量，任何环节失败都自动回退到全量 zip。

        返回 (成功, 暂存目录, 错误信息)。暂存目录内容：
        - 增量成功：只含与本地不同的文件（安装时复制这些文件即等价于增量更新）
        - 回退全量：完整的新版本目录
        """
        callback = progress_callback or self._download_progress_callback

        # 源码运行时目录结构与应用目录不同，无法用 manifest 比对，直接走全量
        if _is_packaged():
            success, staging_dir, error = self._download_incremental(callback)
            if success:
                return True, staging_dir, None
            logger.warning(f"Incremental update failed: {error}. Falling back to full package.")

        return self._download_full(callback)

    def _download_incremental(self, callback):
        """按 manifest 逐文件增量下载，返回 (成功, 暂存目录, 错误信息)。"""
        staging_dir = os.path.join(tempfile.gettempdir(), f"{self.APP_NAME}_patch_extract")
        try:
            manifest = self._fetch_manifest()
            if manifest is None:
                return False, None, "cannot fetch update manifest"

            manifest_files = manifest.get("files") or []
            app_dir = os.path.dirname(self.get_local_exe_path())
            to_fetch = _select_files_to_fetch(manifest_files, app_dir)
            total = len(to_fetch)
            logger.info(
                f"Incremental update: {total}/{len(manifest_files)} file(s) need download "
                f"(manifest version {manifest.get('version')})"
            )
            if total == 0:
                return False, None, "no files differ from manifest"
            if total > self.MAX_INCREMENTAL_FILES:
                return False, None, (
                    f"too many files differ ({total} > {self.MAX_INCREMENTAL_FILES}), "
                    "using full package"
                )

            if os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            os.makedirs(staging_dir, exist_ok=True)

            for index, entry in enumerate(to_fetch, start=1):
                label = f"Downloading update... {index}/{total} files"
                if callback:
                    callback(int((index - 1) * 100 / total), label)
                self._fetch_asset(entry, staging_dir)
                if callback:
                    callback(int(index * 100 / total), label)

            return True, staging_dir, None
        except Exception as e:
            shutil.rmtree(staging_dir, ignore_errors=True)
            error = f"incremental download failed: {e}"
            logger.warning(error)
            return False, None, error

    def _fetch_manifest(self):
        """下载并解析增量清单；失败返回 None（由调用方回退全量）。"""
        try:
            response, _used_url = _try_request(_build_proxy_urls(self.MANIFEST_URL), timeout=15)
            data = response.json()
            if not isinstance(data, dict) or not isinstance(data.get("files"), list):
                logger.warning("Manifest has unexpected structure, ignoring")
                return None
            return data
        except Exception as e:
            logger.warning(f"Failed to fetch update manifest: {e}")
            return None

    def _fetch_asset(self, entry, staging_dir):
        """下载单个 .gz 资产并解压到暂存目录，同时校验大小与 sha256。"""
        asset_url = f"{self.RELEASE_ASSET_BASE}/{quote(entry['asset'])}"
        target_path = os.path.join(staging_dir, *entry["path"].split("/"))
        os.makedirs(os.path.dirname(target_path), exist_ok=True)

        response, _used_url = _try_request(_build_proxy_urls(asset_url), timeout=60, stream=True)
        try:
            digest = hashlib.sha256()
            written = 0
            # gzip 流式解压：16 + MAX_WBITS 表示数据带 gzip 头
            decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            with open(target_path, "wb") as out:
                for chunk in response.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    data = decompressor.decompress(chunk)
                    if data:
                        out.write(data)
                        digest.update(data)
                        written += len(data)
                tail = decompressor.flush()
                if tail:
                    out.write(tail)
                    digest.update(tail)
                    written += len(tail)
        finally:
            response.close()

        if written != entry.get("size") or digest.hexdigest() != entry.get("sha256"):
            os.remove(target_path)
            raise ValueError(
                f"integrity check failed for {entry['path']} "
                f"(expected {entry.get('size')} bytes, got {written})"
            )

    def _download_full(self, callback):
        """全量回退：下载完整 zip 并解压，返回 (成功, 解压目录, 错误信息)。"""
        try:
            download_urls = _build_proxy_urls(self.GITHUB_DOWNLOAD_URL)
            response, used_url = _try_request(download_urls, timeout=30, stream=True)
            logger.info(f"Downloading from: {used_url[:80]}...")

            total_size = int(response.headers.get('content-length', 0))
            downloaded_size = 0

            temp_dir = tempfile.gettempdir()
            temp_zip_path = os.path.join(temp_dir, f"{self.APP_NAME}_new.zip")

            with open(temp_zip_path, "wb") as zip_file:
                for chunk in response.iter_content(chunk_size=8192):
                    if chunk:
                        zip_file.write(chunk)
                        downloaded_size += len(chunk)
                        if total_size > 0 and callback:
                            progress = int((downloaded_size / total_size) * 100)
                            callback(progress, f"Downloading update... {progress}%")
                        elif callback:
                            callback(None, f"Downloading update... {downloaded_size} bytes")

            # 校验 1：文件大小与服务器声明一致（代理可能中途截断）
            if total_size > 0 and downloaded_size != total_size:
                os.remove(temp_zip_path)
                error = (f"Download incomplete: expected {total_size} bytes, "
                         f"got {downloaded_size} bytes.")
                logger.error(error)
                return False, None, error

            # 校验 2：必须是以 PK 开头的 zip 文件，
            # 防止代理返回 200 + HTML 错误页时把垃圾内容当作更新包。
            with open(temp_zip_path, "rb") as f:
                if f.read(2) != b"PK":
                    os.remove(temp_zip_path)
                    error = ("Downloaded file is not a valid zip archive "
                             "(the proxy may have returned an error page).")
                    logger.error(error)
                    return False, None, error

            # 解压到临时目录
            temp_extract_dir = os.path.join(temp_dir, f"{self.APP_NAME}_new_extract")
            if os.path.exists(temp_extract_dir):
                shutil.rmtree(temp_extract_dir)
            os.makedirs(temp_extract_dir, exist_ok=True)

            with zipfile.ZipFile(temp_zip_path, "r") as zf:
                zf.extractall(temp_extract_dir)

            # 校验 3：解压后必须包含 MiniTools.exe，防止 zip 内容异常
            extracted_exe = os.path.join(temp_extract_dir, self.EXE_NAME)
            if not os.path.isfile(extracted_exe):
                shutil.rmtree(temp_extract_dir, ignore_errors=True)
                os.remove(temp_zip_path)
                error = "Update package is invalid: MiniTools.exe not found after extraction."
                logger.error(error)
                return False, None, error

            os.remove(temp_zip_path)
            return True, temp_extract_dir, None
        except requests.exceptions.Timeout:
            error = "Download timed out. Please check your network connection and try again."
            logger.error(error)
            return False, None, error
        except requests.exceptions.RequestException as e:
            error = f"Network error: {str(e)}"
            logger.error(error)
            return False, None, error
        except Exception as e:
            error = f"An error occurred: {str(e)}"
            logger.error(error)
            return False, None, error

    def prepare_updater_script(self, temp_dir, local_exe_path):
        """生成更新脚本（复制暂存目录内容到应用目录）。

        temp_dir: 暂存目录。增量下载时只含与本地有差异的文件；回退全量时
                  是完整的新版本目录。两种情况都用同一套复制逻辑。
        local_exe_path: 当前运行的 exe 路径（应用目录）

        更新策略：用 robocopy /E 把暂存目录内容复制到应用目录。
        - 暂存目录中存在的文件：覆盖旧版本
        - 暂存目录中不存在的文件：保留（用户的 settings.json、自定义动画/图片、
          logs/ 等不会被删除）
        - 旧版本中已删除的文件：会残留（小项目可接受，避免误删用户数据）

        脚本必须保证「应用一定会被重新拉起」，否则更新等于把应用弄丢：
        - 应用目录可写时不提权（只在确实不可写时才请求管理员权限），
          避免用户点掉 UAC 后旧进程已结束、新进程没人启动；
        - 复制前先备份将被覆盖的文件，复制完校验 exe 大小，启动失败自动回滚；
        - 复制失败（robocopy 返回 >= 8）时也直接拉起现有版本，不再 pause 卡住；
        - 全过程写入应用目录下的 update.log，便于下次定位问题。
        """
        # 源码模式没有可替换的 exe，且 sys.executable 是 python.exe，
        # 绝不能把它当作更新目标（否则会覆盖 Python 安装目录并弹出解释器窗口）。
        if not _is_packaged():
            logger.error("Auto-update is only supported in packaged exe, skipping")
            return None

        exe_name = os.path.basename(local_exe_path)
        if not exe_name.lower().endswith(".exe") or not os.path.isfile(local_exe_path):
            logger.error(f"Unexpected local executable path: {local_exe_path}")
            return None

        try:
            app_dir = os.path.dirname(local_exe_path)
            # 增量更新时暂存目录里通常没有 exe；有的话用它做复制后的完整性校验
            staged_exe = os.path.join(temp_dir, exe_name)
            new_exe_size = os.path.getsize(staged_exe) if os.path.isfile(staged_exe) else 0

            updater_script = os.path.join(app_dir, "updater.bat")
            content = _UPDATER_TEMPLATE
            for placeholder, value in (
                ("__APP_DIR__", app_dir),
                ("__EXE_NAME__", exe_name),
                ("__SRC_DIR__", os.path.normpath(temp_dir)),
                ("__NEW_EXE_SIZE__", str(new_exe_size)),
            ):
                content = content.replace(placeholder, value)

            with open(updater_script, "w", encoding="utf-8") as f:
                f.write(content)
            logger.info(f"Updater script written: {updater_script} (staged exe size={new_exe_size})")
            return updater_script
        except Exception as e:
            logger.error(f"Error preparing updater script: {e}")
            return None

    def run_updater(self, updater_script):
        """Run the updater script."""
        try:
            env = os.environ.copy()
            env['PATH'] = env.get('PATH', '') + r';C:\Windows\System32;C:\Windows\SysWOW64'
            env['TEMP'] = os.environ.get('TEMP', '')
            env['TMP'] = os.environ.get('TMP', '')
            # GUI 进程没有控制台，脚本里的控制台工具不能依赖 stdin
            subprocess.Popen(updater_script, shell=True, env=env,
                             stdin=subprocess.DEVNULL)
            return True, "Updater started successfully."
        except Exception as e:
            error = f"Error running updater: {e}"
            logger.error(error)
            return False, error

    def get_local_exe_path(self):
        """获取当前运行的 exe 路径（更新替换目标）。"""
        return get_exe_path()

update_service = UpdateService()