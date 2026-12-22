"""Git evidence for a local research run. No remote operations."""

import re
import subprocess
from hashlib import sha256
from pathlib import Path
from typing import Annotated

from pydantic import Field

from trading.domain.common import Model, Sha256

GitID = Annotated[str, Field(pattern="^[a-f0-9]{40}$")]


class Source(Model):
    head: GitID
    tree: GitID
    index: GitID
    work: Sha256
    lock: Sha256
    dirty: bool

    def require(self, commit: str, *, published_tree: str | None = None):
        # The caller must obtain published_tree from a verified remote commit.
        if not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError("Invalid revision")
        if self.dirty or self.index != self.tree:
            if (
                not self.dirty
                and published_tree == self.index
                and commit != self.head
                and len(commit) == 40
            ):
                return
            raise ValueError("Unverified tree")
        if commit != self.head or published_tree not in (None, self.tree):
            raise ValueError("Wrong commit")


def capture(root: Path) -> Source:
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    def rev(expr):
        return git("rev-parse", "--verify", expr).decode().strip()

    listed = git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    digest = sha256()
    for name in sorted(set(listed.split(b"\0")) - {b""}):
        file = root / name.decode("utf-8")
        if file.is_symlink():
            raise ValueError("Source symlink")
        digest.update(name + b"\0")
        digest.update(sha256(file.read_bytes()).digest() if file.exists() else b"missing")
    return Source(
        head=rev("HEAD"),
        tree=rev("HEAD^{tree}"),
        index=git("write-tree").decode().strip(),
        work=digest.hexdigest(),
        lock=sha256((root / "uv.lock").read_bytes()).hexdigest(),
        dirty=bool(
            git("diff", "--name-only", "-z")
            or git("ls-files", "--others", "--exclude-standard", "-z")
        ),
    )
