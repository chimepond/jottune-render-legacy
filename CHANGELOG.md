# Changelog

Copyright (c) 2026 Nenad Micic. SPDX-License-Identifier: Apache-2.0

## Unreleased

First public version.

- `convert` writes a new MP3 or WAV from a local audio file. `stream` relays
  a file, standard input or an HTTP(S) stream to standard output or to a
  local Icecast source mount.
- Routes: Keys stereo, binaural stereo, first- and third-order Ambisonics in
  ACN/SN3D, and a synthetic 7.1.4 speaker bed. Profiles `keysH`, `linH` and
  `tanhH` from 5 to 90 degrees in steps of 5, optionally mirrored.
- A network stream is read as one named format, MP3 unless `--input-format`
  says otherwise, through a loopback proxy that connects only to the
  stream's origin and to public addresses.
- The decoder, the filter and the encoder each run confined: `sandbox-exec`
  on macOS, Landlock and seccomp on Linux. `--confine require` is the
  default.
- Builds against JotTune Synth 0.1.0. Tested with FFmpeg 6.1.1 on Linux
  x86-64 and FFmpeg 8.0.1 on macOS arm64.
