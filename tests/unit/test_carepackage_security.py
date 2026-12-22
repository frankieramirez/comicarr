#  Copyright (C) 2025-2026 Comicarr contributors
#
#  This file is part of Comicarr.
#
#  Comicarr is free software: you can redistribute it and/or modify
#  it under the terms of the GNU General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.

"""Security regression tests for support carepackage redaction."""

import configparser
import zipfile

import pytest

from comicarr.app.config import ini as config_module
from comicarr.app.core import encrypted as encrypted_module
from comicarr.app.core import runtime
from comicarr.app.system import carepackage
from comicarr.app.system.carepackage import carePackage


def test_carepackage_redacts_every_encrypted_config_item(tmp_path, monkeypatch):
    """Carepackages should redact the same secrets config encryption protects."""
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path))
    configured_redactions = carePackage().cleaned_list

    for section, key in config_module.ENCRYPTED_CONFIG_ITEMS.values():
        assert (section, key) in configured_redactions


def test_carepackage_clean_config_and_logs_redact_newer_secrets(tmp_path, monkeypatch):
    """Previously omitted encrypted secrets must not appear in bundles or logs."""
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    data_dir.mkdir()
    log_dir.mkdir()

    config_path = data_dir / "config.ini"
    parser = configparser.ConfigParser()
    parser["Logs"] = {"log_dir": str(log_dir)}
    parser["Git"] = {"git_user": "comicarr", "git_branch": "main", "git_token": "github-secret", "git_path": ""}
    parser["Newznab"] = {"extra_newznabs": ""}
    parser["Torznab"] = {"extra_torznabs": ""}
    parser["SLACK"] = {"slack_webhook_url": "slack-secret"}
    parser["MATTERMOST"] = {"mattermost_webhook_url": "mattermost-secret"}
    parser["MATRIX"] = {"matrix_access_token": "matrix-secret"}
    parser["AI"] = {"ai_api_key": "ai-secret"}
    parser["Database"] = {"database_url": "postgres://user:database-secret@example/db"}
    with open(config_path, "w") as config_file:
        parser.write(config_file)

    runtime_32p_credentials = {
        "user": "24680",
        "auth": "runtime-auth-token",
        "authkey": "runtime-auth-key",
        "passkey": "runtime-pass-key",
    }
    monkeypatch.setattr(runtime.current(), "keys_32p", runtime_32p_credentials)

    log_path = log_dir / "comicarr.log"
    log_path.write_text(
        "slack-secret mattermost-secret matrix-secret ai-secret "
        "github-secret postgres://user:database-secret@example/db\n"
        "uid:24680 / authkey:runtime-auth-key / passkey:runtime-pass-key\n"
        "32P feed auth=runtime-auth-token\n"
    )
    (data_dir / "comicarr.db").write_text("")

    monkeypatch.setattr(runtime.current(), "data_dir", str(data_dir))
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path))

    package = carePackage(maintenance=True)
    package.cleaned_config()
    package.filename = str(log_dir / "ComicarrRunningEnvironment.txt")
    package.panicfile = str(log_dir / "carepackage.zip")
    with open(package.filename, "w") as environment_file:
        environment_file.write("environment\n")

    secrets = (
        "slack-secret",
        "mattermost-secret",
        "matrix-secret",
        "ai-secret",
        "database-secret",
        "github-secret",
        *runtime_32p_credentials.values(),
    )
    expected_redacted_options = (
        ("Git", "git_token"),
        ("SLACK", "slack_webhook_url"),
        ("MATTERMOST", "mattermost_webhook_url"),
        ("MATRIX", "matrix_access_token"),
        ("AI", "ai_api_key"),
        ("Database", "database_url"),
    )

    clean_config_text = (log_dir / "clean_config.ini").read_text()
    for secret in secrets:
        assert secret not in clean_config_text

    clean_parser = configparser.ConfigParser()
    clean_parser.read_string(clean_config_text)
    for section, option in expected_redacted_options:
        assert clean_parser.get(section, option) == "xXX[REMOVED]XXx"

    package.panicbutton()

    with zipfile.ZipFile(log_dir / "carepackage.zip", "r") as bundle:
        redacted_log = bundle.read("comicarr.log").decode("utf-8")
        zip_clean_config = bundle.read("clean_config.ini").decode("utf-8")

    for secret in secrets:
        assert secret not in redacted_log
        assert secret not in zip_clean_config
    assert "-REDACTED-" in redacted_log

    zip_parser = configparser.ConfigParser()
    zip_parser.read_string(zip_clean_config)
    for section, option in expected_redacted_options:
        assert zip_parser.get(section, option) == "xXX[REMOVED]XXx"


def test_carepackage_redacts_fernet_provider_extras_without_runtime_config(tmp_path, monkeypatch):
    """Maintenance bundles decrypt 6/7-field provider keys using explicit authority."""
    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    secure_dir = data_dir / ".secure"
    data_dir.mkdir()
    log_dir.mkdir()
    secure_dir.mkdir()
    monkeypatch.setattr(encrypted_module, "_fernet_instance", None)

    newznab_secret = "newznab-provider-secret"
    torznab_secret = "torznab-provider-secret"
    newznab_token = encrypted_module.Encryptor(newznab_secret, secure_dir=str(secure_dir)).encrypt_it()["password"]
    torznab_token = encrypted_module.Encryptor(torznab_secret, secure_dir=str(secure_dir)).encrypt_it()["password"]

    parser = configparser.ConfigParser()
    parser["General"] = {"config_version": "15", "secure_dir": "None"}
    parser["Logs"] = {"log_dir": str(log_dir)}
    parser["Git"] = {"git_user": "comicarr", "git_branch": "main", "git_token": "", "git_path": ""}
    parser["Newznab"] = {
        "extra_newznabs": ", ".join(["Newz", "https://newz.test", "1", newznab_token, "5030", "1", "101"])
    }
    parser["Torznab"] = {"extra_torznabs": ", ".join(["Torz", "https://torz.test", "1", torznab_token, "5070", "1"])}
    config_path = data_dir / "config.ini"
    with open(config_path, "w") as config_file:
        parser.write(config_file)

    bearer_secret = "diagnostic-bearer-secret"
    basic_secret = "diagnostic-basic-secret"
    token_secret = "diagnostic-token-secret"
    query_secret = "diagnostic-query-secret"
    (log_dir / "comicarr.log").write_text(
        "%s %s\n" % (newznab_secret, torznab_secret)
        + "provider_list: {'newznab_info': ('Newz', 'https://newz.test', '1', '%s')}\n" % newznab_secret
        + "Authorization: Bearer %s\n" % bearer_secret
        + "Authorization: Basic %s\n" % basic_secret
        + "{'Authorization': 'Token %s'}\n" % token_secret
        + "https://torz.test/api?apikey=%s\n" % query_secret
    )
    (data_dir / "comicarr.db").write_text("")

    monkeypatch.setattr(runtime.current(), "config", None)
    monkeypatch.setattr(runtime.current(), "data_dir", str(data_dir))
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "keys_32p", {})

    package = carePackage(maintenance=True)
    package.cleaned_config()
    clean_config = (log_dir / "clean_config.ini").read_text()
    package.filename = str(log_dir / "ComicarrRunningEnvironment.txt")
    package.panicfile = str(log_dir / "carepackage.zip")
    with open(package.filename, "w") as environment_file:
        environment_file.write("environment\n")
    package.panicbutton()

    with zipfile.ZipFile(package.panicfile, "r") as bundle:
        redacted_log = bundle.read("comicarr.log").decode("utf-8")
        zipped_config = bundle.read("clean_config.ini").decode("utf-8")

    for secret in (
        newznab_secret,
        torznab_secret,
        newznab_token,
        torznab_token,
        bearer_secret,
        basic_secret,
        token_secret,
        query_secret,
    ):
        assert secret not in clean_config
        assert secret not in zipped_config
        assert secret not in redacted_log
    assert "REDACTED" in redacted_log.upper()


def test_carepackage_missing_provider_key_redacts_without_creating_replacement(tmp_path, monkeypatch):
    """Reading diagnostics is side-effect free when Fernet authority is missing."""
    from cryptography.fernet import Fernet

    data_dir = tmp_path / "data"
    log_dir = tmp_path / "logs"
    secure_dir = data_dir / ".secure"
    data_dir.mkdir()
    log_dir.mkdir()
    secure_dir.mkdir()
    token = Fernet(Fernet.generate_key()).encrypt(b"unrecoverable-secret").decode()
    parser = configparser.ConfigParser()
    parser["General"] = {"config_version": "15", "secure_dir": str(secure_dir)}
    parser["Logs"] = {"log_dir": str(log_dir)}
    parser["Git"] = {"git_user": "comicarr", "git_branch": "main", "git_token": "", "git_path": ""}
    parser["Newznab"] = {"extra_newznabs": ", ".join(["Newz", "https://newz.test", "1", token, "5030", "1", "101"])}
    parser["Torznab"] = {"extra_torznabs": ""}
    with open(data_dir / "config.ini", "w") as config_file:
        parser.write(config_file)

    monkeypatch.setattr(encrypted_module, "_fernet_instance", None)
    monkeypatch.setattr(encrypted_module, "_fernet_secure_dir", None)
    monkeypatch.setattr(runtime.current(), "config", None)
    monkeypatch.setattr(runtime.current(), "data_dir", str(data_dir))
    monkeypatch.setattr(runtime.current(), "prog_dir", str(tmp_path))
    monkeypatch.setattr(runtime.current(), "keys_32p", {})

    package = carePackage(maintenance=True)
    package.cleaned_config()

    assert token not in (log_dir / "clean_config.ini").read_text()
    assert not (secure_dir / "master.key").exists()


def test_encrypt_items_handles_git_token_auth_tuple(tmp_path, monkeypatch):
    """configure() rewrites GIT_TOKEN to a requests auth tuple before encrypt_items.

    encrypt_items must encrypt the string token without AttributeError on .startswith.
    """
    secure_dir = tmp_path / "secure"
    secure_dir.mkdir()
    config_path = tmp_path / "config.ini"
    config_path.write_text("")

    # Reset Fernet cache so master.key is loaded from this test's SECURE_DIR.
    monkeypatch.setattr(encrypted_module, "_fernet_instance", None)

    cfg = config_module.Config(str(config_path))
    for attr_name in config_module.ENCRYPTED_CONFIG_ITEMS:
        setattr(cfg, attr_name, None)
    cfg.GIT_TOKEN = ("ghp_test_token_value", "x-oauth-basic")
    cfg.SECURE_DIR = str(secure_dir)
    cfg.WRITE_THE_CONFIG = False

    monkeypatch.setattr(runtime.current(), "config", cfg)
    monkeypatch.setattr(runtime.current(), "data_dir", str(tmp_path))

    parser = config_module.config
    if not parser.has_section("Git"):
        parser.add_section("Git")

    # Must not raise; must Fernet-encrypt the string token into the parser.
    cfg.encrypt_items(mode="encrypt", updateconfig=True)

    encrypted_token = parser.get("Git", "git_token")
    assert encrypted_token.startswith("gAAAAA")
    assert "ghp_test_token_value" not in encrypted_token
    # Runtime auth tuple shape is unchanged (encrypt writes the parser only).
    assert cfg.GIT_TOKEN == ("ghp_test_token_value", "x-oauth-basic")


@pytest.mark.parametrize(
    "name",
    ["COMICARR_DATABASE_URL", "DATABASE_URL", "PG_DSN", "DISCORD_WEBHOOK", "PROXY_URL", "BASIC_AUTH", "SSH_AUTH_SOCK"],
)
def test_environment_section_skips_secret_names(name):
    assert carepackage._is_secret_env_name(name)


@pytest.mark.parametrize("name", ["PATH", "HOME", "TZ", "PUID", "LANG"])
def test_environment_section_keeps_ordinary_names(name):
    assert not carepackage._is_secret_env_name(name)
