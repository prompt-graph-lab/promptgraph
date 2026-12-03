# Global Module Library write protocol v1

PromptGraph and cooperating applications use this protocol for each mutation of
the prompt-only Global Module Library. The existing `global_module_library_dir`
setting selects the folder, with `~/PromptGraph/modules` as the default. The exact
filename is `global_modules.json`. The version identifies the writer protocol.
The JSON has no new field, revision sidecar or lock file. Other applications need
the same protocol before writing to the shared library.

## Location and lock identity

The writer supports the [Windows runtime](../supported-environment.md) with a
local fixed NTFS volume. Start with an ordinary absolute drive-letter path.
Open the directory with `CreateFileW`, `OPEN_EXISTING`,
`FILE_FLAG_BACKUP_SEMANTICS`, `GENERIC_READ` and read/write sharing without
delete sharing. Obtain its normalized `GetFinalPathNameByHandleW` result with
`VOLUME_NAME_GUID` (1). Require an ordinary directory on a fixed NTFS volume
and use the resolved local path for the library and artifacts. Local aliases
such as junctions and differences in case resolve to the same directory.
Unresolved aliases, reparse points at the resolved directory, device and
reserved names, UNC or mapped network volumes, and other filesystems refuse
writes. The library and artifacts must be ordinary disk files with one hard
link. Open them with `FILE_FLAG_OPEN_REPARSE_POINT` and reject reparse attributes.

When the selected folder is missing, observation captures the closest existing
eligible ancestor's identity and the missing child components. Only an explicit
write can create those components under the still-current pinned ancestor.
Another writer might have already created an ordinary child. The missing
suffix cannot introduce a reparse point. The actual selected folder must be
established before taking the lock. Reads and settings changes create nothing.

Query [FILE_ID_INFO](https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_id_info)
with `GetFileInformationByHandleEx` (`FileIdInfo`, 18). Encode
`VolumeSerialNumber` as **16 lowercase hex digits**, followed by a dot and
the **32 lowercase hex digits** for the 16 `FileId.Identifier` bytes in
array order. A failed query or all-zero file ID refuses. Append the encoding
to the exact, case-sensitive prefix shown below. The suffix has no path,
user or session component.

```text
Global\PromptGraph.GlobalModuleLibrary.Write.v1.<volume-hex>.<raw-file-id-hex>
```

| Volume serial | Raw File ID bytes | Complete mutex name |
| --- | --- | --- |
| `0x0123456789ABCDEF` | `00 01 02 03 04 05 06 07 08 09 0a 0b 0c 0d 0e 0f` | `Global\PromptGraph.GlobalModuleLibrary.Write.v1.0123456789abcdef.000102030405060708090a0b0c0d0e0f` |
| `0x1` | `ef cd ab 89 67 45 23 01 00 00 00 00 00 00 00 00` | `Global\PromptGraph.GlobalModuleLibrary.Write.v1.0000000000000001.efcdab89674523010000000000000000` |

Use [CreateMutexW](https://learn.microsoft.com/en-us/windows/win32/api/synchapi/nf-synchapi-createmutexw)
with initial ownership false and a non-inheritable handle. The creator uses
the DACL `D:P(A;;GA;;;<TokenUser SID>)(A;;GA;;;SY)`. The prefix selects the
[machine-wide namespace](https://learn.microsoft.com/en-us/windows/win32/termserv/kernel-object-namespaces)
across Windows sessions. Supported use is cooperating processes running as
the same Windows account. If an incompatible token or preexisting object
denies access, refuse. All participants must use one name and lock mechanism.
The mutex does not authenticate the caller or exclude an administrator or
an application that ignores the protocol.

Wait once for **3,000 ms**. `WAIT_OBJECT_0` and `WAIT_ABANDONED` grant
ownership. In either case revalidate the folder and begin a fresh strict
read. Abandonment does not resume a prior write or make leftover files
authoritative. Other wait results refuse the write. The owning thread
holds the mutex through validation, publication, verification and any
precommit cleanup. Call `ReleaseMutex` once from that thread and close its
handle on all paths. The timeout bounds the wait for ownership. It does
not bound filesystem operations.

## Authoritative read and review

- A missing library (`ERROR_FILE_NOT_FOUND`, 2, inside the pinned existing
  folder), a valid empty object, and a read or decoding failure are different
  states. A zero-byte file is invalid. Read at most **16 MiB plus one byte**.
  The output limit is also 16 MiB.
- Use UTF-8 JSON without a BOM. Refuse duplicate keys at any depth after JSON
  unescaping and lone surrogates anywhere in text. The root is at depth zero,
  with a maximum depth of 64. Integers have at most 1,024 decimal digits,
  excluding the sign. Decimal or exponent numbers must be finite in binary64
  and equal in decimal value to their shortest round-trip spelling. This
  rejects nonfinite numbers, overflow and values that would lose precision.
- The root is a Module-name-to-entry object or the legacy single-key wrapper
  `{"module_library": { ... }}`. Preserve its form. Wrapper siblings or the
  exact case-sensitive Module name `module_library` refuse writes, including
  legacy string entries and names inside the wrapper. Refuse a sole wrapper
  whose inner object could be a Module definition. A field of the expected
  type listed below is evidence of a definition. A dictionary-valued field
  that is itself entry-shaped (string `body` or object `graph`) can instead
  be an ordinary wrapped Module of that name. For example, string shorthand
  for a wrapped Module named `body` is indistinguishable from a definition.
- Names must be nonblank. Entries can be legacy prompt strings or objects
  with a string `body` or an object `graph`. When present, `body`, `type` and
  `category` are strings, `graph` and `attribute_groups` are objects,
  `core_tokens` is an array of strings, and `min_match_tokens` is an integer.
  A graph's `nodes` and `edges` are arrays of objects if present, and
  `metadata` is an object if present. Node fields `id`, `kind`, `text`,
  `module_name` and `ref`, and edge fields `source`, `target` and `kind`
  are strings when present. Attribute Group entries are objects with string arrays
  for `tokens` and `core_tokens` when present. Invalid graphs or a normalization
  that would discard graph records or collapse Attribute Groups refuse the
  write. A peer may refuse a shape it cannot safely interpret.
- Keep untouched entries in original order as their JSON values, including
  legacy strings and unknown nested metadata. Formatting and numeric spellings
  can change. Top-level per-entry `reference_assets` on disk refuses writes to
  the library, which avoids silently deleting or copying stale Project-local
  data to a backup. The read-only view can still omit the field. Incoming
  Project copies omit it before serialization. Unrecognized metadata is
  opaque and never interpreted as an asset location. The compatibility reader
  used on unsupported platforms or locations supplies browsing only.

A review binds the configured folder and its identity, the names present,
and the observed revision. A revision is the file's own `FILE_ID_INFO`
identity encoded as above together with lowercase SHA-256 hex of the
**original raw bytes**. A missing file has no revision. No read-only fallback
can supply this review.

One action changes one Module. For an add, the name must be absent in both the
review and the locked read. Separate additions can reuse a valid existing
library even if the reviewed file was absent or its revision changed. If the
review observed a file and the locked read finds it missing, refuse with
`library_changed` before staging. Creation requires a fresh review of the
missing file. Deleting the last Module leaves a valid empty file, which can
still accept a disjoint add.

Overwrite and delete require an existing reviewed name and a match on the
entire existing revision. Rename also requires an absent destination at review
and commit. Any revision change requires reviewing these actions again, even
if the entry appears unchanged. Outfit copy binds both entries to that same
revision. Cache refresh and a change of configured folder invalidate earlier
UI drafts and confirmations.

The manager retains unrelated entry extensions, existing Attribute Groups and
graph metadata. It refuses a flat body edit if rebuilding the graph would drop
unknown node or edge fields. AnimaDex and Project import replace the specifically
approved prompt definition while retaining existing top-level extensions the
incoming entry does not supply. Outfit copy adds one new group and preserves old
group records. The writer takes detached change data and calls no application
callbacks inside the transaction.

## Publication and receipt

1. Pin the approved directory, acquire the mutex and recheck the directory
   binding. Read and validate current bytes. Check the reviewed preconditions,
   apply the single change to fresh raw entries and validate the complete output.
2. Generate a 32-character lowercase hexadecimal UUID. Create
   `.global_modules.json.<uuid>.tmp` in the same directory with `CREATE_NEW`, a
   non-inheritable handle and the protected current-user and SYSTEM DACL above.
   Write, flush and fsync. After closing the write handle, check the staged
   file's native identity and complete bytes.
3. If a library exists, exclusively create
   `.global_modules.json.<uuid>.bak` with the same ACL, flush and verification.
   Its contents are the original bytes exactly. Leave the live file in place.
   Check the directory binding and original file revision again before publish.
4. Publish with one same-directory rename. For a missing target use a
   no-replace rename, and for an existing target use native atomic replacement
   (Windows Python `os.replace`). Do not move the original aside first.
   While holding the mutex, verify the directory, final bytes and that the
   final native file identity is the staged identity.
5. Publish the verified readback view and revision to the session cache. On
   refusal or uncertainty, refresh the observation and require a new review.

| Outcome | Evidence and use |
| --- | --- |
| `refused` | Refused before a live publish could take effect. A definite first-create collision leaves the winner in place. Precommit cleanup removes only this attempt's files by verified native handle when possible. |
| `committed_verified` | The staged native identity and bytes were observed at the final name under the mutex. The previous file's verified backup is retained when present. |
| `outcome_unknown` | Publication was attempted and the result could not be verified, or handle teardown failed after possible publication. Retain this attempt's files and backup. Refresh for inspection without retrying the write. |

The mutex exists while handles to it are open. Subsequent transactions ignore
all backup and temporary names. The writer never adopts leftovers, prunes
backups, takes over an on-disk lock or automatically restores a backup.
Cleanup can fail and leave a file. Successful replacements retain one backup
each, with the same per-file size bound as the library. Backup retention is
manual. Error messages omit file paths and definition data.

An independent caller adding `Blue ribbon` first observes its absence. It
derives the mutex from the pinned directory, waits, rereads the library, then
adds the name only if still absent. It stages, publishes and verifies while
holding the mutex, preserving names added before it acquired the lock. An
overwrite would also compare the exact reviewed revision. The
[independent Windows test peer](../../tests/fixtures/global_library_v1_windows_peer.py)
shows the native derivation and publication sequence for disposable fixtures
without using PromptGraph or Streamlit.

Legacy builds and external editors can still change the file between the final
check and replacement or after readback. The check is not compare-and-swap
against such writers. The contract provides neither cross-host exclusion nor
a power-loss durability or cross-file atomicity guarantee. Project JSON
persistence is outside this protocol.
