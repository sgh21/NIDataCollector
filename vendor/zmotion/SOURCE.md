# ZMotion Windows x64 vendor package

## Source

- Vendor: Shenzhen ZMotion Technology Co., Ltd.
- Official download page: https://www.zmotionglobal.com/download_list_21.html
- Direct package URL: https://www.zmotionglobal.com/upload/Windows%20Python%20%2864%29.zip
- Page entry: `Windows Python (64)`
- Page release date: 2025-11-27
- Original package name: `Windows Python (64).zip`
- Architecture: Windows x64 / PE machine 0x8664
- Downloaded on: 2026-07-16

## Repository locations and hashes

| File | Version | SHA-256 |
|---|---:|---|
| `archive/Windows Python (64).zip` | vendor archive | `FCBBD05CBAC5E02034BD2CE0C4CF52C7AA177A4574BD9EDB73B26104F31A1D32` |
| `windows/x64/zauxdll.dll` | 2.1.1.0 | `D61011B39E0CDB79BB4C89AE497844E27871B993CC1B408E5A12E428063883F5` |
| `windows/x64/zmotion.dll` | 4.8.6.64 | `A6938DEDC08352F749C1E551B2945D0BD9EDE5647D9FBF9B6824A593BC9DE4FE` |
| `windows/x64/zauxdll.lib` | x64 import library | `5F527030161C5DC987E1A19E1C8FCEDB9DBCBA89158C738169940D30545D887E` |
| `windows/x64/zauxdll2.h` | API header | `E35988AE304F902CC459A755966D486302876FF43A6905CCF77E36A2A27E6E32` |
| `reference/zauxdllPython.py` | vendor reference wrapper | `792808B841BCC398338AAF128CA3A052AFB4A7C57FCA261FAE92810D682FD0D7` |

The application does not install or copy these DLLs into Conda, Python, Windows,
or a global search path. `src/lpmc/native.py` resolves this directory from the
repository root and temporarily registers only this directory for dependency
loading.

The vendor Python wrapper is preserved as reference material only. The project
uses typed signatures from `zauxdll2.h` and avoids the wrapper's dependency on
the process working directory.

## ZDevelop engineering tool

- Official product page: https://www.zmotionglobal.com/download_list_14.html
- Direct package URL: https://www.zmotionglobal.com/upload/ZDevelop3.10.10.zip
- Original package name: `ZDevelop3.10.10.zip`
- Package version: 3.10.10
- Official release date: 2023-08-23
- Downloaded on: 2026-07-16
- Archive location: `tools/archive/ZDevelop3.10.10.zip`
- Extracted location: `tools/ZDevelop3.10.10/ZDevelop3.10.10/ZDevelop3.10.10/`
- Archive SHA-256: `9AB8360460E905E6B4C6ADA8DA6F833AF9F1C2F2D25F0BAF93F3953C77758463`
- `ZDevelop.exe` architecture: Windows x86 / PE machine `0x014C`
- `ZDevelop.exe` SHA-256: `5EB7138B44D44E32E78AC2125F081540C1DA991E6E35C54AF52239F09F26F1B7`

ZDevelop is a portable repository-local tool and was not installed into
Windows or a Conda environment. Its own 3.10 documentation says controller
program source cannot be uploaded from a controller; therefore a full source
backup cannot be reconstructed from the ECI3428. Use the repository's
read-only JSON snapshot before any commissioning writes.
