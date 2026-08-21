# ZMotion Windows x64 runtime

- Vendor: Shenzhen ZMotion Technology Co., Ltd.
- Official page: https://www.zmotionglobal.com/download_list_21.html
- Original package: `Windows Python (64).zip`
- Direct package URL: https://www.zmotionglobal.com/upload/Windows%20Python%20%2864%29.zip
- Page release date: 2025-11-27
- Downloaded: 2026-07-16
- Architecture: Windows x64 / PE machine `0x8664`
- Original archive SHA-256:
  `FCBBD05CBAC5E02034BD2CE0C4CF52C7AA177A4574BD9EDB73B26104F31A1D32`

Only the two runtime DLLs required by the application are retained:

| File | Version | SHA-256 |
|---|---:|---|
| `windows/x64/zauxdll.dll` | 2.1.1.0 | `D61011B39E0CDB79BB4C89AE497844E27871B993CC1B408E5A12E428063883F5` |
| `windows/x64/zmotion.dll` | 4.8.6.64 | `A6938DEDC08352F749C1E551B2945D0BD9EDE5647D9FBF9B6824A593BC9DE4FE` |

`src/lpmc/native.py` resolves this directory from the repository root and
temporarily adds only this directory to the Windows DLL search path. The files
are not copied into Conda, Python, Windows, or another global directory.
