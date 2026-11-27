# Security

Send suspected security vulnerabilities privately to
[support@chimepond.com](mailto:support@chimepond.com). Include the affected
version, the operating system, the FFmpeg version, a description and a
minimal reproduction when safe. Do not post credentials or private
recordings in a public issue. A public issue is not a private reporting
channel, and GitHub private vulnerability reporting is an option only when
it is enabled on the published repository.

This beta has no long-term support commitment or guaranteed response time.

## What a stream server can and cannot do

`jottune-render stream URL` reads bytes chosen by the server at that URL.
The tool assumes that the server may be hostile and that FFmpeg, which
parses those bytes, may have a bug the server can reach.

- **The server does not choose the parser.** A network stream is read as
  one named format, MP3 unless `--input-format` says otherwise, with the
  matching decoders only. A playlist, another container or another codec
  sent in its place is an error.
- **The server cannot point the client at a local service.** The decoder
  has no network access except a loopback proxy inside `jottune-render`.
  The proxy connects to the host and port on the command line. It connects
  to any other target, such as the target of a redirect, only when every
  address that name resolves to is public.
- **A fault in a stage stays in that stage.** The decoder, the filter and
  the encoder each run with only the files and ports their role needs
  (`--confine`, required by default). A stage cannot start another program,
  read a home directory, change or remove a file, listen for connections or
  signal another process. The stages inherit no tokens, proxy settings or
  FFmpeg switches from the caller's environment.
- **Stage messages cannot drive the terminal.** No stage has the terminal
  open, and control characters in a stage's messages are replaced before
  they are printed.

A report is in scope when a stream, a file or a redirect makes the tool
cross one of these lines, or when the confinement allows something the
README says it prevents.

## Limits

The stages are narrowed. They are not isolated in a container or a virtual
machine.

- A server can still end the relay. It can close the connection, send data
  that is not the expected format, or trigger a decoder fault. The command
  then exits with an error, so run a relay under a supervisor.
- A stage has no memory or processor ceiling.
- A compromised decoder can ask the proxy for any public address, and it
  can read what it was granted: system libraries, certificate stores and
  the stream itself.
- On Linux a stage can still `stat` a path it cannot open. It learns
  whether a guessed name exists, its size and its times. It does not get
  the contents or a directory listing.
- On Linux the network rule names a TCP port, not an address, so the one
  granted port number is reachable on any host. On macOS the rule names
  loopback.
- The Linux launcher is tested on x86-64. Kernels before Linux 6.2, and
  before 6.7 for a network input or an Icecast output, cannot apply every
  rule. `--confine require` refuses to run there, and `best-effort`
  applies the rest.
- On macOS the confinement uses `sandbox-exec`, which Apple marks as
  deprecated. On a system that no longer applies profiles,
  `--confine require` refuses to run.
- On macOS a stage can still message the system services that Apple's
  baseline profile opens to every sandboxed process, such as logging,
  preferences and certificate trust.
- A local file and standard input are detected from their content unless
  `--input-format` names the format. Name it for a file from a source you
  do not trust.
- The Icecast source password is passed to FFmpeg as an argument and is
  visible to local process inspection. Use a dedicated source credential.

Copyright (c) 2026 Nenad Micic. SPDX-License-Identifier: Apache-2.0
