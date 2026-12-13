from __future__ import annotations

import json
import os
import re
import sublime
import time
import zipfile
from functools import partial
from pathlib import Path
from typing import Any, ClassVar

from LSP.plugin import (
    ClientConfig,
    LspPlugin,
    OnPreStartContext,
    filename_to_uri,
)
from lsp_utils import (
    InstallDirectory,
    download_and_extract,
    download_and_extract_github_asset,
    fetch_latest_github_release_tag,
    http_request,
)

__all__ = ["LemminxPlugin", "plugin_loaded", "plugin_unloaded"]

# Servers that previous releases downloaded directly into the package storage.
LEGACY_SERVER_FILES = (
    "lemminx-linux",
    "lemminx-linux-x86_64",
    "lemminx-osx-aarch_64",
    "lemminx-osx-x86_64",
    "lemminx-win32.exe",
    "lemminx.jar",
)


class BaseServerHandler:
    install_dir_name: ClassVar[str] = ""
    """
    The name of the installation directories within the package storage.
    """

    @classmethod
    def install(cls) -> str:
        """
        Install the server unless installed already and return the path to it.
        """
        version = cls.resolve_server_version()
        install_dir = InstallDirectory(
            LemminxPlugin.plugin_storage_path, cls.install_dir_name, version
        )
        server_dir = install_dir.install(partial(cls.download, version))
        return str(server_dir / cls.server_file_name(version))

    @classmethod
    def resolve_server_version(cls) -> str:
        """
        Return the server version to use, checking for a new release at most once a week.
        """
        requested_version = str(LemminxPlugin.root_settings.get("server_version", "latest"))
        if requested_version != "latest":
            return requested_version
        next_update_check, latest_version = cls.load_metadata()
        if latest_version and int(time.time()) < next_update_check:
            return latest_version
        try:
            latest_version = cls.available_version()
        except Exception:
            if not latest_version:
                raise
            cls.save_metadata(False, latest_version)
            return latest_version
        cls.save_metadata(True, latest_version)
        return latest_version

    @classmethod
    def available_version(cls) -> str:
        """
        Fetch and return available version to upgrade to.
        """
        raise NotImplementedError()

    @classmethod
    def download(cls, version: str, path: Path) -> None:
        """
        Download the given server version into the installation directory.
        """
        raise NotImplementedError()

    @classmethod
    def server_file_name(cls, version: str) -> str:
        """
        Return the name of the language server binary within the installation directory.
        """
        raise NotImplementedError()

    @classmethod
    def configure(cls, configuration: ClientConfig, server_path: str) -> None:
        raise NotImplementedError()

    @classmethod
    def metadata_file(cls) -> str:
        """
        Build and return absolute path to meta data file
        storing the latest language server version and when to check for updates.
        """
        raise NotImplementedError()

    @classmethod
    def load_metadata(cls) -> tuple[int, str]:
        try:
            with open(cls.metadata_file()) as fobj:
                data = json.load(fobj)
                return int(data["timestamp"]), data["version"]
        except (FileNotFoundError, KeyError, TypeError, ValueError):
            return 0, ""

    @classmethod
    def save_metadata(cls, success: bool, version: str) -> None:
        next_run_delay = (7 * 24 * 60 * 60) if success else (6 * 60 * 60)
        os.makedirs(LemminxPlugin.storage_path(), exist_ok=True)
        with open(cls.metadata_file(), "w") as fobj:
            json.dump(
                {
                    "timestamp": int(time.time()) + next_run_delay,
                    "version": version,
                },
                fp=fobj,
            )


class BinaryServerHandler(BaseServerHandler):
    """
    This class describes a binary server handler.

    It installs or upgrades compiled GraalVM LemMinX language server from
    https://github.com/redhat-developer/vscode-xml/releases

    The version to use is specified by `server_version` setting in LSP-lemminx.sublime-settings.
    If set to `latest` updates are checked once a week.

    Every version is installed into its own directory within the package storage.
    """

    install_dir_name = "binary-server"

    @classmethod
    def configure(cls, configuration: ClientConfig, server_path: str) -> None:
        configuration.command = [server_path]
        additional_args = LemminxPlugin.root_settings.get("server_binary_args", [])
        if additional_args:
            configuration.command.extend(additional_args)

    # server specific methods

    @classmethod
    def available_version(cls) -> str:
        return fetch_latest_github_release_tag(cls.repository())

    @classmethod
    def download(cls, version: str, path: Path) -> None:
        download_and_extract_github_asset(
            cls.repository(),
            version,
            f"{cls.asset_base_name(version)}.zip",
            path,
            executables=[cls.server_file_name(version)],
        )

    @classmethod
    def repository(cls) -> str:
        return "redhat-developer/vscode-xml"

    @classmethod
    def asset_base_name(cls, version: str) -> str:
        names = {
            "linux-x64": "lemminx-linux" if version_tuple(version) < version_tuple('0.29.1') else "lemminx-linux-x86_64",
            "osx-arm64": "lemminx-osx-aarch_64",
            "osx-x64": "lemminx-osx-x86_64",
            "windows-x64": "lemminx-win32",
        }
        try:
            return names[f"{sublime.platform()}-{sublime.arch()}"]
        except KeyError:
            raise RuntimeError("Binary server not supported on this platform!")

    @classmethod
    def metadata_file(cls) -> str:
        return os.path.join(LemminxPlugin.storage_path(), "binary_server.json")

    @classmethod
    def server_file_name(cls, version: str) -> str:
        name = cls.asset_base_name(version)
        return f"{name}.exe" if sublime.platform() == "windows" else name

    @classmethod
    def is_supported(cls):
        arch = sublime.arch()
        os = sublime.platform()
        return arch == "x64" or os == "osx" and arch == "arm64"


def version_tuple(value: str) -> tuple[int, int, int]:
    ''' Naive function to compare versions. '''
    if value == 'latest':
        return (999, 0, 0)
    try:
        v = value.split(".")
        return (int(v[0]), int(v[1]), int(v[2]))
    except Exception:
        return (0, 0, 0)


class JavaServerHandler(BaseServerHandler):
    """
    This class describes a Java server handler.

    It installs or upgrades the LemMinX language server uber jar from
    https://repo.eclipse.org/content/repositories/lemminx-releases/org/eclipse/lemminx/org.eclipse.lemminx

    The version to use is specified by `server_version` setting in LSP-lemminx.sublime-settings.
    If set to `latest` updates are checked once a week, by reading the latest version from the
    <release> node of maven-metadata.xml.

    Every version is installed into its own directory within the package storage.
    """

    install_dir_name = "java-server"

    @classmethod
    def configure(cls, configuration: ClientConfig, server_path: str) -> None:
        configuration.command = [
            "java",
            *(LemminxPlugin.root_settings.get("java_vmargs") or []),
            "-jar", server_path
        ]

    # server specific methods

    @classmethod
    def available_version(cls) -> str:
        with http_request(f"{cls.repo_url()}/maven-metadata.xml") as response:
            content = response.read().decode("utf-8")

        match = re.search(
            r"<release>\s*(\d+\.\d+\.\d+)\s*</release>",
            content,
            re.IGNORECASE | re.MULTILINE,
        )
        if not match:
            raise ValueError("Can't determine latest release!")
        return match.group(1)

    @classmethod
    def download(cls, version: str, path: Path) -> None:
        url = f"{cls.repo_url()}/{version}/org.eclipse.lemminx-{version}-uber.jar"
        download_and_extract(url, path, filename=cls.server_file_name(version))

    @classmethod
    def repo_url(cls) -> str:
        return "https://repo.eclipse.org/content/repositories/lemminx-releases/org/eclipse/lemminx/org.eclipse.lemminx"

    @classmethod
    def metadata_file(cls) -> str:
        return os.path.join(LemminxPlugin.storage_path(), "java_server.json")

    @classmethod
    def server_file_name(cls, version: str) -> str:
        return "lemminx.jar"


class LemminxPlugin(LspPlugin):

    file_associations: list[dict[str, str]] = [
        {
            "pattern": "**/*.sublime-snippet",
            "systemId": "$storage_uri/cache/sublime/sublime-snippet.xsd",
        },
        {
            "pattern": "**/*.tmPreferences",
            "systemId": "$storage_uri/cache/sublime/tmPreferences.xsd",
        },
        {
            "pattern": "**/*.hidden-tmPreferences",
            "systemId": "$storage_uri/cache/sublime/tmPreferences.xsd",
        },
        {
            "pattern": "**/*.tmTheme",
            "systemId": "$storage_uri/cache/sublime/tmTheme.xsd",
        },
        {
            "pattern": "**/*.hidden-tmTheme",
            "systemId": "$storage_uri/cache/sublime/tmTheme.xsd",
        },
    ]

    package_name: str = __spec__.parent
    """
    The package name on file system.

    Main purpose is to provide python version agnostic package name for use
    in path sensitive locations, to ensure plugin even works if user installs
    package with different name.
    """

    root_settings: dict[str, Any] = {}
    """
    Root package settings (updated when the server starts).
    """

    _server: type[BinaryServerHandler] | type[JavaServerHandler] | None = None

    # LSP API methods

    @classmethod
    def on_pre_start_async(cls, context: OnPreStartContext) -> None:
        configuration = context.configuration
        cls.root_settings = configuration.root_settings
        server_path = cls.server().install()
        cls.remove_legacy_installation()
        context.variables.update(cls.additional_variables())
        # add hard-coded and dynamic settings (not advertised via schema)
        configuration.settings.set(
            "xml.fileAssociations",
            cls.file_associations + (configuration.settings.get("xml.fileAssociations") or []),
        )
        configuration.settings.set("xml.server.workDir", cls.storage_path())
        configuration.settings.set("xml.telemetry.enabled", False)
        # apply settings to initialization options
        configuration.initialization_options.set("settings.xml", configuration.settings.get("xml"))
        # apply hard coded initialization options
        configuration.initialization_options.set("extendedClientCapabilities", {
            "actionableNotificationSupport": False,
            "openSettingsCommandSupport": False,
            "bindingWizardSupport": False,
            "shouldLanguageServerExitOnShutdown": True,
        })
        # forward request to server provider
        cls.server().configure(configuration, server_path)

    @classmethod
    def remove_legacy_installation(cls) -> None:
        """Remove the servers that previous releases downloaded directly into the package storage."""
        for name in LEGACY_SERVER_FILES:
            try:
                (cls.plugin_storage_path / name).unlink()
            except OSError:
                pass  # Already removed, or still in use (on Windows) and retried on the next start.

    # LemMinX specific methods

    @classmethod
    def server(cls) -> type[BinaryServerHandler] | type[JavaServerHandler]:
        if cls._server is None:
            if cls.root_settings.get("server_binary", True) and BinaryServerHandler.is_supported():
                cls._server = BinaryServerHandler
            else:
                cls._server = JavaServerHandler
        return cls._server

    @classmethod
    def additional_variables(cls) -> dict[str, str]:
        return {
            "package_path": cls.package_path(),
            "storage_path": cls.storage_path(),
            "package_uri": cls.package_uri(),
            "storage_uri": cls.storage_uri(),
        }

    # internal methods

    @classmethod
    def cleanup(cls) -> None:
        try:
            from package_control import events  # type: ignore

            if events.remove(cls.package_name):
                sublime.set_timeout_async(cls.remove_storage_path, 1000)
        except ImportError:
            pass  # Package Control is not required.

    @classmethod
    def remove_storage_path(cls) -> None:
        from shutil import rmtree

        storage_path = cls.storage_path()
        # Enable long path support on on Windows
        # to avoid errors when cleaning up paths with more than 256 chars.
        # see: https://stackoverflow.com/a/14076169/4643765
        # see: https://learn.microsoft.com/en-us/windows/win32/fileio/maximum-file-path-limitation
        if sublime.platform() == "windows":
            storage_path = Rf"\\?\{storage_path}"

        rmtree(storage_path, ignore_errors=True)

    @classmethod
    def package_path(cls) -> str:
        return os.path.join(sublime.packages_path(), cls.package_name)

    @classmethod
    def package_uri(cls) -> str:
        return filename_to_uri(cls.package_path())

    @classmethod
    def storage_path(cls) -> str:
        return str(cls.plugin_storage_path)

    @classmethod
    def storage_uri(cls) -> str:
        return filename_to_uri(cls.storage_path())

    @classmethod
    def install_schemas(cls) -> None:
        """
        Extract scheme files from sublime-package file.

        LemMinX can't read schemas or catalogs from zipped packages.
        """
        dest_path = os.path.join(cls.storage_path(), "cache", "sublime")
        pkg_path = os.path.dirname(__file__)
        if ".sublime-package" in pkg_path:
            with zipfile.ZipFile(file=pkg_path) as pkg:
                for zipinfo in pkg.infolist():
                    if zipinfo.filename.startswith("schemas/"):
                        zipinfo.filename = zipinfo.filename[len("schemas/") :]
                        if zipinfo.filename:
                            pkg.extract(zipinfo, path=dest_path)
        else:
            import shutil

            os.makedirs(dest_path, exist_ok=True)
            src_path = os.path.join(pkg_path, "schemas")
            for f in os.listdir(src_path):
                shutil.copy(os.path.join(src_path, f), dest_path)


def plugin_loaded() -> None:
    try:
        LemminxPlugin.install_schemas()
    except OSError:
        print("LSP-lemminx: Unable to install schemes!")

    LemminxPlugin.register()


def plugin_unloaded() -> None:
    LemminxPlugin.cleanup()
    LemminxPlugin.unregister()
