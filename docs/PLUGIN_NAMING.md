# Plugin name matching

Display names are text, even when they contain slashes or dots. They must not
be parsed as filesystem paths. A filename extension is stripped only when it
is a recognized plugin extension: `.dll`, `.vst3`, `.clap`, `.aaxplugin`, or
`.bundle`.

Normalization preserves complete channel-layout names, decimal versions,
Unicode letters/digits and combining vowel marks, and meaningful `+` / `#` signs. Unicode compatibility
normalization and case folding make equivalent spellings match. Spaces and
cosmetic separators still match across formats. Trailing format and architecture
tags require a delimiter or matched brackets. Bare numbers remain product
identity, including bracketed numbers; explicit tags such as `(x64)` and
`64-bit` are removed.

Vendor aliases must be identical after normalization or differ by known
trailing business descriptors such as `Audio`, `Software`, or `Ltd`.
Arbitrary substrings (`Art` / `Arturia`, `Waves` / `NewWaves`) do not establish
vendor identity. Punctuation-only names use a record-specific grouping key.
Owner-created same-plugin links still take precedence.

The next app startup refreshes the derived `normalized_name` column once.
Plugin IDs, paths, display names, manual edits and researched metadata are
preserved. Browse also computes its grouping keys from current display names,
so it does not depend on a rescan to repair the erroneous groups.

## Catalog audit

A read-only snapshot of the current 919-record catalog identified 28 damaged
keys. The affected names included:

- 23 unrelated Waves `Mono/Stereo` entries that all became `stereo` and merged.
- `LoAir 5.0/5.1`, which became only `5`.
- `LoAir 5.1` and `MasterComp Compressor v3.1`, whose final numeric segments vanished.
- `Master EQ-432`, whose final `32` was mistaken for a bitness suffix.
- `L1+ Ultramaximizer Stereo`, whose `+` was discarded.

The corrected audit produces 917 groups. GTR Solo Tool Rack Mono/Stereo has
only its own record. The only remaining group with differently spelled names
is the expected `KSHMR Essentials Kick` / `KSHMREssentialsKick` pair.

Regression tests cover these cases plus non-Latin names, composed Unicode,
product names ending in `win` / `32` / `64`, format aliases, vendor boundaries,
manual grouping links, cleanup-proposal isolation, and idempotent key refresh.
