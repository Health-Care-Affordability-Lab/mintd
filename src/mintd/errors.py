"""The error a seam raises for the user to read: ``cli.main`` renders it once,
and the advice more than one verb shares."""

from __future__ import annotations

import os
import re
import shlex

# Credentials a catalog URL may carry. An http(s) URL loses its whole userinfo
# (a token often sits there as the user); any other scheme loses only the
# password, so `ssh://git@host` keeps its login name.
# `\b` lets `git+https://TOKEN@` match; the password pattern starts only where a
# run of scheme characters starts (the lookbehind), so a long `a-b-c-...` token
# costs one pass, not one per letter.
# The userinfo stops at `#`, `?` and `,` too, so `https://host#frag@x` (no path,
# an @ later) is left alone rather than eaten.
_HTTP_USERINFO = re.compile(r"(?i)\b(https?://)[^/\s@'\"#?,]+@")
_PASSWORD = re.compile(r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://[^/\s:@'\"#?,]+):[^/\s@'\"#?,]+@")


def strip_userinfo(text: str) -> str:
    """``text`` with the credentials taken out of every URL in it. Everything
    mintd prints passes through this. A quote in the userinfo stops the match,
    so it never runs past a quoted URL or across compact-JSON fields; a
    password containing one is left as is."""
    if "://" not in text or "@" not in text:
        return text
    return _PASSWORD.sub(r"\1@", _HTTP_USERINFO.sub(r"\1", text))


def _credentials_out(url: str) -> str:
    """``url`` with its credentials taken out of its structure and its shape
    kept: for http(s) all of the userinfo, for another scheme the password (a
    login name is no secret, and SSH needs it), and scp-like
    ``user:pw@host:path`` becomes ``user@host:path``."""
    url = url.strip()
    if "://" in url:
        # The userinfo ends at the last "@" before the first "/" after the
        # scheme, as git reads it. Not urlsplit's netloc, which also stops at
        # a "#" or "?" a password may hold.
        scheme, _, rest = url.partition("://")
        authority = rest.split("/", 1)[0]
        userinfo, at, hostport = authority.rpartition("@")
        if not at:
            return url
        http = scheme.lower() in ("http", "https", "git+http", "git+https")
        login = "" if http else f"{userinfo.split(':', 1)[0]}@"
        return f"{scheme}://{login}{hostport}{rest[len(authority):]}"
    userinfo, at, rest = url.rpartition("@")
    if at and ":" in rest and "/" not in userinfo:  # scp-like with userinfo; not an "@" in a path
        return f"{userinfo.split(':', 1)[0]}@{rest}"
    return url


def unreachable_repo_hint(repo_url: str) -> str:
    """What to do when a producer's repository can't be reached. One wording
    for every verb that meets it; the URL is quoted where it sits in a command,
    since the producer controls it."""
    from ._registry_git_ops import (
        NETWORK_TOO,
        github_access_hint,
        github_owner,
        github_refusal,
        url_git_uses,
    )

    refused = github_refusal(repo_url)
    if refused is not None:  # refused before git ran: what to fix, not a network failure
        return refused.hint or ""
    # The URL is a value here, so its credentials come out of its structure,
    # whatever characters the password holds; strip_userinfo, which stops at
    # "#" and "?", stays the backstop for free text.
    url = _credentials_out(repo_url)
    moved = "if it moved, the catalog entry is out of date, so tell the producer"
    used = url_git_uses(repo_url)
    if github_owner(used):  # GitHub is reached through gh: say which account to use
        return f"could not reach the producer's repository {url}: {github_access_hint(used)}; {NETWORK_TOO}; {moved}"
    return (
        f"could not reach the producer's repository {url}: check your network and git access "
        f"(git ls-remote {shlex.quote(url)}); {moved}"
    )


class MintdError(Exception):
    """What failed (the message), what to do next (``hint``) and the exit code.

    A subclass may set ``hint`` or ``exit_code`` on the class; the constructor
    overrides them only when given.
    """

    hint: str | None = None
    exit_code: int = 1

    def __init__(self, message: str = "", hint: str | None = None, exit_code: int | None = None) -> None:
        super().__init__(message)
        if hint is not None:
            self.hint = hint
        if exit_code is not None:
            self.exit_code = exit_code


class CloneFailedHere(MintdError):
    """git reached the producer's repository, and the clone failed on this
    computer (``failed_here_hint`` says how). Raised in place of an unreachable
    producer, whose hint sends the user to the network or another gh account."""


#: What git and dvc print when a clone fails on this computer, not at the
#: producer: the OS's words for a full disk (dvc's ``[Errno 28]``, git's write
#: error), and a name in the producer's tree git won't write here, refused by
#: git (``invalid path``, in git's words and in dvc's) or by the OS (``File
#: name too long``; ``Filename too long`` on Windows). Each pattern runs to the
#: line's last quote or colon, since git prints the path raw.
_DISK_FULL = "No space left on device"
_REFUSED = (
    (re.compile(r"invalid path '(.+)'\s*$", re.MULTILINE), "isn't valid on"),
    (re.compile(r"(?:cannot stat|unable to create file|cannot create directory at) '?(.+?)'?: File ?name too long\s*$",
                re.MULTILINE), "is too long for"),
)
#: git's own error line for a write this account may not make here. An SSH
#: refusal ("git@github.com: Permission denied (publickey).") isn't one.
_CANT_WRITE = re.compile(r"^(?:error|fatal): .*(?:: Permission denied|: Read-only file system|insufficient permission.*)",
                         re.MULTILINE)
#: The path in that line: its last quoted one, or the database git couldn't add to.
_DENIED_PATH = re.compile(r"'([^'\n]+)'[^'\n]*$|repository database (\S+)")


def _outside(path: str, folder: str) -> bool:
    """Whether git's ``path`` is a full path out of ``folder`` (a relative one is git's own, in it)."""
    if not os.path.isabs(path):
        return False
    try:
        return os.path.commonpath([os.path.realpath(path), os.path.realpath(folder)]) != os.path.realpath(folder)
    except ValueError:  # Windows: another drive
        return True


def failed_here_hint(stderr: str, folder: str, *, tmp: bool = False, producer: bool = True) -> str | None:
    """What to do when ``stderr`` shows a clone failed on this computer, or
    None when it shows no such cause. ``folder`` is where the clone went: with
    ``tmp``, the temporary folder, which TMPDIR moves. Not ``producer``: a
    repository such as the catalog's, without the producer's remedies. A line
    git passes on from the other side starts ``remote:``, and is not this
    computer's."""
    here = "\n".join(line for line in stderr.split("\n") if not line.startswith("remote:"))
    if _DISK_FULL in here:
        room = "set TMPDIR to a folder on a disk with room" if tmp else "clone to a disk with room: --dest <dir>"
        return f"the disk holding {folder} is full\nfree space there" + (f", or {room}" if producer else "")
    for refused, why in _REFUSED:
        if bad := refused.search(here):
            source, who = ("the producer's repo", "the producer") if producer else ("its repo", "whoever keeps it")
            return f"git won't write '{bad[1]}' from {source}:\nits name {why} this computer\nask {who} to rename it"
    if line := _CANT_WRITE.search(here):
        path = _DENIED_PATH.search(line[0])
        if path and _outside(denied := path[1] or path[2], folder):
            return f"this account was refused '{denied}'\ncheck its permissions"
        return f"this account can't write in {folder}\ncheck the permissions there"
    return None


_PLAIN_URL = re.compile(
    r"(?i)file:///.*|(?:(?:(?:git\+)?ssh|ssh\+git)://(?:[^\s/:@?#,%]+@)?|[a-z][a-z0-9+.-]*://)"
    # A host is required: git reads `https:///user:pw@host/r` as that login. And no "@" in what follows a port:
    # `https://user:12/pw@host` is a password with a raw "/", read as host `user`.
    r"(?:\[[0-9a-f:.]+\]|[^\s/:@?#,]+)(?:/[^?#]*|:\d*(?:/[^?#@]*)?)?")
# With no scheme: `user:password@host:path` (the user may be empty), or a "?" or "#" in the host or after a ":".
# The lookahead leaves a Windows path (`C:\repo\a@b`) alone: no name in one holds a ":" or a "?".
_SCP_CREDENTIAL = re.compile(r"(?![A-Za-z]:[\\/][^:?]*$)(?:[^/:@]*:[^/]*@|[^/:?#]*(?::.*(?:@[^/]*:|[?#])|[?#]))")

# Must be a plain URL or is refused: anything with "://", a scheme with one slash or a backslash (curl reads a login
# from `https:/user:pw@host`), and git's `helper::address`.
_CLAIMS_A_SCHEME = re.compile(r"(?i).*://|(?:git\+)?(?:https?|ftps?|ssh(?:\+git)?|git|s3|file):[\\/]|[a-z0-9][a-z0-9+.-]*::")
# Python's urlsplit drops a tab or a newline inside a URL, so what it hides is read all the same. A plain space
# passes: dvc takes `s3://bucket/my lab`, and folders have them.
_CONTROL = re.compile(r"[^\S ]|[\x00-\x1f\x7f-\x9f]")

URL_REFUSED = "holds a credential, a query or a fragment, or isn't a well-formed URL"
CREDENTIAL_FIX = ("edit the URL in that file, then revoke the credential\n"
                  "GitHub is reached through gh, other git hosts through git's helper\n"
                  "S3 through the AWS credentials file")


def url_refusal(url: str) -> str | None:
    """Why mintd won't read ``url``, or None. The reason quotes no part of it.

    Refused: a login on a URL that isn't ssh (a token can sit there, so a
    login with no secret, as in `https://user@host/r.git`, is refused too), a
    password on any address, a "?" or "#", a URL with no host, a port that
    isn't digits, a control character or any whitespace but a space inside,
    http(s), ftp(s), ssh, git, s3 or file (or a `git+` form) not followed by
    "//", git's `helper::address`, and an "@" after a port (write one that
    belongs to the path as `%40`). Not judged, because each reads as an
    ordinary address: a token in the path, a token as an ssh login or as a
    login with a raw "/" and no colon, and an address with no scheme whose
    first ":" comes before any "@" (`someone:12,pass/word@host`, which git
    reads as host `someone`). `file://` and local paths otherwise pass.
    Anything over 2,000 characters is refused."""
    url = url.strip()
    # The length first: the second pattern is quadratic on a long run of "@".
    refused = len(url) > 2000 or _CONTROL.search(url) or (
        not _PLAIN_URL.fullmatch(url) if _CLAIMS_A_SCHEME.match(url) else _SCP_CREDENTIAL.match(url))
    return URL_REFUSED if refused else None
