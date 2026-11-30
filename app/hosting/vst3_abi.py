"""VST3 ABI for VEXT's native host (app/hosting/vst3.py and its objects): interface IDs, result codes,
enums, vtable slot numbers and ctypes structures, transcribed from the VST3 interface headers
(pluginterfaces). Pure ctypes and uuid: no numpy, so it imports in the 32-bit worker too.

Slot numbers count from 0 (QueryInterface, AddRef, Release), so IPluginBase's initialize is 3 for every
interface derived from it. The struct sizes and offsets are checked in tools/tests/test_vst3_abi.py.
"""

import ctypes
import uuid
from ctypes import POINTER, c_double, c_float, c_int8, c_int16, c_int32, c_int64, c_uint8, c_uint16, c_uint32, c_uint64, c_void_p

# ---------- helpers (names and behaviour as in the previous vst3.py) ----------


class Vst3Error(Exception):
    pass


def _iid(text: str) -> bytes:
    return uuid.UUID(text).bytes_le  # COM-compatible layout (Windows)


_METHODS: dict = {}  # (vtable_addr, index, restype, argtypes) -> WINFUNCTYPE callable


def _method(obj, index: int, restype, *argtypes):
    """Method `index` of the COM interface pointer `obj` (this-call on x64 = first argument)."""
    vtable = ctypes.cast(obj, POINTER(c_void_p))[0]
    if not vtable:
        raise Vst3Error("COM object has a null vtable")
    key = (vtable, index, restype, argtypes)
    fn = _METHODS.get(key)
    if fn is None:
        slot = ctypes.cast(vtable, POINTER(c_void_p))[index]
        if not slot:
            raise Vst3Error(f"COM vtable slot {index} is null")
        fn = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(slot)
        _METHODS[key] = fn
    return lambda *args: fn(obj, *args)


def _query(obj, iid: bytes):
    """QueryInterface (slot 0). Returns the interface pointer as an int, or None."""
    if not obj:
        return None
    iid_buf = ctypes.create_string_buffer(bytes(iid), 16)
    out = c_void_p()
    hr = _method(obj, 0, c_int32, c_void_p, c_void_p)(ctypes.addressof(iid_buf), ctypes.addressof(out))
    if (hr & 0xFFFFFFFF) == kResultOk and out.value:
        return out.value
    return None


def _release(obj) -> None:
    """Release (slot 2)."""
    if obj:
        _method(obj, 2, c_uint32)()


# ---------- constants ----------

kResultOk = kResultTrue = 0
kResultFalse = 1
kInvalidArgument = 0x80070057
kNotImplemented = 0x80004001
kNoInterface = 0x80004002
kInternalError = 0x80004005
# Results are declared c_int32 in ctypes, so 0x8000xxxx comes back negative: compare `r & 0xFFFFFFFF`.

kAudio, kEvent = 0, 1  # MediaTypes
kInput, kOutput = 0, 1  # BusDirections
kMain, kAux = 0, 1  # BusTypes
kDefaultActive = 1  # BusInfo.flags bit
kRealtime, kPrefetch, kOffline = 0, 1, 2  # ProcessModes
kSample32, kSample64 = 0, 1  # SymbolicSampleSizes
kSpeakerL = 1 << 0
kSpeakerR = 1 << 1
kSpeakerC = 1 << 2
kSpeakerLfe = 1 << 3
kSpeakerLs = 1 << 4
kSpeakerRs = 1 << 5
kSpeakerLc = 1 << 6
kSpeakerRc = 1 << 7
kSpeakerS = 1 << 8
kSpeakerSl = 1 << 9
kSpeakerSr = 1 << 10
kSpeakerTc = 1 << 11
kSpeakerTm = kSpeakerTc  # alias for Top Center / Top Middle
kSpeakerTfl = 1 << 12
kSpeakerTfc = 1 << 13
kSpeakerTfr = 1 << 14
kSpeakerTrl = 1 << 15
kSpeakerTrc = 1 << 16
kSpeakerTrr = 1 << 17
kSpeakerLfe2 = 1 << 18
kSpeakerM = 1 << 19
kSpeakerStereo = kSpeakerL | kSpeakerR
kSpeakerMono = kSpeakerM
SPEAKER_MONO = kSpeakerMono
SPEAKER_STEREO = kSpeakerStereo
SPEAKER_51 = kSpeakerL | kSpeakerR | kSpeakerC | kSpeakerLfe | kSpeakerLs | kSpeakerRs
SPEAKER_71 = SPEAKER_51 | kSpeakerLc | kSpeakerRc  # k71Cine

_STD_ARRANGEMENTS = {
    1: SPEAKER_MONO,
    2: SPEAKER_STEREO,
    6: SPEAKER_51,
    8: SPEAKER_71,
}


def speaker_count(arr: int) -> int:
    """Popcount of a 64-bit VST3 SpeakerArrangement bitmask."""
    return (int(arr) & 0xFFFFFFFFFFFFFFFF).bit_count()


def arrangement_for_channels(n: int) -> int:
    """SpeakerArrangement for channel count n (1 mono, 2 stereo, 6 -> 5.1, 8 -> 7.1, else n lowest bits)."""
    count = int(n)
    if count <= 0:
        return 0
    if count in _STD_ARRANGEMENTS:
        return _STD_ARRANGEMENTS[count]
    if count >= 64:
        return 0xFFFFFFFFFFFFFFFF
    return (1 << count) - 1


kPlatformTypeHWND = b"HWND"
kIBSeekSet, kIBSeekCur, kIBSeekEnd = 0, 1, 2  # IBStream seek modes
# Event types (ivstevents.h)
kNoteOnEvent, kNoteOffEvent, kDataEvent, kPolyPressureEvent = 0, 1, 2, 3
kNoteExpressionValueEvent, kNoteExpressionTextEvent, kChordEvent, kScaleEvent = 4, 5, 6, 7
kNoteExpressionIntValueEvent = 8
kLegacyMIDICCOutEvent = 65535
kMidiSysEx = 0  # DataEvent.DataTypes
kIsLive = 1  # Event.flags
# Controller numbers (ivstmidicontrollers.h)
kAfterTouch, kPitchBend, kCtrlProgramChange, kCtrlPolyPressure = 128, 129, 130, 131
# restartComponent flags
kReloadComponent, kIoChanged, kParamValuesChanged, kLatencyChanged = 1, 2, 4, 8
kParamTitlesChanged, kMidiCCAssignmentChanged = 16, 32
# ProcessContext.state flags
kPlaying = 1 << 1
kSystemTimeValid = 1 << 8
kProjectTimeMusicValid = 1 << 9
kTempoValid = 1 << 10
kBarPositionValid = 1 << 11
kTimeSigValid = 1 << 13
kContTimeValid = 1 << 17
# IProcessContextRequirements::Flags (the fields a plugin asks the host to fill; see tempo_hint.py)
kNeedProjectTimeMusic = 1 << 2
kNeedBarPositionMusic = 1 << 3
kNeedCycleMusic = 1 << 4
kNeedSamplesToNextClock = 1 << 5
kNeedTempo = 1 << 6
kNeedTimeSignature = 1 << 7

# ---------- interface IDs ----------

IID_FUnknown = _iid("00000000-0000-0000-C000-000000000046")
IID_IPluginFactory2 = _iid("0007B650-F24B-4C0B-A464-EDB9F00B2ABB")
IID_IPluginFactory3 = _iid("4555A2AB-C123-4E57-9B12-291036878931")
IID_IComponent = _iid("E831FF31-F2D5-4301-928E-BBEE25697802")
IID_IAudioProcessor = _iid("42043F99-B7DA-453C-A569-E79D9AAEC33D")
IID_IEditController = _iid("DCD7BBE3-7742-448D-A874-AACC979C759E")
IID_IConnectionPoint = _iid("70A4156F-6E6E-4026-9891-48BFAA60D8D1")
IID_IHostApplication = _iid("58E595CC-DB2D-4969-8B6A-AF8C36A664E5")
IID_IMessage = _iid("936F033B-C6C0-47DB-BB08-82F813C1E613")
IID_IAttributeList = _iid("1E5F0AEB-CC7F-4533-A254-401138AD5EE4")
IID_IComponentHandler = _iid("93A0BEA3-0BD0-45DB-8E89-0B0CC1E46AC6")
IID_IPlugFrame = _iid("367FAF01-AFA9-4693-8D4D-A2A0ED0882A3")
IID_IPlugView = _iid("5BC32507-D060-49EA-A615-1B522B755B29")
IID_IPlugViewContentScaleSupport = _iid("65ED9690-8AC4-4525-8AAD-EF7A72EA703F")
IID_IBStream = _iid("C3BF6EA2-3099-4752-9B6B-F9901EE33E9B")
IID_IEventList = _iid("3A2C4214-3463-49FE-B2C4-F397B9695A44")
IID_IParameterChanges = _iid("A4779663-0BB6-4A56-B443-84A8466FEB9D")
IID_IParamValueQueue = _iid("01263A18-ED07-4F6F-98C9-D3564686F9BA")
IID_IMidiMapping = _iid("DF0FF9F7-49B7-4669-B63A-B7327ADBF5E5")
IID_IPlugInterfaceSupport = _iid("4FB58B9E-9EAA-4E0F-AB36-1C1CCCB56FEA")
IID_IProcessContextRequirements = _iid("2A654303-EF76-4E3D-95B3-FE83BB029101")

# ---------- vtable slots (index into the vtable) ----------
# FUnknown

SLOT_FUnknown_queryInterface = 0
SLOT_FUnknown_addRef = 1
SLOT_FUnknown_release = 2

# IPluginFactory

SLOT_IPluginFactory_getFactoryInfo = 3
SLOT_IPluginFactory_countClasses = 4
SLOT_IPluginFactory_getClassInfo = 5
SLOT_IPluginFactory_createInstance = 6

# IPluginFactory2

SLOT_IPluginFactory2_getClassInfo2 = 7

# IPluginFactory3

SLOT_IPluginFactory3_getClassInfoUnicode = 8
SLOT_IPluginFactory3_setHostContext = 9

# IPluginBase

SLOT_IPluginBase_initialize = 3
SLOT_IPluginBase_terminate = 4

# IComponent

SLOT_IComponent_getControllerClassId = 5
SLOT_IComponent_setIoMode = 6
SLOT_IComponent_getBusCount = 7
SLOT_IComponent_getBusInfo = 8
SLOT_IComponent_getRoutingInfo = 9
SLOT_IComponent_activateBus = 10
SLOT_IComponent_setActive = 11
SLOT_IComponent_setState = 12
SLOT_IComponent_getState = 13

# IAudioProcessor

SLOT_IAudioProcessor_setBusArrangements = 3
SLOT_IAudioProcessor_getBusArrangement = 4
SLOT_IAudioProcessor_canProcessSampleSize = 5
SLOT_IAudioProcessor_getLatencySamples = 6
SLOT_IAudioProcessor_setupProcessing = 7
SLOT_IAudioProcessor_setProcessing = 8
SLOT_IAudioProcessor_process = 9
SLOT_IAudioProcessor_getTailSamples = 10

# IEditController

SLOT_IEditController_setComponentState = 5
SLOT_IEditController_setState = 6
SLOT_IEditController_getState = 7
SLOT_IEditController_getParameterCount = 8
SLOT_IEditController_getParameterInfo = 9
SLOT_IEditController_getParamStringByValue = 10
SLOT_IEditController_getParamValueByString = 11
SLOT_IEditController_normalizedParamToPlain = 12
SLOT_IEditController_plainParamToNormalized = 13
SLOT_IEditController_getParamNormalized = 14
SLOT_IEditController_setParamNormalized = 15
SLOT_IEditController_setComponentHandler = 16
SLOT_IEditController_createView = 17

# IConnectionPoint

SLOT_IConnectionPoint_connect = 3
SLOT_IConnectionPoint_disconnect = 4
SLOT_IConnectionPoint_notify = 5

# IMidiMapping

SLOT_IMidiMapping_getMidiControllerAssignment = 3  # (int32 busIndex, int16 channel, int16 ctrl, uint32* id)

# IPlugView

SLOT_IPlugView_isPlatformTypeSupported = 3
SLOT_IPlugView_attached = 4
SLOT_IPlugView_removed = 5
SLOT_IPlugView_onWheel = 6
SLOT_IPlugView_onKeyDown = 7
SLOT_IPlugView_onKeyUp = 8
SLOT_IPlugView_getSize = 9
SLOT_IPlugView_onSize = 10
SLOT_IPlugView_onFocus = 11
SLOT_IPlugView_setFrame = 12
SLOT_IPlugView_canResize = 13
SLOT_IPlugView_checkSizeConstraint = 14

# IPlugViewContentScaleSupport

SLOT_IPlugViewContentScaleSupport_setContentScaleFactor = 3  # (float)

# ---------- structures (natural alignment; sizes and offsets asserted in tools/tests/test_vst3_abi.py) ----------


class PClassInfo(ctypes.Structure):
    _fields_ = [("cid", c_uint8 * 16), ("cardinality", c_int32), ("category", ctypes.c_char * 32),
                ("name", ctypes.c_char * 64)]


class PClassInfo2(ctypes.Structure):
    _fields_ = [("cid", c_uint8 * 16), ("cardinality", c_int32), ("category", ctypes.c_char * 32),
                ("name", ctypes.c_char * 64), ("classFlags", c_uint32), ("subCategories", ctypes.c_char * 128),
                ("vendor", ctypes.c_char * 64), ("version", ctypes.c_char * 64),
                ("sdkVersion", ctypes.c_char * 64)]


class PFactoryInfo(ctypes.Structure):
    _fields_ = [("vendor", ctypes.c_char * 64), ("url", ctypes.c_char * 256), ("email", ctypes.c_char * 128),
                ("flags", c_int32)]


class BusInfo(ctypes.Structure):
    _fields_ = [("mediaType", c_int32), ("direction", c_int32), ("channelCount", c_int32),
                ("name", ctypes.c_wchar * 128), ("busType", c_int32), ("flags", c_uint32)]


class ProcessSetup(ctypes.Structure):
    _fields_ = [("processMode", c_int32), ("symbolicSampleSize", c_int32), ("maxSamplesPerBlock", c_int32),
                ("sampleRate", c_double)]


class _AudioBusBuffersUnion(ctypes.Union):
    _fields_ = [("channelBuffers32", POINTER(POINTER(c_float))),
                ("channelBuffers64", POINTER(POINTER(c_double)))]


class AudioBusBuffers(ctypes.Structure):
    _anonymous_ = ("_buffers",)
    _fields_ = [("numChannels", c_int32), ("silenceFlags", c_uint64),
                ("_buffers", _AudioBusBuffersUnion)]


class Chord(ctypes.Structure):
    _fields_ = [("keyNote", c_uint8), ("rootNote", c_uint8), ("chordMask", c_int16)]


class FrameRate(ctypes.Structure):
    _fields_ = [("framesPerSecond", c_uint32), ("flags", c_uint32)]


class ProcessContext(ctypes.Structure):
    _fields_ = [("state", c_uint32), ("sampleRate", c_double), ("projectTimeSamples", c_int64),
                ("systemTime", c_int64), ("continousTimeSamples", c_int64), ("projectTimeMusic", c_double),
                ("barPositionMusic", c_double), ("cycleStartMusic", c_double), ("cycleEndMusic", c_double),
                ("tempo", c_double), ("timeSigNumerator", c_int32), ("timeSigDenominator", c_int32),
                ("chord", Chord), ("smpteOffsetSubframes", c_int32), ("frameRate", FrameRate),
                ("samplesToNextClock", c_int32)]


class ProcessData(ctypes.Structure):
    _fields_ = [("processMode", c_int32), ("symbolicSampleSize", c_int32), ("numSamples", c_int32),
                ("numInputs", c_int32), ("numOutputs", c_int32), ("inputs", POINTER(AudioBusBuffers)),
                ("outputs", POINTER(AudioBusBuffers)), ("inputParameterChanges", c_void_p),
                ("outputParameterChanges", c_void_p), ("inputEvents", c_void_p), ("outputEvents", c_void_p),
                ("processContext", POINTER(ProcessContext))]


class ViewRect(ctypes.Structure):
    _fields_ = [("left", c_int32), ("top", c_int32), ("right", c_int32), ("bottom", c_int32)]


class ParameterInfo(ctypes.Structure):
    _fields_ = [("id", c_uint32), ("title", ctypes.c_wchar * 128), ("shortTitle", ctypes.c_wchar * 128),
                ("units", ctypes.c_wchar * 128), ("stepCount", c_int32), ("defaultNormalizedValue", c_double),
                ("unitId", c_int32), ("flags", c_int32)]


class NoteOnEvent(ctypes.Structure):
    _fields_ = [("channel", c_int16), ("pitch", c_int16), ("tuning", c_float), ("velocity", c_float),
                ("length", c_int32), ("noteId", c_int32)]


class NoteOffEvent(ctypes.Structure):
    _fields_ = [("channel", c_int16), ("pitch", c_int16), ("velocity", c_float), ("noteId", c_int32),
                ("tuning", c_float)]


class PolyPressureEvent(ctypes.Structure):
    _fields_ = [("channel", c_int16), ("pitch", c_int16), ("pressure", c_float), ("noteId", c_int32)]


class DataEvent(ctypes.Structure):
    _fields_ = [("size", c_uint32), ("type", c_uint32), ("bytes", c_void_p)]


class NoteExpressionValueEvent(ctypes.Structure):
    _fields_ = [("typeId", c_uint32), ("noteId", c_int32), ("value", c_double)]


class NoteExpressionTextEvent(ctypes.Structure):
    _fields_ = [("typeId", c_uint32), ("noteId", c_int32), ("textLen", c_uint32), ("text", c_void_p)]


class ChordEvent(ctypes.Structure):
    _fields_ = [("root", c_int16), ("bassNote", c_int16), ("mask", c_int16), ("textLen", c_uint16), ("text", c_void_p)]


class ScaleEvent(ctypes.Structure):
    _fields_ = [("root", c_int16), ("mask", c_int16), ("textLen", c_uint16), ("text", c_void_p)]


class LegacyMIDICCOutEvent(ctypes.Structure):
    _fields_ = [("controlNumber", c_uint8), ("channel", c_int8), ("value", c_int8), ("value2", c_int8)]


class _EventUnion(ctypes.Union):
    _fields_ = [("noteOn", NoteOnEvent), ("noteOff", NoteOffEvent), ("polyPressure", PolyPressureEvent),
                ("data", DataEvent), ("noteExpressionValue", NoteExpressionValueEvent),
                ("noteExpressionText", NoteExpressionTextEvent), ("chord", ChordEvent), ("scale", ScaleEvent),
                ("midiCCOut", LegacyMIDICCOutEvent), ("_raw", c_uint8 * 24)]


class Event(ctypes.Structure):
    _fields_ = [("busIndex", c_int32), ("sampleOffset", c_int32), ("ppqPosition", c_double),
                ("flags", c_uint16), ("type", c_uint16), ("u", _EventUnion)]
