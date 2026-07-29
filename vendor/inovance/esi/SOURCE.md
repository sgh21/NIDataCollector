# Inovance SV630N EtherCAT ESI

## Identified drive

- Nameplate model: `SV630NS2R8I`
- Input: single-phase AC 200-240 V, 4.0 A, 50/60 Hz
- Output: three-phase AC 0-240 V, 2.8 A, 0-500 Hz, 400 W
- Official search API: `https://www.inovance.com/portal-front/api/home/search?key=SV630NS2R8I&showChannel=2`
- Download authorization API: `https://www.inovance.com/portal-front/api/common/download/before`
- Downloaded on: 2026-07-16

## Selected ESI

The exact-model official search result selects document `0302BC91-RCE`,
`INOVANCE_SV630N_1Axis_V16.xml`, edition/compatibility `H0E-96=37.16/6A00`.

| Repository file | Official document | Official edition | Size | SHA-256 |
|---|---|---|---:|---|
| `sv630n/INOVANCE_SV630N_1Axis_V16_A01.xml` | `0302BC91-RCE/A01/INOVANCE_SV630N_1Axis_V16.xml` | `H0E-96=37.16/6A00` | 380072 | `E6F39FD4E0F8801C83EC3AC796E138FE3EE1566CB94BB28285B93538FDB9E4A1` |
| `sv630n/INOVANCE_SV630N_1Axis_V16_A04.xml` | `0302BM53-RCE/A04/INOVANCE_SV630N_1Axis_V16.xml` | `H01-00=3704.8/H00-02=000.00/H01-01=3703.1/H00-06=000.00/H0E-96=037.16/F000` | 380072 | `E6F39FD4E0F8801C83EC3AC796E138FE3EE1566CB94BB28285B93538FDB9E4A1` |

The A01 and A04 downloads are byte-for-byte identical. The XML declares:

- EtherCAT type: `InoSV630N`
- Device name: `SV630N_1Axis_03716`
- Vendor ID: `0x00100000`
- Product code: `0x000C0112`
- Revision: `0x00010000`

Those three identity values exactly match the values read from live ECI3428
EtherCAT node 0. The previously considered SV660N ESI is not used because the
physical nameplate proves this platform uses SV630NS2R8I drives.
