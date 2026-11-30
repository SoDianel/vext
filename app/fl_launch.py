"""Read-only FL preset resolution and the local controller bridge."""

import csv
import copy
import hashlib
import hmac
import io
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

from app import db, fl_database, fl_records, logbuf, pictures
from app.config import FL_PLUGIN_DB_ROOT, PROJECT_ROOT

try:
    import winreg
except ImportError:  # not Windows
    winreg = None

CONTROLLER_SCRIPT_NAME = "device_VEXT.py"
BRIDGE_CONFIG_NAME = "config.json"
PRESET_GLOB = "*.fst"


CONTROLLER_REVISION = 12

BRIDGE_DIR = PROJECT_ROOT / "fl-bridge"
SCRIPT = Path(__file__).parent / "static" / "fl-controller" / CONTROLLER_SCRIPT_NAME
_lock = threading.Lock()
_result = {"state": "idle"}
_process_cache = (0.0, False)
_listing_cache: tuple = (None, [])
_digest_cache: dict = {}
_listing_lock = threading.Lock()
_library_lock = threading.Lock()
_library_cache = {}
_index_manifest_cache = {}
_index_manifest_lock = threading.Lock()
_LIBRARY_TTL = 5.0
_filed_cache: dict[str, tuple[float, dict]] = {}
_filed_lock = threading.Lock()
_FILED_TTL = 10.0
_nfo_cache: dict[Path, tuple[tuple[int, int, int], dict]] = {}
_log_lock = threading.Lock()
_logged_events: set[tuple] = set()
_log_order: deque = deque(maxlen=512)
_log_started = time.time()


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _exchange_file(name: str) -> Path:
    config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
    return Path(config.get("directory", str(BRIDGE_DIR))) / name


def roots(conn) -> tuple[Path, Path]:
    installed = Path(db.get_setting(conn, "fl_plugin_db_root", FL_PLUGIN_DB_ROOT)).resolve()
    return installed, installed.parent


def _nfo_fields(path: Path) -> dict:
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    previous = _nfo_cache.get(path)
    if previous is not None and previous[0] == stamp:
        return previous[1]
    fields = {key: value for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
              if "=" in line for key, value in [line.split("=", 1)]}
    if len(_nfo_cache) >= 20000:
        _nfo_cache.clear()
    _nfo_cache[path] = (stamp, fields)
    return fields


def _index_manifest(root):
    marker = root / "VEXT" / ".vext-index.json"
    if not marker.is_file():
        return None
    if marker.is_symlink() or marker.parent.is_symlink():
        raise ValueError("Symlinked VEXT indexes are not supported.")
    stamp = _file_stamp(marker)
    key = str(root)
    with _index_manifest_lock:
        previous = _index_manifest_cache.get(key)
        if previous and previous[0] == stamp:
            return previous[1]
        manifest = _read_json(marker)
        if not manifest.get("managed_by_vext") or manifest.get("schema_version") != 2:
            raise ValueError("The VEXT alphabetical index needs updating. Re-index it in FL Database.")
        _index_manifest_cache[key] = (stamp, manifest)
        return manifest


def _prefer_indexed(root, preset):
    """Keep Installed identity stable; navigate and drag its verified alphabetical copy."""
    manifest = _index_manifest(root)
    if manifest is None:
        return preset
    entry = manifest.get("entries", {}).get(preset["key"])
    if not isinstance(entry, dict):
        raise ValueError("This plugin is missing from the VEXT index. Re-index it in FL Database.")
    relative = Path(str(entry.get("path", "")).replace("\\", "/"))
    parts = relative.parts
    if (relative.is_absolute() or len(parts) != 4 or ".." in parts or parts[0] != "VEXT"
            or parts[1] != preset["kind"] or relative.suffix.lower() != ".fst"):
        raise ValueError("Invalid VEXT index entry. Re-index it in FL Database.")
    target = root / relative
    cursor = root
    for part in parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError("Symlinked VEXT presets are not supported.")
    source = Path(preset["path"])
    if target.with_suffix('.nfo').is_symlink() or source.with_suffix('.nfo').is_symlink():
        raise ValueError("Symlinked FL metadata is not supported.")
    try:
        valid = (target.is_file() and target.resolve().is_relative_to((root / "VEXT").resolve())
                 and _fst_digest(source).hex() == entry.get("fst_sha256")
                 and _fst_digest(target).hex() == entry.get("fst_sha256")
                 and _fst_digest(source.with_suffix('.nfo')).hex() == entry.get("source_nfo_sha256")
                 and _fst_digest(target.with_suffix('.nfo')).hex() == entry.get("indexed_nfo_sha256"))
    except OSError:
        valid = False
    if not valid:
        raise ValueError("The VEXT index copy changed or is missing. Re-index it in FL Database.")
    return {**preset, "source_path": str(source), "path": str(target),
            "browser_key": relative.as_posix(), "index_group": parts[2],
            "index_groups": manifest.get("group_names", {}).get(preset["kind"], [parts[2]]),
            "route": [root.name, *parts[:-1], target.stem]}


def presets(conn, plugin_id: int) -> list[dict]:
    """Resolve Installed records through the FL inventory matcher, including catalog copies."""
    rows = list(db.all_plugins(conn))
    selected = next((r for r in rows if r["id"] == plugin_id), None)
    if selected is None:
        raise ValueError("Plugin not found.")
    if selected["format"] == "AAX":
        raise ValueError("This plugin cannot be loaded in FL Studio.")
    from app import dedup
    groups = dedup.unify_groups(rows)
    group_id = groups[plugin_id]
    member_ids = {r["id"] for r in rows if groups[r["id"]] == group_id}
    blocked = {p.casefold() for p in db.quarantined_host_paths(conn)}
    usable = _usable_preset_ids(rows, member_ids, blocked)
    if not usable:
        raise ValueError("This plugin is missing, corrupted, quarantined, or unsupported in FL Studio.")
    _, root = roots(conn)
    index = fl_records.context(conn)
    found, seen = [], set()
    for record in index["records"]:
        preset = _preset_from_record(conn, record, index, usable, root, seen)
        if preset is not None:
            found.append(preset)
    found.sort(key=lambda p: (p["name"].casefold(), p["format"].casefold(), p["key"].casefold()))
    return found


def _usable_preset_ids(rows, member_ids, blocked) -> set[int]:
    from app.hosting import waves
    return {r["id"] for r in rows if r["id"] in member_ids and r["format"] != "AAX"
              and r["status"] != "corrupted" and r["host_path"].casefold() not in blocked
              and Path(waves.bundle_path(r["host_path"]) if r["format"] == "WAVES" else r["host_path"]).exists()}


def _preset_from_record(conn, record, index, usable, root, seen) -> dict | None:
    row = fl_records.match(conn, record, index)
    if row is None or row["id"] not in usable:
        return None
    fst = record["fst"].resolve()
    if fst in seen or not fst.is_file():
        return None
    if not fst.is_relative_to(root):
        return None
    relative = fst.relative_to(root)
    if (len(relative.parts) < 4 or relative.parts[0].casefold() != "installed"
            or relative.parts[1].casefold() not in ("effects", "generators")
            or relative.parts[2].casefold() not in ("vst", "vst3", "clap", "fruity")):
        return None
    seen.add(fst)
    return _prefer_indexed(root, {"plugin_id": row["id"], "key": relative.as_posix(), "name": record["name"],
                  "path": str(fst), "root": str(root), "route": [root.name, *relative.parts[:-1], fst.stem],
                  "kind": record["section"], "format": relative.parts[2]})


def select_preset(conn, plugin_id: int | None, key: str) -> dict:
    if plugin_id is None:
        return preset_by_key(conn, key)
    if key:
        # Validate only the selected file and current catalog identity. Rebuilding
        # the entire FL inventory here takes longer than a normal drag gesture.
        from app import dedup
        picked = preset_by_key(conn, key)
        rows = list(db.all_plugins(conn))
        selected = next((row for row in rows if row['id'] == plugin_id), None)
        if selected is None or selected['format'] == 'AAX':
            raise ValueError('This plugin cannot be loaded in FL Studio.')
        groups = dedup.unify_groups(rows)
        if groups.get(plugin_id) != groups.get(picked['plugin_id']):
            raise ValueError('The FL preset no longer matches this plugin. Refresh the library and retry.')
        return picked
    choices = presets(conn, plugin_id)
    selected = choices
    if not selected:
        raise ValueError("No matching Installed FL preset. Scan the plugin in FL Studio's Plugin Manager, then retry.")
    if len(selected) != 1:
        raise ValueError("Choose the FL preset and format to load.")
    return selected[0]


def _controller_source(config):
    return SCRIPT.read_text(encoding="utf-8-sig").replace(
        "CONTROLLER_CONFIG = None  # populated by the VEXT installer",
        "CONTROLLER_CONFIG = " + repr(config))


def setup_info(conn) -> dict:
    installed, _ = roots(conn)
    destination = installed.parent.parent.parent / "Settings" / "Hardware" / "VEXT"
    script_path = destination / CONTROLLER_SCRIPT_NAME
    config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
    expected = {"directory": str(destination.resolve()), "secret": config.get("secret")}
    current = script_path.read_text(encoding="utf-8") if script_path.is_file() else ""
    installed = bool(current and config.get("secret") and config.get("directory") == expected["directory"])
    return {"script_path": str(script_path), "installed": installed,
            "update_available": bool(current and current != _controller_source(expected)),
            "port": db.get_setting(conn, "fl_launch_port", "VEXT"), "result": status(),
            "midi_driver": _midi_driver_info()}


def _midi_driver_info() -> dict:
    """The VEXT MIDI port driver state for the setup card. Never raises."""
    try:
        from app.hosting import midi_driver_install, midi_driver_state
        state = midi_driver_state.driver_state()
        name = str(state.get("state") or "unknown")
        return {"state": name, "installed": name == "installed_ok",
                "needs_restart_of_apps": bool(state.get("restart_apps_required", False)),
                "helper_found": midi_driver_install.find_setup_exe() is not None}
    except Exception as exc:
        return {"state": "unknown", "installed": False, "needs_restart_of_apps": False,
                "helper_found": False, "error": str(exc)}


def install(conn, expected_path: str) -> dict:
    info = setup_info(conn)
    destination = Path(info["script_path"])
    if str(destination) != expected_path:
        raise ValueError("The FL data folder changed. Review the script destination again.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Archive only VEXT's known legacy files, outside FL's Hardware folder.
    legacy = [p for p in destination.parent.iterdir() if p.is_file() and (
        p.name.startswith(CONTROLLER_SCRIPT_NAME) or p.name in {
            "vext_config.json", "vext_config.json.bak", "diagnostics.json", "heartbeat.json",
            "heartbeat.json.tmp", "request.json", "response.json"})]
    if legacy:
        archive = BRIDGE_DIR / "controller-backups" / str(time.time_ns())
        archive.mkdir(parents=True, exist_ok=True)
        for path in legacy:
            shutil.copy2(path, archive / path.name)
    config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
    config = {"directory": str(destination.parent.resolve()), "secret": config.get("secret") or secrets.token_hex(32)}
    destination.write_text(_controller_source(config), encoding="utf-8")
    _write_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME, config)
    for path in legacy:
        if path != destination:
            path.unlink()
    return setup_info(conn)


def _controller_events():
    config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
    if not config.get("secret"):
        return []
    try:
        with _exchange_file("script.log").open("rb") as stream:
            stream.seek(0, 2)
            stream.seek(max(0, stream.tell() - 262144))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    result = []
    for line in lines:
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            signature = event.pop("signature", "")
            expected = hmac.new(config["secret"].encode("utf-8"),
                json.dumps(event, sort_keys=True, separators=(",", ":")).encode("utf-8"), hashlib.sha256).hexdigest()
            if isinstance(signature, str) and hmac.compare_digest(signature, expected):
                result.append(event)
        except ValueError:
            continue
    return result


def _log_once(key: tuple, text: str, level: str = "error") -> None:
    with _log_lock:
        if key in _logged_events:
            return
        if len(_log_order) == _log_order.maxlen:
            _logged_events.discard(_log_order[0])
        _log_order.append(key)
        _logged_events.add(key)
        secret = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME).get("secret")
        if isinstance(secret, str) and secret:
            text = text.replace(secret, "[redacted]")
        logbuf.add("FL controller", text, level)


def collect_logs() -> None:
    config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
    secret = config.get("secret")
    if not isinstance(secret, str) or not secret:
        return
    events = [e for e in _controller_events() if e.get("kind") == "diagnostic"]
    for event in events[-64:]:
        if not _valid_controller_diagnostic(event, _log_started, time.time()):
            continue
        _log_once(("diagnostic", event.get("id")), _controller_diagnostic_text(event), event.get("level", "error"))


def _valid_controller_diagnostic(event, started, now) -> bool:
    if not isinstance(event, dict):
        return False
    event_id, stamp = event.get("id"), event.get("time")
    if not isinstance(event_id, str) or not event_id or len(event_id) > 128:
        return False
    if not isinstance(stamp, (int, float)) or not started <= stamp <= now + 5:
        return False
    return event.get("level", "error") in ("info", "warning", "error")


def _controller_diagnostic_text(event) -> str:
    stage = str(event.get("stage", "script"))[:100]
    message = str(event.get("message", ""))[:4000]
    context = ""
    if event.get("plugin"):
        context += " | Plugin: " + str(event["plugin"])[:500]
    if event.get("build"):
        context += " | Build: " + str(event["build"])[:100]
    if event.get("request_id"):
        context += " | Request: " + str(event["request_id"])[:128]
    text = stage + ": " + message + context
    if event.get("traceback"):
        text += "\n" + str(event["traceback"])[-16000:]
    return text


def _log_request_failure(result: dict) -> None:
    if result.get("state") not in ("error", "unknown") or result.get("diagnostic_id"):
        return
    message = str(result.get("message", "FL request failed."))
    if result.get("plugin"):
        message += " | Plugin: " + str(result["plugin"])
    _log_once(("request", result.get("id"), result.get("state")), message)


def status() -> dict:
    collect_logs()
    result = dict(_result)
    if result.get("state") in ("pending", "accepted", "activating"):
        replies = [e for e in _controller_events() if e.get("kind") == "reply" and e.get("id") == result.get("id")]
        if replies:
            reply = replies[-1]
            result.update(reply)
            if reply.get("revision") != CONTROLLER_REVISION:
                result.update(state="error", message="FL is running an older VEXT controller. Reload the script in FL Studio.")
        if result.get("state") in ("pending", "accepted", "activating") and time.time() > result["expires"]:
            message = ("FL received the request but did not finish. Check script.log and FL for an open dialog."
                       if replies else "FL did not acknowledge the request. Reload the VEXT controller in FL MIDI settings and check script.log.")
            result.update(state="unknown", message=message)
        _result.update(result)
        collect_logs()
    _log_request_failure(result)
    return result


def fl_running() -> bool:
    """Inspect process names only; cache the Windows query between UI polls."""
    global _process_cache
    now = time.monotonic()
    if now - _process_cache[0] < 3:
        return _process_cache[1]
    running = False
    if os.name == "nt":
        try:
            output = subprocess.run(
                ["tasklist.exe", "/FO", "CSV", "/NH"], check=False, capture_output=True,
                text=True, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            running = any(row and row[0].casefold() in {"fl.exe", "fl64.exe", "fl (scaled).exe", "fl64 (scaled).exe"}
                          for row in csv.reader(io.StringIO(output.stdout)))
        except (OSError, subprocess.TimeoutExpired):
            pass
    _process_cache = (now, running)
    return running


def connection(conn) -> dict:
    info = setup_info(conn)
    running = fl_running()
    events = _controller_events()
    beats = [e for e in events if e.get("kind") == "heartbeat"]
    heartbeat = beats[-1] if beats else {}
    acks = [e for e in events if e.get("kind") == "reply" and e.get("state") == "ready"
            and e.get("revision") == CONTROLLER_REVISION and e.get("time", 0) >= _log_started
            and e.get("session") == heartbeat.get("session")]
    acknowledged = bool(acks and 0 <= time.time() - acks[-1].get("time", 0) < 10)
    config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
    stamp = heartbeat.get("time", 0)
    fresh = isinstance(stamp, (int, float)) and 0 <= time.time() - stamp < 6
    connected = bool(running and info["installed"] and not info["update_available"]
                     and config.get("secret") and heartbeat.get("alive") and fresh and acknowledged
                     and heartbeat.get("revision") == CONTROLLER_REVISION)
    binding = fl_midi_binding()
    message = _connection_message(running, info, heartbeat, fresh, acknowledged, connected, binding)
    return {"running": running, "connected": connected, "needs_probe": bool(running and info["installed"] and not info["update_available"] and (not acknowledged or time.time() - acks[-1].get("time", 0) >= 4)), "message": message, "transport": acks[-1].get("transport") if acknowledged else None, "binding": binding}


# FL Studio stores its MIDI device rows in HKCU. VEXT only receives MIDI when the VEXT input and
# the VEXT output share one Port number. Everything below is read-only and never raises.
FL_REGISTRY_KEY = r"Software\Image-Line"
FL_MIDI_DEVICE = "VEXT"
FL_MIDI_STEPS = (
    "FL Studio > Options > MIDI.",
    "Input: select VEXT, tick Enable, Controller type = VEXT, set a Port number.",
    "Output: select VEXT and set the SAME Port number.",
    "Reload the controller (toggle Enable).",
)
_FL_BINDING_MESSAGES = {
    "no_input": "FL has not seen the VEXT port yet: restart FL Studio.",
    "input_disabled": "In FL Studio > Options > MIDI, tick Enable on the VEXT input, then reload the controller.",
    "wrong_controller": "In FL Studio > Options > MIDI, set the VEXT input Controller type to VEXT, then reload the controller.",
    "no_input_port": "In FL Studio > Options > MIDI, set a Port number on the VEXT input, then reload the controller.",
    "no_output_port": "In FL Studio > Options > MIDI, set a Port number on the VEXT output, the SAME number as the VEXT input, then reload the controller.",
    "port_mismatch": "In FL Studio > Options > MIDI assign the VEXT input and the VEXT output the SAME Port number, then reload the controller.",
}
_FL_MIDI_INPUT_VALUES = ("Port", "Type", "Enabled", "ScriptFolder", "ConnectionCounter")


def _as_int(value):
    # FL writes these rows as REG_SZ text ("2", "-3"), so numeric strings are accepted too.
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _binding_result(state, fl_version, input_info, output_info) -> dict:
    return {"ok": state == "ok", "state": state, "fl_version": fl_version, "input": input_info,
            "output": output_info,
            "steps": list(FL_MIDI_STEPS) if state not in ("ok", "unknown") else []}


def evaluate_binding(input_row, output_row) -> dict:
    """Pure rule set. input_row / output_row are dicts keyed by FL's registry value names, or None when the row is missing."""
    port = _as_int((input_row or {}).get("Port"))
    input_info = None if input_row is None else {
        "port": port, "enabled": _as_int(input_row.get("Enabled")) == 1,
        "script_folder": input_row.get("ScriptFolder") if isinstance(input_row.get("ScriptFolder"), str) else None,
        "type": _as_int(input_row.get("Type"))}
    output_port = None if output_row is None else _as_int(output_row.get("Port"))
    output_info = None if output_row is None else {"port": output_port}
    if input_row is None:
        state = "no_input"
    elif not input_info["enabled"]:
        state = "input_disabled"
    elif (input_info["script_folder"] or "").casefold() != "vext" or input_info["type"] != -3:
        state = "wrong_controller"
    elif port is None or port < 0:
        state = "no_input_port"
    elif output_port is None or output_port < 0:
        state = "no_output_port"
    elif port != output_port:
        state = "port_mismatch"
    else:
        state = "ok"
    return _binding_result(state, None, input_info, output_info)


def _reg_subkeys(key) -> list:
    names = []
    index = 0
    while True:
        try:
            names.append(winreg.EnumKey(key, index))
        except OSError:
            return names
        index += 1


def _reg_value(key, name):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return None


def _find_device_row(names, device_name):
    """Exact case-insensitive name first; otherwise a prefix match only when it is unique."""
    target = device_name.casefold()
    exact = [n for n in names if n.casefold() == target]
    if exact:
        return exact[0]
    prefixed = [n for n in names if n.casefold().startswith(target)]
    return prefixed[0] if len(prefixed) == 1 else None


def _read_midi_row(version, section, device_name, value_names):
    try:
        with winreg.OpenKey(version, section, 0, winreg.KEY_READ) as container:
            found = _find_device_row(_reg_subkeys(container), device_name)
            if found is None:
                return None
            with winreg.OpenKey(container, found, 0, winreg.KEY_READ) as row:
                return {name: _reg_value(row, name) for name in value_names}
    except OSError:
        return None


def _read_registry(device_name):
    """One dict per 'FL Studio *' version key, or None when the FL registry cannot be read at all."""
    if winreg is None:
        return None
    versions = []
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, FL_REGISTRY_KEY, 0, winreg.KEY_READ) as root:
        for name in _reg_subkeys(root):
            if not name.casefold().startswith("fl studio "):
                continue
            with winreg.OpenKey(root, name, 0, winreg.KEY_READ) as version:
                versions.append({
                    "name": name, "last_write": winreg.QueryInfoKey(version)[2],
                    "input": _read_midi_row(version, r"Devices\MIDI input", device_name, _FL_MIDI_INPUT_VALUES),
                    "output": _read_midi_row(version, r"Devices\MIDI output", device_name, ("Port",))})
    return versions


def _connection_counter(version) -> int:
    value = _as_int((version["input"] or {}).get("ConnectionCounter"))
    return -1 if value is None else value


def fl_midi_binding(device_name=FL_MIDI_DEVICE) -> dict:
    """Which FL Studio MIDI port rows VEXT is bound to. Never writes and never raises."""
    try:
        versions = _read_registry(device_name)
        if not versions:
            return _binding_result("unknown", None, None, None)
        with_input = [v for v in versions if v["input"] is not None]
        chosen = max(with_input or versions, key=lambda v: (_connection_counter(v), v["last_write"]))
        result = evaluate_binding(chosen["input"], chosen["output"])
        result["fl_version"] = chosen["name"]
        return result
    except Exception:
        return _binding_result("unknown", None, None, None)


def _connection_message(running, info, heartbeat, fresh, acknowledged, connected, binding=None) -> str:
    if connected:
        message = "Connected to FL Studio"
    else:
        message = "FL Studio running, controller disconnected" if running else "FL Studio closed"
    if running and not connected:
        if not info["installed"]:
            message = "Install the VEXT controller from Configuration > DAWs."
        elif info["update_available"]:
            message = "Update the VEXT controller, then reload it in FL Studio."
        elif heartbeat.get("revision") != CONTROLLER_REVISION:
            message = "FL is running an older VEXT controller. Reload the script or restart FL Studio."
        elif (binding or {}).get("state") in _FL_BINDING_MESSAGES:
            message = _FL_BINDING_MESSAGES[binding["state"]]
        elif fresh and not acknowledged:
            message = "Controller is running; checking the request connection to FL."
        elif not fresh:
            message = "Reload the VEXT controller in FL Studio MIDI settings; no heartbeat received."
        else:
            message = "VEXT controller settings do not match. Reinstall it from Configuration > DAWs."
    return message


def _enqueue_controller_request(request):
    config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
    value = {k: v for k, v in request.items() if k != "secret"}
    value.update(kind="request", time=time.time())
    value["signature"] = hmac.new(config["secret"].encode("utf-8"),
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"), hashlib.sha256).hexdigest()
    path = _exchange_file("script.log")
    for attempt in range(20):
        try:
            with path.open("a+", encoding="utf-8") as stream:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    stream.seek(0, 2)
                    stream.write(json.dumps(value, ensure_ascii=True) + "\n")
                    stream.flush()
                finally:
                    if os.name == "nt":
                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            return
        except OSError:
            if attempt == 19:
                raise
            time.sleep(.01)


def send(conn, preset: dict | None = None, *, navigate_only=False) -> dict:
    global _result
    from app import midi_protocol, virtual_midi_service
    from app.hosting.midi_output import stream_sysex

    with _lock:
        if status().get("state") in ("pending", "accepted", "activating"):
            raise ValueError("Wait for the current FL request to finish.")
        info = setup_info(conn)
        if not info["installed"]:
            raise ValueError("Install the VEXT controller from Configuration > DAWs first.")
        if info["update_available"]:
            raise ValueError("Update the VEXT controller from Configuration > DAWs, then reload it in FL.")
        if preset is not None and not connection(conn)["connected"]:
            raise ValueError("Connect the VEXT controller in FL Studio before loading a plugin.")
        config = _read_json(BRIDGE_DIR / BRIDGE_CONFIG_NAME)
        request_id = secrets.token_hex(16)
        command = "ping"
        if preset:
            command = "locate" if navigate_only else "load"
        request = {"id": request_id, "secret": config["secret"], "created_at": time.time(), "expires": time.time() + 25,
                   "command": command, "preset": preset, "revision": CONTROLLER_REVISION}
        _result = {"id": request_id, "state": "pending", "expires": request["expires"],
                   "plugin": (preset or {}).get("name", ""), "message": "Waiting for FL Studio acknowledgement..."}
        try:
            _enqueue_controller_request(request)
        except OSError as exc:
            _result.update(state="error", message="Could not queue the FL controller request: " + str(exc))
            raise ValueError(_result["message"]) from exc
        deliver_pending = _pending_delivery(request_id, request)
        threading.Thread(target=deliver_pending, name="fl-local-delivery", daemon=True).start()
        _stream_controller_request(request_id, request, preset, info, midi_protocol, virtual_midi_service, stream_sysex)
        return status()


def _fl_studio_installed(conn) -> bool:
    # Same rule as web.py's _fl_studio_info (which we can't import: it imports this module's routes).
    from app.config import detect_fl_studio_root

    detected, _ = detect_fl_studio_root(db.get_setting(conn, "fl_studio_root", ""))
    return os.path.isdir(os.path.join(detected, "Plugins"))


def _configured(conn) -> tuple[bool, str]:
    if not _fl_studio_installed(conn):
        return False, "Install FL Studio and open connection setup in the VEXT bubble."
    info = setup_info(conn)
    if info["update_available"]:
        return False, "Update the VEXT controller in Configuration > DAWs."
    if not info["installed"]:
        return False, "Install the VEXT controller in Configuration > DAWs."
    return True, ""


def preset_by_key(conn, key: str) -> dict:
    """A launcher key names one real FST under FL's Installed plugin database."""
    _, root = roots(conn)
    relative, parts, kind, fmt = _preset_key_parts(key)
    candidate = root / relative
    # Reject symlinks anywhere below the configured plugin database root. Resolving
    # first and checking containment alone would allow an in-root alias to a
    # different Installed entry to acquire a misleading key.
    cursor = root
    try:
        for part in relative.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise ValueError("Symlinked FL presets are not supported.")
        path = candidate.resolve()
    except OSError as exc:
        raise ValueError("The FL preset is missing or outside the plugin database.") from exc
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("The FL preset is missing or outside the plugin database.")
    if any(part.casefold() == "new" for part in path.relative_to(root).parts[:-1]):
        raise ValueError("Choose a plugin preset from FL's Installed database, not New.")
    row = _preset_row(conn, path)
    if row is not None:
        _validate_preset_binary(conn, row)
    return _prefer_indexed(root, {"plugin_id": row["id"] if row is not None else None, "key": relative.as_posix(), "name": path.stem, "path": str(path), "root": str(root),
            "route": [root.name, *parts[:-1], path.stem], "kind": kind, "format": fmt})


def _preset_key_parts(key) -> tuple:
    normalized = str(key).replace("\\", "/")
    relative = Path(normalized)
    parts = relative.parts
    if (not normalized or relative.is_absolute() or ".." in parts
            or relative.suffix.lower() != ".fst"):
        raise ValueError("Invalid FL preset key.")
    if parts[0].casefold() != "installed":
        raise ValueError("Choose a plugin preset from FL's Installed plugin database.")
    if len(parts) < 4 or parts[1].casefold() not in ("effects", "generators") or parts[2].casefold() not in ("vst", "vst3", "clap", "fruity"):
        raise ValueError("Choose a plugin preset from FL's format folders.")
    kind = "Effects" if parts[1].casefold() == "effects" else "Generators"
    fmt = parts[2].upper() if parts[2].casefold() != "fruity" else "Fruity"
    return relative, parts, kind, fmt


def _validate_preset_binary(conn, row) -> None:
    from app.hosting import waves
    binary = waves.bundle_path(row["host_path"]) if row["format"] == "WAVES" else row["host_path"]
    if not Path(binary).exists():
        raise ValueError("The plugin binary is missing. Rescan the plugin in FL Studio's Plugin Manager, then retry.")
    blocked = {p.casefold() for p in db.quarantined_host_paths(conn)}
    if row["format"] == "AAX" or row["status"] == "corrupted" or row["host_path"].casefold() in blocked:
        raise ValueError("This plugin is corrupted or quarantined.")


def _preset_row(conn, fst: Path, _rows=None, _links=None):
    """Resolve one Installed record without rescanning every other preset."""
    try:
        target = fst.resolve()
        installed, _ = roots(conn)
        if not target.is_relative_to(installed) or not target.is_file():
            return None
        parts = target.relative_to(installed).parts
        if (len(parts) < 3 or parts[0].casefold() not in ('effects', 'generators')
                or any(part.casefold() == 'new' for part in parts[:-1])):
            return None
        info = fl_records.fields(target.with_suffix('.nfo'))
        filename = info.get('ps_file_filename_0')
        if not filename:
            return None
        index = fl_records.context(conn, include_installed=False)
        record = {'filename': filename, 'name': info.get('ps_name') or target.stem,
                  'binary_key': fl_records.binary_key(filename, index['fl_root']),
                  'section': 'Effects' if parts[0].casefold() == 'effects' else 'Generators'}
        return fl_records.match(conn, record, index)
    except (OSError, ValueError):
        return None


def preset_image(conn, key: str) -> Path | None:
    preset = preset_by_key(conn, key)
    root = Path(preset["root"])
    fst = Path(preset.get("source_path", preset["path"]))
    try:
        fields = _nfo_fields(fst.with_suffix(".nfo"))
    except OSError:
        fields = {}
    bitmap = next((value for name, value in fields.items() if name.lower() == "bitmap"), fst.with_suffix(".png").name)
    image = (fst.parent / bitmap).resolve()
    if image.is_relative_to(root) and image.suffix.lower() == ".png" and image.is_file():
        return image
    # No own picture: the filed copy with the same section and name may supply one.
    filed = _filed_pictures(root).get((preset["kind"], fst.stem.casefold()))
    if filed is not None and filed.is_relative_to(root) and filed.suffix.lower() == ".png" and filed.is_file():
        return filed
    return None


def _filed_pictures(root: Path) -> dict:
    """Pictures of the filed copies under Effects and Generators, by (section, stem); never Installed."""
    key = str(root)
    with _filed_lock:
        cached = _filed_cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < _FILED_TTL:
            return cached[1]
        result = _collect_filed_pictures(root)
        _filed_cache[key] = (time.monotonic(), result)
        return result


def _filed_picture_path(fst, base) -> Path | None:
    try:
        bitmap = next((value for name, value in _nfo_fields(fst.with_suffix(".nfo")).items()
                       if name.lower() == "bitmap"), "")
    except OSError:
        bitmap = ""
    try:
        picture = (fst.parent / bitmap if bitmap else fst.with_suffix(".png")).resolve()
        if picture.suffix.lower() != ".png" or not picture.is_relative_to(base) or not picture.is_file():
            return None
    except (OSError, ValueError):
        return None
    return picture


def _collect_filed_pictures(root) -> dict[tuple[str, str], Path]:
    found: dict = {}
    ambiguous: set = set()
    for section in ("Effects", "Generators"):
        folder = root / section
        if not folder.is_dir():
            continue
        base = folder.resolve()
        for fst in folder.rglob(PRESET_GLOB):
            picture = _filed_picture_path(fst, base)
            if picture is None:
                continue
            slot = (section, fst.stem.casefold())
            if found.setdefault(slot, picture) != picture:
                ambiguous.add(slot)  # two different pictures: never guess which one is right
    return {slot: picture for slot, picture in found.items() if slot not in ambiguous}


def _file_stamp(path: Path) -> tuple:
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    except OSError:
        return ()


def _fst_digest(path: Path) -> bytes:
    stamp = _file_stamp(path)
    cached = _digest_cache.get(path)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    digest = hashlib.sha256(path.read_bytes()).digest()
    if len(_digest_cache) > 20000:
        _digest_cache.clear()
    _digest_cache[path] = (stamp, digest)
    return digest


def launchable(conn) -> list[dict]:
    """Lists FL's Installed plugin database only; the catalog only supplies verified enrichment."""
    global _listing_cache
    installed, root = roots(conn)
    rows, links = list(db.all_plugins(conn)), db.fl_links(conn)
    blocked = {p.lower() for p in db.quarantined_host_paths(conn)}
    cat_map, pics = db.category_tags_by_plugin(conn), pictures.picture_index()
    filed = _filed_pictures(root)
    files = []
    for section in ("Effects", "Generators"):
        for fmt in ("VST", "VST3", "CLAP", "Fruity"):
            folder = installed / section / fmt
            if folder.is_dir():
                files.extend(sorted(folder.glob(PRESET_GLOB)))
    signature = (str(root), tuple(tuple(row) for row in rows), tuple(sorted(links.items())),
                 repr(cat_map), tuple(sorted(blocked)), tuple(sorted(pics.items())),
                 tuple((str(fst), str(fst.resolve()), _file_stamp(fst), _file_stamp(fst.with_suffix(".nfo")),
                        _file_stamp(fst.with_suffix(".png"))) for fst in files),
                 tuple(sorted((slot, str(picture), _file_stamp(picture)) for slot, picture in filed.items())))
    with _listing_lock:
        if signature == _listing_cache[0]:
            return _listing_cache[1]
    out = _build_listing(conn, root, files, rows, links, blocked, cat_map, pics, filed)
    with _listing_lock:
        _listing_cache = (signature, out)
    return out


def library_plugins(conn) -> list[dict]:
    """Reuse a short-lived browse snapshot; selecting/loading still revalidates the preset.

    Database commits invalidate immediately, including WAL commits. External FL
    filesystem edits are picked up within five seconds without walking the entire
    Installed tree on every request or every bubble entry.
    """
    installed, _ = roots(conn)
    database = next((r[2] for r in conn.execute('PRAGMA database_list') if r[1] == 'main'), '')
    stamps = tuple(_file_stamp(Path(database + suffix)) for suffix in ('', '-wal')) if database else ()
    key = (database or id(conn), str(installed), stamps, conn.total_changes, _file_stamp(installed.parent / "VEXT" / ".vext-index.json"))
    with _library_lock:
        cached = _library_cache.get(key)
        if cached and time.monotonic() - cached[0] < _LIBRARY_TTL:
            return copy.deepcopy(cached[1])
        result = _library_plugins(conn)
        if len(_library_cache) >= 8:
            _library_cache.clear()
        _library_cache[key] = (time.monotonic(), result)
        return copy.deepcopy(result)


def _library_plugins(conn) -> list[dict]:
    """Return every safe physical Installed .fst, enriching only verified identities."""
    installed, root = roots(conn)
    index = fl_records.context(conn)
    cat_map = db.category_tags_by_plugin(conn)
    pic_index = pictures.picture_index()
    try:
        manifest = _index_manifest(root) or {}
    except ValueError:
        manifest = {}  # Keep the library visible; selecting an invalid index gives the repair instruction.
    indexed_entries = manifest.get("entries", {})
    files = _installed_preset_files(installed)
    # Match once per .nfo record. A physical .fst with no matching record remains
    # visible, but its name is never used to infer a VEXT plugin identity.
    records = _installed_preset_records(index, conn)
    directories = {root: True}

    safe_directory = _preset_directory_check(directories, root)

    result, seen = [], set()
    for fst in files:
        try:
            _collect_library_preset(fst, safe_directory, root, seen, records, cat_map, indexed_entries, pic_index, result)
        except (OSError, ValueError):
            continue
    result.sort(key=lambda p: (p["name"].casefold(), p["key"].casefold()))
    return result


def _build_listing(conn, root, files, rows, links, blocked, cat_map, pics, filed):
    out, seen = [], set()
    for fst in files:
        try:
            entry = _listing_entry(conn, root, fst, rows, links, blocked, cat_map, pics, filed, seen)
            if entry is not None:
                out.append(entry)
        except OSError:
            continue
    return out


def _listing_entry(conn, root, fst, rows, links, blocked, cat_map, pics, filed, seen) -> dict | None:
    resolved = fst.resolve()
    if not resolved.is_relative_to(root) or not resolved.is_file():
        return None
    relative = fst.relative_to(root)
    kind = relative.parts[1]
    # Never list the same Installed preset twice.
    identity = (kind, fst.stem.casefold(), _fst_digest(resolved))
    if identity in seen:
        return None
    row = _preset_row(conn, resolved, rows, links)
    if row is not None and (row["format"] == "AAX" or row["status"] == "corrupted" or row["host_path"].lower() in blocked):
        return None
    seen.add(identity)
    return _listing_payload(fst, relative, kind, row, cat_map, pics, filed)


def _listing_payload(fst, relative, kind, row, cat_map, pics, filed) -> dict:
    fields = _nfo_fields(fst.with_suffix(".nfo")) if fst.with_suffix(".nfo").is_file() else {}
    image = fst.with_suffix(".png").is_file() or any(name.lower() == "bitmap" for name in fields)
    categories = [(kind, "fl-" + kind.lower())]
    if row is not None:
        categories.extend((name, slug) for name, slug, _ in cat_map.get(row["id"], []))
    return {"id": row["id"] if row is not None else None,
                "key": relative.as_posix(), "name": fst.stem,
                "vendor": (row["vendor"] if row is not None else fields.get("ps_vendor", "")) or "Unassigned",
                "plugin_type": "Effect" if kind == "Effects" else "Instrument",
                "format": relative.parts[2],
                "has_image": bool(row is not None and pictures.picture_stamp(row["host_path"], pics) is not None),
                "has_preset_image": image, "has_filed_image": (kind, fst.stem.casefold()) in filed,
                "categories": categories}


def menu(conn, include_plugins: bool = False) -> dict:
    """Categories and vendors that have at least one launchable plugin, for the bubble's rings."""
    categories: dict[str, dict] = {}
    vendors: dict[str, dict] = {}
    plugins = launchable(conn)
    for plugin in plugins:
        for name, slug in plugin["categories"]:
            entry = categories.setdefault(slug.casefold(), {"slug": slug, "name": name, "count": 0})
            entry["count"] += 1
        if plugin["vendor"]:
            entry = vendors.setdefault(plugin["vendor"].casefold(), {"name": plugin["vendor"], "count": 0})
            entry["count"] += 1
    configured, reason = _configured(conn)

    def by_name(entry):
        return entry["name"].casefold()

    result = {"configured": configured, "reason": reason,
              "categories": sorted(categories.values(), key=by_name),
              "vendors": sorted(vendors.values(), key=by_name)}
    if include_plugins:
        result["plugins"] = plugins
    return result


def plugins_for(conn, kind: str, value: str) -> dict:
    """The launchable plugins in one category (slug) or from one vendor (name), by name."""
    if kind not in ("category", "vendor"):
        raise ValueError("kind must be category or vendor.")
    wanted = value.strip().casefold()
    title = value.strip()
    matches = []
    if not wanted:  # an empty vendor is no group: never list the plugins without one
        return {"title": title, "plugins": matches}
    for plugin in launchable(conn):
        if kind == "category":
            names = [name for name, slug in plugin["categories"] if slug.casefold() == wanted]
            if not names:
                continue
            title = names[0]
        else:
            if plugin["vendor"].casefold() != wanted:
                continue
            title = plugin["vendor"]
        matches.append({key: plugin[key] for key in ("id", "key", "name", "vendor", "plugin_type", "format", "has_image", "has_preset_image")})
    matches.sort(key=lambda p: p["name"].casefold())
    return {"title": title, "plugins": matches}


def diagnostic_ping(database):
    """A load-free packaged-controller check; never starts or changes the virtual MIDI port."""
    with db.connect(database) as conn:
        try:
            send(conn)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                result = status()
                if result.get("state") not in ("pending", "accepted", "activating"):
                    break
                time.sleep(.1)
            link = connection(conn)
            value = {"state": result.get("state"), "connected": link["connected"],
                     "transport": link.get("transport"), "message": result.get("message")}
        except (ValueError, OSError) as exc:
            value = {"state": "error", "connected": False, "message": str(exc)}
    print(json.dumps(value, ensure_ascii=True))
    return 0 if value.get("connected") and value.get("state") == "ready" else 1


def diagnostic_locate(database, key):
    """Select a resolved browser entry without loading or changing a plugin."""
    with db.connect(database) as conn:
        try:
            send(conn)
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline and status().get("state") in ("pending", "accepted", "activating"):
                time.sleep(.05)
            preset = preset_by_key(conn, key)
            send(conn, preset, navigate_only=True)
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                result = status()
                if result.get("state") not in ("pending", "accepted", "activating"):
                    break
                time.sleep(.05)
            value = {"state": result.get("state"), "message": result.get("message"),
                     "browser_key": preset.get("browser_key"), "route": result.get("route"), "steps": result.get("steps")}
        except (ValueError, OSError) as exc:
            value = {"state": "error", "message": str(exc)}
    print(json.dumps(value, ensure_ascii=True))
    return 0 if value.get("state") == "located" else 1


def _library_plugin_info(fst, resolved, rel, parts, records, seen, cat_map, indexed_entries, pic_index, result):
    record = records.get(fst.absolute())
    row = record[0] if record else None
    seen.add(resolved)
    info = record[1] if record else fl_records.fields(resolved.with_suffix(".nfo"))
    kind = "Effects" if parts[1].casefold() == "effects" else "Generators"
    cats = [{"name": kind}]
    if row is not None:
        cats.extend({"name": name} for name, _, _ in cat_map.get(row["id"], []))
    image = resolved.with_suffix(".png").is_file() or any(k.casefold() == "bitmap" for k in info)
    indexed = indexed_entries.get(rel.as_posix(), {})
    browser_key = indexed.get("path")
    result.append({"id": row["id"] if row is not None else None,
                   "key": rel.as_posix(), "browser_key": browser_key,
                   "index_group": Path(browser_key).parts[2] if browser_key and len(Path(browser_key).parts) == 4 else None,
                   "name": info.get("ps_name") or resolved.stem,
                   "vendor": ((row["vendor"] if row is not None else info.get("ps_vendor")) or "Unassigned"),
                   "plugin_type": "effect" if kind == "Effects" else "synth",
                   "format": parts[2], "categories": cats,
                   "has_image": bool(row is not None and pictures.picture_stamp(row["host_path"], pic_index) is not None),
                   "has_preset_image": image})


def _installed_preset_records(index, conn):
    records = {}
    for record in index["records"]:
        try:
            fst_path = record["fst"]
            if fst_path.with_suffix(".nfo").is_symlink():
                continue
            records[fst_path.absolute()] = (fl_records.match(conn, record, index), record['fields'])
        except (OSError, ValueError):
            continue
    return records


def _installed_preset_files(installed):
    files = []
    for section in ("Effects", "Generators"):
        for fmt in ("VST", "VST3", "CLAP", "Fruity"):
            folder = installed / section / fmt
            if folder.is_dir():
                files.extend(folder.rglob(PRESET_GLOB))
    return files


def _stream_controller_request(request_id, request, preset, info, midi_protocol, virtual_midi_service, stream_sysex):
    first_sent = threading.Event()
    failure = []
    def messages():
        yield midi_protocol.command(request_id, request)
        first_sent.set()
        if preset is None:
            return
        while time.time() < request["expires"]:
            time.sleep(.04)
            current = status()
            if current.get("id") != request_id or current.get("state") not in ("pending", "accepted", "activating"):
                return
            yield midi_protocol.tick(request_id)
    def authorize(message):
        virtual_midi_service.authorize_for_port(info["port"], request_id)
    def transport():
        try:
            stream_sysex(info["port"], messages(), before_send=authorize, keep_open=True)
        except (OSError, ValueError) as exc:
            failure.append(str(exc))
            virtual_midi_service.revoke_for_port(info["port"], request_id)
            _log_once(("midi-fallback", info["port"]),
                      "MIDI wake-up unavailable; the signed local controller queue remains active: " + str(exc), "warning")
        finally:
            first_sent.set()
    threading.Thread(target=transport, name="fl-midi-stream", daemon=True).start()
    first_sent.wait(3)


def _pending_delivery(request_id, request):
    def deliver_pending():
        # Append writes may collide with a heartbeat. Redeliver the SAME nonce only before acceptance.
        for delay in (.25, .5, 1):
            time.sleep(delay)
            current = status()
            if current.get("id") != request_id or current.get("state") != "pending":
                return
            try:
                _enqueue_controller_request(request)
            except OSError:
                return
    return deliver_pending




def _collect_library_preset(fst, safe_directory, root, seen, records, cat_map, indexed_entries, pic_index, result):
    # Check the original path before resolving it: after resolution an
    # in-root directory symlink would otherwise be indistinguishable.
    if fst.is_symlink() or not safe_directory(fst.parent):
        return
    resolved = fst.resolve()
    if (not resolved.is_file() or not resolved.is_relative_to(root)
            or any(p.casefold() == "new" for p in resolved.relative_to(root).parts[:-1])):
        return
    rel = resolved.relative_to(root)
    parts = rel.parts
    if (len(parts) < 4 or parts[0].casefold() != "installed"
            or parts[1].casefold() not in ("effects", "generators")
            or parts[2].casefold() not in ("vst", "vst3", "clap", "fruity")):
        return
    if resolved in seen:
        return
    _library_plugin_info(fst, resolved, rel, parts, records, seen, cat_map, indexed_entries, pic_index, result)


def _preset_directory_check(directories, root):
    def safe_directory(directory):
        if directory not in directories:
            if not directory.is_relative_to(root) or directory.is_symlink():
                directories[directory] = False
            else:
                directories[directory] = safe_directory(directory.parent)
        return directories[directory]
    return safe_directory
