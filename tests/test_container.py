"""Tests of the prompt, `rebox remove` and `rebox container` (no Apptainer needed)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from rebox import container as ct
from rebox import run as run_mod
from rebox.cli import main
from rebox.config import ConfigError, UserConfig, load_env
from rebox.init import check_deletable, init_config


@pytest.fixture()
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UserConfig:
    monkeypatch.setenv("REBOX_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("REBOX_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(run_mod, "apptainer_bin", lambda: "apptainer")
    monkeypatch.setattr(run_mod, "user_systemd_available", lambda: False)
    monkeypatch.setattr("rebox.export.apptainer_version", lambda: "test")
    monkeypatch.chdir(tmp_path)
    config = UserConfig.default()
    init_config(config, display=False, gpu=False)
    return config


def new_env(config: UserConfig, name: str = "demo", extra: str = "") -> Path:
    assert main(["new", name]) == 0
    directory = config.environments()[name]
    if extra:
        path = directory / "rebox.toml"
        path.write_text(extra + "\n" + path.read_text())
    return directory


# --------------------------------------------------------------------------- #
# Prompt
# --------------------------------------------------------------------------- #

def test_prompt_shows_the_environment_name(config):
    new_env(config)
    env = load_env(config, "demo")
    assert env.prompt == r"(demo) \w\$ "
    argv = run_mod.build_command(env, ["bash"]).argv
    assert r"PS1=(demo) \w\$ " in argv
    assert r"PROMPT_COMMAND=PS1='(demo) \w\$ '; unset PROMPT_COMMAND" in argv
    assert run_mod.shell_argv(env)[-2:] == ["--change-ps1", "false"]


def test_prompt_from_defaults_and_environment(config):
    config.defaults_file.write_text(config.defaults_file.read_text().replace(
        r"prompt = '({name}) \w\$ '", "prompt = '{name}> '"))
    new_env(config, "a")
    new_env(config, "b", "prompt = '[b-env:{name}] $ '")
    assert load_env(config, "a").prompt == "a> "
    assert load_env(config, "b").prompt == "[b-env:b] $ "
    from rebox.export import resolved_sandbox_toml
    assert resolved_sandbox_toml(load_env(config, "b"))["prompt"] == "[b-env:{name}] $ "


def test_invalid_prompt(config):
    new_env(config, "x", "prompt = 3")
    with pytest.raises(ConfigError, match="prompt must be a string"):
        load_env(config, "x")


# --------------------------------------------------------------------------- #
# remove
# --------------------------------------------------------------------------- #

def test_remove_keeps_files_by_default(config, capsys):
    directory = new_env(config)
    assert main(["remove", "demo"]) == 0
    assert config.environments() == {} and (directory / "rebox.toml").is_file()
    assert main(["register", str(directory)]) == 0
    assert main(["unregister", "demo"]) == 0  # old name still works
    assert main(["remove", "demo"]) == 2
    assert "No environment named 'demo'" in capsys.readouterr().err


def test_remove_and_delete(config, monkeypatch, capsys):
    directory = new_env(config)
    readonly = directory / ".state" / "home" / "cache" / "ro"
    readonly.mkdir(parents=True)
    (readonly / "f").write_text("x")
    readonly.chmod(0o500)

    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # not a terminal
    assert main(["remove", "demo", "--delete"]) == 2
    assert "add --yes" in capsys.readouterr().err
    assert directory.is_dir() and "demo" in config.environments()

    assert main(["rm", "demo", "--delete", "--yes"]) == 0
    assert not directory.exists() and config.environments() == {}


def test_delete_refuses_dangerous_directories(config, tmp_path):
    with pytest.raises(ConfigError, match="Refusing"):
        check_deletable(config, Path.home())
    (tmp_path / "plain").mkdir()
    with pytest.raises(ConfigError, match="no rebox.toml"):
        check_deletable(config, tmp_path / "plain")
    outer = new_env(config, "outer")
    inner = outer / "inner"
    inner.mkdir()
    (inner / "rebox.toml").write_text("")
    config.register("inner", inner)
    with pytest.raises(ConfigError, match="contains other environments"):
        check_deletable(config, outer)


# --------------------------------------------------------------------------- #
# container
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("fmt,output,expected", [
    (None, "x.sif", "sif"), (None, "x.tar", "docker-archive"), (None, "x.oci.tar", "oci-archive"),
    ("pcocc", "x", "docker-archive"), ("apptainer", "x", "sif"), ("podman", "x.tar", "oci-archive"),
])
def test_formats(fmt, output, expected):
    assert ct.normalize_format(fmt, Path(output)) == expected


def test_bad_format():
    with pytest.raises(ConfigError, match="Cannot guess"):
        ct.normalize_format(None, Path("x.img"))
    with pytest.raises(ConfigError, match="Unknown container format"):
        ct.normalize_format("vmdk", Path("x"))


@pytest.mark.parametrize("target,expected,registry", [
    ("ghcr.io/me/env:1", ("docker", "ghcr.io/me/env:1"), "ghcr.io"),
    ("docker://quay.io/me/env", ("docker", "quay.io/me/env"), "quay.io"),
    ("me/env:latest", ("docker", "me/env:latest"), "docker.io"),
    ("codeberg.org/me/env:2", ("docker", "codeberg.org/me/env:2"), "codeberg.org"),
    ("localhost:5000/env", ("docker", "localhost:5000/env"), "localhost:5000"),
    ("oras://registry.gitlab.com/g/p/env:1", ("oras", "registry.gitlab.com/g/p/env:1"), "registry.gitlab.com"),
])
def test_push_targets(target, expected, registry):
    assert ct.parse_push_target(target) == expected
    assert ct.registry_of(expected[1]) == registry


def test_bad_push_target():
    with pytest.raises(ConfigError, match="Unsupported push target"):
        ct.parse_push_target("s3://bucket/x")


def fake_rootfs(rootfs: Path) -> None:
    (rootfs / "usr" / "bin").mkdir(parents=True)
    (rootfs / "usr" / "bin" / "tool").write_text("#!/bin/sh\n")
    (rootfs / "usr" / "bin" / "tool").chmod(0o755)
    (rootfs / "usr" / "bin" / "hard").hardlink_to(rootfs / "usr" / "bin" / "tool")
    (rootfs / "etc").mkdir()
    (rootfs / "etc" / "link").symlink_to("../usr/bin/tool")
    env_dir = rootfs / ".singularity.d" / "env"
    env_dir.mkdir(parents=True)
    (env_dir / "10-docker2singularity.sh").write_text(
        '#!/bin/sh\nexport PATH="${PATH:-/usr/bin:/bin}"\nexport LANG="C.UTF-8"\n')
    (env_dir / "90-environment.sh").write_text(
        '#!/bin/sh\n    export HOME=/home/sandbox\n    export TOOL_HOME="/opt/tool"\n'
        '    export PATH="/opt/tool/bin:$PATH"\n    export LITERAL=\'$PATH\'\n'
        '    export ESCAPED="a\\$b"\n')
    (env_dir / "99-base.sh").write_text('export PS1="Apptainer> "\n')
    (rootfs / ".singularity.d" / "runscript").write_text("#!/bin/sh\n")
    (rootfs / "environment").symlink_to(".singularity.d/env/90-environment.sh")
    (rootfs / "rebox").mkdir()


def test_container_environment(config, tmp_path):
    new_env(config)
    env = load_env(config, "demo")
    fake_rootfs(tmp_path / "rootfs")
    variables = ct.container_environment(env, tmp_path / "rootfs")
    assert variables["PATH"] == f"/opt/tool/bin:{ct.DEFAULT_PATH}"
    assert variables["LANG"] == "C.UTF-8" and variables["TOOL_HOME"] == "/opt/tool"
    assert variables["LITERAL"] == "$PATH" and variables["ESCAPED"] == "a$b"
    assert variables["HOME"] == "/home/sandbox" and variables["REBOX_NAME"] == "demo"
    assert variables["PS1"] == r"(demo) \w\$ "


def test_oci_layout(tmp_path):
    rootfs = tmp_path / "rootfs"
    fake_rootfs(rootfs)
    image = ct.write_oci_layout(rootfs, tmp_path / "oci", environment={"A": "1"},
                                command=["bash"], labels={"l": "v"}, tag="1.0")
    blobs = image.layout / "blobs" / "sha256"
    for blob in blobs.iterdir():  # every blob is stored under its digest
        assert hashlib.sha256(blob.read_bytes()).hexdigest() == blob.name
    index = json.loads((image.layout / "index.json").read_text())
    entry = index["manifests"][0]
    assert entry["annotations"]["org.opencontainers.image.ref.name"] == "1.0"
    manifest = json.loads((blobs / entry["digest"][7:]).read_text())
    config = json.loads((blobs / manifest["config"]["digest"][7:]).read_text())
    assert config["config"]["Env"] == ["A=1"] and config["config"]["Cmd"] == ["bash"]
    assert config["config"]["WorkingDir"] == "/rebox"
    layer = (blobs / manifest["layers"][0]["digest"][7:]).read_bytes()
    raw = gzip.decompress(layer)
    assert config["rootfs"]["diff_ids"] == [f"sha256:{hashlib.sha256(raw).hexdigest()}"]
    with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert not any(n.startswith(".singularity.d") or n == "environment" for n in members)
    assert members["usr/bin/hard"].mode & 0o777 == 0o755  # first in sorted order
    assert members["usr/bin/tool"].islnk() and members["usr/bin/tool"].linkname == "usr/bin/hard"
    assert members["etc/link"].issym()
    assert {(m.uid, m.gid) for m in members.values()} == {(0, 0)}
    assert "rebox" in members


@pytest.fixture()
def recorded(config, monkeypatch, tmp_path):
    """Run `rebox container` with fake external tools; return the commands run."""
    directory = new_env(config)
    env = load_env(config, "demo")
    env.image.parent.mkdir(parents=True, exist_ok=True)
    env.image.write_bytes(b"sif")
    (directory / "workspace" / ".pixi" / "envs" / "default" / "conda-meta").mkdir(parents=True)
    (directory / ".state" / "home").mkdir()
    (directory / ".state" / "home" / "secret").write_text("token")
    commands: list[list[str]] = []
    monkeypatch.setattr(ct, "extract_sif", lambda image, rootfs: fake_rootfs(rootfs))
    monkeypatch.setattr(ct, "tool", lambda name: name)
    monkeypatch.setattr(ct, "apptainer_bin", lambda: "apptainer")

    def run_cmd(cmd, **kwargs):
        commands.append(cmd)
        if cmd[:4] == ["apptainer", "--quiet", "build", "--force"]:
            rootfs = Path(cmd[5])
            assert (rootfs / "rebox" / ".pixi" / "envs").is_dir()
            assert (rootfs / "opt" / "rebox" / "rebox.toml").is_file()
            script = (rootfs / ct.ENV_SCRIPT).read_text()
            assert "PS1=" in script
            assert 'export PATH="/rebox/.pixi/envs/default/bin:$PATH"' in script
            assert "export CONDA_PREFIX=/rebox/.pixi/envs/default" in script
            environment = (rootfs / ".singularity.d" / "env" / "90-environment.sh").read_text()
            assert "if [ -w /home/sandbox ]; then export HOME=/home/sandbox; fi" in environment
            assert "--rcfile /opt/rebox/bashrc" in (rootfs / ".singularity.d" / "runscript").read_text()
            bashrc = (rootfs / "opt" / "rebox" / "bashrc").read_text()
            assert "etc/conda/activate.d/*.sh" in bashrc and "PS1='(demo) \\w\\$ '" in bashrc
            Path(cmd[4]).write_bytes(b"new sif")
    monkeypatch.setattr(ct, "run_cmd", run_cmd)
    return commands


def test_container_sif_and_oci_archive(recorded, tmp_path, capsys):
    assert main(["container", "demo", "-o", "out/demo.sif"]) == 0
    assert (tmp_path / "out" / "demo.sif").read_bytes() == b"new sif"
    assert "pcocc-rs image import sif:demo.sif" in capsys.readouterr().out
    assert main(["container", "demo", "-o", "out/demo.oci.tar", "--tag", "2.0"]) == 0
    with tarfile.open(tmp_path / "out" / "demo.oci.tar") as tar:
        names = tar.getnames()
        index = json.loads(tar.extractfile("index.json").read())
    assert "oci-layout" in names
    assert index["manifests"][0]["annotations"]["org.opencontainers.image.ref.name"] == "2.0"
    assert not [p for p in (tmp_path / "out").iterdir() if p.name.startswith(".rebox-container")]


def test_container_docker_archive_and_push(recorded, tmp_path, capsys):
    assert main(["container", "demo", "-o", "demo.tar", "--format", "pcocc",
                 "--push", "ghcr.io/me/demo:1.2", "--authfile", "auth.json"]) == 0
    archive, push = recorded
    assert archive[:3] == ["skopeo", "--insecure-policy", "copy"]
    assert archive[3].startswith("oci:") and archive[3].endswith(":1.2")
    assert archive[4] == f"docker-archive:{tmp_path / 'demo.tar'}:rebox-demo:1.2"
    assert push[:5] == ["skopeo", "--insecure-policy", "copy", "--dest-authfile", "auth.json"]
    assert push[-1] == "docker://ghcr.io/me/demo:1.2"
    out = capsys.readouterr().out
    assert "docker-archive:demo.tar" in out and "Pushed to ghcr.io/me/demo:1.2 (GitHub)" in out


def test_container_oras_push(recorded):
    assert main(["container", "demo", "--push", "oras://codeberg.org/me/demo:1"]) == 0
    build, push = recorded
    assert build[3] == "--force" and build[4].endswith("demo.sif")
    assert push == ["apptainer", "push", build[4], "oras://codeberg.org/me/demo:1"]


def test_container_needs_a_target_and_an_image(config, recorded):
    assert main(["container", "demo"]) == 2
    load_env(config, "demo").image.unlink()
    with pytest.raises(ConfigError, match="not built"):
        ct.assemble_rootfs(load_env(config, "demo"), Path("/nonexistent"))


def test_home_is_included_on_request(config, recorded, monkeypatch, tmp_path):
    seen = []
    original = ct.write_oci_layout

    def spy(rootfs, layout, **kwargs):
        seen.append((rootfs / "home" / "sandbox" / "secret").is_file())
        env = dict(kwargs["environment"])
        assert env["PATH"].startswith("/rebox/.pixi/envs/default/bin:/opt/tool/bin:")
        assert env["CONDA_PREFIX"] == "/rebox/.pixi/envs/default" and env["PIXI_PROJECT_NAME"] == "demo"
        assert env["HOME"] == "/home/sandbox"
        assert kwargs["command"] == ["/bin/bash", "--rcfile", "/opt/rebox/bashrc", "-i"]
        return original(rootfs, layout, **kwargs)
    monkeypatch.setattr(ct, "write_oci_layout", spy)
    assert main(["container", "demo", "-o", "a.oci.tar"]) == 0
    assert main(["container", "demo", "-o", "b.oci.tar", "--include-home"]) == 0
    assert seen == [False, True]


def test_sif_partition_offset(monkeypatch):
    listing = ("ID   |GROUP   |LINK    |SIF POSITION (start-end)  |TYPE\n"
               "1    |1       |NONE    |32176-32327               |Def.FILE\n"
               "4    |1       |NONE    |36864-28344320            |FS (Squashfs/*System/amd64)\n")

    class Result:
        stdout = listing
    monkeypatch.setattr(ct, "apptainer_bin", lambda: "apptainer")
    monkeypatch.setattr(ct.subprocess, "run", lambda *a, **k: Result())
    assert ct.sif_system_partition(Path("x.sif")) == 36864
