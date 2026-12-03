"""Tests of the user configuration, the environment registry, the builtin
recipe source, migration of old projects and offline bundles."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from rebox import __version__
from rebox.cli import main
from rebox.config import ConfigError, UserConfig, load_env
from rebox.init import init_config, migrate_project
from rebox.recipes import BUILTIN_RECIPES, BuiltinSource, read_locked


def latest(name: str) -> str:
    """Newest version of a builtin recipe (tests must not hardcode it)."""
    return f"builtin:{name}@{BuiltinSource('builtin').versions(name)[0]}"


@pytest.fixture()
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UserConfig:
    """An empty user configuration in tmp_path/config; the current directory is tmp_path/work."""
    monkeypatch.setenv("REBOX_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("REBOX_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr("rebox.export.apptainer_version", lambda: "test")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return UserConfig.default()


def add_env(directory: Path, recipes: str = "[]") -> Path:
    directory.mkdir(parents=True)
    (directory / "rebox.toml").write_text(f"[build]\nrecipes = {recipes}\n")
    return directory


def test_default_location_follows_xdg(monkeypatch, tmp_path):
    monkeypatch.delenv("REBOX_CONFIG_DIR", raising=False)
    monkeypatch.delenv("REBOX_CACHE_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    config = UserConfig.default()
    assert config.defaults_file == tmp_path / "xdg-config" / "rebox" / "defaults.toml"
    assert config.sources_cache == tmp_path / "xdg-cache" / "rebox" / "sources"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert UserConfig.default().dir == tmp_path / "home" / ".config" / "rebox"


def test_config_is_created_on_first_use(config, capsys):
    assert not config.exists()
    assert main(["list"]) == 0
    captured = capsys.readouterr()
    assert config.defaults_file.is_file() and (config.recipes_dir / "source.toml").is_file()
    assert "first use of rebox" in captured.err
    assert f"Builtin recipes: {BUILTIN_RECIPES}" in captured.out
    assert f"Local recipes:   {config.recipes_dir}" in captured.out

    with pytest.raises(ConfigError, match="already exists"):
        init_config(config)
    assert main(["init", "--force"]) == 0
    assert config.defaults_file.with_name("defaults.toml.bak").is_file()


def test_new_environment_anywhere(config, tmp_path, capsys):
    assert main(["new", "here"]) == 0  # default: ./NAME
    assert main(["new", "there", "nodejs", "--path", str(tmp_path / "elsewhere" / "x")]) == 0
    assert config.environments() == {"here": tmp_path / "work" / "here",
                                     "there": tmp_path / "elsewhere" / "x"}
    env = load_env(config, "there", check_binds=False)
    assert env.dir == tmp_path / "elsewhere" / "x"
    assert [r.ref for r in env.recipes] == [latest("base"), latest("pixi"), latest("nodejs")]
    # Also found from its directory, under its registered name
    assert load_env(config, tmp_path / "elsewhere" / "x", resolve_recipes=False).name == "there"
    assert load_env(config, "../elsewhere/x", resolve_recipes=False).name == "there"

    assert main(["new", "here"]) == 2  # name already registered
    assert "already registered" in capsys.readouterr().err
    assert main(["list"]) == 0
    out = capsys.readouterr().out
    assert "here " in out and str(tmp_path / "elsewhere" / "x") in out

    with pytest.raises(ConfigError, match="Unknown environment 'nope'"):
        load_env(config, "nope")


def test_register_and_unregister(config, tmp_path, capsys):
    init_config(config)
    directory = add_env(tmp_path / "some" / "env")
    assert main(["register", str(directory)]) == 0
    assert config.environments() == {"env": directory}
    assert main(["register", str(directory), "--name", "renamed"]) == 0
    assert config.environments() == {"renamed": directory}
    other = add_env(tmp_path / "other" / "env")
    assert main(["register", str(other), "--name", "renamed"]) == 2
    assert main(["unregister", "renamed"]) == 0
    assert config.environments() == {} and directory.is_dir()
    assert main(["register", str(tmp_path)]) == 2
    assert "rebox.toml is missing" in capsys.readouterr().err

    shutil_dir = add_env(tmp_path / "gone")
    config.register("gone", shutil_dir)
    (shutil_dir / "rebox.toml").unlink()
    assert main(["list"]) == 0
    assert "[missing]" in capsys.readouterr().out


def test_examples(config, tmp_path):
    assert main(["init", "--examples"]) == 0
    examples = tmp_path / "work" / "rebox-examples"
    for path in ("malware-lab/rebox.toml", "vscode/workspace/pixi.toml"):
        assert (examples / path).is_file(), path
    assert set(config.environments()) == {"ai-agent", "malware-lab", "vscode"}
    env = load_env(config, "malware-lab", check_binds=False)
    assert [r.ref for r in env.recipes][:2] == [latest("base"), latest("pixi")]
    assert main(["init", "--examples"]) == 0  # config exists: only the examples are (re)considered


def test_local_recipes_override_builtin(config, tmp_path):
    init_config(config)
    custom = config.recipes_dir / "pixi" / "9.0.0.toml"
    custom.parent.mkdir()
    custom.write_text('requires = ["base"]\npost = "echo my pixi"\n')
    env = load_env(config, add_env(tmp_path / "e"))
    assert [r.ref for r in env.recipes] == [latest("base"), "local:pixi@9.0.0"]


def test_env_source_paths_are_relative_to_the_env(config, tmp_path):
    init_config(config)
    directory = add_env(tmp_path / "e", '["mine:tool"]')
    (directory / "rebox.toml").write_text('[sources.mine]\npath = "my-recipes"\n'
                                          + (directory / "rebox.toml").read_text())
    (directory / "my-recipes" / "tool").mkdir(parents=True)
    (directory / "my-recipes" / "tool" / "1.0.toml").write_text('post = "true"\n')
    env = load_env(config, directory)
    assert env.sources["mine"].root == directory / "my-recipes"
    assert env.sources["local"].root == config.recipes_dir


def test_builtin_lock_entry(config, tmp_path):
    init_config(config)
    from rebox.export import write_lock
    env = load_env(config, add_env(tmp_path / "e"))
    write_lock(env)
    assert env.lock_file == tmp_path / "e" / "rebox.lock.toml"
    text = env.lock_file.read_text()
    assert 'source_type = "builtin"' in text and f'rebox_version = "{__version__}"' in text
    assert set(read_locked(env.lock_file)) == {("builtin", "base"), ("builtin", "pixi")}


def test_old_layouts_are_reported(config, tmp_path, monkeypatch):
    init_config(config)
    old = tmp_path / "old-env"
    old.mkdir()
    (old / "sandbox.toml").write_text("")
    with pytest.raises(ConfigError, match="sandbox.toml to rebox.toml"):
        from rebox.config import merged_config
        merged_config(config, old)
    (tmp_path / "work" / "rebox-defaults.toml").write_text("")
    with pytest.raises(ConfigError, match="rebox migrate"):
        load_env(config, "myenv")


def test_migrate_old_project(config, tmp_path, capsys):
    project = tmp_path / "proj"
    (project / "recipes" / "tool").mkdir(parents=True)
    (project / "rebox-defaults.toml").write_text(
        '[sources.local]\npath = "recipes"\n[sources.builtin]\nbuiltin = true\n'
        '[build]\nbase_image = "docker://debian:12-slim"\ndefault_recipes = ["base"]\n')
    (project / "recipes" / "tool" / "1.0.0.toml").write_text('post = "echo tool"\n')
    add_env(project / "envs" / "a", '["tool"]')
    add_env(project / "envs" / "b")
    assert main(["migrate", str(project)]) == 0
    assert "defaults imported" in capsys.readouterr().out
    assert config.environments() == {"a": project / "envs" / "a", "b": project / "envs" / "b"}
    assert (config.recipes_dir / "tool" / "1.0.0.toml").is_file()
    env = load_env(config, "a")
    assert [r.ref for r in env.recipes] == [latest("base"), "local:tool@1.0.0"]

    # A second migration changes nothing; a conflicting recipe is reported
    (project / "recipes" / "tool" / "1.0.0.toml").write_text('post = "echo other"\n')
    notes = migrate_project(config, project)
    assert any("defaults NOT imported" in n for n in notes)
    assert any("differs" in n for n in notes)


def test_pack_and_unpack(config, tmp_path, capsys):
    init_config(config)
    config.register("e", add_env(tmp_path / "e"))
    env = load_env(config, "e")
    env.image.parent.mkdir(parents=True)
    env.image.write_bytes(b"fake image")
    (env.workspace / "pixi.toml").parent.mkdir(parents=True)
    (env.workspace / "pixi.toml").write_text("[workspace]\n")
    (env.workspace / ".pixi" / "envs" / "default").mkdir(parents=True)
    (env.home_dir / "secret").parent.mkdir(parents=True)
    (env.home_dir / "secret").write_text("token")

    from rebox.export import pack_env, unpack_bundle
    bundle = pack_env(env, tmp_path / "e-bundle.tar")
    names = tarfile.open(bundle).getnames()
    assert "e-bundle/rebox-bundle.toml" in names
    assert "e-bundle/rebox.toml" in names
    assert "e-bundle/.state/image.sif" in names
    assert "e-bundle/workspace/.pixi/envs/default" in names
    assert not any("secret" in n for n in names)  # home left out by default

    assert main(["unpack", str(bundle), str(tmp_path / "deployed"), "--name", "e2"]) == 0
    assert "rebox shell e2" in capsys.readouterr().out
    assert config.environments()["e2"] == tmp_path / "deployed"
    unpacked = load_env(config, "e2")
    assert unpacked.image.read_bytes() == b"fake image"
    assert [r.ref for r in unpacked.recipes] == [r.ref for r in env.recipes]
    assert not any(s.kind == "local" and s.root == config.recipes_dir for s in unpacked.sources.values())

    with pytest.raises(ConfigError, match="not empty"):
        unpack_bundle(bundle, tmp_path / "deployed")
    # Name already taken: unpacked but not registered
    assert main(["unpack", str(bundle), str(tmp_path / "deployed2")]) == 0
    assert "not registered" in capsys.readouterr().err


def _tar(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_unpack_old_format_bundle(config, tmp_path):
    import hashlib
    init_config(config)
    image = b"old image"
    bundle = _tar(tmp_path / "old.tar", {
        "b/rebox-bundle.toml": (f'format = 1\nenvironment = "e"\n'
                                f'image_sha256 = "{hashlib.sha256(image).hexdigest()}"\n').encode(),
        "b/rebox-defaults.toml": b"",
        "b/recipes/builtin/base/1.0.0.toml": b'post = "true"\n',
        "b/envs/e/rebox.toml": (b'inherit_defaults = false\n[sources.builtin]\npath = "recipes/builtin"\n'
                                b'[build]\nbase_image = "docker://debian:12"\nrecipes = ["base"]\n'),
        "b/envs/e/.state/image.sif": image,
    })
    assert main(["unpack", str(bundle), str(tmp_path / "out")]) == 0
    env = load_env(config, "e")
    assert env.dir == tmp_path / "out" and env.image.read_bytes() == image
    assert [r.ref for r in env.recipes] == ["builtin:base@1.0.0"]


def test_unpack_rejects_corrupted_or_foreign_archives(tmp_path):
    from rebox.export import unpack_bundle
    foreign = _tar(tmp_path / "foreign.tar", {"x/readme.txt": b"hello"})
    with pytest.raises(ConfigError, match="not a rebox bundle"):
        unpack_bundle(foreign, tmp_path / "out")

    bad = _tar(tmp_path / "bad.tar", {
        "b/rebox-bundle.toml": b'format = 2\nenvironment = "e"\nimage_sha256 = "0"\n',
        "b/.state/image.sif": b"tampered",
    })
    with pytest.raises(ConfigError, match="corrupted"):
        unpack_bundle(bad, tmp_path / "out2")
    assert not (tmp_path / "out2").exists()

    evil = _tar(tmp_path / "evil.tar", {
        "b/rebox-bundle.toml": b'format = 1\nenvironment = "../../x"\nimage_sha256 = "0"\n',
    })
    with pytest.raises(ConfigError, match="Invalid environment name"):
        unpack_bundle(evil, tmp_path / "out3")
