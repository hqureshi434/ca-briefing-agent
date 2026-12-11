"""Container runtime fixes, imported first by app.py.

Some hosts (Nasiko's free tier) run the container with a read-only root filesystem and an
unwritable HOME. CrewAI writes under ~/.local/share on import and the Relate graph needs a
folder, so find a writable directory and point HOME, TMPDIR and BRIEFING_DB at it.
Logs directory paths only; no env values.
"""
import os
import tempfile

CANDIDATES = [os.environ.get("HOME", ""), "/tmp", "/dev/shm", "/var/tmp", "/run", "/workspace",
              "/app", os.getcwd()]


def _writable(d: str) -> bool:
    if not d or not os.path.isdir(d):
        return False
    try:
        with tempfile.NamedTemporaryFile(dir=d):
            return True
    except OSError:
        return False


results = {d: _writable(d) for d in dict.fromkeys(CANDIDATES) if d}
base = next((d for d, ok in results.items() if ok), None)
print(">>> Writable dirs: " + ", ".join(f"{d}={'yes' if ok else 'no'}" for d, ok in results.items()),
      flush=True)
if base and not _writable(os.environ.get("HOME", "")):
    root = os.path.join(base, "agent-home")
    os.makedirs(os.path.join(root, ".local", "share"), exist_ok=True)
    os.environ["HOME"] = root
    os.environ["XDG_DATA_HOME"] = os.path.join(root, ".local", "share")
    os.environ["TMPDIR"] = base
    tempfile.tempdir = base
    db = os.environ.get("BRIEFING_DB", "")
    if not db or not _writable(os.path.dirname(db) or "."):
        os.environ["BRIEFING_DB"] = os.path.join(root, "briefing.relate")
    print(f">>> Using {root} as HOME and graph folder (HOME was not writable)", flush=True)
