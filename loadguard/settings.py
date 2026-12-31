"""Settings and folders. Everything lives in the user's own config and state folders."""
import json
import os
import pathlib
import shutil

DEFAULTS = {
    "warn_pct": 12,        # "getting low" below this share of memory available
    "crit_pct": 6,         # "nearly full" below this share
    "notify": True,
    "auto_pause": True,    # pause Load Guard's own jobs when memory is nearly full
    "parallel": 1,
    "job_cap_gb": 4.0,
    "job_cores": max(1, (os.cpu_count() or 2) // 2),
}
LIMITS = {"warn_pct": (3, 50), "crit_pct": (2, 40), "parallel": (1, 8),
          "job_cap_gb": (0.1, 1024), "job_cores": (1, os.cpu_count() or 1)}


def _dir(var, fallback):
    base = os.environ.get(var) or os.path.join(os.path.expanduser("~"), fallback)
    path = pathlib.Path(base) / "loadguard"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def config_dir():
    return _dir("XDG_CONFIG_HOME", ".config")


def state_dir():
    return _dir("XDG_STATE_HOME", ".local/state")


def command():
    """What to type to call Load Guard here: the installed command, or the script in its folder."""
    if shutil.which("loadguard"):
        return "loadguard"
    path = str(pathlib.Path(__file__).resolve().parent.parent / "run.sh")
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path.startswith(home + "/") else path


def plain(text):
    """Text that can always be shown: file names need not be valid UTF-8."""
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def write_atomic(path, text):
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="surrogateescape") as f:
        f.write(text)
    os.replace(tmp, path)


def load():
    values = dict(DEFAULTS)
    try:
        saved = json.loads((config_dir() / "settings.json").read_text())
    except (OSError, ValueError):
        saved = {}
    if isinstance(saved, dict):
        for key, default in DEFAULTS.items():
            v = saved.get(key)
            if isinstance(default, bool):
                if isinstance(v, bool):
                    values[key] = v
            elif isinstance(v, (int, float)) and not isinstance(v, bool):
                low, high = LIMITS[key]
                values[key] = type(default)(min(high, max(low, v)))
    values["crit_pct"] = min(values["crit_pct"], values["warn_pct"] - 1)
    return values


def save(values):
    write_atomic(config_dir() / "settings.json", json.dumps(values, indent=1))
