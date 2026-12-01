"""NAME_FILE: secrets from files, with NAME winning, empty files unset and unreadable files fatal."""
import pytest

from helio.secret_files import SecretFileError, check_secret_files, secret


@pytest.fixture
def env(monkeypatch):
    monkeypatch.delenv("DEMO_SECRET", raising=False)
    monkeypatch.delenv("DEMO_SECRET_FILE", raising=False)
    return monkeypatch


def test_reads_the_file_without_its_trailing_newline(env, tmp_path):
    (tmp_path / "s").write_bytes(b"from-file\r\n")
    env.setenv("DEMO_SECRET_FILE", str(tmp_path / "s"))
    assert secret("DEMO_SECRET") == "from-file"
    (tmp_path / "s").write_text("line\n\n")
    assert secret("DEMO_SECRET") == "line\n"


def test_the_variable_wins_over_the_file(env, tmp_path):
    (tmp_path / "s").write_text("from-file\n")
    env.setenv("DEMO_SECRET_FILE", str(tmp_path / "s"))
    env.setenv("DEMO_SECRET", "from-env")
    assert secret("DEMO_SECRET") == "from-env"
    env.setenv("DEMO_SECRET", "")
    assert secret("DEMO_SECRET") == "from-file"


def test_an_empty_file_counts_as_unset(env, tmp_path):
    (tmp_path / "s").write_text("\n")
    env.setenv("DEMO_SECRET_FILE", str(tmp_path / "s"))
    assert secret("DEMO_SECRET", "fallback") == "fallback"


def test_nothing_set_gives_the_default(env):
    assert secret("DEMO_SECRET") == ""
    check_secret_files(["DEMO_SECRET"])


def test_a_missing_file_stops_loudly(env, tmp_path):
    env.setenv("DEMO_SECRET_FILE", str(tmp_path / "missing"))
    with pytest.raises(SecretFileError, match="DEMO_SECRET_FILE"):
        secret("DEMO_SECRET")
    with pytest.raises(SecretFileError):
        check_secret_files(["DEMO_SECRET"])
    env.setenv("DEMO_SECRET_FILE", str(tmp_path))
    with pytest.raises(SecretFileError):
        secret("DEMO_SECRET")


def test_database_url_reads_files(env, tmp_path, monkeypatch):
    from helio.db import database_url

    for name in ("HELIO_DATABASE_URL", "HELIO_DATABASE_URL_FILE", "PGHOST", "PGPASSWORD", "PGPASSWORD_FILE"):
        monkeypatch.delenv(name, raising=False)
    assert database_url() is None
    (tmp_path / "url").write_text("postgresql://helio@db/helio\n")
    monkeypatch.setenv("HELIO_DATABASE_URL_FILE", str(tmp_path / "url"))
    assert database_url() == "postgresql://helio@db/helio"
    monkeypatch.delenv("HELIO_DATABASE_URL_FILE")
    monkeypatch.setenv("PGHOST", "helio-pg-rw")
    assert database_url() == ""
    (tmp_path / "pw").write_text("s3cret\n")
    monkeypatch.setenv("PGPASSWORD_FILE", str(tmp_path / "pw"))
    assert database_url() == "password=s3cret"
    monkeypatch.setenv("PGPASSWORD", "from-env")
    assert database_url() == ""
