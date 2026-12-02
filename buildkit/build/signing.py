"""Authenticode code signing for the NOP build kit.

Signing is OFF unless one source of a certificate is configured through environment variables (nothing secret is
ever stored in the kit or printed to the build log):

  NOP_SIGN_PFX [+ NOP_SIGN_PFX_PASSWORD or NOP_SIGN_PFX_PASSWORD_FILE]   a .pfx file
  NOP_SIGN_THUMBPRINT [+ NOP_SIGN_STORE, NOP_SIGN_MACHINE_STORE=1]       a certificate in a Windows store or on a token
  NOP_SIGN_DLIB + NOP_SIGN_DMDF                                          Azure Artifact (Trusted) Signing dlib + metadata
  NOP_SIGN_CMD                                                           any command; it must contain $f (the file)

  NOP_SIGN_TIMESTAMP   RFC 3161 server (default http://timestamp.digicert.com)
  NOP_SIGN_DESCRIPTION shown by Windows (default "NOP - NikOmniPlayer");  NOP_SIGN_URL  optional
  NOP_SIGN_SIGNTOOL    path to signtool.exe (otherwise PATH and the Windows SDK folders are searched)
  NOP_SIGN_EXPECT      optional: part of the publisher name that the signature must contain
  NOP_SIGN=0           switch signing off even when a certificate is configured
"""
from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import kitlib
from kitlib import KitError, log

DEFAULT_TIMESTAMP = "http://timestamp.digicert.com"
DEFAULT_DESCRIPTION = "NOP - NikOmniPlayer"
SOURCES = ("NOP_SIGN_PFX", "NOP_SIGN_THUMBPRINT", "NOP_SIGN_DLIB", "NOP_SIGN_CMD")


@dataclass
class SignConfig:
    mode: str                                  # pfx | thumbprint | dlib | command
    signtool: str = ""
    timestamp: str = DEFAULT_TIMESTAMP
    description: str = DEFAULT_DESCRIPTION
    url: str = ""
    pfx: str = ""
    password: str = ""
    thumbprint: str = ""
    machine_store: bool = False
    store: str = "My"
    dlib: str = ""
    dmdf: str = ""
    command: str = ""
    expect: list[str] = field(default_factory=list)

    @property
    def secrets(self) -> list[str]:
        return [value for value in (self.password,) if value]

    def describe(self) -> str:
        return {"pfx": "certificate file (.pfx)", "thumbprint": "certificate from a Windows store / token",
                "dlib": "Azure Artifact Signing", "command": "custom command"}[self.mode]


def find_signtool(env: dict | None = None) -> str | None:
    env = os.environ if env is None else env
    explicit = env.get("NOP_SIGN_SIGNTOOL")
    if explicit:
        return explicit if Path(explicit).is_file() else None
    found = shutil.which("signtool")
    if found:
        return found
    roots = [env.get("ProgramFiles(x86)"), env.get("ProgramFiles")]
    for root in filter(None, roots):
        hits = sorted(glob.glob(str(Path(root) / "Windows Kits" / "10" / "bin" / "*" / "x64" / "signtool.exe")), reverse=True)
        if hits:
            return hits[0]
    return None


def config_from_env(env: dict | None = None) -> SignConfig | None:
    """The signing configuration, or None when signing is not requested. Raises KitError for a broken setup."""
    env = dict(os.environ if env is None else env)
    if env.get("NOP_SIGN", "").strip().lower() in {"0", "off", "no", "false"}:
        return None
    used = [name for name in SOURCES if env.get(name)]
    if not used:
        return None
    if len(used) > 1:
        raise KitError("Several signing sources are set (" + ", ".join(used) + "). Keep exactly one of NOP_SIGN_PFX, "
                       "NOP_SIGN_THUMBPRINT, NOP_SIGN_DLIB or NOP_SIGN_CMD.")
    common = dict(timestamp=env.get("NOP_SIGN_TIMESTAMP") or DEFAULT_TIMESTAMP,
                  description=env.get("NOP_SIGN_DESCRIPTION") or DEFAULT_DESCRIPTION, url=env.get("NOP_SIGN_URL", ""),
                  expect=[part.strip() for part in env.get("NOP_SIGN_EXPECT", "").split(";") if part.strip()])
    source = used[0]
    if source == "NOP_SIGN_CMD":
        command = env["NOP_SIGN_CMD"]
        if "$f" not in command:
            raise KitError("NOP_SIGN_CMD must contain $f where the path of the file to sign is inserted.")
        return SignConfig(mode="command", command=command, **common)
    signtool = find_signtool(env)
    if not signtool:
        raise KitError("signtool.exe was not found. Install the Windows SDK (the 'Signing Tools' part is enough) or set "
                       "NOP_SIGN_SIGNTOOL to its full path.")
    if source == "NOP_SIGN_PFX":
        pfx = env["NOP_SIGN_PFX"]
        if not Path(pfx).is_file():
            raise KitError(f"NOP_SIGN_PFX points to a missing file: {pfx}")
        password = env.get("NOP_SIGN_PFX_PASSWORD", "")
        password_file = env.get("NOP_SIGN_PFX_PASSWORD_FILE")
        if password_file:
            if not Path(password_file).is_file():
                raise KitError(f"NOP_SIGN_PFX_PASSWORD_FILE points to a missing file: {password_file}")
            password = Path(password_file).read_text(encoding="utf-8-sig").strip()
        return SignConfig(mode="pfx", signtool=signtool, pfx=pfx, password=password, **common)
    if source == "NOP_SIGN_THUMBPRINT":
        thumbprint = re.sub(r"\s+", "", env["NOP_SIGN_THUMBPRINT"])
        if not re.fullmatch(r"[0-9A-Fa-f]{40}", thumbprint):
            raise KitError("NOP_SIGN_THUMBPRINT must be the 40-digit SHA-1 thumbprint of the certificate.")
        return SignConfig(mode="thumbprint", signtool=signtool, thumbprint=thumbprint,
                          machine_store=env.get("NOP_SIGN_MACHINE_STORE", "") in {"1", "yes", "true"},
                          store=env.get("NOP_SIGN_STORE") or "My", **common)
    dlib, dmdf = env["NOP_SIGN_DLIB"], env.get("NOP_SIGN_DMDF", "")
    if not Path(dlib).is_file() or not dmdf or not Path(dmdf).is_file():
        raise KitError("NOP_SIGN_DLIB and NOP_SIGN_DMDF must both point to existing files (the Azure signing dlib and its metadata json).")
    return SignConfig(mode="dlib", signtool=signtool, dlib=dlib, dmdf=dmdf, **common)


def signtool_arguments(cfg: SignConfig) -> list[str]:
    """Arguments after 'signtool' and before the file name (modes pfx, thumbprint, dlib)."""
    args = ["sign", "/fd", "sha256", "/tr", cfg.timestamp, "/td", "sha256", "/d", cfg.description]
    if cfg.url:
        args += ["/du", cfg.url]
    if cfg.mode == "pfx":
        args += ["/f", cfg.pfx] + (["/p", cfg.password] if cfg.password else [])
    elif cfg.mode == "thumbprint":
        args += ["/sha1", cfg.thumbprint, "/s", cfg.store] + (["/sm"] if cfg.machine_store else [])
    elif cfg.mode == "dlib":
        args += ["/dlib", cfg.dlib, "/dmdf", cfg.dmdf]
    else:
        raise KitError("signtool_arguments is not used for a custom command.")
    return args


def _inno_argument(value: str) -> str:
    """One argument inside an Inno Setup Sign Tool command: $ -> $$ and quotes -> $q."""
    value = value.replace("$", "$$")
    if re.search(r'[\s"]', value) or value == "":
        return "$q" + value.replace('"', "$q") + "$q"
    return value


def inno_tool_command(cfg: SignConfig) -> str:
    """The text for ISCC's /Snopsign=... Inno replaces $f by the quoted file name (the docs say it is already quoted)."""
    if cfg.mode == "command":
        return cfg.command.replace('"', "$q")
    return " ".join([_inno_argument(cfg.signtool)] + [_inno_argument(a) for a in signtool_arguments(cfg)] + ["$f"])


def sign_file(cfg: SignConfig, path: Path, attempts: int = 3, pause: float = 5.0) -> None:
    """Sign one file (a few attempts: timestamp servers are sometimes busy). The password never reaches the log."""
    path = Path(path)
    log(f"  signing {path.name} ({cfg.describe()})")
    last = ""
    for attempt in range(1, attempts + 1):
        if cfg.mode == "command":
            command = cfg.command.replace("$f", f'"{path}"')
            result = subprocess.run(command, shell=True, capture_output=True, text=True, errors="replace", timeout=600)
        else:
            result = subprocess.run([cfg.signtool, *signtool_arguments(cfg), str(path)], capture_output=True, text=True,
                                    errors="replace", timeout=600)
        if result.returncode == 0:
            return
        last = kitlib.mask_secrets(((result.stdout or "") + (result.stderr or "")).strip(), cfg.secrets)
        last = " ".join(last.split())[-400:]
        if attempt < attempts:
            log(f"  attempt {attempt} failed ({last[:120]}); trying again")
            time.sleep(pause)
    raise KitError(f"Signing {path.name} failed after {attempts} attempts: {last}")


def verify_signature(path: Path, expect: list[str] | None = None) -> str:
    """Valid Authenticode signature (Windows only). Returns the publisher subject."""
    return kitlib.verify_authenticode(Path(path), expect or [""])
