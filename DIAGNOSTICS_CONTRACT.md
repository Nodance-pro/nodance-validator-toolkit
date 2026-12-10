# Diagnostics Report v1 and compatibility contract

Status: v0.3.0 diagnostics cover the standalone Linux and passive block groups. Network Diagnostics is deferred to v0.4.0. The Checker and Comparator remain the compatibility baseline.

## CLI and dispatch

The current increment accepts the Linux group, the block group with one device selector, and standalone help.

```text
python3 nodance_diagnostics.py --group linux [--json]
python3 nodance_diagnostics.py --group block --device NAME [--json]
python3 nodance_diagnostics.py --group linux --group block --device NAME [--json]
python3 nodance_diagnostics.py --help
```

The deferred network design reserves these forms for future review. The current CLI rejects the network group and its selector as usage errors before collection.

```text
python3 nodance_diagnostics.py --group network --interface NAME [--json]
python3 nodance_diagnostics.py --group linux --group block --device NAME --group network --interface NAME --json
```

The entry point determines the route before argument parsing. Every argument to `nodance_check.py` goes to the existing parser, including empty argv, exact or abbreviated positional tokens, and option values literally equal to `diagnostics`. There is no new dispatch token on either entry point. Preserve legacy unique long-option prefixes and ambiguity errors. In particular, argparse honors the early exits in `nodance_check.py diagnostics --help`, `diagnostics --version` and `diagnostics --v`, while `nodance_check.py diagnostics` by itself is a usage error. The legacy `--` behavior remains the parser's own. Chain and role labels select no collectors. The Comparator retains its current CLI, strict Snapshot v2 input and Comparison v1 output.

The `nodance_diagnostics.py` entry point handles `--help` and `-h` only as the sole argument, returning 0 with help on stdout and empty stderr. These exact forms take precedence over platform validation. Help mixed with any other argument is a usage error, including `--help --help`. There is no companion `--version` option or abbreviation. The existing Checker provides the toolkit version. Empty argv, unknown options, any positional token including `diagnostics` or `diag`, and a standalone `--` anywhere (including at the end) are usage errors.

The companion requires at least one `--group`. Select each of `linux`, `block`, and `network` at most once. Options can appear in any order, including selectors before their groups. Use exact long option names. Options with a value accept either a separate value or `--option=value`. Supply `--device` exactly once if and only if `block` is selected, and `--interface` exactly once if and only if `network` is selected. Unknown groups, missing values, repeated selectors, and repeated groups are usage errors. Text is the default output. A single valueless `--json` selects JSON. Repeated `--json`, `--json=...`, and other mode flags such as `--text` or `--format` are usage errors. All legacy health flags are invalid on this route. Validate the entire argv, selector syntax, and supported platform before reading metric sources. A validated selector for an absent target is unavailable evidence. On non-Linux systems a collection request is an unsupported-platform usage error.

Legacy calls continue to run only the existing five checks and emit the existing snapshot or text. Companion calls run only the explicitly selected groups. After successful argument validation on Linux, output one complete report on stdout, including incomplete reports. `--json` emits one UTF-8 JSON object and one terminating newline. The default companion text uses the same fixed group order, stable metric IDs, normalized values and units, unavailable reasons and report status. Reports and usage errors omit raw selectors, OS error details, and source data. Usage failures exit 2 with empty stdout and sanitized stderr. A valid collection exits 0 for `COMPLETE` or 2 for `INCOMPLETE`, with empty stderr for expected collection failures. There is no companion warning exit in v1. The legacy 0/1/2 precedence is unchanged. Unexpected internal or output failures must return nonzero with a fixed stderr message when writable, without emitting a fallback snapshot. Buffer and validate before writing. Output I/O failure can still truncate bytes already written to the caller's pipe.

## Diagnostic envelope

All object keys below are required, listed in serialization order. Reject duplicate keys, additional fields, nonfinite numbers and invalid key/value types. The distinction between a required and optional metric affects completeness, not whether its entry is present. See the [synthetic example](tests/fixtures/diagnostics_contracts/diagnostics-v1.json).

| Top-level field | Contract |
| --- | --- |
| `format` | Exact string `nodance-diagnostics` |
| `diagnostics_schema_version` | Integer `1`. No Snapshot `schema_version` field. |
| `observed_at_utc` | Collection start in UTC, fixed `YYYY-MM-DDTHH:MM:SS.ffffffZ` form with a valid calendar date |
| `duration_ms` | Nonnegative JSON-safe integer, monotonic elapsed milliseconds rounded down, from collection start through the last observation or scheduling stop. Excludes parsing argv and rendering. |
| `status` | `COMPLETE` if every requested group is complete, otherwise `INCOMPLETE` |
| `groups` | Nonempty ordered array, only selected groups, in registry order `linux`, `block`, `network` |

Group keys in order are `id`, `scope`, `observed_at_utc`, `status`, and `metrics`. Scope is `local_kernel_view` for `linux`, `visible_block_device` for `block`, or `current_network_namespace` for `network`. Scope describes what the process can observe. It conveys no host identity, namespace identity, cgroup capacity, physical-device continuity or cross-host comparability. Group time uses the same UTC format at the first observation attempt, or null if the whole group was never attempted. Each group includes its entire metric manifest in the order below. Group status is `COMPLETE` only if all required metrics are available. An unavailable optional metric stays visible without changing completeness.

Metric keys in order are `id`, `value`, `reason`. Available values have null reason. Unavailable values have null value and one reason:

| Reason | Meaning |
| --- | --- |
| `UNSUPPORTED` | Recognized unavailable feature, device sentinel, or undefined metric for the observed scope |
| `EXCLUDED_BY_POLICY` | Metric is reserved in the manifest and collection of its source is prohibited by the release policy |
| `MISSING` | Expected field, file or selected target absent |
| `PERMISSION_DENIED` | Source refused the read |
| `MALFORMED_SOURCE` | Invalid encoding, token, shape or range |
| `TIMEOUT` | Scheduling budget elapsed before the source could be started or before its result could be accepted |
| `OVERSIZE` | Source, enumeration or aggregate byte cap exhausted |
| `INCONSISTENT_SOURCE` | Contradictory values from one record or target changed during collection |
| `IO_ERROR` | Other local read failure |

Preserve valid independent fields when another field fails. Fixed `EXCLUDED_BY_POLICY` and `UNSUPPORTED` reasons take precedence over source errors, deadlines, and target identity failures. Check fixed reasons before scheduling a read. For other metrics, reject results at or after the deadline and use `TIMEOUT` for late results and reads skipped due to the deadline. Preserve independent results accepted before the deadline. Invalidate dependent values when a contradiction makes them unreliable. If target identity cannot be revalidated, retain the selected group and its entire manifest as `INCOMPLETE`. Discard its source-backed observations and use `INCONSISTENT_SOURCE` for its non-fixed metrics. A missing or null value never substitutes for measured zero or false. No health thresholds or cross-report deltas. There is no comparison support. The existing Comparator must reject this envelope with `UNSUPPORTED_SCHEMA_VERSION`. The CI artifact validator must reject it as both a direct snapshot and a nested snapshot, without allowlist changes.

Numeric types are strict. JSON integers use 0 through 9,007,199,254,740,991 (`2^53 - 1`) unless a narrower range is specified. Wide counters always use canonical ASCII decimal strings in the range 0 through 18,446,744,073,709,551,615 (`2^64 - 1`). Booleans are distinct from numbers. Maximum output is 16 KiB including newline for either format. Use a fixed manifest and bounded fields, construct the report in memory within this cap, and emit no partial report on a pre-write validation or size failure.

Use scaled integers for sources that emit decimal hundredths. Canonical decimal strings would preserve precision but make these bounded metrics less convenient for JSON clients. Narrowing a fractional JSON number range would still require an explicit round-trip rule. Scaling the kernel's two decimal digits preserves the exact observed precision with integer arithmetic and interoperable JSON numbers.

Check ASCII token length before conversion. Token limits exclude field separators. An overlength token yields `OVERSIZE`. Within the length limit, invalid syntax, negative values, nonfinite spellings and values outside the field's range yield `MALFORMED_SOURCE`, except for explicitly recognized device sentinels. No leading zero except the single digit zero before any decimal point. No plus sign, exponent, embedded whitespace or Unicode digits.

| Numeric form | Source syntax and cap | Accepted boundary |
| --- | --- | --- |
| Wide counter strings | `0` or `[1-9][0-9]{0,19}`, at most 20 bytes | Preserve canonical `"0"` through `"18446744073709551615"`. A 20-digit value above the maximum is malformed. |
| Safe integer gauge | `0` or `[1-9][0-9]{0,15}`, at most 16 bytes | Accept 0 through 9,007,199,254,740,991. |
| Uptime and load | `(0|[1-9][0-9]{0,13})\.[0-9]{2}`, at most 17 bytes | Accept `0.00` through `90071992547409.91`. Multiply the integral part by 100 and add the two fractional digits. Emit a JSON integer. The next hundredth, `90071992547409.92`, is malformed. |
| PSI averages | `(0|[1-9][0-9]{0,2})\.[0-9]{2}`, at most 6 bytes | Accept `0.00` through `100.00`. Emit a JSON integer in hundredths of a percentage point, 0 through 10,000. |
| Link speed, if approved | Canonical integer digits, at most 10 bytes, with `-1` recognized separately | Accept 1 through 2,147,483,647, with the sentinels specified below. |

`duration_ms` is generated by integer monotonic clock arithmetic. Its upper limit is the JSON-safe integer maximum. Treat an invalid internal duration as a report construction failure. No source token is read for carrier.

## Collector manifest and source allowlist

All fields in each row are in order. A designation of optional applies to every field in that row. Unsupported PSI sources and unsupported virtual-link metadata are normal capability differences.

### Linux baseline

| Source | Metric IDs in order | Representation | Completeness |
| --- | --- | --- | --- |
| `/proc/uptime`, first field only | `uptime_cs` | JSON-safe integer centiseconds in the process-visible Linux uptime view, including suspend as reported by procfs. Do not derive a boot time. | Required |
| `uname` via standard library, release field only | `kernel_release` | ASCII string of 1–64 bytes matching `[A-Za-z0-9._+~-]+`. Omit nodename, kernel build string and machine name. | Required |
| `/proc/loadavg`, first three fields only | `load_avg_1m_x100`, `load_avg_5m_x100`, `load_avg_15m_x100` | JSON integers in hundredths of a task. Source `1.25` emits `125`. Load measures runnable or uninterruptible task demand. | Required |
| `/proc/meminfo`, only `SwapTotal`, `SwapFree` | `swap_total_kib`, `swap_free_kib` | Wide decimal strings in KiB. These are size observations and can decrease. Kernel `kB` denotes KiB here. A zero total and free pair is valid. If free exceeds total, retain a valid total and mark free inconsistent. | Required |
| `/proc/pressure/cpu`, `/proc/pressure/memory`, `/proc/pressure/io` | For each resource `cpu`, `memory`, `io`, in that order, emit the prefix `psi_<resource>_<state>_` with suffixes `avg10_pct_x100`, `avg60_pct_x100`, `avg300_pct_x100`, `total_us`, for states `some` then `full`. | Averaged percentages over 10, 60 and 300 seconds use hundredths of a percentage point. Total is a wide counter string in microseconds. Lines and tokens are keyed, so an absent or duplicate key cannot be read as a neighboring value. | Optional |

Always report system-wide CPU `full` as `UNSUPPORTED`, even when the kernel exposes a compatibility row of zeroes. This does not apply to a cgroup PSI scope, which is outside v1. A kernel lacking a pressure resource yields `UNSUPPORTED` for its metrics, while a missing expected field in a readable supported row yields `MISSING`. A malformed supported row does not invalidate other valid resources. Read no other procfs files, sysctls, cgroup trees or environment fields. [Kernel PSI documentation](https://docs.kernel.org/accounting/psi.html) · [Linux uptime interface](https://man7.org/linux/man-pages/man5/proc_uptime.5.html)

### Block storage

Read the selected whole device's `stat` through the `/sys/block/NAME` directory. No partition, `/dev` access, filesystem stat, SMART, benchmarks, or procfs fallback. All eleven base metrics are required. The documented base layout is ordered as follows:

| Index (1-based) | ID | Unit and meaning |
| --- | --- | --- |
| 1 | `reads_completed` | Cumulative operations |
| 2 | `reads_merged` | Cumulative operations |
| 3 | `sectors_read` | Cumulative 512-byte sectors, irrespective of physical sector size |
| 4 | `read_time_ms` | Cumulative milliseconds |
| 5 | `writes_completed` | Cumulative operations |
| 6 | `writes_merged` | Cumulative operations |
| 7 | `sectors_written` | Cumulative 512-byte sectors |
| 8 | `write_time_ms` | Cumulative milliseconds |
| 9 | `io_in_flight` | Instantaneous operations gauge |
| 10 | `io_time_ms` | Cumulative milliseconds charged for I/O activity |
| 11 | `weighted_io_time_ms` | Cumulative weighted milliseconds |

Use wide counter strings except for the JSON-safe gauge. Support a single newline-terminated record with 11 fields, the standard 15- and 17-field layouts, or an append-only extension of up to 32 fields. Validate bounded numeric suffix tokens before accepting the extended layout, then omit them from the report. A shorter historic four-field partition layout is unsupported. Any truncated base layout or unrecognized intermediate layout is malformed. Preserve independently valid base fields when the layout is intact and a base token fails validation. Kernel counters can wrap, reset or be aggregated from different instants. Virtual and stacked devices describe the selected layer. A single snapshot provides no latency or rate measurement. [Kernel block statistics](https://docs.kernel.org/admin-guide/iostats.html)

The approved `stat` show handler observes software accounting and existing requests. Linux 5.15 aggregates counters and inspects existing in-flight requests. In the reviewed Linux 6.8 and 6.18.64 paths, an in-flight request can cause the show handler to call `update_io_ticks`, which advances internal accounting for activity already underway. The read can take kernel locks and walk request tags or per-CPU statistics. This is passive collection with an accounting effect. The reviewed paths submit no storage requests, generate no artificial workload and change no device configuration. [Linux 5.15 show handler](https://github.com/torvalds/linux/blob/v5.15/block/genhd.c#L883-L925) · [Linux 6.8 show handler](https://github.com/torvalds/linux/blob/v6.8/block/genhd.c#L953-L999) · [Linux 6.8 accounting](https://github.com/torvalds/linux/blob/v6.8/block/blk-core.c#L972-L986) · [Linux 6.18.64 show handler](https://github.com/gregkh/linux/blob/v6.18.64/block/genhd.c#L1066-L1107)

**Filesystem safety decision:** Exclude inode collection from v0.3.0. No user-supplied path, mount selector, inode claim, or new `statvfs` call is part of the CLI or envelope. Before reconsidering, use a separately reviewed fixed local filesystem type allowlist, examine mount topology without walking the target, reject autofs, remote and unknown layers, and specify descriptor-based mount-ID and filesystem-type validation. A lexical path check, `mountinfo` alone, and checking filesystem type after resolving a path do not prevent automount or mount-replacement races. Re-test bind mounts, symlinks, replacement and cancellation in disposable mount namespaces before approval. A future inode contract must distinguish `f_files` from usable `f_favail`, reject contradictory readings and distinguish filesystems without inode accounting from a measured lack of free inodes. The existing legacy `--disk-path` behavior is outside the companion boundary.

### Passive network (deferred to v0.4.0)

The proposed sources are `operstate` and the four named `statistics/` files. Resolve them relative to the selected `/sys/class/net/NAME` directory after confinement. TOOLKIT-22B verified the upstream `operstate` path and deferred the group because the required counters can invoke driver callbacks that access hardware registers. Any future counter collection needs source-specific approval. Speed and duplex remain conditional sources. No netlink calls, sockets or use of external commands.

| Source | Metric ID | Contract | Completeness |
| --- | --- | --- | --- |
| `operstate` | `operstate` | Exact Linux enum `unknown`, `notpresent`, `down`, `lowerlayerdown`, `testing`, `dormant`, `up`. The measured enum `unknown` is distinct from an unavailable file. | Required |
| No approved source | `carrier` | Always null with `EXCLUDED_BY_POLICY` in v0.3.0. Reserved boolean field. | Optional |
| `speed` | `link_speed_mbps` | Positive integer through 2,147,483,647 in decimal Mbit/s. Sentinel `-1` or `4294967295` is unsupported. Virtual or driver-reported speed is nominal metadata, with no throughput inference. | Optional |
| `duplex` | `duplex` | `half` or `full`; driver `unknown` is unsupported. | Optional |
| `statistics/rx_errors`, `tx_errors`, `rx_dropped`, `tx_dropped` under `statistics/` | `rx_errors`, `tx_errors`, `rx_dropped`, `tx_dropped` | Cumulative wide counter strings. No cross-field sum or simultaneity assumption. | Required |

Each sysfs attribute is an independent read. Opening with read-only permissions prevents a userspace write through that descriptor. A sysfs show handler may still synchronize with kernel state, wait on locks, run driver code or process a pending state change. Passive collection requires a source review of the handler and the paths it calls.

- Exclude carrier in v0.3.0. Linux v6.8 reads can take RTNL and call `linkwatch_sync_dev()`. That path can process a pending link event, activate or deactivate device queues and emit a state change. Do not open the carrier attribute, look it up through another interface, or infer false from `operstate`. [Linux v6.8 sysfs implementation](https://github.com/torvalds/linux/blob/v6.8/net/core/net-sysfs.c) · [Link event handling](https://github.com/torvalds/linux/blob/007722b8211f7b34fdf21b1e6a9c32497633ea29/net/core/link_watch.c#L166-L187)
- `operstate` observes current state through `READ_ONCE` and checks whether the interface is running on the reviewed upstream path. It does not call link watch or an ethtool handler on that path. Reconfirm this on targeted kernels and verify disappearance and replacement behavior. [Upstream operational-state read](https://github.com/torvalds/linux/blob/007722b8211f7b34fdf21b1e6a9c32497633ea29/net/core/net-sysfs.c#L440-L465)
- Each statistics read goes through `dev_get_stats()` under RCU on the reviewed upstream path. It can fetch the complete stats structure and call a driver stats callback even when one field is returned. Review callback side effects and cost on the supported kernel and device classes. Bound collection to the four named fields and exclude unsupported paths. If the required fields cannot be supported within the passive contract, defer the network group. [Upstream stats read](https://github.com/torvalds/linux/blob/007722b8211f7b34fdf21b1e6a9c32497633ea29/net/core/net-sysfs.c#L823-L845) · [Driver statistics expectations](https://docs.kernel.org/networking/statistics.html)
- Speed and duplex may acquire RTNL or device locks and query driver ethtool settings. Each requires explicit source approval before any read, including a supported kernel and driver scope, review of operational side effects and acceptable blocking behavior. Until then emit `UNSUPPORTED` for both. [Upstream link settings and attributes](https://github.com/torvalds/linux/blob/007722b8211f7b34fdf21b1e6a9c32497633ea29/net/core/net-sysfs.c#L122-L162)

Do not publish interface names, addresses, routes, or DNS. Drops are interface counters and give no evidence of end-to-end packet loss, latency or throughput.

Protocol counters are a separate future opt-in group, with no CLI flag or fields in this release. Future evaluation can allowlist a small set of TCP/UDP keys in `/proc/net/snmp` and IPv6 keys in `/proc/net/snmp6`, require matching header/value counts for paired rows, and label results as namespace totals rather than interface totals. A parser must handle absent tables, duplicate and reordered keys, malformed values, bounded width and unsupported IP versions. [Kernel networking statistics](https://docs.kernel.org/networking/statistics.html)

## Selector and reader trust boundary

Validate names as ASCII before path construction. A block name matches `[A-Za-z0-9][A-Za-z0-9_.-]{0,62}`; an interface name matches the same alphabet with at most 15 bytes. These are deliberately narrower than some kernel naming rules. Reject path separators, dot components, whitespace, colons, leading dashes and raw user paths. Look up exactly one name in each fixed class directory using a directory descriptor. No glob, inventory listing or discovery is needed, so inventory enumeration is limited to zero entries beyond direct lookups.

Open procfs and sysfs roots as directories without following symlinks. Verify their filesystem types on the open descriptors with Linux `fstatfs`. The confinement contract uses Linux `openat2` relative to the verified root with `RESOLVE_BENEATH | RESOLVE_NO_XDEV | RESOLVE_NO_SYMLINKS`. This rejects crossing submounts, including bind mounts, during lookup. The class link itself is the sole final-component exception, opened as a link descriptor with `O_PATH | O_NOFOLLOW` and never followed by the kernel. A bounded `readlinkat` reads that descriptor. If the kernel, sandbox or standard-library platform binding cannot enforce these constraints, return `UNSUPPORTED` before reading a value. Use no weaker path-based fallback. Any additional metadata files require a reviewed change to the allowlist.

The TOOLKIT-21 procfs binding supports Linux x86-64 and AArch64 LP64 ABIs through the Python standard library. It pins the process-visible `/proc` directory with `O_PATH | O_DIRECTORY | O_NOFOLLOW`. Before any metric lookup, `fstatfs` and `fstat` must identify a procfs directory with `PROC_ROOT_INO` (1). Linux installs that inode at the procfs superblock root. Process-specific procfs directories can also receive inode 1 from the general VFS allocator, so a separate root-specific check is required. [Procfs superblock setup](https://github.com/torvalds/linux/blob/v5.15/fs/proc/root.c#L162-L209) · [VFS inode allocator](https://github.com/torvalds/linux/blob/v5.15/fs/inode.c#L902-L923)

The only additional identity path allowed is the single component `driver`. These Linux kernel baselines register that directory directly under the procfs superblock root. Their process and thread lookup tables and subordinate directories do not provide that root entry. The reader requires the directory to open relative to the pinned descriptor using `O_PATH | O_DIRECTORY | O_CLOEXEC` and the same three `openat2` resolve flags as metric lookup. The marker cannot be supplied by a symlink, magic link or submount. The reader neither reads nor lists the marker. It closes the marker descriptor immediately, retaining only the original root descriptor for metric lookup. This is one metadata lookup, checked against the scheduling deadline, with zero source bytes and no report field. An absent, inaccessible or overmounted marker makes procfs observations unavailable. This includes a `subset=pid` procfs view that hides the marker. [Linux 5.15 registration](https://github.com/torvalds/linux/blob/v5.15/fs/proc/root.c#L291-L307) · [Linux 6.8 registration](https://github.com/torvalds/linux/blob/v6.8/fs/proc/root.c#L288-L306) · [Linux 6.18.64 registration](https://github.com/gregkh/linux/blob/v6.18.64/fs/proc/root.c#L373-L391)

The checks establish the filesystem root within the process-visible mount configuration and trusted kernel's procfs layout. A bind of a genuine procfs root can pass. The check provides no attestation of the host, mount namespace or procfs PID namespace. A kernel or privileged administrator that changes the assumed procfs layout is outside this trust boundary.

A failed root metadata check, unavailable binding, or confinement failure leaves affected readings unavailable. At the `openat2` boundary, `EPERM` and `EACCES` return `UNSUPPORTED` because both a confinement syscall denial and an ordinary path permission denial can use those errors. That classification makes no claim about the cause. A permission error from a read on an already-open source returns `PERMISSION_DENIED`. There is no weaker open or retry. The platform's kernel release can still be reported independently.

For selected targets, read the single expected class symlink as data. Resolve relative kernel links lexically, bound the link to 1 KiB and 32 components, and admit only normalized paths below `/sys/devices/` with the exact selected leaf and the class-specific constraints below. The future network group also requires the `net/NAME` suffix. Walk from the trusted sysfs directory descriptor with no symlink following on the resolved components and with verified filesystem and mount identity. Open only allowlisted attribute names relative to that descriptor, with no symlink following. Do not treat final-path `realpath` plus a string prefix as confinement. Verify filesystem and mount identity before reading each opened attribute. Pin descriptors during the read and revalidate the class link and target identity afterward. A disappearing field is missing if the target still matches. If it moved or was replaced, invalidate the group as inconsistent. This is observation of a mutable kernel view, with no claim of an atomic snapshot or detection of every identical-looking ABA replacement.

The block reader pins the process-visible `/sys` as a directory and checks `SYSFS_MAGIC` and kernfs root inode 1. In the reviewed LP64 kernels, kernfs allocates the root first and reserves that inode in the hierarchy's IDR for its lifetime. This distinguishes the filesystem root from a bound subtree. A bind of the actual filesystem root can pass. The check provides no host or namespace attestation. [Kernfs root allocation](https://github.com/torvalds/linux/blob/v6.8/fs/kernfs/dir.c#L952-L987) · [Kernfs inode allocation](https://github.com/torvalds/linux/blob/v6.8/fs/kernfs/dir.c#L605-L651)

The block class-link exception permits only `block/NAME` under that descriptor. Whole-device scope comes from the kernel's top-level `/sys/block` links, which the disk registration path creates for whole disks. Partition registration places partitions below their parent disk and in `/sys/class/block`. The reader uses neither location to select partitions. A bounded empty-path `readlinkat` reads the pinned link as data. The kernel target must start with `../devices/` and end with the exact selected `NAME`, with no empty or additional dot components. Intermediate names depend on the driver. This covers both `../devices/.../block/NAME` and controller-relative routes such as `../devices/.../nvme/nvme0/nvme0n1`. [Whole-disk links](https://github.com/torvalds/linux/blob/v6.8/block/genhd.c#L445-L468) · [Partition registration](https://github.com/torvalds/linux/blob/v6.8/block/partitions/core.c#L329-L362) · [NVMe namespace registration](https://github.com/torvalds/linux/blob/v6.8/drivers/nvme/host/core.c#L3730-L3760) · [Driver-core parent selection](https://github.com/torvalds/linux/blob/v6.8/drivers/base/core.c#L3192-L3214)

Every subsequent open rejects links and mount crossings. The only value source is `stat` on the pinned target directory. Before accepting values, the reader reopens the class link and target and compares the link inode, normalized route and target inode within the pinned filesystem, while the initial descriptors remain open. No serial number, device node or mount information is read. An absent class entry yields `MISSING`. A changed or unverifiable target after initial resolution yields `INCONSISTENT_SOURCE`, or `TIMEOUT` if the deadline elapsed. The group retains every metric entry. This check can detect observable hotplug and replacement during one collection. It provides no physical-device continuity across reports or atomic kernel snapshot. [Kernfs inode lifetime](https://github.com/torvalds/linux/blob/v6.8/fs/kernfs/inode.c#L199-L254)

All new reads run as the invoking user with the standard library. No privilege elevation, shell, writes, device opens, subprocesses, sockets, config discovery, credential reads, keys, wallets, or process environment inspection. Output permits only typed values and fixed labels after validation. Group timestamps, kernel release, uptime and hardware behavior still disclose operational characteristics. The caller decides where stdout goes. There is no automatic file persistence, sharing, or artifact upload.

## Resource contract and worker lifecycle

| Resource | Contract |
| --- | --- |
| Source bytes | At most 64 KiB from each procfs/sysfs source, at most 256 KiB for the invocation. Count raw bytes including rejected content and link metadata. Count bytes from filesystem-identity or mount metadata reads against the same caps if used. |
| Limit handling | Use bounded streaming reads. If the byte budget fills without an observed EOF, classify as oversize without a one-byte lookahead. Check aggregate availability before opening each source. Do not fall back to another source on failure. |
| Work | At most one selected block device and one selected interface. Fixed source list and finite manifest, bounded selector/path lengths and parser tokens, sequential collection, no retries and no directory enumeration. Close descriptors on each success and failure path. |
| Scheduling | Five seconds of monotonic elapsed time. Check before starting each source and after it returns. Reject late data and mark unattempted requested fields `TIMEOUT` unless they have a fixed unavailable reason. Preserve already accepted independent results. Excludes time writing to stdout. |
| Parent response | No hard five-second wall-clock promise. A synchronous read in uninterruptible kernel I/O, a stalled scheduler, or a blocked output consumer can delay return. The deadline bounds scheduling and acceptance of results. |
| Worker lifetime | No tool-owned child or background worker in v0.3.0. Constrain the source set to reviewed kernel observation paths. Exclude operations whose blocking behavior is unacceptable for a synchronous opt-in command. No detached threads or helper processes. |

The Linux source reader makes one native `read` call per bounded chunk. A surfaced `EINTR` makes the source unavailable with `IO_ERROR` before the deadline or `TIMEOUT` at or after it. The reader does not resubmit it. When a read returns bytes, charge all returned bytes before deciding whether the result arrived too late. Kernel restart behavior follows the caller's existing signal disposition. The collector installs no signal handlers or timers.

A timeout around a thread cannot cancel a kernel-blocked read. A subprocess with a parent-owned deadline could return a report before a worker stops, but sending SIGKILL does not guarantee prompt termination of a task in uninterruptible I/O. Waiting to reap loses the response guarantee. Returning immediately leaves a surviving task and repeated invocations could accumulate workers. Reconsider a worker design only if there is an independently validated host-local admission limit that remains in force across parent exit and subsequent invocations, a bounded parent response path, and a responsible reaper. A per-invocation process limit alone is insufficient. None of that infrastructure is needed or approved for this release. Filesystem inode collection is excluded and unreviewed driver-query reads remain outside the synchronous allowlist. This contract accepts a residual kernel-stall risk for approved sources. It neither demonstrates a hard wall-clock guarantee nor closes any future hard-deadline requirement.

## Staging and review gates

The legacy goldens were generated with the published v0.2.0 Checker and Comparator at `fcadfbc6e01917290c3112342553f54c90b17d54` with a fixed clock and mocked Linux readings. The baseline pins CLI abbreviations and early exits, checks typed payloads and duplicate keys, and validates emitted snapshots with the existing Comparator reader. The companion fixture is synthetic. Inodes remain outside the release, and the scheduling deadline needs no background workers. Hard response deadlines and inode support remain unresolved for any future scope that needs them.

The TOOLKIT-21 increment implements the separate companion entry point, its envelope, and the Linux baseline group. Its local validation uses the executable legacy baseline and separate companion acceptance cases for:

- Route isolation and no metric reads for help or invalid arguments. Check empty argv, positional dispatch spellings, exact help alone and mixed help, version options, `--` anywhere, duplicate and reordered options, unknown groups, extra or missing selectors, unknown options, and output mode conflicts. Later stages test valid selectors and combinations as those groups are introduced.
- Exit 0 for complete results or standalone companion help, exit 2 for incomplete results or usage errors, and one stdout document for a JSON report. Check stderr and stdout redaction on invalid input and read failures.
- Synthetic parser errors, valid partial results, zero versus null, exact numeric types and scales, every source token-length limit, range boundaries, nonfinite spellings and measured zero.
- Byte and scheduling caps with an injected clock, descriptor confinement and cleanup, deterministic serialization, no cross-route calls, and no selector or source data on stdout or stderr.

The runtime remains standard-library Python 3.8, 3.10 and 3.12. TOOLKIT-22 may review the block and passive interface groups separately. Require a zero-access assertion for carrier and for speed or duplex before their approval. If a reader cannot demonstrate confinement, passive semantics or acceptable synchronous behavior, omit that source from collection. Future hosted validation should use disposable runners and independent source observations with documented unavailable cases.

PR #7 displayed all eight required contexts and all 16 checks passed. Blocking behavior while checks were pending was not directly observed. Preserve all eight required context names. P2 upload-action XML parser risk, independent ZIP and sanitized hosted-log audit, and single-maintainer review remain open. Python 3.8 is upstream end of life and stays in the test matrix pending a separate policy decision. Hosted diagnostics acceptance remains a release gate.
