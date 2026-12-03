"""Turning a whole environment into a standalone container image.

The built image is extracted to a directory, the installed Pixi workspace is
copied to /rebox (and the persistent home to /home/sandbox, on request), then
the tree is written as:

* an Apptainer SIF file (``apptainer build``),
* an OCI image (layout written here), saved as an OCI or Docker archive
  (``docker load``, ``podman load``, ``pcocc-rs image import docker-archive:``)
  or pushed to a registry with ``skopeo``,
* a SIF pushed to a registry as an ORAS artifact (``apptainer push``).

Resources (binds, network, limits) are not part of an image: they are applied
by whoever runs the container.
"""

from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import tomli_w

from . import __version__
from .config import SANDBOX_HOME, WORKSPACE_TARGET, ConfigError, SandboxEnv
from .run import apptainer_bin, prompt_env

FORMATS = ("sif", "docker-archive", "oci-archive")
FORMAT_ALIASES = {"apptainer": "sif", "singularity": "sif", "docker": "docker-archive",
                  "pcocc": "docker-archive", "podman": "oci-archive", "oci": "oci-archive"}
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
INFO_DIR = "/opt/rebox"
ENV_SCRIPT = ".singularity.d/env/99-zz-rebox.sh"

# Well-known registries, for messages only: any registry speaking the OCI
# distribution API works (Forgejo/Gitea: the instance host, e.g. codeberg.org).
KNOWN_REGISTRIES = {
    "docker.io": "Docker Hub", "ghcr.io": "GitHub", "registry.gitlab.com": "GitLab",
    "quay.io": "Quay", "codeberg.org": "Codeberg (Forgejo)",
}


def normalize_format(fmt: str | None, output: Path | None) -> str:
    if fmt:
        fmt = FORMAT_ALIASES.get(fmt, fmt)
        if fmt not in FORMATS:
            raise ConfigError(f"Unknown container format '{fmt}' (use one of {', '.join(FORMATS)}, "
                              f"or {', '.join(FORMAT_ALIASES)})")
        return fmt
    name = output.name if output else ""
    if name.endswith(".sif"):
        return "sif"
    if name.endswith((".oci.tar", ".oci")):
        return "oci-archive"
    if name.endswith(".tar"):
        return "docker-archive"
    raise ConfigError("Cannot guess the format from the output name: use .sif, .tar (Docker "
                      "archive), .oci.tar (OCI archive), or --format")


def parse_push_target(target: str) -> tuple[str, str]:
    """'ghcr.io/u/img:1' -> ('docker', 'ghcr.io/u/img:1'); 'oras://...' -> ('oras', ...)."""
    scheme, sep, ref = target.partition("://")
    if not sep:
        scheme, ref = "docker", target
    if scheme not in ("docker", "oras"):
        raise ConfigError(f"Unsupported push target '{target}': use REGISTRY/REPOSITORY[:TAG] "
                          "(or docker://...) for an OCI image, oras://... for a SIF file")
    if not ref or ref.startswith("/") or " " in ref:
        raise ConfigError(f"Invalid image reference '{target}'")
    return scheme, ref


def registry_of(ref: str) -> str:
    first = ref.split("/", 1)[0]
    if "/" in ref and ("." in first or ":" in first or first == "localhost"):
        return first
    return "docker.io"


def tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ConfigError(f"{name} not found on PATH (it is a dependency of rebox: update the rebox "
                          f"installation, or install {name} from conda-forge)")
    return path


# --------------------------------------------------------------------------- #
# Root filesystem
# --------------------------------------------------------------------------- #


def run_cmd(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    print("$ " + shlex.join(cmd), flush=True)
    return subprocess.run(cmd, check=True, **kwargs)


BASHRC = f"{INFO_DIR}/bashrc"


def entry_command(env: SandboxEnv) -> list[str]:
    """Default command of the container: an interactive shell with the Pixi environment active.

    Not `pixi shell` as in `rebox shell`: a SIF image is read-only, and pixi
    may want to write in the workspace.
    """
    return ["/bin/bash", "--rcfile", BASHRC, "-i"]


def pixi_activation(rootfs: Path, path: str) -> dict[str, str]:
    """Static activation of the default Pixi environment of the workspace (if installed).

    ``path`` is the PATH before activation. The activation scripts of the
    packages (etc/conda/activate.d) are sourced by the container shell only.
    """
    prefix = f"{WORKSPACE_TARGET}/.pixi/envs/default"
    if not (rootfs / prefix.lstrip("/") / "conda-meta").is_dir():
        return {}
    name = "default"
    manifest = rootfs / WORKSPACE_TARGET.lstrip("/") / "pixi.toml"
    try:
        import tomllib
        data = tomllib.loads(manifest.read_text())
        name = str((data.get("workspace") or data.get("project") or {}).get("name") or name)
    except (OSError, ValueError):
        pass
    return {
        "PATH": f"{prefix}/bin:{path}",
        "CONDA_PREFIX": prefix,
        "CONDA_DEFAULT_ENV": name,
        "PIXI_PROJECT_ROOT": WORKSPACE_TARGET,
        "PIXI_PROJECT_MANIFEST": f"{WORKSPACE_TARGET}/pixi.toml",
        "PIXI_PROJECT_NAME": name,
        "PIXI_ENVIRONMENT_NAME": "default",
        "PIXI_IN_SHELL": "1",
    }


def bashrc(env: SandboxEnv) -> str:
    prefix = f"{WORKSPACE_TARGET}/.pixi/envs/default"
    return f"""\
# Startup file of the container shell (made by `rebox container`).
[ -r /etc/bash.bashrc ] && . /etc/bash.bashrc
[ -r "$HOME/.bashrc" ] && . "$HOME/.bashrc"
# Activation scripts of the packages of the Pixi environment
for f in {prefix}/etc/conda/activate.d/*.sh; do
    [ -r "$f" ] && . "$f"
done
unset f
PS1={shlex.quote(env.prompt)}
unset PROMPT_COMMAND
"""


def sif_system_partition(image: Path) -> int:
    """Offset of the root filesystem (squashfs) in a SIF file."""
    listing = subprocess.run([apptainer_bin(), "sif", "list", str(image)],
                             capture_output=True, text=True, check=True).stdout
    for line in listing.splitlines():
        fields = [f.strip() for f in line.split("|")]
        if len(fields) == 5 and "Squashfs" in fields[4] and "System" in fields[4]:
            return int(fields[3].split("-")[0])
    raise ConfigError(f"No squashfs root filesystem found in {image}")


def extract_sif(image: Path, rootfs: Path) -> None:
    """Extract the root filesystem of a SIF image (no container runtime, FUSE or root needed)."""
    offset = sif_system_partition(image)
    print(f"Extracting {image}...", flush=True)
    run_cmd([tool("unsquashfs"), "-quiet", "-no-progress", "-no-xattrs", "-offset", str(offset),
             "-dest", str(rootfs), str(image)], stdout=subprocess.DEVNULL)


def assemble_rootfs(env: SandboxEnv, rootfs: Path, *, include_home: bool = False) -> None:
    """Extract the image of ``env`` into ``rootfs`` and add the workspace and metadata."""
    if not env.image.is_file():
        raise ConfigError(f"Image not built yet: run `rebox build {env.name}` first")
    if not (env.workspace / "pixi.toml").is_file():
        print("note: the environment has no workspace/pixi.toml")
    extract_sif(env.image, rootfs)

    workspace = rootfs / WORKSPACE_TARGET.lstrip("/")
    workspace.mkdir(parents=True, exist_ok=True)
    print(f"Copying the workspace into {WORKSPACE_TARGET}...", flush=True)
    shutil.copytree(env.workspace, workspace, symlinks=True, dirs_exist_ok=True)
    if include_home and env.home_dir.is_dir():
        print(f"Copying the persistent home into {SANDBOX_HOME}...", flush=True)
        shutil.copytree(env.home_dir, rootfs / SANDBOX_HOME.lstrip("/"), symlinks=True, dirs_exist_ok=True)

    from .export import lock_data, resolved_sandbox_toml
    from .build import render_def
    info = rootfs / INFO_DIR.lstrip("/")
    info.mkdir(parents=True, exist_ok=True)
    (info / "rebox.toml").write_text(
        f"# Configuration of environment '{env.name}' (defaults merged in). Resources\n"
        "# (binds, network, limits) are not applied by a container runtime.\n"
        + tomli_w.dumps(resolved_sandbox_toml(env)))
    (info / "rebox.lock.toml").write_text(tomli_w.dumps(lock_data(env)))
    (info / "build.def").write_text(render_def(env))

    (info / "bashrc").write_text(bashrc(env))

    # Apptainer metadata: home, prompt, Pixi environment, default shell.
    singularity = rootfs / ".singularity.d"
    if singularity.is_dir():
        environment = singularity / "env" / "90-environment.sh"
        if environment.is_file():
            # The image is read-only: use /home/sandbox only if something
            # writable is mounted there, otherwise keep Apptainer's home.
            environment.write_text(environment.read_text().replace(
                f"export HOME={SANDBOX_HOME}\n",
                f'if [ -w {SANDBOX_HOME} ]; then export HOME={SANDBOX_HOME}; fi\n'))
        script = singularity / "env" / Path(ENV_SCRIPT).name
        script.parent.mkdir(parents=True, exist_ok=True)
        variables = {**prompt_env(env), **pixi_activation(rootfs, "$PATH")}
        script.write_text("".join(
            f'export {k}="{v}"\n' if k == "PATH" else f"export {k}={shlex.quote(v)}\n"
            for k, v in variables.items()))
        runscript = singularity / "runscript"
        runscript.write_text("#!/bin/sh\ncd " + WORKSPACE_TARGET + " 2>/dev/null\n"
                             'if [ "$#" -gt 0 ]; then exec "$@"; fi\n'
                             f"exec {shlex.join(entry_command(env))}\n")
        runscript.chmod(0o755)


_EXPORT_RE = re.compile(r"^\s*export\s+([A-Za-z_][A-Za-z0-9_]*)=(.*?)\s*$")
_REF_RE = re.compile(r"(?<!\\)\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}|(?<!\\)\$([A-Za-z_][A-Za-z0-9_]*)")


def _shell_value(text: str, variables: dict[str, str]) -> str:
    """Value of a simple shell word: quotes removed, $VAR / ${VAR} / ${VAR:-x} expanded."""
    if len(text) >= 2 and text[0] == text[-1] == "'":
        return text[1:-1]
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]

    def repl(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(3)
        value = variables.get(name, "")
        if not value and match.group(2) is not None:
            return match.group(2)
        return value

    expanded = _REF_RE.sub(repl, text)
    return re.sub(r'\\([\\"`$])', r"\1", expanded)


def container_environment(env: SandboxEnv, rootfs: Path) -> dict[str, str]:
    """Environment variables of the image (base image and recipes) for an OCI config.

    Read from the Apptainer environment scripts of the image (simple ``export``
    lines only): they are parsed, never executed on the host.
    """
    variables: dict[str, str] = {"PATH": DEFAULT_PATH}
    env_dir = rootfs / ".singularity.d" / "env"
    for script in sorted(env_dir.glob("*.sh")) if env_dir.is_dir() else []:
        if script.name.startswith("99-") or script.is_symlink():
            continue  # Apptainer runtime scripts, rebox prompt
        for line in script.read_text(errors="replace").splitlines():
            match = _EXPORT_RE.match(line)
            if match:
                variables[match.group(1)] = _shell_value(match.group(2), variables)
    return clean_environment(variables, env)


def clean_environment(variables: dict[str, str], env: SandboxEnv) -> dict[str, str]:
    drop = {"PWD", "OLDPWD", "SHLVL", "_", "TERM", "HOSTNAME", "USER", "LOGNAME"}
    cleaned = {}
    for key, value in variables.items():
        if key in drop or key.startswith(("APPTAINER", "SINGULARITY")):
            continue
        if key == "LD_LIBRARY_PATH":
            parts = [p for p in value.split(":") if p and not p.startswith("/.singularity.d")]
            if not parts:
                continue
            value = ":".join(parts)
        cleaned[key] = value
    cleaned.setdefault("PATH", DEFAULT_PATH)
    cleaned["HOME"] = SANDBOX_HOME
    cleaned["REBOX_NAME"] = env.name
    cleaned["REBOX_WORKSPACE"] = WORKSPACE_TARGET
    cleaned.update(prompt_env(env))
    return cleaned


def oci_environment(env: SandboxEnv, rootfs: Path) -> dict[str, str]:
    variables = container_environment(env, rootfs)
    variables.update(pixi_activation(rootfs, variables["PATH"]))
    return variables


# --------------------------------------------------------------------------- #
# OCI image layout
# --------------------------------------------------------------------------- #


class _HashingWriter:
    """File-like object computing the sha256 and size of what goes through it."""

    def __init__(self, target) -> None:
        self.target = target
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self.digest.update(data)
        self.size += len(data)
        return self.target.write(data)

    def flush(self) -> None:
        self.target.flush()


def _walk(rootfs: Path) -> Iterator[Path]:
    """Every path of the tree, parents first, sorted (reproducible layers)."""
    for dirpath, dirnames, filenames in os.walk(rootfs):
        dirnames.sort()
        here = Path(dirpath)
        if here == rootfs:  # Apptainer metadata, useless in an OCI image
            dirnames[:] = [d for d in dirnames if d != ".singularity.d"]
            filenames = [f for f in filenames if not ((here / f).is_symlink() and os.readlink(
                here / f).lstrip("/").startswith(".singularity.d"))]
        for name in sorted(dirnames + filenames):
            yield here / name


def write_layer(rootfs: Path, blob_dir: Path, mtime: int | None = None) -> tuple[str, str, int]:
    """Write ``rootfs`` as a gzipped tar layer; return (digest, diff_id, size)."""
    tmp = blob_dir / "layer.tmp"
    with tmp.open("wb") as raw:
        compressed = _HashingWriter(raw)
        with gzip.GzipFile(fileobj=compressed, mode="wb", compresslevel=6, mtime=0) as gz:
            uncompressed = _HashingWriter(gz)
            with tarfile.open(fileobj=uncompressed, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                for path in _walk(rootfs):
                    info = tar.gettarinfo(str(path), arcname=path.relative_to(rootfs).as_posix())
                    if info is None:  # sockets
                        continue
                    info.uid = info.gid = 0
                    info.uname = info.gname = "root"
                    if mtime is not None:
                        info.mtime = mtime
                    if info.isreg():
                        with path.open("rb") as fh:
                            tar.addfile(info, fh)
                    else:
                        tar.addfile(info)
    digest = compressed.digest.hexdigest()
    tmp.replace(blob_dir / digest)
    return f"sha256:{digest}", f"sha256:{uncompressed.digest.hexdigest()}", compressed.size


def _write_blob(blob_dir: Path, data: bytes) -> tuple[str, int]:
    digest = hashlib.sha256(data).hexdigest()
    (blob_dir / digest).write_bytes(data)
    return f"sha256:{digest}", len(data)


def oci_architecture() -> str:
    machine = platform.machine()
    return {"x86_64": "amd64", "aarch64": "arm64", "ppc64le": "ppc64le"}.get(machine, machine)


@dataclass
class OciImage:
    layout: Path
    tag: str
    manifest_digest: str


def write_oci_layout(rootfs: Path, layout: Path, *, environment: dict[str, str], command: list[str],
                     labels: dict[str, str], tag: str = "latest") -> OciImage:
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)
    epoch = os.environ.get("SOURCE_DATE_EPOCH")
    mtime = int(epoch) if epoch and epoch.isdigit() else None
    created = (dt.datetime.fromtimestamp(mtime, dt.timezone.utc) if mtime is not None
               else dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds").replace("+00:00", "Z")
    print("Writing the image layer...", flush=True)
    layer_digest, diff_id, layer_size = write_layer(rootfs, blobs, mtime)
    config = {
        "created": created,
        "architecture": oci_architecture(),
        "os": "linux",
        "config": {
            "Env": [f"{k}={v}" for k, v in environment.items()],
            "Cmd": command,
            "WorkingDir": WORKSPACE_TARGET,
            "Labels": labels,
        },
        "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        "history": [{"created": created, "created_by": f"rebox {__version__} container"}],
    }
    config_digest, config_size = _write_blob(blobs, json.dumps(config, indent=1).encode())
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json",
                   "digest": config_digest, "size": config_size},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest, "size": layer_size}],
        "annotations": labels,
    }
    manifest_digest, manifest_size = _write_blob(blobs, json.dumps(manifest, indent=1).encode())
    (layout / "oci-layout").write_text(json.dumps({"imageLayoutVersion": "1.0.0"}))
    (layout / "index.json").write_text(json.dumps({
        "schemaVersion": 2,
        "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json",
                       "digest": manifest_digest, "size": manifest_size,
                       "annotations": {"org.opencontainers.image.ref.name": tag}}],
    }, indent=1))
    return OciImage(layout, tag, manifest_digest)


def write_oci_archive(image: OciImage, output: Path) -> None:
    with tarfile.open(output, "w") as tar:
        for name in ("oci-layout", "index.json", "blobs"):
            tar.add(image.layout / name, arcname=name)


def image_labels(env: SandboxEnv) -> dict[str, str]:
    return {
        "org.opencontainers.image.title": env.name,
        "org.opencontainers.image.description": env.description,
        "org.opencontainers.image.created": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "org.rebox.version": __version__,
        "org.rebox.recipes": ",".join(r.ref for r in env.recipes),
    }


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def skopeo_base(*, authfile: str | None = None) -> list[str]:
    # --insecure-policy: no /etc/containers/policy.json is needed (the source is local)
    cmd = [tool("skopeo"), "--insecure-policy", "copy"]
    if authfile:
        cmd += ["--dest-authfile", authfile]
    return cmd


def make_container(env: SandboxEnv, *, output: Path | None = None, fmt: str | None = None,
                   push: str | None = None, tag: str | None = None, include_home: bool = False,
                   authfile: str | None = None) -> list[str]:
    """Write ``env`` as a container file and/or push it; return notes for the user."""
    if not output and not push:
        raise ConfigError("Give an output file (-o FILE) and/or a registry (--push REFERENCE)")
    fmt = normalize_format(fmt, output) if output else None
    scheme, ref = parse_push_target(push) if push else (None, None)
    image_tag = tag or (ref.rsplit(":", 1)[1] if ref and ":" in ref.rsplit("/", 1)[-1] else "latest")
    notes: list[str] = []
    if output:
        output = output.resolve()
        output.parent.mkdir(parents=True, exist_ok=True)
    work_parent = output.parent if output else env.state_dir
    work_parent.mkdir(parents=True, exist_ok=True)
    from .init import force_rmtree
    work = Path(tempfile.mkdtemp(prefix=".rebox-container-", dir=work_parent))
    try:
        rootfs = work / "rootfs"
        assemble_rootfs(env, rootfs, include_home=include_home)
        need_sif = fmt == "sif" or scheme == "oras"
        need_oci = fmt in ("docker-archive", "oci-archive") or scheme == "docker"
        sif = None
        if need_sif:
            sif = output if fmt == "sif" else work / f"{env.name}.sif"
            run_cmd([apptainer_bin(), "--quiet", "build", "--force", str(sif), str(rootfs)])
            if fmt == "sif":
                notes.append(f"Apptainer image: {sif} (run it with `apptainer run {sif.name}`; "
                             f"pcocc: `pcocc-rs image import sif:{sif.name} {env.name}`)")
        oci = None
        if need_oci:
            oci = write_oci_layout(rootfs, work / "oci", environment=oci_environment(env, rootfs),
                                   command=entry_command(env), labels=image_labels(env), tag=image_tag)
            if fmt == "oci-archive":
                write_oci_archive(oci, output)
                notes.append(f"OCI archive: {output} (`podman load -i {output.name}`, "
                             f"`skopeo copy oci-archive:{output.name} ...`)")
            elif fmt == "docker-archive":
                if output.exists():
                    output.unlink()
                run_cmd(skopeo_base() + [f"oci:{oci.layout}:{oci.tag}",
                         f"docker-archive:{output}:rebox-{env.name}:{image_tag}"])
                notes.append(f"Docker archive: {output} (`docker load -i {output.name}`, "
                             f"`podman load -i {output.name}`, "
                             f"pcocc: `pcocc-rs image import docker-archive:{output.name} {env.name}`)")
        if scheme == "docker":
            run_cmd(skopeo_base(authfile=authfile)
                    + [f"oci:{oci.layout}:{oci.tag}", f"docker://{ref}"])
            notes.append(f"Pushed to {ref} ({KNOWN_REGISTRIES.get(registry_of(ref), registry_of(ref))}): "
                         f"`docker run -it {ref}`, `apptainer run docker://{ref}`")
        elif scheme == "oras":
            if authfile:
                notes.append("--authfile is ignored for oras:// (use `rebox login --oras`)")
            run_cmd([apptainer_bin(), "push", str(sif), f"oras://{ref}"])
            notes.append(f"Pushed the SIF file to oras://{ref}: `apptainer pull oras://{ref}`")
    finally:
        force_rmtree(work)
    return notes


def login(registry: str, *, username: str, password: str, oras: bool = False) -> None:
    """Store registry credentials for skopeo (OCI pushes) and optionally Apptainer (oras://)."""
    registry = registry.removeprefix("docker://").removeprefix("oras://").rstrip("/")
    subprocess.run([tool("skopeo"), "login", "--username", username, "--password-stdin", registry],
                   input=password, text=True, check=True)
    if oras:
        subprocess.run([apptainer_bin(), "registry", "login", "--username", username, "--password-stdin",
                        f"oras://{registry}"], input=password, text=True, check=True)
