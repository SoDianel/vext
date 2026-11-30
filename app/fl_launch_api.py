"""Authenticated actions for FL Studio loading; GETs only inspect state."""

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app import applog, db, fl_launch, midi_loopback, virtual_midi_service
from app.hosting import midi_driver_install
from app.config import DB_PATH

router = APIRouter(prefix="/api/fl-launch")

# Explicit setup actions reserve the selected port for this app session. GETs
# and ordinary startup never activate the bridge.
_reservation_active = False
_reservation_changed = lambda: None

def configure_reservation(callback):
    global _reservation_changed
    _reservation_changed = callback

def reservation_active():
    return _reservation_active

def _activate_reservation():
    global _reservation_active
    _reservation_active = True
    _reservation_changed()



class PresetBody(BaseModel):
    plugin_id: int | None = None
    key: str = Field(default="", max_length=2000)


class InstallBody(BaseModel):
    path: str
    confirmed: bool = False


class MidiDriverBody(BaseModel):
    action: str = Field(default="", max_length=20)
    confirmed: bool = False


class PortBody(BaseModel):
    port: str


@router.get("/setup")
def setup():
    with db.connect(DB_PATH) as conn:
        value = fl_launch.setup_info(conn)
    value["loopback"] = midi_loopback.inspect(value["port"])
    value["loopback"]["managed"] = virtual_midi_service.status()
    value["outputs"] = value["loopback"]["outputs"]
    value["binding"] = fl_launch.fl_midi_binding()
    return value


@router.put("/port")
def set_port(body: PortBody):
    name = body.port.strip()
    if not name or len(name) > 256:
        raise HTTPException(400, "Choose a MIDI output port.")
    try:
        from app.hosting.midi_output import list_outputs
        outputs = list_outputs(strict=True)
    except Exception as exc:
        raise HTTPException(409, f"Could not list MIDI outputs: {exc}") from exc
    if outputs.count(name) != 1:
        raise HTTPException(409, "That MIDI output is missing or ambiguous. Refresh the port list and select a unique output.")
    if fl_launch.status().get("state") in ("pending", "accepted", "activating"):
        raise HTTPException(409, "Wait for the current FL request before changing MIDI outputs.")
    from app.hosting.midi_output import close_outputs
    close_outputs()
    with db.connect(DB_PATH) as conn:
        db.set_setting(conn, "fl_launch_port", name)
    _activate_reservation()
    return {"port": name}


@router.post("/virtual-midi/start")
def start_virtual_midi():
    # Explicit bubble action only. Inspection and ordinary app startup never reserve this port.
    result = virtual_midi_service.start()
    _activate_reservation()
    return result


@router.get("/connection")
def connection():
    with db.connect(DB_PATH) as conn:
        return fl_launch.connection(conn)


@router.get("/status")
def status():
    return fl_launch.status()


@router.get("/menu")
def menu(include_plugins: bool = False):
    with db.connect(DB_PATH) as conn:
        return fl_launch.menu(conn, include_plugins=include_plugins)


@router.get("/library")
def library():
    """Browse physical FL Installed presets, including entries unknown to VEXT."""
    with db.connect(DB_PATH) as conn:
        return {"plugins": fl_launch.library_plugins(conn)}


@router.get("/plugins")
def menu_plugins(kind: str = "", value: str = Query("", max_length=200)):
    try:
        with db.connect(DB_PATH) as conn:
            return fl_launch.plugins_for(conn, kind, value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/preset")
def preset_by_key(key: str = Query(..., max_length=2000)):
    try:
        with db.connect(DB_PATH) as conn:
            return fl_launch.preset_by_key(conn, key)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/preset-image")
def preset_image(key: str = Query(..., max_length=2000)):
    try:
        with db.connect(DB_PATH) as conn:
            image = fl_launch.preset_image(conn, key)
        if image is None:
            raise HTTPException(404, "No FL preset image.")
        return FileResponse(image, media_type="image/png")
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/presets/{plugin_id}")
def presets(plugin_id: int):
    try:
        with db.connect(DB_PATH) as conn:
            return {"presets": fl_launch.presets(conn, plugin_id)}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/install")
def install(body: InstallBody):
    if not body.confirmed:
        raise HTTPException(400, "Confirm the controller script installation first.")
    try:
        with db.connect(DB_PATH) as conn:
            result = fl_launch.install(conn, body.path)
        applog.log_event("FL controller installed/updated after confirmation: " + body.path)
        return result
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/midi-driver")
def midi_driver(body: MidiDriverBody):
    actions = {"install": midi_driver_install.install, "repair": midi_driver_install.repair,
               "uninstall": midi_driver_install.uninstall}
    if body.action not in actions:
        raise HTTPException(400, "Choose install, repair or uninstall for the MIDI port.")
    if not body.confirmed:
        raise HTTPException(400, "Confirm the MIDI port change first. Windows will ask for administrator permission.")
    result = actions[body.action]()
    applog.log_event(f"VEXT MIDI port {body.action}: ok={result['ok']} declined={result['declined']}"
                     + (f" error={result['error']}" if result["error"] else ""))
    return result


@router.post("/ping")
def ping():
    _activate_reservation()
    try:
        with db.connect(DB_PATH) as conn:
            return fl_launch.send(conn)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/drag-resolve")
def drag_resolve(body: PresetBody):
    try:
        with db.connect(DB_PATH) as conn:
            return fl_launch.select_preset(conn, body.plugin_id, body.key)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/load")
def load(body: PresetBody):
    try:
        with db.connect(DB_PATH) as conn:
            preset = fl_launch.select_preset(conn, body.plugin_id, body.key)
            return fl_launch.send(conn, preset)
    except (ValueError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc
