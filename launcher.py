import os
import sys
import json
import shutil
import subprocess
import threading
import traceback
import urllib.request
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# Увеличиваем устойчивость HTTP-запросов при скачивании метаданных и ядер
_orig_request = requests.Session.request


def _patched_request(self, method, url, *args, **kwargs):
    kwargs.setdefault("timeout", 60)
    if not any(isinstance(a, HTTPAdapter) for a in self.adapters.values()):
        retry = Retry(total=5, backoff_factor=1.5, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retry)
        self.mount("https://", adapter)
        self.mount("http://", adapter)
    return _orig_request(self, method, url, *args, **kwargs)


requests.Session.request = _patched_request

import webview
import minecraft_launcher_lib

# -------------------- НАСТРОЙКИ --------------------

if getattr(sys, 'frozen', False):
    BASE_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(sys._MEIPASS)
else:
    BASE_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = BASE_DIR

MINECRAFT_DIR = BASE_DIR / ".minecraft_custom"
SERVERS_DIR = BASE_DIR / "local_servers"
BUILDTOOLS_DIR = BASE_DIR / "buildtools_cache"

COMPATIBLE_VERSIONS = ["1.21.4", "1.21.3", "1.21.1", "1.21", "1.20.6", "1.20.5"]
SERVER_SOFTWARE_TYPES = ["Vanilla", "Paper", "Spigot"]

JAVA_PATH = None
HTML_FILE = RESOURCE_DIR / "launcher.html"
RESOURCE_PACK_NAME = "AetherLauncherUI.zip"

BUILDTOOLS_URL = "https://hub.spigotmc.org/jenkins/job/BuildTools/lastSuccessfulBuild/artifact/target/BuildTools.jar"


def find_java(prefer_console=False):
    """Ищет Java: сначала заданный путь, затем Java в PATH и стандартных папках."""
    candidates = []
    if JAVA_PATH:
        candidates.append(Path(JAVA_PATH))

    if prefer_console:
        path_java = shutil.which("java") or shutil.which("javaw")
    else:
        path_java = shutil.which("javaw") or shutil.which("java")

    if path_java:
        candidates.append(Path(path_java))

    local = Path(os.environ.get("LOCALAPPDATA", ""))
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))

    ordered_bins = ["java.exe", "javaw.exe"] if prefer_console else ["javaw.exe", "java.exe"]
    for exe_name in ordered_bins:
        candidates.extend([
            local / "Programs" / "Eclipse Adoptium" / "jdk-25" / "bin" / exe_name,
            local / "Programs" / "Eclipse Adoptium" / "jdk-21" / "bin" / exe_name,
            program_files / "Eclipse Adoptium" / "jdk-25" / "bin" / exe_name,
            program_files / "Eclipse Adoptium" / "jdk-21" / "bin" / exe_name,
        ])

    for candidate in candidates:
        if candidate and candidate.is_file():
            return str(candidate)
    return None


def get_vanilla_server_jar_url(version):
    """Получает ссылку на официальный server.jar через манифест Mojang."""
    manifest_url = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
    req = urllib.request.Request(manifest_url, headers={"User-Agent": "AetherLauncher/2.1"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        manifest = json.loads(resp.read().decode("utf-8"))

    version_meta_url = None
    for v in manifest.get("versions", []):
        if v.get("id") == version:
            version_meta_url = v.get("url")
            break

    if not version_meta_url:
        raise RuntimeError(f"Версия {version} не найдена в манифесте Mojang")

    req_ver = urllib.request.Request(version_meta_url, headers={"User-Agent": "AetherLauncher/2.1"})
    with urllib.request.urlopen(req_ver, timeout=30) as resp:
        details = json.loads(resp.read().decode("utf-8"))

    server_info = details.get("downloads", {}).get("server")
    if server_info and server_info.get("url"):
        return server_info["url"]

    raise RuntimeError(f"Для версии {version} отсутствует серверный jar в метаданных Mojang")


def get_paper_server_jar_url(version):
    """Получает ссылку на последний билд Paper для указанной версии через PaperMC Downloads API."""
    api_url = f"https://fill.papermc.io/v3/projects/paper/versions/{version}/builds/latest"
    req = urllib.request.Request(api_url, headers={"User-Agent": "AetherLauncher/2.1"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    downloads = data.get("downloads", {})
    for key in ("server:default", "default", "application"):
        entry = downloads.get(key)
        if isinstance(entry, dict) and entry.get("url"):
            return entry["url"]

    for entry in downloads.values():
        if isinstance(entry, dict) and entry.get("url"):
            return entry["url"]

    raise RuntimeError(f"Не удалось найти ссылку на jar для Paper {version}")


def download_file(url, dest_path):
    """Скачивает файл по URL."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": "AetherLauncher/2.1"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest_path, "wb") as out:
        shutil.copyfileobj(resp, out)


class LauncherAPI:
    def __init__(self):
        self._status = "Готов к запуску"
        self._launching = False
        self._lock = threading.Lock()

        self._server_process = None
        self._server_running = False
        self._server_logs = []
        self._server_lock = threading.Lock()

    def get_status(self):
        with self._lock:
            return {
                "status": self._status,
                "launching": self._launching
            }

    def get_compatible_versions(self):
        return COMPATIBLE_VERSIONS

    def get_server_software_types(self):
        return SERVER_SOFTWARE_TYPES

    def _set_status(self, message, launching=None):
        with self._lock:
            self._status = message
            if launching is not None:
                self._launching = launching

    def _append_server_log(self, line):
        with self._server_lock:
            self._server_logs.append(line.rstrip("\r\n"))
            if len(self._server_logs) > 400:
                self._server_logs = self._server_logs[-400:]

    def get_server_status(self):
        with self._server_lock:
            running = self._server_running and (self._server_process is not None and self._server_process.poll() is None)
            if not running:
                self._server_running = False
            return {
                "running": running,
                "logs": list(self._server_logs),
                "servers_dir": str(SERVERS_DIR)
            }

    def start_local_server(
        self,
        version,
        ram_gb="4G",
        port="25565",
        accept_eula=True,
        server_name="default",
        software="Vanilla",
    ):
        if version not in COMPATIBLE_VERSIONS:
            return {"ok": False, "error": "Выбрана несовместимая версия сервера"}

        software_clean = (software or "Vanilla").strip()
        if software_clean not in SERVER_SOFTWARE_TYPES:
            return {"ok": False, "error": "Неподдерживаемое ядро сервера (доступны: Vanilla, Paper, Spigot)"}

        try:
            port_num = int(str(port).strip())
            if not (1024 <= port_num <= 65535):
                return {"ok": False, "error": "Порт должен быть в диапазоне от 1024 до 65535"}
        except ValueError:
            return {"ok": False, "error": "Некорректный номер порта"}

        ram_clean = (ram_gb or "4G").strip().upper()
        if not ram_clean.endswith(("G", "M")) or not ram_clean[:-1].isdigit():
            return {"ok": False, "error": "Некорректный объём ОЗУ (например, 2G или 4G)"}

        safe_name = "".join(c for c in (server_name or "default") if c.isalnum() or c in ("_", "-")).strip() or "default"

        with self._server_lock:
            if self._server_running and self._server_process and self._server_process.poll() is None:
                return {"ok": False, "error": "Локальный сервер уже запущен"}
            self._server_running = True
            self._server_logs = []

        threading.Thread(
            target=self._server_worker,
            args=(version, ram_clean, port_num, bool(accept_eula), safe_name, software_clean),
            daemon=True
        ).start()
        return {"ok": True}

    def _prepare_spigot_jar(self, java, version, target_jar):
        """Собирает Spigot через BuildTools и копирует готовый jar в target_jar."""
        bt_ver_dir = BUILDTOOLS_DIR / version
        bt_ver_dir.mkdir(parents=True, exist_ok=True)
        bt_jar = bt_ver_dir / "BuildTools.jar"

        if not bt_jar.is_file():
            self._append_server_log("[Launcher] Скачивание Spigot BuildTools.jar...")
            download_file(BUILDTOOLS_URL, bt_jar)

        self._append_server_log(f"[Launcher] Сборка Spigot {version} через BuildTools (может занять несколько минут)...")
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        build_proc = subprocess.Popen(
            [java, "-jar", str(bt_jar), "--rev", version, "--nogui"],
            cwd=str(bt_ver_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
        for line in build_proc.stdout:
            self._append_server_log(line)
        build_proc.wait()

        if build_proc.returncode != 0:
            raise RuntimeError(f"BuildTools завершился с ошибкой (код {build_proc.returncode})")

        candidates = sorted(
            [p for p in bt_ver_dir.glob(f"spigot-{version}*.jar") if "remapped" not in p.name and "api" not in p.name],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if not candidates:
            candidates = sorted(bt_ver_dir.glob("spigot-*.jar"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not candidates:
            raise RuntimeError("Не удалось найти собранный spigot-*.jar после работы BuildTools")

        shutil.copy2(candidates[0], target_jar)
        self._append_server_log(f"[Launcher] Spigot собран и скопирован: {candidates[0].name}")

    def _server_worker(self, version, ram_clean, port_num, accept_eula, safe_name, software):
        try:
            java = find_java(prefer_console=True)
            if not java:
                raise RuntimeError("Java не найдена. Установите Java 21 или 25 и перезапустите лаунчер.")

            server_dir = SERVERS_DIR / f"{safe_name}_{software.lower()}_{version}"
            server_dir.mkdir(parents=True, exist_ok=True)
            jar_path = server_dir / "server.jar"

            if not jar_path.is_file():
                if software == "Vanilla":
                    self._append_server_log(f"[Launcher] Скачивание официального Vanilla server.jar для {version}...")
                    url = get_vanilla_server_jar_url(version)
                    download_file(url, jar_path)
                    self._append_server_log("[Launcher] Vanilla server.jar успешно загружен.")
                elif software == "Paper":
                    self._append_server_log(f"[Launcher] Скачивание последнего билда Paper для {version}...")
                    url = get_paper_server_jar_url(version)
                    download_file(url, jar_path)
                    self._append_server_log("[Launcher] Paper jar успешно загружен.")
                elif software == "Spigot":
                    self._prepare_spigot_jar(java, version, jar_path)

            props_path = server_dir / "server.properties"
            props_lines = []
            has_port = False
            if props_path.is_file():
                with open(props_path, "r", encoding="utf-8") as f:
                    for line in f:
                        if line.startswith("server-port="):
                            props_lines.append(f"server-port={port_num}\n")
                            has_port = True
                        else:
                            props_lines.append(line)
            if not has_port:
                props_lines.append(f"server-port={port_num}\n")
            with open(props_path, "w", encoding="utf-8") as f:
                f.writelines(props_lines)

            eula_path = server_dir / "eula.txt"
            if accept_eula:
                with open(eula_path, "w", encoding="utf-8") as f:
                    f.write("eula=true\n")
                self._append_server_log("[Launcher] EULA принят автоматически (eula=true).")
            elif not eula_path.is_file():
                with open(eula_path, "w", encoding="utf-8") as f:
                    f.write("eula=false\n")
                self._append_server_log("[Launcher] Создан eula.txt (eula=false). Включите автопринятие EULA для запуска.")
                with self._server_lock:
                    self._server_running = False
                return

            cmd = [
                java,
                f"-Xms{ram_clean}",
                f"-Xmx{ram_clean}",
                "-jar",
                str(jar_path),
                "nogui"
            ]

            self._append_server_log(f"[Launcher] Запуск {software} сервера на 127.0.0.1:{port_num} ({ram_clean} RAM)...")

            creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            proc = subprocess.Popen(
                cmd,
                cwd=str(server_dir),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags
            )

            with self._server_lock:
                self._server_process = proc

            for line in proc.stdout:
                self._append_server_log(line)

            proc.wait()
            self._append_server_log(f"[Launcher] Сервер остановлен (код: {proc.returncode}).")

        except Exception as exc:
            traceback.print_exc()
            self._append_server_log(f"[Launcher ERROR] {exc}")
        finally:
            with self._server_lock:
                self._server_running = False
                self._server_process = None

    def stop_local_server(self):
        with self._server_lock:
            proc = self._server_process
        if proc and proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.write("stop\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                proc.wait(timeout=15)
                return {"ok": True, "msg": "Сервер корректно остановлен"}
            except Exception:
                proc.terminate()
                return {"ok": True, "msg": "Процесс сервера завершён принудительно"}
        return {"ok": False, "msg": "Сервер не запущен"}

    def launch(self, username, version, loader_type, server_host="", server_port=""):
        username = (username or "").strip()
        if not username:
            return "Введите игровой никнейм"
        if len(username) > 16 or not username.replace("_", "").isalnum():
            return "Ник должен содержать только латинские буквы, цифры и _ (до 16 символов)"

        if version not in COMPATIBLE_VERSIONS:
            return "Выбрана несовместимая версия игры"

        with self._lock:
            if self._launching:
                return "Игра уже запускается"
            self._launching = True
            self._status = f"Подготовка Minecraft {version} ({loader_type})..."

        threading.Thread(
            target=self._launch_worker,
            args=(username, version, loader_type, (server_host or "").strip(), (server_port or "").strip()),
            daemon=True
        ).start()
        return "STARTED"

    def _launch_worker(self, username, version, loader_type, server_host, server_port):
        global window
        try:
            java = find_java(prefer_console=False)
            if not java:
                raise RuntimeError("Java не найдена. Установи Java 21/25 и перезапусти лаунчер.")

            MINECRAFT_DIR.mkdir(parents=True, exist_ok=True)

            source_pack = RESOURCE_DIR / RESOURCE_PACK_NAME
            target_packs_dir = MINECRAFT_DIR / "resourcepacks"

            if source_pack.is_file():
                target_packs_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_pack, target_packs_dir / RESOURCE_PACK_NAME)

                options_file = MINECRAFT_DIR / "options.txt"
                options_lines = []
                pack_line = f'resourcePacks:["file/{RESOURCE_PACK_NAME}"]\n'

                if options_file.is_file():
                    with open(options_file, "r", encoding="utf-8") as f:
                        for line in f:
                            if not line.startswith("resourcePacks:"):
                                options_lines.append(line)

                options_lines.append(pack_line)
                with open(options_file, "w", encoding="utf-8") as f:
                    f.writelines(options_lines)

            self._set_status(f"Проверка и установка чистого Minecraft {version}...")
            minecraft_launcher_lib.install.install_minecraft_version(version, str(MINECRAFT_DIR))

            target_version_id = version

            if loader_type == "Fabric":
                self._set_status(f"Проверка и установка Fabric для {version}...")
                minecraft_launcher_lib.fabric.install_fabric(version, str(MINECRAFT_DIR))

                versions_dir = MINECRAFT_DIR / "versions"
                if versions_dir.exists():
                    possible = [f.name for f in versions_dir.iterdir() if f.is_dir() and f.name.startswith("fabric-loader-") and version in f.name]
                    if possible:
                        target_version_id = max(possible, key=lambda n: (versions_dir / n).stat().st_mtime)

            elif loader_type == "Forge":
                self._set_status(f"Проверка и установка Forge для {version}...")
                forge_version = minecraft_launcher_lib.forge.get_latest_forge_version(version)
                if not forge_version:
                    raise RuntimeError(f"Forge не найден или еще не выпущен для версии {version}")

                minecraft_launcher_lib.forge.install_forge_version(forge_version, str(MINECRAFT_DIR))

                versions_dir = MINECRAFT_DIR / "versions"
                if versions_dir.exists():
                    possible = [f.name for f in versions_dir.iterdir() if f.is_dir() and "forge" in f.name.lower() and version in f.name]
                    if possible:
                        target_version_id = max(possible, key=lambda n: (versions_dir / n).stat().st_mtime)

            self._set_status("Запуск Minecraft...")

            options = {
                "username": username,
                "uuid": "00000000-0000-0000-0000-000000000000",
                "token": "00000000000000000000000000000000",
                "launcherName": "AetherLauncher",
                "launcherVersion": "2.1",
                "executablePath": java,
            }

            if server_host:
                options["server"] = server_host
                if server_port:
                    options["port"] = str(server_port)

            command = minecraft_launcher_lib.command.get_minecraft_command(
                target_version_id,
                str(MINECRAFT_DIR),
                options
            )

            if window:
                window.minimize()

            process = subprocess.Popen(command, cwd=str(BASE_DIR))
            process.wait()

            if window:
                window.restore()

            self._set_status(f"Minecraft закрыт (код завершения: {process.returncode})", launching=False)

        except Exception as exc:
            traceback.print_exc()
            if window:
                try:
                    window.restore()
                except Exception:
                    pass
            self._set_status(f"Ошибка запуска: {str(exc)}", launching=False)

    def choose_and_install_file(self, element_type):
        global window
        try:
            if element_type == "mod":
                target_dir = MINECRAFT_DIR / "mods"
                file_types = ("Minecraft Mods (*.jar)",)
                expected_extension = ".jar"
            elif element_type == "shader":
                target_dir = MINECRAFT_DIR / "shaderpacks"
                file_types = ("ZIP Archives (*.zip)",)
                expected_extension = ".zip"
            elif element_type == "pack":
                target_dir = MINECRAFT_DIR / "resourcepacks"
                file_types = ("ZIP Archives (*.zip)",)
                expected_extension = ".zip"
            else:
                return "Неизвестный тип файла"

            target_dir.mkdir(parents=True, exist_ok=True)

            if not window:
                return "Окно лаунчера ещё не готово"

            selected = window.create_file_dialog(webview.FileDialog.OPEN, allow_multiple=False, file_types=file_types)
            if not selected:
                return "CANCEL"

            while isinstance(selected, (tuple, list)):
                if not selected:
                    return "CANCEL"
                selected = selected[0]

            if not isinstance(selected, (str, os.PathLike)):
                return "Не удалось получить путь к файлу"

            source = Path(selected)
            if not source.is_file():
                return "Выбранный файл не найден"
            if source.suffix.lower() != expected_extension:
                return "Неподходящее расширение файла"

            destination = target_dir / source.name
            shutil.copy2(source, destination)
            return "OK"
        except Exception as exc:
            traceback.print_exc()
            return f"Ошибка копирования: {str(exc)}"


api = LauncherAPI()
window = None

if __name__ == "__main__":
    if not HTML_FILE.is_file():
        raise FileNotFoundError("Не найден файл интерфейса: " + str(HTML_FILE))

    window = webview.create_window(
        title="Aether Launcher",
        url=HTML_FILE.as_uri(),
        js_api=api,
        width=920,
        height=660,
        min_size=(740, 520),
        resizable=True
    )
    webview.start()
