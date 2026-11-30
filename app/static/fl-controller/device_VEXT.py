# name=VEXT
"""FL Studio controller: exact preset navigation, with no translated menu commands.

Installed as one self-contained script. script.log is the acknowledgement channel.
"""

import json
import hmac
import hashlib
import os
import sys
import time
import traceback

import channels
import midi
import mixer
import plugins
import ui

SCRIPT_LOG_NAME = "script.log"
NOTHING_LOADED_MESSAGE = ". Nothing was loaded."


CONTROLLER_REVISION = 12
SCRIPT_BUILD = "indexed-browser-5"
CONTROLLER_CONFIG = None  # populated by the VEXT installer
_FRAME = object()

_job = None
_request = None
_steps = 0
_seen = set()
_heartbeat_at = 0
_last_error = {}
_controller_started = time.time()
_log_session = str(int(_controller_started * 1000000))
_log_seq = 0
_last_landing = None
_pending_log = []
_last_poll = 0


def _read(path):
    with open(path, encoding="utf-8") as stream:
        return json.load(stream)


def _config():
    if not isinstance(CONTROLLER_CONFIG, dict):
        raise RuntimeError("Install this controller from VEXT Configuration > DAWs.")
    return CONTROLLER_CONFIG


def _write_event(kind, **fields):
    config = _config()
    value = dict(kind=kind, time=time.time(), session=_log_session,
                 revision=CONTROLLER_REVISION, build=SCRIPT_BUILD, **fields)
    value["signature"] = hmac.new(config["secret"].encode("utf-8"),
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8"), hashlib.sha256).hexdigest()
    _pending_log.append(value)
    _flush_log()


def _flush_log():
    path = os.path.join(_config()["directory"], SCRIPT_LOG_NAME)
    if not _pending_log:
        return
    # FL's sandbox rejects seeking, descriptor access and file locks. Use its supported text I/O.
    try:
        if _job is None and os.path.isfile(path) and os.path.getsize(path) > 1024 * 1024:
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("")
        with open(path, "a", encoding="utf-8") as stream:
            stream.write("".join(json.dumps(v, ensure_ascii=True) + "\n" for v in _pending_log))
        _pending_log.clear()
    except Exception:
        del _pending_log[:-64]
        raise


def _poll_requests():
    global _last_poll
    now = time.time()
    if now - _last_poll < .1:
        return
    _last_poll = now
    config = _config()
    path = os.path.join(config["directory"], SCRIPT_LOG_NAME)
    try:
        with open(path, "r", encoding="utf-8") as stream:
            lines = stream.read()[-65536:].splitlines()
    except OSError:
        return
    for line in lines:
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or request.get("kind") != "request":
                continue
            signature = request.pop("signature", "")
            expected = hmac.new(config["secret"].encode("utf-8"),
                json.dumps(request, sort_keys=True, separators=(",", ":")).encode("utf-8"), hashlib.sha256).hexdigest()
            if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
                continue
            request["secret"] = config["secret"]
            _accept_request(request, "local")
        except (ValueError, KeyError, TypeError):
            continue


def _diagnostic(stage, message, request=None, level="error"):
    global _log_seq
    _log_seq += 1
    event_id = _log_session + ":" + str(_log_seq)
    extra = {}
    trace = traceback.format_exc()
    if trace.strip() != "NoneType: None":
        extra["traceback"] = trace[-16000:]
    if request:
        extra.update(request_id=request.get("id", ""), plugin=(request.get("preset") or {}).get("name", ""))
    try:
        _write_event("diagnostic", id=event_id, stage=stage, message=str(message)[:4000], level=level, **extra)
        return event_id
    except Exception:
        return None


def _reply(request, state, message, **extra):
    _write_event("reply", id=request["id"], state=state, message=message, **extra)
    if state in ("error", "unknown"):
        _diagnostic(request.get("command", "request"), message, request)


def _report_error(stage, error):
    global _last_error
    message = stage + ": " + str(error)
    if _last_error.get(stage) != message:
        _last_error[stage] = message
        print("VEXT: " + message)
        _diagnostic(stage, str(error))


def _heartbeat(stamp):
    _write_event("heartbeat", alive=bool(stamp))


def _caption():
    value = ui.getFocusedNodeCaption() or ""
    return value[:-4] if value.lower().endswith(".fst") else value


def _tick():
    global _steps
    _steps += 1
    if _steps > 16000 or time.time() >= _request["expires"]:
        raise RuntimeError("Browser navigation timed out. Open FL's Plugins Browser tab and try again.")
    if ui.isInPopupMenu():
        raise RuntimeError("Close FL's open menu or dialog before loading a plugin.")


def _settle(frames=3, seconds=0.0):
    # These yields must return to FL, not just advance this generator in the same callback.
    until = time.time() + seconds
    for _ in range(frames):
        yield _FRAME
    while time.time() < until:
        yield _FRAME


def _plugins_tab():
    ui.showWindow(midi.widBrowser)
    ui.setFocused(midi.widBrowser)
    yield from _settle()
    name = ui.navigateBrowserTabs(0) or ""
    for direction in (midi.FPT_Left, midi.FPT_Right):
        for _ in range(32):
            if name.strip().casefold() == "plugins":
                return
            following = ui.navigateBrowserTabs(direction) or ""
            yield from _settle()
            if following == name:
                break
            name = following
    raise RuntimeError("FL Browser's Plugins tab was not found. Last tab: " + name)


def _nav(direction):
    _tick()
    # Down uses FL's synchronous next-node call; Up uses the documented FPT_Up value.
    if direction == midi.FPT_Up:
        ui.up()
    elif direction == midi.FPT_Down:
        ui.navigateBrowser(1, 0)
    elif direction == midi.FPT_Left:
        ui.left()
    elif direction == midi.FPT_Right:
        ui.right()
    else:
        raise RuntimeError("Unsupported Browser direction.")
    if direction in (midi.FPT_Left, midi.FPT_Right):
        yield from _settle()
    else:
        yield
    return _caption()


def _sibling(name):
    for _ in range(6000):
        current = _caption()
        if current.casefold() == name.casefold():
            return
        # Do not collapse while searching: tree rebuilds can freeze caption readback.
        following = yield from _nav(midi.FPT_Down)
        if following == current:
            yield from _settle()
            if _caption() == current:
                break
    raise RuntimeError("Preset path not found in FL Browser: " + name + ". Selection stopped at " + _caption() + NOTHING_LOADED_MESSAGE)


def _locate(route):
    yield from _plugins_tab()
    # Collapse only the selected branch in one bounded burst, before reading the rebuilt tree.
    # Waiting after every individual Left was the expensive part of the old reset.
    for _ in range(min(2 * len(route) + 4, 64)):
        _tick()
        ui.left()
    yield from _settle(seconds=0.12)
    for _ in range(256):
        if _caption().casefold() == route[0].casefold():
            break
        before = _caption()
        after = yield from _nav(midi.FPT_Up)
        if after == before:
            yield from _settle(seconds=0.06)
            if _caption() == before:
                break
    yield from _descend(route)


def _installed_route(route):
    return (len(route) == 5 and route[1] == "Installed"
            and route[2] in ("Effects", "Generators")
            and route[3] in ("CLAP", "Fruity", "VST", "VST3"))


def _indexed_route(route):
    return (len(route) == 5 and route[1] == "VEXT" and route[2] in ("Effects", "Generators")
            and route[3].split(" ", 1)[0].isdigit())


def _folder_child_matches(current, kind, name, allowed, nested) -> bool:
    if kind < 0:
        if current.casefold() == name.casefold():
            return True
        if current.casefold() not in allowed and nested is not None and current.casefold() not in nested:
            raise RuntimeError("Browser left the expected folder level while finding " + name
                               + ": selected " + current + NOTHING_LOADED_MESSAGE)
    return False


def _folder_child(name, allowed, nested=()):
    # Check folder names and node types while moving forward. Do not rebuild the tree mid-search.
    allowed = {value.casefold() for value in allowed}
    nested = None if nested is None else {value.casefold() for value in nested}
    for _ in range(6000):
        _tick()
        current = _caption()
        kind = ui.getFocusedNodeFileType()
        if _folder_child_matches(current, kind, name, allowed, nested):
            return
        following = yield from _nav(midi.FPT_Down)
        if following == current:
            yield from _settle(seconds=0.06)
            if _caption() == current:
                break
    raise RuntimeError("Folder " + name + " was not found at its expected Browser level. Nothing was loaded.")


def _installed_descent(route):
    yield from _sibling(route[0])
    if ui.getFocusedNodeFileType() >= 0:
        raise RuntimeError("The Plugin database root is not selected. Nothing was loaded.")
    formats = ("CLAP", "Fruity", "New", "VST", "VST3")
    if _indexed_route(route):
        groups = (_request.get("preset") or {}).get("index_groups") or [route[3]]
        levels = ((route[1], ("Effects", "Generators", "Installed", "VEXT"), None),
                  (route[2], ("Effects", "Generators"), None),
                  (route[3], groups, ()))
    else:
        levels = ((route[1], ("Effects", "Generators", "Installed", "VEXT"), None),
                  (route[2], ("Effects", "Generators"), formats),
                  (route[3], formats, ()))
    for target, allowed, nested in levels:
        ui.toggleBrowserNode(1)
        yield from _settle(seconds=0.06)
        yield from _nav(midi.FPT_Down)
        yield from _folder_child(target, allowed, nested)
    ui.toggleBrowserNode(1)
    yield from _settle(seconds=0.06)
    yield from _nav(midi.FPT_Down)
    yield from _find_preset_leaf(route)


def _preset_leaf_matches(route, current, kind) -> bool:
    if kind < 0:
        raise RuntimeError("Reached another folder before finding " + route[-1] + NOTHING_LOADED_MESSAGE)
    if current.casefold() == route[-1].casefold():
        if kind != getattr(midi, "SBN_FST", 4):
            raise RuntimeError("The selected Browser item is not an FL preset. Nothing was loaded.")
        return True
    return False


def _find_preset_leaf(route):
    for _ in range(31 if _indexed_route(route) else 6000):
        _tick()
        current = _caption()
        kind = ui.getFocusedNodeFileType()
        if _preset_leaf_matches(route, current, kind):
            return
        following = yield from _nav(midi.FPT_Down)
        if following == current:
            yield from _settle(seconds=0.06)
            if _caption() == current:
                break
    raise RuntimeError("Preset not found inside " + route[2] + "/" + route[3] + ": " + route[-1])


def _descend(route):
    if _installed_route(route) or _indexed_route(route):
        yield from _installed_descent(route)
        return
    for index, name in enumerate(route):
        yield from _sibling(name)
        if index < len(route) - 1:
            ui.toggleBrowserNode(1)
            yield from _settle()
            # Expanding leaves the folder selected. Down enters its first child;
            # Right can toggle an already-expanded folder closed in FL.
            yield from _nav(midi.FPT_Down)


def _verify_ancestry(route):
    ui.showWindow(midi.widBrowser)
    ui.setFocused(midi.widBrowser)
    yield from _settle(seconds=0.06)
    if not ui.getFocused(midi.widBrowser):
        raise RuntimeError("FL Browser did not take keyboard focus. Close FL dialogs and plugin editors, then try again.")
    # Keep the folder check, but do not add a second collapse after Left.
    if _caption().casefold() != route[-1].casefold():
        raise RuntimeError("The Browser selection changed. Nothing was loaded.")
    for parent in reversed(route[:-1]):
        yield from _verify_browser_parent(parent)


def _wait_browser_parent(parent, deadline):
    while True:
        actual = _caption()
        if actual.casefold() == parent.casefold():
            break
        if time.time() >= deadline:
            break
        yield _FRAME
    return actual


def _verify_browser_parent(parent):
    before = _caption()
    actual = before
    for _ in range(2):
        _tick()
        ui.left()
        yield from _settle(seconds=0.06)
        deadline = min(_request["expires"], time.time() + 0.25)
        actual = yield from _wait_browser_parent(parent, deadline)
        if actual.casefold() == parent.casefold():
            break
        # Left can collapse in place first. A second Left is allowed only if it stayed there.
        if actual != before:
            break
    if actual.casefold() != parent.casefold():
        raise RuntimeError("Browser folder check failed: expected " + parent + ", selected " + actual
                           + " (from " + before + "). Nothing was loaded.")


def _locate_only(request):
    route = request["preset"]["route"]
    yield from _locate(route)
    if _caption().casefold() != route[-1].casefold() or ui.getFocusedNodeFileType() != getattr(midi, "SBN_FST", 4):
        raise RuntimeError("The indexed preset was not selected.")
    _reply(request, "located", "Selected the preset in FL's VEXT index.", route=route, steps=_steps)


def _release_effect_editor():
    # FL retains a selected effect slot after its editor loses focus. A later Enter can replace it.
    selected = mixer.getActiveEffectIndex()
    spot = selected if isinstance(selected, tuple) and len(selected) == 2 else _last_landing
    if not spot or not plugins.isValid(*spot):
        return
    ui.showWindow(midi.widChannelRack)
    ui.setFocused(midi.widChannelRack)
    yield from _settle()
    mixer.focusEditor(*spot)
    yield from _settle()
    if mixer.getActiveEffectIndex() != tuple(spot):
        raise RuntimeError("Close the previous effect editor and click the destination mixer insert, then retry.")
    ui.escape()
    yield from _settle()
    if mixer.getActiveEffectIndex() == tuple(spot):
        raise RuntimeError("FL kept the previous effect slot selected. Close its editor before loading again.")


def _load(request):
    preset = request["preset"]
    route = preset["route"]
    _validate_load_preset(preset)
    destination = _load_destination(preset)
    if preset["kind"] == "Effects":
        yield from _release_effect_editor()
    yield from _locate(route)
    if not (_installed_route(route) or _indexed_route(route)):
        # Filed/manual presets still use the conservative ancestry check.
        yield from _verify_ancestry(route)
        yield from _descend(route)
    _verify_load_selection(route, destination)
    yield from _activate_load(request, destination)


def _validate_load_preset(preset):
    route = preset["route"]
    if not (3 <= len(route) <= 32) or any(not isinstance(p, str) or not p or p in (".", "..") for p in route):
        raise RuntimeError("Invalid preset route.")
    if not os.path.isfile(preset["path"]) or not preset["path"].lower().endswith(".fst"):
        raise RuntimeError("The FL preset is missing. Refresh it in VEXT.")


def _load_destination(preset):
    track = mixer.trackNumber()
    channel = channels.selectedChannel()
    count = channels.channelCount()
    old_generator = plugins.getPluginName(channel) if preset["kind"] == "Generators" and channel >= 0 and plugins.isValid(channel) else None
    if preset["kind"] == "Effects" and all(plugins.isValid(track, slot) for slot in range(10)):
        raise RuntimeError("The selected mixer insert has no empty effect slot.")
    return {"track": track, "channel": channel, "count": count, "old_generator": old_generator}


def _verify_load_selection(route, destination):
    # Installed paths have been checked level-by-level; do not leave the found preset.
    if _caption().casefold() != route[-1].casefold() or ui.getFocusedNodeFileType() < 0:
        raise RuntimeError("FL did not select a preset file. Nothing was loaded.")
    if mixer.trackNumber() != destination["track"] or channels.selectedChannel() != destination["channel"]:
        raise RuntimeError("The selected FL destination changed. Nothing was loaded.")
    _tick()
    if not ui.getFocused(midi.widBrowser):
        raise RuntimeError("FL Browser lost keyboard focus. Nothing was loaded.")


def _activate_load(request, destination):
    preset = request["preset"]
    track, channel = destination["track"], destination["channel"]
    # Record the point of no return before asking FL to open it; never automatically retry.
    _reply(request, "activating", "FL is opening the preset. Do not repeat the request.")
    # Browser Enter reads the channel's routing for effects. Restore that routing even if FL fails.
    old_route = channels.getTargetFxTrack(channel) if preset["kind"] == "Effects" and channel >= 0 else None
    before = {slot for slot in range(10) if plugins.isValid(track, slot)} if preset["kind"] == "Effects" else set()
    try:
        if old_route is not None and old_route != track:
            channels.setTargetFxTrack(channel, track)
        ui.enter()
        yield from _wait_load_landing(request, destination, before)
    finally:
        if old_route is not None and channels.getTargetFxTrack(channel) != old_route:
            channels.setTargetFxTrack(channel, old_route)


def _wait_load_landing(request, destination, before):
    until = min(request["expires"], time.time() + 8)
    while time.time() < until:
        yield _FRAME
        if _confirm_load_landing(request, destination, before):
            return
    _reply(request, "unknown", "FL opened the preset but its destination could not be confirmed. Check FL before retrying.")


def _confirm_load_landing(request, destination, before):
    global _last_landing
    track = destination["track"]
    if request["preset"]["kind"] == "Generators":
        if _generator_loaded(destination):
            _reply(request, "sent", "FL opened the generator preset. Check its Channel Rack channel.")
            return True
    else:
        added = [slot for slot in range(10) if slot not in before and plugins.isValid(track, slot)]
        if added:
            _last_landing = (track, added[0])
            _reply(request, "sent", "FL added the effect to mixer insert " + str(track) + ", slot " + str(added[0] + 1) + ".", landing=list(_last_landing))
            return True
    return False


def _generator_loaded(destination):
    channel = destination["channel"]
    return channels.channelCount() > destination["count"] or (
        channel >= 0 and plugins.isValid(channel) and plugins.getPluginName(channel) != destination["old_generator"])


def OnInit():
    print("VEXT controller: " + SCRIPT_BUILD)
    _heartbeat(time.time())
    _diagnostic("startup", "Controller ready", level="info")


_pumping = False
_last_pump = 0


def OnSysEx(event):
    global _job, _request, _steps
    try:
        data = bytes(event.sysex or b"")
        if not (data.startswith(b"\xf0\x7dVEXT") and data[-1:] == b"\xf7"):
            return
        event.handled = True
        OnIdle()  # MIDI is also a heartbeat/clock on FL builds without idle callbacks.
        if len(data) < 40:
            return
        request_id = data[7:39].decode("ascii")
        if data[6] == 2:
            if _request and _request.get("id") == request_id:
                _pump()
            return
        if data[6] != 1:
            return
        request = json.loads(data[39:-1].decode("ascii"))
        if request.get("id") == request_id:
            _accept_request(request, "midi")
    except Exception as exc:
        _report_error("MIDI request", exc)


def _accept_request(request, transport):
    global _job, _request, _steps
    config = _config()
    request_id = request.get("id", "")
    if (len(request_id) != 32 or any(c not in "0123456789abcdef" for c in request_id)
            or request.get("secret") != config["secret"] or time.time() >= request.get("expires", 0)
            or request.get("created_at", time.time()) < _controller_started or request_id in _seen):
        return
    _seen.add(request_id)
    if len(_seen) > 128:
        _seen.clear()
        _seen.add(request_id)
    if _job is not None:
        _reply(request, "error", "Another FL load is still running.")
        return
    if request.get("revision") != CONTROLLER_REVISION:
        _reply(request, "error", "Update VEXT and reload its controller in FL Studio.")
        return
    _reply(request, "accepted", "FL received the request.", transport=transport)
    if request.get("command") == "ping":
        _reply(request, "ready", "FL Studio is listening to VEXT.", transport=transport)
    elif request.get("command") in ("load", "locate"):
        _request, _steps = request, 0
        _job = _locate_only(request) if request["command"] == "locate" else _load(request)
        _pump()


def _pump():
    global _job, _pumping, _last_pump
    if _job is None or _pumping or time.time() - _last_pump < .01:
        return
    _pumping = True
    _last_pump = time.time()
    try:
        started = time.time()
        for _ in range(24):
            if next(_job) is _FRAME or time.time() - started > .012:
                break
    except StopIteration:
        _job = None
    except Exception as exc:
        _job = None
        try:
            _reply(_request, "error", str(exc))
        except Exception as reply_error:
            _report_error("Request reply", reply_error)
    finally:
        _pumping = False


def OnIdle():
    global _job, _heartbeat_at
    now = time.time()
    try:
        _poll_requests()
        _flush_log()
    except Exception as exc:
        _report_error("Local request", exc)
    if now - _heartbeat_at >= 1:
        _heartbeat_at = now
        try:
            _heartbeat(now)
        except (OSError, ValueError, KeyError, SystemError) as exc:
            _report_error("Controller heartbeat", exc)
    _pump()


def OnRefresh(_flags):
    _pump()


def OnMidiIn(event):
    event.handled = False
    _pump()




def OnDeInit():
    global _job
    try:
        _heartbeat(0)
        if _job is not None:
            _reply(_request, "unknown", "The FL controller stopped. Check FL before loading again.")
    except (OSError, ValueError, KeyError, SystemError) as exc:
        _report_error("Controller shutdown", exc)
    finally:
        if _job is not None:
            _job.close()
        _job = None
