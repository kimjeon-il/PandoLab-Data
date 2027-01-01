"""Reserve peak local bytes through the shared Pando admission point."""
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess


@contextmanager
def reserve_space(directory, peak, label, purpose="scratch", *, resource=None):
    library = Path(__file__).resolve().parents[2]
    root = Path(os.environ.get("PANDO_CONSUMER_ROOT", library.parent / "development")).resolve()
    hook = (library / "tools/register-consumer.mjs").as_uri()
    tool = root / "scripts/lib/workspace-storage.mjs"

    def call(*args):
        with subprocess.Popen(["node", "--import", hook, str(tool), *args], cwd=root,
                              env={**os.environ, "PANDO_CONSUMER_ROOT": str(root)}, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf8") as child:
            out, error = child.communicate()
            if child.returncode:
                raise OSError(error.strip() or "Storage reservation failed")
            return out.strip()

    token = call("reserve", str(Path(directory).absolute()), str(peak), purpose, label, resource or "")
    try:
        yield
    finally:
        call("release", token)
