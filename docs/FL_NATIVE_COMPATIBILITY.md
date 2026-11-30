# FL Studio plugin format compatibility

Testing version: **VEXT 0.9.0-beta.1**.

| Format or feature | Available in VEXT |
|---|---|
| FL-NATIVE installed plugin files | Catalog scanning and metadata only; hosting unavailable, like AAX. |
| AAX installed plugin files | Catalog scanning and metadata only; hosting unavailable. |
| Official FL Studio VSTi (VST2/VST3) | Supported through ordinary VST hosting. |
| Other Image-Line VST2/VST3 plugins | Supported through ordinary VST hosting. |
| FL Studio plugin database | Scanning, indexing, thumbnail matching and reviewed reorganization remain available. |

All FL-NATIVE entries are unavailable for editor opening, picture capture, audio
processing and MIDI playback. Previous per-binary validation and experimental
capability lists no longer describe supported behavior. Run native plugins in
FL Studio, or use a separately installed supported VST version where available.

VEXT does not bundle Image-Line plugin binaries or factory content. Removing the
experimental runtime and FLEX pack cache feature does not delete user caches,
downloaded packs or FL Studio data. See [support scope](FL_NATIVE_SCOPE.md).
