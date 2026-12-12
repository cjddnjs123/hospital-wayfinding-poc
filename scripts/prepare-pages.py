"""Create an exact-commit Pages archive containing only tracked public assets."""
import argparse
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import subprocess
import tarfile

ROOT_FILES = {
    "index.html", "style.css", "site.js", "ar-world.js", "seg.js",
    "seg-patch.js", "seg-worker.js", "CREDITS.txt", ".nojekyll",
}

def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args])

def prepare(root, output, commit):
    root = root.resolve()
    if git(root, "rev-parse", "HEAD").decode().strip() != commit:
        raise ValueError("Checkout does not match the requested commit.")
    subprocess.run(["git", "-C", str(root), "diff", "--quiet", "HEAD", "--"], check=True)
    selected = []
    for record in git(root, "ls-files", "--stage", "-z").decode().split("\0"):
        if not record:
            continue
        metadata, name = record.split("\t", 1)
        mode, _, stage = metadata.split()
        path = PurePosixPath(name)
        public = name in ROOT_FILES or path.parts[0] in {"assets", "external"}
        if not public or (name != ".nojekyll" and any(p.startswith(".") for p in path.parts)):
            continue
        if path.is_absolute() or ".." in path.parts or mode not in {"100644", "100755"} or stage != "0":
            raise ValueError("Only regular public files are allowed: " + name)
        source = root / name
        if any((root / Path(*path.parts[:i])).is_symlink() for i in range(1, len(path.parts) + 1)):
            raise ValueError("Symlink is not allowed: " + name)
        selected.append(name)
    if not ROOT_FILES.issubset(selected):
        raise ValueError("A required public entry file is missing.")
    selected.sort()
    total = 0
    with output.open("xb") as target, tarfile.open(fileobj=target, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name in selected:
            data = (root / name).read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
            total += len(data)
    summary = {"commit": commit, "files": len(selected), "source_bytes": total,
               "artifact_sha256": hashlib.sha256(output.read_bytes()).hexdigest()}
    return summary

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prepare(Path.cwd(), args.output, args.commit), sort_keys=True))
