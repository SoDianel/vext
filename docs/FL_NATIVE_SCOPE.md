# FL-NATIVE catalog scope

Testing version: **VEXT 0.9.0-beta.1**.

FL-NATIVE is catalog-only and unavailable for hosting in VEXT, like AAX.
VEXT can scan installed FL Studio native plugin files and retain their metadata,
pictures and catalog identity. Catalog inclusion does not enable opening an
editor, picture capture, audio processing, MIDI playback or native worker startup.
Use FL Studio itself to run its native plugins.

The official **FL Studio VSTi**, installed as VST2 or VST3, remains supported
through VEXT's ordinary VST hosting path. It is distinct from FL-NATIVE entries.
Other installed Image-Line VST2/VST3 plugins use those ordinary hosting paths too.

FL Studio database scanning, automatic indexing, thumbnail matching and reviewed
Vendor/Category reorganization remain available. These features operate on the
catalog and database files and do not require native plugin hosting.

The experimental FL Native runtime and its FLEX pack cache feature have been
removed. VEXT no longer validates, copies or watches FLEX packs for that runtime.
This change does not delete existing user cache files, downloaded packs, FL Studio
content or database data.

See [format compatibility](FL_NATIVE_COMPATIBILITY.md) for the hosting distinction.
