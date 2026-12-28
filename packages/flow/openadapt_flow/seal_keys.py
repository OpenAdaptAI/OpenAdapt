"""Where an offline Seal's signing key comes from.

By default the runner generates an Ed25519 key under the Seal home
(:mod:`openadapt_flow.execute.keys`). A production site signs with a key it
controls instead, named by ``OPENADAPT_SEAL_KEY`` (or ``--key``):

* ``file:/path/to/seal-key.pem``: a PKCS#8 PEM Ed25519 key the customer
  provides. ``OPENADAPT_SEAL_KEY_FILE=/path`` is the same thing. An encrypted
  PEM is opened with ``OPENADAPT_SEAL_KEY_PASSPHRASE``.
* ``keychain:NAME``: a key held in the OS keychain through the ``keyring``
  library (``pip install 'openadapt-flow[keychain]'``): macOS Keychain,
  Windows Credential Manager (encrypted with DPAPI), or the Linux Secret
  Service. ``openadapt-flow local-seal key create --key keychain:NAME`` makes
  one there without writing it to disk.
* ``pkcs11:token=...;object=...``: a key on a PKCS#11 hardware token or HSM
  (RFC 7512 URI, ``pip install 'openadapt-flow[pkcs11]'``). The key never
  leaves the token. The module comes from ``module-path=`` in the URI or
  ``OPENADAPT_SEAL_PKCS11_MODULE``; the PIN from ``pin-source=env:VAR`` or
  ``OPENADAPT_SEAL_PKCS11_PIN``. The token must support CKM_EDDSA.

When a key is configured and cannot be used, signing stops with
:class:`KeyUnavailable`. It never falls back to a generated key.
"""

from __future__ import annotations

import base64
import contextlib
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Mapping, Optional
from urllib.parse import unquote, unquote_to_bytes

from openadapt_types.seal import seal_key_id

if TYPE_CHECKING:
    from openadapt_flow.execute.keys import PinnedKeyDir

ENV_KEY = "OPENADAPT_SEAL_KEY"
ENV_KEY_FILE = "OPENADAPT_SEAL_KEY_FILE"
ENV_KEY_PASSPHRASE = "OPENADAPT_SEAL_KEY_PASSPHRASE"
ENV_PKCS11_MODULE = "OPENADAPT_SEAL_PKCS11_MODULE"
ENV_PKCS11_PIN = "OPENADAPT_SEAL_PKCS11_PIN"
KEYCHAIN_SERVICE = "openadapt-seal"

KeySource = Literal["generated", "file", "keychain", "pkcs11"]


class KeyUnavailable(RuntimeError):
    """The configured Seal key cannot be used. Nothing was signed."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def _raw_public_of(private_key: Any) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )


class SealSigner:
    """An Ed25519 key that signs Seals. Subclasses hold the key material."""

    source: KeySource = "generated"
    label: str = ""

    def public_raw(self) -> bytes:
        raise NotImplementedError

    def sign(self, payload: bytes) -> bytes:
        raise NotImplementedError

    def sign_ph(self, message: bytes) -> bytes:
        """Ed25519ph (prehashed, empty context) over ``message``, as Rekor checks it."""
        raise NotImplementedError

    @property
    def key_id(self) -> str:
        return seal_key_id(self.public_raw())

    def registry_entry(self) -> dict[str, str]:
        """This key as one pinned key-registry entry."""
        return {
            "key_id": self.key_id,
            "public_key": base64.b64encode(self.public_raw()).decode("ascii"),
            "status": "active",
        }

    def describe(self) -> str:
        return f"{self.source}:{self.label}" if self.label else self.source


class SoftwareSigner(SealSigner):
    """A key held in this process's memory: generated, file or keychain."""

    def __init__(self, private_key: Any, source: KeySource, label: str = "") -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PrivateKey,
        )

        if not isinstance(private_key, Ed25519PrivateKey):
            raise KeyUnavailable("key_not_ed25519", f"{source} key is not Ed25519")
        self._key = private_key
        self.source = source
        self.label = label

    def public_raw(self) -> bytes:
        return _raw_public_of(self._key)

    def sign(self, payload: bytes) -> bytes:
        return self._key.sign(payload)

    def sign_ph(self, message: bytes) -> bytes:
        import hashlib

        from cryptography.hazmat.primitives import serialization

        from openadapt_flow.ed25519ph import sign_prehashed

        seed = self._key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )
        return sign_prehashed(seed, hashlib.sha512(message).digest())


def configured_spec(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """The key the environment names, or ``None`` for the generated key."""
    env = os.environ if env is None else env
    spec = str(env.get(ENV_KEY, "") or "").strip()
    path = str(env.get(ENV_KEY_FILE, "") or "").strip()
    if spec and path:
        raise KeyUnavailable(
            "key_config_conflict", f"set {ENV_KEY} or {ENV_KEY_FILE}, not both"
        )
    if path:
        return "file:" + path
    return spec or None


def resolve_signer(
    spec: Optional[str],
    *,
    home: Path,
    env: Optional[Mapping[str, str]] = None,
) -> SealSigner:
    """Open the key ``spec`` names. ``None`` or ``generated`` is the runner's key.

    Every key is checked for its role the same way, wherever it comes
    from: a key bound or archived as the demo key, beside it or in the Seal
    home's own or demo key directory, or whose role record cannot be read,
    stops with ``key_role_conflict``. A configured key is then bound to the
    machine role (:func:`openadapt_flow.execute.keys.bind_machine_role`)
    before it is returned, so the demo slot never takes it afterwards. A key
    file's directory, parent and grandparent stay open throughout, so its
    other slot is the one beside the file the key was read from.
    """
    env = os.environ if env is None else env
    with contextlib.ExitStack() as stack:
        signer, key_dirs, pinned = _open_signer(spec, home=home, env=env, stack=stack)
        _check_role(signer, home=home, key_dirs=key_dirs, pinned=pinned)
        if signer.source != "generated":  # a generated key is bound already
            _bind_machine_role(signer, home=home, key_dirs=key_dirs, pinned=pinned)
    return signer


def _trust_signer(
    spec: Optional[str],
    home: Path,
    env: Mapping[str, str],
    stack: contextlib.ExitStack,
) -> tuple[SealSigner, tuple[tuple[Path, str], ...], Optional["PinnedKeyDir"]]:
    """Use the initialized trust identity, never a newly generated Seal key."""
    import json

    from openadapt_flow.local_trust import (
        TRUST_DIR_ENV,
        TRUST_METADATA_FILENAME,
        TRUST_PRIVATE_KEY_FILENAME,
        load_local_trust_root,
    )

    directory = Path(env.get(TRUST_DIR_ENV) or Path.home() / ".openadapt" / "trust")
    root, _ = load_local_trust_root(directory)
    message = (
        "Regulated mode needs a matching Ed25519 key. Run 'openadapt trust init' "
        "or configure OPENADAPT_SEAL_KEY."
    )
    if spec == "generated" or root is None:
        raise KeyUnavailable("key_unavailable", message)
    try:
        meta = json.loads(
            (root.key_dir / TRUST_METADATA_FILENAME).read_text(encoding="utf-8")
        )
        if meta.get("storage_backend", "file") == "file":
            # Reuse the pinned file and role checks for standalone Flow.
            result = _open_signer(
                f"file:{root.key_dir / TRUST_PRIVATE_KEY_FILENAME}",
                home=home,
                env=env,
                stack=stack,
            )
        else:
            # Only the optional launcher knows how to open its OS keystore.
            from openadapt.trust_init import load_private_key

            result = (
                SoftwareSigner(load_private_key(root.key_dir), "keychain"),
                (),
                None,
            )
        if result[0].public_raw() != root.public_key.public_bytes_raw():
            raise ValueError
        return result
    except (ImportError, OSError, TypeError, ValueError) as exc:
        raise KeyUnavailable("key_unavailable", message) from exc


def _open_signer(
    spec: Optional[str],
    *,
    home: Path,
    env: Mapping[str, str],
    stack: contextlib.ExitStack,
) -> tuple[SealSigner, tuple[tuple[Path, str], ...], Optional["PinnedKeyDir"]]:
    """The key ``spec`` names, each key directory it was read from with the
    key file's name there, whose own role record is read too, and, for a
    key file, its directory held open until ``stack`` closes."""
    if spec is None or spec == "generated":
        from openadapt_flow._regulated_policy import is_regulated_mode

        if is_regulated_mode((), env):
            return _trust_signer(spec, home, env, stack)
        from openadapt_flow.execute.keys import (
            _KEY_NAME,
            key_dir,
            load_or_create_private_key,
        )

        try:  # every directory _check_role reads, checked before binding
            key = load_or_create_private_key(
                home, demo=False, extra_key_dirs=_home_key_dirs(home)
            )
        except (OSError, ValueError) as exc:
            raise KeyUnavailable("key_role_conflict", str(exc)) from exc
        return SoftwareSigner(key, "generated"), ((key_dir(home), _KEY_NAME),), None
    kind, sep, rest = spec.partition(":")
    if not sep or not rest:
        raise KeyUnavailable(
            "key_config_invalid", "use file:PATH, keychain:NAME or pkcs11:URI"
        )
    if kind == "file":
        # Resolved once, as the OS opens it (a ``..`` after a symlink is the
        # target's parent): the key is read from the file whose directory,
        # as written and resolved, is checked, never from a later resolution.
        from openadapt_flow.execute.keys import _logical_path

        named = Path(rest).expanduser()
        try:
            logical = _logical_path(named)
            real = logical.resolve(strict=True)
        except (FileNotFoundError, NotADirectoryError) as exc:
            raise KeyUnavailable("key_unavailable", f"no key file at {named}") from exc
        except (OSError, RuntimeError) as exc:  # a symlink loop, a denied lookup
            raise KeyUnavailable(
                "key_unavailable", f"{named} is not a readable PEM private key ({exc})"
            ) from exc
        signer, pinned = _file_signer(real, env, label=str(named), stack=stack)
        key_dirs = ((real.parent, real.name), (logical.parent, logical.name))
        return signer, key_dirs, pinned
    if kind == "keychain":
        return _keychain_signer(rest), (), None
    if kind == "pkcs11":
        return Pkcs11Signer.from_uri(spec, env), (), None
    raise KeyUnavailable(
        "key_config_invalid",
        f"unknown key source {kind!r}; use file, keychain or pkcs11",
    )


def _home_key_dirs(home: Path) -> tuple[Path, Path]:
    """The Seal home's own and demo key directories: with their parents and
    grandparents, ``home/keys``, ``home/demo/keys``, ``home/demo/issuers``
    and ``home/issuers`` are read for every key, whatever its source."""
    from openadapt_flow.execute.keys import DEMO_KEY_DIR, key_dir

    return key_dir(home), key_dir(home / DEMO_KEY_DIR)


def _check_role(
    signer: SealSigner,
    *,
    home: Path,
    key_dirs: tuple[tuple[Path, str], ...] = (),
    pinned: Optional["PinnedKeyDir"] = None,
) -> None:
    """Refuse ``signer``'s key as the Seal key when it is a demo key, by
    the check :func:`openadapt_flow.execute.keys.bind_key_role` makes, but
    writing nothing. Each of ``key_dirs`` (a directory and the key file's
    name in it, whose own role record is read beside the directory's) is
    checked as a generated key's directory would be, and so is the other
    role's slot beside each that is a ``keys`` (``worker/keys`` for a key
    file in ``worker/demo/keys``), as a generated key's bind checks it:
    for the directory the key file was read from (``pinned``), through its
    parent and grandparent held open since. So are the Seal home's own and
    demo key directories, whatever the source: the demo key provisioned
    again as a file or keychain item, or a key the home binds as demo, is
    refused."""
    from openadapt_flow.execute.keys import _KEY_NAME, check_key_role

    home_dirs = tuple((one, _KEY_NAME) for one in _home_key_dirs(home))
    try:
        public = _public_of(signer)
        for directory, pem_name in dict.fromkeys(
            (*key_dirs, *((one, _KEY_NAME) for one in _siblings(key_dirs)), *home_dirs)
        ):
            check_key_role(public, demo=False, key_dir=directory, pem_name=pem_name)
        if pinned is not None:
            pinned.check_role(public, demo=False)
            pinned.check_siblings(public, demo=False)
    except (OSError, ValueError) as exc:
        raise KeyUnavailable("key_role_conflict", str(exc)) from exc


def _bind_machine_role(
    signer: SealSigner,
    *,
    home: Path,
    key_dirs: tuple[tuple[Path, str], ...],
    pinned: Optional["PinnedKeyDir"],
) -> None:
    """Record ``signer``'s key as the machine key in the Seal home's key
    slot, and beside its key file (``pinned``) where that can take it, with
    every directory :func:`_check_role` reads checked again under the role
    locks a demo bind takes."""
    from openadapt_flow.execute.keys import bind_machine_role

    checked = (
        *_home_key_dirs(home),
        *(one for one, _ in key_dirs),
        *_siblings(key_dirs),
    )
    try:
        bind_machine_role(_public_of(signer), home=home, pinned=pinned, checked=checked)
    except (OSError, ValueError) as exc:
        raise KeyUnavailable("key_role_conflict", str(exc)) from exc


def _public_of(signer: SealSigner) -> Any:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    return Ed25519PublicKey.from_public_bytes(signer.public_raw())


def _siblings(key_dirs: tuple[tuple[Path, str], ...]) -> list[Path]:
    """The other role's slot beside each of ``key_dirs`` that is a ``keys``."""
    from openadapt_flow.execute.keys import _physical_siblings

    return _physical_siblings((), (one for one, _ in key_dirs))


def _check_file_mode(label: str, mode: int) -> None:
    if sys.platform == "win32":
        return
    if mode & 0o077:
        raise KeyUnavailable(
            "key_file_permissions",
            f"{label} is open to its group or other users; chmod 600 (or 400) it",
        )


def _file_signer(
    path: Path, env: Mapping[str, str], *, label: str, stack: contextlib.ExitStack
) -> tuple[SealSigner, "PinnedKeyDir"]:
    """Read the key at ``path`` (resolved), opened once without following a
    symlink there, so the file checked and the file read are the same file.
    Its directory, parent and grandparent stay open until ``stack`` closes,
    so the role record beside it, the issuer archives at all three levels
    and the other role's slot beside it are checked, and its role bound, in
    the directories the key came from, however they are renamed meanwhile;
    with that directory held open."""
    from cryptography.hazmat.primitives import serialization

    from openadapt_flow.execute.keys import (
        HardLinkedKey,
        NotRegularFile,
        PinnedKeyDir,
    )

    unreadable = f"{label} is not a readable PEM private key"
    try:
        pinned = stack.enter_context(PinnedKeyDir(path.parent))
        try:  # its mode is checked before any of it is read
            data, _ = pinned.read_key(
                path.name, check_mode=lambda mode: _check_file_mode(label, mode)
            )
        except HardLinkedKey as exc:  # a link elsewhere may hold another role
            raise KeyUnavailable("key_role_conflict", f"{label}: {exc}") from exc
        except (FileNotFoundError, NotADirectoryError, NotRegularFile) as exc:
            raise KeyUnavailable("key_unavailable", f"no key file at {label}") from exc
        except OSError as exc:  # ELOOP: swapped for a symlink since resolved
            raise KeyUnavailable("key_unavailable", f"{unreadable} ({exc})") from exc
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise KeyUnavailable("key_unavailable", f"no key file at {label}") from exc
    except OSError as exc:
        raise KeyUnavailable("key_unavailable", f"{unreadable} ({exc})") from exc
    passphrase = env.get(ENV_KEY_PASSPHRASE)
    try:
        key = serialization.load_pem_private_key(
            data,
            password=passphrase.encode("utf-8") if passphrase else None,
        )
    except (OSError, TypeError, ValueError) as exc:
        raise KeyUnavailable("key_unavailable", f"{unreadable} ({exc})") from exc
    return SoftwareSigner(key, "file", label), pinned


def _keyring() -> Any:
    try:
        import keyring  # type: ignore[import-not-found]
    except ImportError as exc:
        raise KeyUnavailable(
            "key_unavailable",
            "keychain keys need the keyring library: "
            "pip install 'openadapt-flow[keychain]'",
        ) from exc
    return keyring


def _keychain_signer(name: str) -> SealSigner:
    from cryptography.hazmat.primitives import serialization

    keyring = _keyring()
    try:
        pem = keyring.get_password(KEYCHAIN_SERVICE, name)
    except Exception as exc:  # a locked or absent keychain backend
        raise KeyUnavailable(
            "key_unavailable", f"the OS keychain refused: {type(exc).__name__}"
        ) from exc
    if not pem:
        raise KeyUnavailable(
            "key_unavailable", f"no key named {name!r} in the OS keychain"
        )
    try:
        key = serialization.load_pem_private_key(pem.encode("ascii"), password=None)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise KeyUnavailable(
            "key_unavailable", f"keychain item {name!r} is not a PEM private key"
        ) from exc
    return SoftwareSigner(key, "keychain", name)


def create_key(spec: str) -> SealSigner:
    """Generate a new Ed25519 key at ``spec`` (``file:`` or ``keychain:``).

    Refuses to replace a key that already exists. A PKCS#11 key is made with
    the token's own tools, so the private half never exists outside it.
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    kind, _, rest = spec.partition(":")
    if kind not in ("file", "keychain") or not rest:
        raise KeyUnavailable(
            "key_config_invalid",
            "create makes file:PATH or keychain:NAME keys; make PKCS#11 keys "
            "with the token's tools",
        )
    key = Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    if kind == "file":
        path = Path(rest).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError as exc:
            raise KeyUnavailable("key_exists", f"{path} already exists") from exc
        with os.fdopen(fd, "wb") as fh:
            fh.write(pem)
        return SoftwareSigner(key, "file", str(path))
    keyring = _keyring()
    if keyring.get_password(KEYCHAIN_SERVICE, rest):
        raise KeyUnavailable("key_exists", f"keychain already holds {rest!r}")
    keyring.set_password(KEYCHAIN_SERVICE, rest, pem.decode("ascii"))
    return SoftwareSigner(key, "keychain", rest)


def _parse_pkcs11_uri(uri: str) -> tuple[dict[str, str], dict[str, str]]:
    """Split an RFC 7512 URI into path and query attributes (percent-decoded)."""
    body = uri[len("pkcs11:") :]
    path_part, _, query_part = body.partition("?")

    def pairs(text: str, sep: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for item in filter(None, text.split(sep)):
            name, eq, value = item.partition("=")
            if not eq:
                raise KeyUnavailable(
                    "key_config_invalid", f"bad PKCS#11 URI part {item!r}"
                )
            out[name.strip()] = value
        return out

    return pairs(path_part, ";"), pairs(query_part, "&")


class Pkcs11Signer(SealSigner):
    """An Ed25519 key that stays on a PKCS#11 token; each signature opens a session."""

    source: KeySource = "pkcs11"

    def __init__(
        self,
        module: str,
        token: str,
        *,
        label: Optional[str] = None,
        key_id: Optional[bytes] = None,
        pin: Optional[str] = None,
    ) -> None:
        if not (label or key_id):
            raise KeyUnavailable(
                "key_config_invalid", "a PKCS#11 key needs object= or id="
            )
        self.module = module
        self.token = token
        self.object_label = label
        self.object_id = key_id
        self._pin = pin
        self.label = f"token={token};object={label or key_id.hex()}"  # type: ignore[union-attr]
        self._public: Optional[bytes] = None

    @classmethod
    def from_uri(cls, uri: str, env: Mapping[str, str]) -> "Pkcs11Signer":
        attrs, query = _parse_pkcs11_uri(uri)
        module = unquote(query.get("module-path", "")) or env.get(ENV_PKCS11_MODULE, "")
        if not module:
            raise KeyUnavailable(
                "key_config_invalid",
                f"name the PKCS#11 module with module-path= or {ENV_PKCS11_MODULE}",
            )
        token = unquote(attrs.get("token", ""))
        if not token:
            raise KeyUnavailable("key_config_invalid", "a PKCS#11 key needs token=")
        pin_source = unquote(query.get("pin-source", ""))
        if "pin-value" in query:
            raise KeyUnavailable(
                "key_config_invalid",
                "put the PIN in an environment variable (pin-source=env:VAR), "
                "not in the URI",
            )
        if pin_source.startswith("env:"):
            pin = env.get(pin_source[4:])
        elif pin_source:
            raise KeyUnavailable("key_config_invalid", "pin-source must be env:VAR")
        else:
            pin = env.get(ENV_PKCS11_PIN)
        raw_id = attrs.get("id")
        return cls(
            module,
            token,
            label=unquote(attrs["object"]) if "object" in attrs else None,
            key_id=unquote_to_bytes(raw_id) if raw_id else None,
            pin=pin,
        )

    def _session(self) -> Any:
        try:
            import pkcs11  # type: ignore[import-not-found]
        except ImportError as exc:
            raise KeyUnavailable(
                "key_unavailable",
                "PKCS#11 keys need python-pkcs11: pip install 'openadapt-flow[pkcs11]'",
            ) from exc
        try:
            lib = pkcs11.lib(self.module)
            token = lib.get_token(token_label=self.token)
            return pkcs11, token.open(user_pin=self._pin)
        except Exception as exc:
            raise KeyUnavailable(
                "key_unavailable",
                f"PKCS#11 token {self.token!r} unavailable: {type(exc).__name__}",
            ) from exc

    def _find(self, pkcs11: Any, session: Any, object_class: Any) -> Any:
        return session.get_key(
            object_class=object_class,
            key_type=pkcs11.KeyType.EC_EDWARDS,
            label=self.object_label,
            id=self.object_id,
        )

    def public_raw(self) -> bytes:
        if self._public is None:
            pkcs11, session = self._session()
            try:
                with session:
                    pub = self._find(pkcs11, session, pkcs11.ObjectClass.PUBLIC_KEY)
                    point = bytes(pub[pkcs11.Attribute.EC_POINT])
            except KeyUnavailable:
                raise
            except Exception as exc:
                raise KeyUnavailable(
                    "key_unavailable",
                    f"no Ed25519 public key {self.label} on the token: "
                    f"{type(exc).__name__}",
                ) from exc
            self._public = _ec_point_raw(point)
        return self._public

    def _sign(self, data: bytes, mechanism_param: Any = None) -> bytes:
        pkcs11, session = self._session()
        try:
            with session:
                priv = self._find(pkcs11, session, pkcs11.ObjectClass.PRIVATE_KEY)
                kwargs: dict[str, Any] = {"mechanism": pkcs11.Mechanism.EDDSA}
                if mechanism_param is not None:
                    kwargs["mechanism_param"] = mechanism_param
                signature = bytes(priv.sign(data, **kwargs))
        except KeyUnavailable:
            raise
        except Exception as exc:
            raise KeyUnavailable(
                "key_unavailable",
                f"the token did not sign with {self.label}: {type(exc).__name__}",
            ) from exc
        if len(signature) != 64:
            raise KeyUnavailable(
                "key_unavailable", "the token returned a bad signature"
            )
        return signature

    def sign(self, payload: bytes) -> bytes:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

        signature = self._sign(payload)
        # Check the token's answer against its public key before trusting it.
        try:
            Ed25519PublicKey.from_public_bytes(self.public_raw()).verify(
                signature, payload
            )
        except InvalidSignature as exc:
            raise KeyUnavailable(
                "key_unavailable", "the token's signature does not verify"
            ) from exc
        return signature

    def sign_ph(self, message: bytes) -> bytes:
        import hashlib

        from openadapt_flow.ed25519ph import verify_prehashed

        digest = hashlib.sha512(message).digest()
        # PKCS#11 3.0 CKM_EDDSA with phFlag set. Tokens differ on whether they
        # hash the input themselves, so try the message, then the digest, and
        # keep only a signature that verifies.
        for data in (message, digest):
            signature = self._sign(data, mechanism_param=(True, None))
            if verify_prehashed(self.public_raw(), digest, signature):
                return signature
        raise KeyUnavailable(
            "key_unavailable", "the token did not produce a valid Ed25519ph signature"
        )


def _ec_point_raw(point: bytes) -> bytes:
    """CKA_EC_POINT for Ed25519: 32 raw bytes, or a DER OCTET STRING of them."""
    if len(point) == 32:
        return point
    if len(point) == 34 and point[0] == 0x04 and point[1] == 32:
        return point[2:]
    raise KeyUnavailable("key_not_ed25519", "the token's key is not Ed25519")
